"""Authorized chance-event prose is distinct from protected mechanics and guidance."""

import asyncio

import pytest

from core.config import settings
from core.schemas import (
    AuditVerdict,
    EvidenceAuditVerdict,
    ChanceEvent,
    ChanceEventResult,
    RoundResolution,
    SecretAdjudication,
    StructuredChanceRule,
)
from logic.dice import combine_private_guidance, structured_rule_text
from logic.llm.errors import LLMResolutionError, PrivacyDisclosureError
from logic.llm.validation import check_public_output, matched_event_effect_fragments
from logic.llm_manager import LLMContextManager
from logic.models import RoundActions
from support import FakeClient, secret_check

EFFECT = (
    'A tiny automaton enters. It shouts: "Tis but a loose rivet! '
    'Have at you, coal-scoundrels!" before leaving. A red lantern falls.'
)
RULE = StructuredChanceRule(chance_percent=5, cadence="per_round", scope="shared", effect=EFFECT)
GUIDANCE = combine_private_guidance("Keep the story going.", RULE)
DIALOGUE = 'The automaton shouts, "Tis but a loose rivet! Have at you, coal-scoundrels!"'


def occurrence(roll=4, source=None):
    return ChanceEventResult(
        event=ChanceEvent(
            source_rule=source or structured_rule_text(RULE),
            trigger="per_round",
            occurrence="round",
            chance_percent=5,
        ),
        roll=roll,
        occurred=roll <= 5,
    )


def narrative(text):
    return RoundResolution(global_narrative=text, player_resolutions={})


@pytest.mark.parametrize("text", [DIALOGUE, "Tis but a loose rivet!", "A tiny automaton enters."])
def test_authored_effect_is_allowed_only_after_authoritative_success(text):
    output = narrative(text)
    check_public_output(output, {}, GUIDANCE, private_events=[occurrence()], chance_rule=RULE)
    for events in ([], [occurrence(6)], [occurrence(source="Some other rule")]):
        with pytest.raises(PrivacyDisclosureError, match="unrevealed private event effect"):
            check_public_output(output, {}, GUIDANCE, private_events=events, chance_rule=RULE)


@pytest.mark.parametrize(
    "leak",
    [
        "The chance was 5%.",
        "scope: shared",
        "cadence: per_round",
        "chance_percent: 5",
        "The private check rolled 4.",
        "Keep the story going.",
        "The password is XY.",
    ],
)
def test_authorized_effect_never_exempts_private_mechanics_or_freeform_secrets(leak):
    guidance = combine_private_guidance("Keep the story going. Password: XY", RULE)
    with pytest.raises(PrivacyDisclosureError):
        check_public_output(
            narrative(DIALOGUE + " " + leak),
            {"event-0": 4},
            guidance,
            private_events=[occurrence()],
            chance_rule=RULE,
        )


def test_only_published_effect_fragments_are_eligible_for_later_references():
    revealed = matched_event_effect_fragments(narrative(DIALOGUE), RULE, [occurrence()])
    check_public_output(
        narrative("They recall the cry, 'Have at you, coal-scoundrels!'"),
        {},
        GUIDANCE,
        private_events=[occurrence(90)],
        chance_rule=RULE,
        revealed_effect_fragments=revealed,
    )
    with pytest.raises(PrivacyDisclosureError, match="unrevealed"):
        check_public_output(
            narrative("A red lantern falls."),
            {},
            GUIDANCE,
            chance_rule=RULE,
            revealed_effect_fragments=revealed,
        )


def test_matching_private_fragment_is_model_only_repair_hint():
    with pytest.raises(PrivacyDisclosureError) as exc:
        check_public_output(narrative("The password is XY."), {}, "Password: XY")
    assert "XY" not in str(exc.value)
    assert "XY" in exc.value.repair_hint


def test_observable_trigger_text_is_not_itself_private_mechanics():
    rule = StructuredChanceRule(
        chance_percent=5,
        cadence="condition",
        scope="shared",
        effect=EFFECT,
        trigger="A player enters the tavern. The door creaks.",
    )
    guidance = structured_rule_text(rule)
    check_public_output(narrative("The door creaks."), {}, guidance, chance_rule=rule)
    with pytest.raises(PrivacyDisclosureError):
        check_public_output(narrative(f"Trigger: {rule.trigger}"), {}, guidance, chance_rule=rule)


def test_per_player_success_does_not_authorize_another_private_recipient():
    rule = RULE.model_copy(update={"scope": "per_player"})
    guidance = structured_rule_text(rule)
    event = ChanceEventResult(
        event=ChanceEvent(
            source_rule=guidance,
            trigger="per_round",
            occurrence="Alice matched the normalized trigger",
            chance_percent=5,
        ),
        roll=4,
        occurred=True,
    )
    check_public_output(
        narrative(DIALOGUE),
        {},
        guidance,
        private_events=[event],
        chance_rule=rule,
        recipient="Alice",
    )
    with pytest.raises(PrivacyDisclosureError, match="unrevealed"):
        check_public_output(
            narrative(DIALOGUE),
            {},
            guidance,
            private_events=[event],
            chance_rule=rule,
            recipient="Bob",
        )
    public = matched_event_effect_fragments(narrative(DIALOGUE), rule, [event])
    check_public_output(
        narrative(DIALOGUE),
        {},
        guidance,
        private_events=[event],
        chance_rule=rule,
        recipient="Bob",
        revealed_effect_fragments=public,
    )


def test_private_repair_hint_not_written_to_ordinary_logs(monkeypatch, caplog):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)
    monkeypatch.setattr(settings.llm, "max_retries", 1)

    async def run():
        calls = []

        def respond(call):
            calls.append(call)
            if len(calls) == 1:
                return RoundResolution(
                    global_narrative="The password is CASE_XY.",
                    player_resolutions={"Alice": "Alice waits."},
                )
            return RoundResolution(
                global_narrative="The room stays quiet.",
                player_resolutions={"Alice": "Alice waits."},
            )

        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("A room.", "Password: CASE_XY")
        await manager.generate_resolution({"Alice": "Wait."})
        assert len(calls) == 2
        assert "CASE_XY" in calls[1]["messages"][-1]["content"]
        assert "named private literal" in calls[1]["messages"][-1]["content"]
        assert "CASE_XY" not in caplog.text
        await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("secret_mode", [False, True])
def test_triggered_event_commits_audience_scoped_fragments(monkeypatch, secret_mode):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)
    monkeypatch.setattr(settings.llm, "max_retries", 0)

    async def run():
        output = DIALOGUE
        owner = "Alice"

        def respond(call):
            schema = call["response_format"]
            if schema is EvidenceAuditVerdict:
                return schema(
                    partial_progress=[],
                    exposure_results=[],
                    discovery_claims=[],
                    regular_results=[],
                    preserved=True,
                    findings=[],
                )
            if schema is AuditVerdict:
                if (
                    "previously_witnessed_effect" in call["messages"][-1]["content"]
                    and output == DIALOGUE
                ):
                    return AuditVerdict(
                        preserved=False,
                        corrections=["The event repeats without a successful roll."],
                    )
                return AuditVerdict(preserved=True, corrections=[])
            data = dict(
                global_narrative=output,
                player_resolutions={"Alice": "Alice waits.", "Bob": "Bob waits."},
            )
            if secret_mode:
                return SecretAdjudication(
                    **data,
                    secret_resolutions={owner: "A red lantern falls."},
                    discoveries={owner: ""},
                )
            return RoundResolution(**data)

        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("A tavern.", GUIDANCE)
        manager.configure_chance_rule(RULE)
        manager.configure_secret_actions(secret_mode)
        actions = RoundActions(
            {"Alice": "Wait.", "Bob": "Wait."},
            {},
            {"Alice": "Observe privately."} if secret_mode else {},
        )
        if secret_mode:
            actions.secret_checks = {"Alice": secret_check()}
        prepared = await manager.stage_resolution(actions, {}, set(), [occurrence()])
        assert not manager._revealed_effect_fragments
        assert not manager._private_effect_fragments
        assert prepared.revealed_effect_fragments
        assert "a red lantern falls" not in prepared.revealed_effect_fragments
        manager.commit_resolution(prepared)
        assert manager._revealed_effect_fragments == prepared.revealed_effect_fragments
        # A subsequent narrative may refer to the published dialogue even after history compaction.
        manager.history.clear()
        if secret_mode:
            # A private-only fragment is not a public disclosure authorization.
            assert "a red lantern falls" in manager._private_effect_fragments["Alice"]
            output = "A red lantern falls."
            with pytest.raises(LLMResolutionError, match="unrevealed"):
                await manager.stage_resolution(actions, {}, set(), [occurrence(99)])
        else:
            with pytest.raises(LLMResolutionError, match="contradicted"):
                await manager.stage_resolution(actions, {}, set(), [occurrence(99)])
        output = "Alice recalls the cry: 'Have at you, coal-scoundrels!'"
        recall = await manager.stage_resolution(actions, {}, set(), [occurrence(99)])
        assert "recalls" in recall.result.global_narrative
        if secret_mode:
            owner = "Bob"
            other = RoundActions(
                {"Alice": "Wait.", "Bob": "Wait."}, {}, {"Bob": "Observe privately."}
            )
            other.secret_checks = {"Bob": secret_check()}
            with pytest.raises(LLMResolutionError, match="unrevealed"):
                await manager.stage_resolution(other, {}, set(), [occurrence(99)])
        manager.set_genesis("A different tavern.", GUIDANCE)
        assert not manager._revealed_effect_fragments
        assert not manager._private_effect_fragments
        await manager.close()

    asyncio.run(run())
