"""Startup isolation and unambiguous secret audit verdicts."""

import asyncio

import pytest

from core.config import settings
from core.schemas import (
    AuditVerdict,
    EvidenceAuditVerdict,
    ScenarioTitle,
    SecretStartResolution,
    StructuredChanceRule,
)
from logic.dice import combine_private_guidance, structured_rule_text
from logic.llm.errors import LLMResolutionError
from logic.llm.request_kind import RequestKind
from logic.llm_manager import LLMContextManager
from support import FakeClient

RULE = StructuredChanceRule(
    chance_percent=5,
    cadence="per_round",
    scope="shared",
    effect='An automaton arrives and cries "Have at you, coal-scoundrels!"',
)
GUIDANCE = "Keep the story going."


@pytest.mark.parametrize(
    "placeholder", ["No corrections required.", "NONE", "No corrections needed", " "]
)
def test_positive_audit_placeholders_are_normalized_but_negative_verdict_is_not(placeholder):
    assert AuditVerdict(preserved=True, corrections=[placeholder]).corrections == []
    negative = AuditVerdict(preserved=False, corrections=[placeholder])
    assert not negative.preserved
    assert negative.corrections == [placeholder]
    mixed = AuditVerdict(preserved=True, corrections=[placeholder, "A private secret was exposed."])
    assert mixed.actionable_corrections == ["A private secret was exposed."]
    assert mixed.corrections


def test_title_opening_and_repairs_never_receive_future_chance_effect(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)
    monkeypatch.setattr(settings.llm, "max_retries", 1)

    async def run():
        openings = []

        def respond(call):
            context = "\n".join(message["content"] for message in call["messages"])
            assert RULE.effect not in context
            assert "coal-scoundrels" not in context
            assert GUIDANCE in context
            schema = call["response_format"]
            if schema is ScenarioTitle:
                return ScenarioTitle(title="A tavern mystery")
            if schema is EvidenceAuditVerdict:
                assert "set preserved=true and findings=[]" in context
                return EvidenceAuditVerdict(
                    partial_progress=[],
                    exposure_results=[],
                    discovery_claims=[],
                    regular_results=[],
                    preserved=True,
                    findings=[],
                )
            assert issubclass(schema, SecretStartResolution)
            openings.append(call)
            # Simulate an accidental occurrence even though the future effect was not supplied.
            text = "Alice and Bob enter the tavern."
            if len(openings) == 1:
                text += " An automaton cries 'Have at you, coal-scoundrels!'"
            return schema(
                global_narrative=text,
                player_resolutions={},
                private_messages={"Alice": "", "Bob": ""},
            )

        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("A tavern mystery.", combine_private_guidance(GUIDANCE, RULE))
        manager.configure_chance_rule(RULE)
        manager.configure_secret_actions(True)
        assert await manager.generate_scenario_title() == "A tavern mystery"
        staged = await manager.stage_start_state(["Alice", "Bob"])
        assert len(openings) == 2
        assert manager.history == []
        manager.commit_resolution(staged)
        assert "coal-scoundrels" not in str(manager.history)
        assert structured_rule_text(RULE) in str(manager._fixed_messages(RequestKind.ROUND))
        await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("retry", [False, True])
def test_inconclusive_negative_audit_is_never_accepted_without_positive_recheck(monkeypatch, retry):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)
    monkeypatch.setattr(settings.llm, "max_retries", int(retry))

    async def run():
        opening_calls = []
        audits = []

        def respond(call):
            schema = call["response_format"]
            if schema is EvidenceAuditVerdict:
                audits.append(call)
                return EvidenceAuditVerdict(
                    partial_progress=[],
                    exposure_results=[],
                    discovery_claims=[],
                    regular_results=[],
                    preserved=len(audits) > 1,
                    findings=[],
                )
            opening_calls.append(call)
            return schema(
                global_narrative="Alice arrives at a gate.",
                player_resolutions={},
                private_messages={"Alice": ""},
            )

        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("A gate.")
        manager.configure_secret_actions(True)
        if retry:
            result = await manager.generate_start_state(["Alice"])
            assert "Alice" in result.global_narrative
            assert len(audits) == 2
        else:
            with pytest.raises(LLMResolutionError, match="inconclusive"):
                await manager.generate_start_state(["Alice"])
            assert manager.history == [] and len(audits) == 1
        assert len(opening_calls) == 1
        await manager.close()

    asyncio.run(run())
