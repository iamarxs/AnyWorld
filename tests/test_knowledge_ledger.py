"""Authoritative discovery audiences survive staged resolution and compaction."""

import asyncio
import json

import pytest
from pydantic import ValidationError

from core.config import settings
from core.schemas import (
    EvidenceAuditVerdict,
    ContextSummary,
    SecretAdjudication,
    SecretContextSummary,
    SummaryAudit,
)
from logic.knowledge import (
    KnowledgeFact,
    allowed_references,
    ledger_message,
    strip_redundant_knowledge_annotations,
    validate_references,
)
from logic.llm.errors import LLMResolutionError
from logic.llm.response_schemas import participant_schema
from logic.llm_manager import LLMContextManager
from logic.models import RoundActions
from logic.llm.validation import check_concrete_outcomes
from logic.llm.prompts import round_memory_prompt
from support import FakeClient, secret_check


def attempts():
    actions = RoundActions(
        {"Alice": "Inspect the window.", "Bob": "Watch the door."},
        {},
        {"Alice": "Quietly pocket the brass key.", "Bob": "Quietly pocket the same key."},
    )
    actions.secret_checks = {
        "Alice": secret_check(True, ("Bob",), contest="key"),
        "Bob": secret_check(True, ("Alice",), contest="key"),
    }
    actions.secret_dice = {"Alice": 22, "Bob": 16}
    return actions


def first_candidate(schema):
    return schema(
        global_narrative="The watch continues.",
        player_resolutions={
            "Alice": "Alice sees darkness outside.",
            "Bob": "Bob sees no visitors.",
        },
        secret_resolutions={"Alice": "You fail unnoticed.", "Bob": "You fail and are spotted."},
        discoveries={"Alice": "", "Bob": "Alice sees Bob trying to take the key."},
    )


@pytest.mark.parametrize("audit_passes", [True, False])
def test_ledger_records_only_actual_exposure_and_survives_compaction(monkeypatch, audit_passes):
    monkeypatch.setattr(settings.llm, "context_window_size", 65_536)
    monkeypatch.setattr(settings.llm, "history_round_limit", 1)

    async def run():
        summary_calls = []
        audit_calls = []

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
            if schema is SummaryAudit:
                audit_calls.append(call)
                assert "planned observers" in call["messages"][-1]["content"]
                audited = json.loads(call["messages"][-2]["content"])
                assert audited["player_states"] == {"Alice": "Guard.", "Bob": "Guard."}
                assert audited["knowledge_refs"] == {"Bob": ["K2", "K3"]}
                return schema(
                    preserved=audit_passes,
                    corrections=(
                        [] if audit_passes else ["The summary changes a lasting world fact."]
                    ),
                )
            if issubclass(schema, ContextSummary):
                summary_calls.append(call)
                assert "You fail unnoticed." not in str(call["messages"])
                assert issubclass(schema, SecretContextSummary)
                refs = {"Bob": ["K1"]} if len(summary_calls) == 1 else {"Bob": ["K2", "K3"]}
                return SecretContextSummary(
                    world_state="The key remains in the box.",
                    player_states={
                        "Alice": "Guard.",
                        "Bob": (
                            "Guard. Knowledge: [K2, K3]." if len(summary_calls) > 1 else "Guard."
                        ),
                    },
                    important_npcs="",
                    unresolved_threads=[],
                    knowledge_refs=refs,
                )
            return first_candidate(schema)

        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("A castle with one brass key.")
        manager.configure_secret_actions(True)
        manager.history = [
            {"role": "user", "content": "Opening input record."},
            {"role": "assistant", "content": "Alice and Bob are guards. " + "Atmosphere. " * 200},
        ]
        manager._known_player_names = ["Alice", "Bob"]
        manager.begin_round_usage(1)
        actions = attempts()
        prepared = await manager.stage_resolution(actions, {}, set())
        assert manager.knowledge_ledger == ()
        manager.commit_resolution(prepared)
        ledger = manager.knowledge_ledger
        assert [(f.fact_id, f.recipient, f.discovery) for f in ledger] == [
            ("K1", "Alice", "none"),
            ("K2", "Bob", "exposed"),
            ("K3", "", "exposed"),
        ]
        assert ledger[2].source_fact_id == "K2"
        assert dict(allowed_references(ledger, ("Alice", "Bob"))) == {
            "Alice": ("K1", "K3"),
            "Bob": ("K2", "K3"),
        }
        assert "knowledge_revelations" not in prepared.result.model_dump()
        retained = round_memory_prompt(actions)["content"]
        assert '"observers"' not in retained
        before_history = list(manager.history)
        before_memory = manager.memory
        await manager._compact_if_needed(
            {"role": "user", "content": "Continue."}, SecretAdjudication, "round"
        )
        assert len(summary_calls) == 2 and len(audit_calls) == 1
        assert manager.knowledge_ledger == ledger
        if audit_passes:
            assert manager.memory is not None and "knowledge_refs" not in manager.memory["content"]
            assert "Knowledge:" not in manager.memory["content"]
        else:
            assert manager.memory == before_memory and manager.history == before_history
        assert ledger_message(ledger) in manager._fixed_messages("dice")
        manager.set_genesis("A new game.")
        assert manager.knowledge_ledger == ()
        await manager.close()

    asyncio.run(run())


REFERENCE_LEDGER = (
    KnowledgeFact("K1", 1, "Alice", "Alice's private fact."),
    KnowledgeFact("K2", 1, "Bob", "Bob's private fact."),
    KnowledgeFact("K3", 1, "", "Public fact."),
)


@pytest.mark.parametrize(
    "text,refs,expected",
    [
        ("Guard. Knowledge: K1.", ["K1"], "Guard."),
        ("Guard; Knowledge: K1; Status: Idle.", ["K1"], "Guard; Status: Idle."),
        ("Guard. Knowledge: [K1, K3]", ["K3", "K1"], "Guard."),
        ("Knowledge: K1, K3. Guard.", ["K1", "K3"], "Guard."),
        ("Guard; Knowledge: [K1].", ["K1"], "Guard"),
    ],
)
def test_strip_only_exact_redundant_reference_annotations(text, refs, expected):
    summary = SecretContextSummary(
        world_state="Quiet.",
        player_states={"Alice": text, "Bob": "Guard."},
        important_npcs="",
        unresolved_threads=[],
        knowledge_refs={"Alice": refs},
    )
    cleaned = strip_redundant_knowledge_annotations(summary, REFERENCE_LEDGER, ("Alice", "Bob"))
    assert cleaned.player_states == {"Alice": expected, "Bob": "Guard."}
    assert cleaned.knowledge_refs == summary.knowledge_refs
    assert summary.player_states["Alice"] == text
    validate_references(cleaned, REFERENCE_LEDGER, ("Alice", "Bob"))


@pytest.mark.parametrize(
    "text,refs",
    [
        ("Guard. Knowledge: K2.", ["K1"]),
        ("Guard. Knowledge: K99.", ["K99"]),
        ("Guard. Knowledge: K1.", ["K1", "K3"]),
        ("Guard. Knowledge: K1, K1.", ["K1"]),
        ("Guard. Knowledge: K1.", []),
        ("Guard. Knowledge: K1 reveals the gate location.", ["K1"]),
        ("Guard. Knowledge: [K1, K3", ["K1", "K3"]),
        ("Knowledge: K1.", ["K1"]),  # No meaningful player state would remain.
    ],
)
def test_strip_does_not_hide_invalid_or_meaningful_reference_prose(text, refs):
    summary = SecretContextSummary(
        world_state="Quiet.",
        player_states={"Alice": text, "Bob": "Guard."},
        important_npcs="",
        unresolved_threads=[],
        knowledge_refs={"Alice": refs},
    )
    cleaned = strip_redundant_knowledge_annotations(summary, REFERENCE_LEDGER, ("Alice", "Bob"))
    assert cleaned is summary
    with pytest.raises(LLMResolutionError, match="duplicated ledger knowledge"):
        validate_references(cleaned, REFERENCE_LEDGER, ("Alice", "Bob"))


def test_strip_does_not_remove_references_in_world_state():
    summary = SecretContextSummary(
        world_state="Quiet. Knowledge: K1.",
        player_states={"Alice": "Guard. Knowledge: K1."},
        important_npcs="",
        unresolved_threads=[],
        knowledge_refs={"Alice": ["K1"]},
    )
    cleaned = strip_redundant_knowledge_annotations(summary, REFERENCE_LEDGER, ("Alice",))
    assert cleaned.world_state == summary.world_state
    with pytest.raises(LLMResolutionError, match="duplicated ledger knowledge"):
        validate_references(cleaned, REFERENCE_LEDGER, ("Alice",))


@pytest.mark.parametrize("provider", ["compatible", "openai"])
def test_summary_schema_rejects_unauthorized_references(provider):
    schema = participant_schema(
        SecretContextSummary,
        ("Alice", "Bob"),
        provider=provider,
        knowledge_ids=(("Alice", ("K1", "K3")), ("Bob", ("K2", "K3"))),
    )
    base = dict(
        world_state="Quiet.",
        player_states={"Alice": "Guard.", "Bob": "Guard."},
        important_npcs="",
        unresolved_threads=[],
    )
    schema(**base, knowledge_refs={"Bob": ["K3"]})
    for refs in ({"Bob": ["K1"]}, {"Bob": ["K2", "K2"]}, {"Other": ["K3"]}, {"Bob": ["K99"]}):
        with pytest.raises(ValidationError, match="unauthorized secret knowledge"):
            schema(**base, knowledge_refs=refs)


@pytest.mark.parametrize("grounded", [True, False])
def test_later_revelation_needs_exact_current_evidence(monkeypatch, grounded):
    monkeypatch.setattr(settings.llm, "context_window_size", 65_536)
    monkeypatch.setattr(settings.llm, "max_retries", 0)

    async def run():
        round_calls = 0

        def respond(call):
            nonlocal round_calls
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
            round_calls += 1
            if round_calls == 1:
                return first_candidate(schema)
            return schema(
                global_narrative="The watch continues.",
                player_resolutions={
                    "Alice": "Alice admits trying to take the key.",
                    "Bob": "Bob hears her admission.",
                },
                secret_resolutions={},
                discoveries={},
                knowledge_revelations=[
                    {
                        "fact_id": "K1",
                        "recipient": "",
                        "evidence": (
                            "Alice admits trying to take the key."
                            if grounded
                            else "An invented witness saw Alice."
                        ),
                    }
                ],
            )

        manager = LLMContextManager(FakeClient(respond))
        manager.configure_secret_actions(True)
        manager.set_genesis("A castle.")
        manager.commit_resolution(await manager.stage_resolution(attempts(), {}, set()))
        previous = manager.knowledge_ledger
        regular = {"Alice": "Confess to Bob.", "Bob": "Listen."}
        if grounded:
            prepared = await manager.stage_resolution(regular, {}, set())
            assert manager.knowledge_ledger == previous
            manager.commit_resolution(prepared)
            assert manager.knowledge_ledger[-1].source_fact_id == "K1"
            assert manager.knowledge_ledger[-1].recipient == ""
            assert manager.knowledge_ledger[0] == previous[0]  # original audience unchanged
        else:
            with pytest.raises(LLMResolutionError, match="lacks authorized current evidence"):
                await manager.stage_resolution(regular, {}, set())
            assert manager.knowledge_ledger == previous
        await manager.close()

    asyncio.run(run())


def test_verbatim_attempt_is_not_a_concrete_outcome():
    from core.schemas import RoundResolution

    result = RoundResolution(
        global_narrative="Quiet.", player_resolutions={"Alice": "Search the table."}
    )
    with pytest.raises(LLMResolutionError, match="concrete result"):
        check_concrete_outcomes(result, {"Alice": "Search the table."})
    check_concrete_outcomes(
        result.model_copy(update={"player_resolutions": {"Alice": "Alice finds nothing."}}),
        {"Alice": "Search the table."},
    )
