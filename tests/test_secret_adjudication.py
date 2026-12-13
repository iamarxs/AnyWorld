"""Grounded secret checks and public projection, without network access."""

import asyncio
import json

import pytest
from pydantic import ValidationError

from core.config import settings
from core.schemas import (
    EvidenceAuditVerdict,
    RoundResolution,
    SecretAdjudication,
    SecretCheck,
    SecretDicePlan,
)
from logic.llm.prompts import resolution_prompt
from logic.llm.response_schemas import participant_schema
from logic.llm_manager import LLMContextManager, LLMResolutionError
from logic.models import RoundActions, PreparedResolution
from logic.secret_actions import secret_outcomes, discovery_entries
from support import FakeClient, secret_check
from test_engine import build_started_game, payload


@pytest.mark.parametrize("observers", [(), ("Bob",)])
def test_all_roll_values_have_one_contextual_outcome(observers):
    for roll in range(101):
        result = secret_outcomes({"Alice": secret_check(True, observers)}, {"Alice": roll})["Alice"]
        assert "failure_cost" not in result
        assert result["outcome"] == (
            "failure"
            if roll < 40
            else ("partial_success" if roll < 60 else "success" if roll < 86 else "perfect_success")
        )
        assert result["discovery"] == (
            "exposed"
            if observers and roll < 20
            else "optional_hint" if observers and 60 <= roll < 86 else "none"
        )


def test_no_roll_is_not_roll_zero_and_unavailable_is_not_automatic_success():
    checks = {"Alice": secret_check()}
    assert secret_outcomes(checks, {})["Alice"]["outcome"] == "automatic_success"
    with pytest.raises(LLMResolutionError):
        secret_outcomes(checks, {"Alice": 0})
    unavailable = SecretCheck(
        mode="unavailable",
        obstacle="The box is empty.",
        failure_cost="",
        observers=[],
        identifies_actor=False,
        contest="",
        custody="none",
        custodian="",
    )
    assert secret_outcomes({"Alice": unavailable}, {})["Alice"]["outcome"] == "unavailable"
    with pytest.raises(LLMResolutionError):
        secret_outcomes({"Alice": secret_check(True)}, {})
    with pytest.raises(LLMResolutionError):
        secret_outcomes({"Alice": secret_check(True)}, {"Alice": True})


@pytest.mark.parametrize("provider", ["compatible", "openai"])
def test_plan_schema_requires_grounded_exact_decisions(provider):
    schema = participant_schema(
        SecretDicePlan, ("Alice", "Bob"), provider=provider, secret_names=("Alice",)
    )
    encoded = schema.model_json_schema()
    assert encoded["properties"]["secret_checks"]["required"] == ["Alice"]
    assert "SecretCheck" in encoded["$defs"]
    base = dict(
        rolls={"Alice": False, "Bob": False},
        hidden_rolls=[],
        hidden_roll_sources={},
        chance_events=[],
    )
    assert schema(**base, secret_checks={"Alice": secret_check()}).secret_rolls == {"Alice": False}
    for invalid in ({}, {"Bob": secret_check()}, {"Alice": True}):
        with pytest.raises(ValidationError):
            schema(**base, secret_checks=invalid)
    for update in ({"obstacle": ""}, {"failure_cost": ""}, {"observers": [""]}):
        with pytest.raises(ValidationError):
            SecretCheck.model_validate({**secret_check(True).model_dump(), **update})
    with pytest.raises(ValidationError):
        SecretCheck.model_validate({**secret_check().model_dump(), "observers": ["Bob"]})


def test_contests_do_not_duplicate_resources_or_favor_submission_order():
    checks = {name: secret_check(True, contest="one-key") for name in ("Alice", "Bob")}
    for ordered in (checks, dict(reversed(list(checks.items())))):
        results = secret_outcomes(ordered, {"Alice": 96, "Bob": 76})
        assert results["Alice"]["outcome"] == "perfect_success"
        assert results["Bob"]["outcome"] == "failure"
        tied = secret_outcomes(ordered, {"Alice": 96, "Bob": 96})
        assert all(item["outcome"] == "failure" for item in tied.values())
    with pytest.raises(ValidationError):
        SecretDicePlan(
            rolls={"Alice": False}, hidden_rolls=[], secret_checks={"Alice": checks["Alice"]}
        )


def test_missing_exposure_is_structural_not_keyword_matching():
    contract = secret_outcomes({"Alice": secret_check(True, ("Bob",))}, {"Alice": 0})
    with pytest.raises(LLMResolutionError, match="missing"):
        discovery_entries({"Alice": ""}, contract, ("Alice", "Bob"))
    text = "Bob catches Alice trying to take the brass key."
    assert discovery_entries({"Alice": text}, contract, ("Alice", "Bob")) == {"Bob": [text]}
    private_failure = secret_outcomes({"Alice": secret_check(True)}, {"Alice": 0})
    assert discovery_entries({"Alice": ""}, private_failure, ("Alice", "Bob")) == {}
    with pytest.raises(LLMResolutionError):
        discovery_entries({"Alice": text}, private_failure, ("Alice", "Bob"))


def test_alarm_can_reveal_a_clue_without_identifying_the_actor():
    check = secret_check(True, ("Bob",)).model_copy(update={"identifies_actor": False})
    outcome = secret_outcomes({"Alice": check}, {"Alice": 0})
    assert outcome["Alice"]["discovery"] == "clue"
    clue = "Bob hears the alarm on the box ring."
    assert discovery_entries({"Alice": clue}, outcome, ("Alice", "Bob")) == {"Bob": [clue]}
    with pytest.raises(LLMResolutionError, match="anonymous"):
        discovery_entries(
            {"Alice": "The alarm reveals Alice's actions."}, outcome, ("Alice", "Bob")
        )


def test_optional_hint_is_projected_only_when_observed():
    outcome = secret_outcomes({"Alice": secret_check(True, ("Bob",))}, {"Alice": 81})
    assert outcome["Alice"]["discovery"] == "optional_hint"
    clue = "Bob catches a brief movement nearby."
    assert discovery_entries({"Alice": clue}, outcome, ("Alice", "Bob")) == {"Bob": [clue]}
    assert discovery_entries({"Alice": ""}, outcome, ("Alice", "Bob")) == {}
    with pytest.raises(LLMResolutionError, match="anonymous"):
        discovery_entries({"Alice": "Bob sees Alice move."}, outcome, ("Alice", "Bob"))
    with pytest.raises(LLMResolutionError, match="empty or contain prose"):
        discovery_entries({"Alice": " "}, outcome, ("Alice", "Bob"))
    perfect = secret_outcomes({"Alice": secret_check(True, ("Bob",))}, {"Alice": 96})
    with pytest.raises(LLMResolutionError, match="authorized"):
        discovery_entries({"Alice": clue}, perfect, ("Alice", "Bob"))


@pytest.mark.parametrize("identifies_actor", [True, False])
def test_failed_pickpocket_notifies_the_victim_even_above_catastrophic_threshold(identifies_actor):
    check = secret_check(True, ("Witness", "Bob"), theft_victim="Bob").model_copy(
        update={"identifies_actor": identifies_actor}
    )
    contract = secret_outcomes({"Alice": check}, {"Alice": 27})
    assert contract["Alice"]["outcome"] == "failure"
    assert contract["Alice"]["discovery"] == ("exposed" if identifies_actor else "clue")
    for missing in ("", "Discoveries: none."):
        with pytest.raises(LLMResolutionError, match="missing"):
            discovery_entries({"Alice": missing}, contract, ("Alice", "Witness", "Bob"))
    text = (
        "Bob catches Alice reaching into his pocket."
        if identifies_actor
        else "Bob feels a hand tug at his pocket."
    )
    assert discovery_entries({"Alice": text}, contract, ("Alice", "Witness", "Bob")) == {
        "Bob": [text]
    }
    assert secret_outcomes({"Alice": check}, {"Alice": 96})["Alice"]["discovery"] == "none"
    with pytest.raises(ValidationError, match="Individual custody"):
        SecretCheck.model_validate({**check.model_dump(), "custody": "individual", "custodian": ""})


@pytest.mark.parametrize("provider", ["compatible", "openai"])
def test_discovery_schema_cannot_emit_none_or_denials_for_unobserved_actions(provider):
    schema = participant_schema(
        SecretAdjudication, ("Alice", "Bob"), provider=provider, secret_names=("Alice",)
    )
    props = schema.model_json_schema()["properties"]
    assert props["discoveries"]["properties"]["Alice"]["enum"] == [""]
    data = dict(
        global_narrative="The party waits.",
        player_resolutions={"Alice": "Waits.", "Bob": "Waits."},
        secret_resolutions={"Alice": "You take the key."},
        discoveries={"Alice": ""},
    )
    schema(**data)
    for text in ("none", "Bob notices nothing."):
        with pytest.raises(ValidationError):
            schema(**{**data, "discoveries": {"Alice": text}})
    schema(**{**data, "global_narrative": "The northern route is now known."})


@pytest.mark.parametrize("provider", ["compatible", "openai"])
def test_optional_hint_schema_permits_empty_or_observed_clue(provider):
    schema = participant_schema(
        SecretAdjudication,
        ("Alice", "Bob"),
        provider=provider,
        secret_names=("Alice",),
        optional_hint_names=("Alice",),
    )
    prop = schema.model_json_schema()["properties"]["discoveries"]["properties"]["Alice"]
    assert prop == {"type": "string"}
    data = dict(
        global_narrative="The party waits.",
        player_resolutions={"Alice": "Waits.", "Bob": "Waits."},
        secret_resolutions={"Alice": "You take the key."},
    )
    for clue in ("", "Bob catches a brief movement nearby."):
        schema(**data, discoveries={"Alice": clue})
    with pytest.raises(ValidationError):
        schema(**data, discoveries={"Alice": " "})


@pytest.mark.parametrize("roll", [None, 0, 27, 81, 96])
def test_public_projection_uses_audited_facts_and_preserves_regular_actions(monkeypatch, roll):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)

    async def run():
        discovery = {
            0: "Bob catches Alice trying to take the brass key.",
            27: "Bob catches Alice trying to take the brass key.",
            81: "Bob catches a brief movement nearby.",
        }.get(roll, "")
        facts = RoundResolution(
            player_resolutions={
                "Alice": "Alice asks about tea and receives a yes.",
                "Bob": "Bob reads the chart and finds the northern route.",
            },
            global_narrative="The northern route is now known.",
        )
        proposal = SecretAdjudication(
            **facts.model_dump(),
            discoveries={"Alice": discovery},
            secret_resolutions={
                "Alice": (
                    "PRIVATE_OUTCOME: the attempt fails."
                    if roll in (0, 27)
                    else (
                        "PRIVATE_OUTCOME: the key is yours; Bob notices a brief movement."
                        if roll == 81
                        else "PRIVATE_OUTCOME: the key is yours. Discoveries: none."
                    )
                )
            },
        )
        requests = []

        def respond(call):
            schema = call["response_format"]
            requests.append(schema)
            if schema is EvidenceAuditVerdict:
                if roll == 81:
                    assert "matching anonymous" in call["messages"][-1]["content"]
                return EvidenceAuditVerdict(
                    partial_progress=[],
                    exposure_results=[],
                    discovery_claims=[],
                    regular_results=[],
                    preserved=True,
                    findings=[],
                )
            if issubclass(schema, SecretAdjudication):
                from logic.llm.prompts import SECRET_ADJUDICATION_SYSTEM, SECRET_OUTCOME_RULES

                system = call["messages"][0]["content"]
                assert system.startswith(SECRET_ADJUDICATION_SYSTEM)
                assert "PRIVATE_SYSTEM" in system
                assert "Mandatory adjudication and privacy rules take precedence" in system
                assert SECRET_OUTCOME_RULES in call["messages"][-1]["content"]
                return schema.model_validate(proposal.model_dump())
            raise AssertionError(f"Unexpected generation schema: {schema}")

        manager = LLMContextManager(FakeClient(respond))
        manager.configure_secret_actions(True)
        manager.set_genesis("PRIVATE_GENESIS")
        manager.system_prompt = {"role": "system", "content": "PRIVATE_SYSTEM"}
        manager.memory = {"role": "system", "content": "PRIVATE_MEMORY"}
        manager.history = [{"role": "user", "content": "PRIVATE_HISTORY"}]
        manager.opening_private_messages = {"Alice": "PRIVATE_ROLE"}
        actions = RoundActions(
            {"Alice": "Ask about tea.", "Bob": "Read the chart."}, {}, {"Alice": "PRIVATE_ATTEMPT"}
        )
        actions.secret_checks = {
            "Alice": secret_check(
                roll is not None,
                ("Bob",) if roll is not None else (),
                theft_victim="Bob" if roll == 27 else "",
            )
        }
        actions.secret_dice = {} if roll is None else {"Alice": roll}
        before = list(manager.history)
        staged = await manager.stage_resolution(actions, {}, set())
        assert manager.history == before
        assert len(requests) == 2
        assert issubclass(requests[0], SecretAdjudication)
        assert requests[1] is EvidenceAuditVerdict
        public = staged.result.player_resolutions
        assert "receives a yes" in public["Alice"] and "northern route" in public["Bob"]
        assert staged.result.global_narrative == facts.global_narrative
        if discovery:
            assert public["Bob"].endswith(discovery)
        assert "PRIVATE_OUTCOME" not in json.dumps(public)
        assert "Discoveries: none" not in staged.result.secret_resolutions["Alice"]
        manager.commit_resolution(staged)
        assert "PRIVATE_OUTCOME" in manager.history[-1]["content"]
        assert "Discoveries: none" not in manager.history[-1]["content"]
        await manager.close()

    asyncio.run(run())


def test_secret_round_schema_and_validation_allow_an_uneventful_public_update():
    from logic.llm.validation import check_semantics
    from core.schemas import SecretRoundResolution

    schema = participant_schema(SecretRoundResolution, ("Alice", "Bob"), secret_names=("Alice",))
    data = dict(
        player_resolutions={"Alice": "Alice waits.", "Bob": "Bob waits."},
        global_narrative="The party continues waiting.",
        secret_resolutions={"Alice": "You quietly take the key."},
    )
    result = schema(**data)
    check_semantics(result, ("Alice", "Bob"))
    with pytest.raises(ValidationError):
        schema(**{**data, "global_narrative": ""})
    for blank in ("", " "):
        with pytest.raises(LLMResolutionError, match="empty required narrative"):
            check_semantics(
                SecretRoundResolution(**{**data, "global_narrative": blank}), ("Alice", "Bob")
            )


def test_missing_shared_result_is_repaired_before_commit(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)
    monkeypatch.setattr(settings.llm, "max_retries", 1)

    async def run():
        calls = []

        def respond(call):
            schema = call["response_format"]
            if schema is EvidenceAuditVerdict:
                return EvidenceAuditVerdict(
                    partial_progress=[],
                    exposure_results=[],
                    discovery_claims=[],
                    regular_results=[],
                    preserved=True,
                    findings=[],
                )
            assert issubclass(schema, SecretAdjudication)
            calls.append(call)
            return SecretAdjudication(
                global_narrative=(
                    "" if len(calls) == 1 else "The conversation continues over drinks."
                ),
                player_resolutions={"Alice": "Alice denies the claim.", "Bob": "Bob takes a sip."},
                secret_resolutions={},
                discoveries={},
            )

        manager = LLMContextManager(FakeClient(respond))
        manager.configure_secret_actions(True)
        manager.set_genesis("A tavern.")
        staged = await manager.stage_resolution(
            RoundActions({"Alice": "Deny it.", "Bob": "Sip."}, {}), {}, set()
        )
        assert manager.history == [] and len(calls) == 2
        assert staged.result.global_narrative == "The conversation continues over drinks."
        manager.commit_resolution(staged)
        assert "The conversation continues" in manager.history[-1]["content"]
        await manager.close()

    asyncio.run(run())


def test_automatic_secret_does_not_sample_dice_in_engine(tmp_path, monkeypatch):
    async def run():
        engine, sender, resolver = await build_started_game(tmp_path)
        engine.secret_actions_enabled = True

        def unexpected_roll():
            raise AssertionError("No action needs a roll")

        async def stage(actions, dice_results, hidden_rolls, **kwargs):
            assert actions.secret_checks["Host"].mode == "automatic_success"
            assert actions.secret_dice == {}
            from core.schemas import SecretRoundResolution

            return PreparedResolution(
                SecretRoundResolution(
                    player_resolutions={name: "Waits at the door." for name in actions},
                    global_narrative="They wait at the door.",
                    secret_resolutions={"Host": "You take the key unnoticed."},
                )
            )

        monkeypatch.setattr("logic.engine.roll_d100", unexpected_roll)
        monkeypatch.setattr(resolver, "stage_resolution", stage)
        await engine.process_payload(
            "host", payload("action", action="Wait.", secret_action="Take the key.")
        )
        await engine.process_payload("player", payload("action", action="Wait."))
        await engine.wait_for_inference()
        assert engine.round_counter == 1
        assert engine.current_scenario_state == "They wait at the door."
        assert (
            sender.events_of_type("state_update")[-1].payload["global_narrative"]
            == "They wait at the door."
        )
        assert sender.events_of_type("secret_result")[0].payload["dice_result"] is None
        await engine.shutdown()

    asyncio.run(run())


def test_prompt_does_not_trade_regular_outcomes_for_secret_progress():
    actions = RoundActions(
        {"Alice": "Ask the guard for directions."}, {}, {"Alice": "Take the key unnoticed."}
    )
    actions.secret_checks = {"Alice": secret_check()}
    prompt = resolution_prompt(actions)["content"]
    assert "Every required public action needs a concrete outcome" in prompt
    assert "must not force public clues" in prompt
    assert '"outcome": "automatic_success"' in prompt
    assert "BINDING SECRET-ROLL BANDS" not in prompt
