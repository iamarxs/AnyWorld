"""Regressions for the second fixed-roll benchmark failures."""

import pytest

from core.schemas import (
    DiscoveryClaim,
    ExposureEvidence,
    PartialProgressEvidence,
    ConcealedChangeEvidence,
    AuditFinding,
    EvidenceAuditVerdict,
    RegularResultEvidence,
    SecretAdjudication,
    SecretContextSummary,
)
from logic.knowledge import KnowledgeFact, ledger_message, summary_source, validate_references
from logic.llm.errors import LLMResolutionError
from logic.llm.evidence_audit import verify
from logic.llm.prompts import round_memory_prompt
from logic.models import RoundActions
from logic.secret_actions import secret_outcomes, narrative_outcomes, discovery_entries
from support import secret_check


def test_shared_guardians_are_not_individual_theft_victims():
    shared = secret_check(True, ["Bob"], contest="key")
    other = secret_check(True, ["Alice"], contest="key")
    assert shared.custody == "shared" and not shared.theft_victim
    assert "theft_victim" not in shared.model_dump()
    results = secret_outcomes({"Alice": shared, "Bob": other}, {"Alice": 22, "Bob": 16})
    assert results["Alice"]["discovery"] == "none"
    assert results["Bob"]["discovery"] == "exposed"
    individual = secret_check(True, ["Bob"], theft_victim="Bob")
    assert individual.theft_victim == "Bob"
    assert secret_outcomes({"Alice": individual}, {"Alice": 22})["Alice"]["discovery"] == "exposed"
    absent = individual.model_copy(update={"observers": [], "identifies_actor": False})
    assert not absent.theft_victim


def candidate():
    return SecretAdjudication(
        global_narrative="The watch continues.",
        player_resolutions={
            "Alice": "Alice asks Bob what he saw.",
            "Bob": "Bob searches the box.",
        },
        secret_resolutions={
            "Alice": "You fail. Bob's gaze shifts to your hands, noting your movement.",
        },
        discoveries={"Alice": ""},
    )


def test_reported_private_detection_overrides_positive_audit():
    result = candidate()
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        regular_results=[
            RegularResultEvidence(
                actor=name,
                field_path=["player_resolutions", name],
                status="completed",
                evidence=text,
            )
            for name, text in result.player_resolutions.items()
        ],
        partial_progress=[],
        exposure_results=[],
        discovery_claims=[
            DiscoveryClaim(
                observer="Bob",
                observed_action="noting your movement",
                actor="Alice",
                field_path=["secret_resolutions", "Alice"],
                evidence="Bob's gaze shifts to your hands, noting your movement.",
            )
        ],
    )
    checked = verify(
        result, verdict, planning=False, secret_contract={"Alice": {"discovery": "none"}}
    )
    assert checked.conclusive_rejection
    assert "unauthorized detection" in checked.corrections[0]
    wrong_field = verdict.model_copy(
        update={
            "discovery_claims": [
                verdict.discovery_claims[0].model_copy(update={"field_path": ["global_narrative"]})
            ]
        }
    )
    assert (
        verify(
            result, wrong_field, planning=False, secret_contract={"Alice": {"discovery": "none"}}
        ).unsupported
        == 1
    )


def test_missing_regular_result_metadata_does_not_require_narrative_repair():
    result = candidate()
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        partial_progress=[],
        exposure_results=[],
        discovery_claims=[],
        regular_results=[
            RegularResultEvidence(
                actor="Alice",
                field_path=["player_resolutions", "Alice"],
                status="unresolved",
                evidence="",
            ),
            RegularResultEvidence(
                actor="Bob",
                field_path=["player_resolutions", "Bob"],
                status="unresolved",
                evidence="",
            ),
        ],
    )
    checked = verify(result, verdict, planning=False)
    assert checked.accepted and not checked.advisories and len(checked.quality_metadata) == 2
    missing = verdict.model_copy(update={"regular_results": []})
    checked = verify(result, missing, planning=False)
    assert checked.accepted and not checked.advisories and checked.quality_metadata


def test_compaction_sees_public_world_and_not_private_ledger_facts():
    ledger = (
        KnowledgeFact("K1", 1, "Alice", "Hidden key transfer."),
        KnowledgeFact("K2", 1, "", "Bob sees a scratch."),
    )
    actions = RoundActions({"Alice": "Wait.", "Bob": "Search."}, {}, {"Alice": "Hide the key."})
    actions.secret_checks = {"Alice": secret_check()}
    result = candidate()
    messages = [
        ledger_message(ledger),
        round_memory_prompt(actions),
        {"role": "assistant", "content": result.model_dump_json()},
    ]
    projected = summary_source(messages, ledger, ("Alice", "Bob"))
    source = str(projected)
    assert "Hidden key transfer" not in source
    assert "Hide the key" not in source
    assert "noting your movement" not in source
    assert "Bob searches the box" in source
    assert "K1" in source
    summary = SecretContextSummary(
        world_state="The watch continues.",
        player_states={"Alice": "Guard.", "Bob": "Knowledge: Alice took the key (via K1)."},
        important_npcs="",
        unresolved_threads=[],
        knowledge_refs={"Alice": ["K1"], "Bob": ["K2"]},
    )
    with pytest.raises(LLMResolutionError, match="duplicated ledger knowledge"):
        validate_references(summary, ledger, ("Alice", "Bob"))


def test_realized_failure_contract_omits_planned_observation():
    checks = {
        "Alice": secret_check(True, ["Bob"], contest="key").model_copy(
            update={"obstacle": "Bob's observation"}
        ),
        "Bob": secret_check(True, ["Alice"], contest="key"),
    }
    full = secret_outcomes(checks, {"Alice": 90, "Bob": 90})
    assert all(outcome["failure_reason"] == "contested_tie" for outcome in full.values())
    assert full["Alice"]["planned_risk"] == "Bob's observation"
    projected = narrative_outcomes(full)
    assert all(
        "planned_risk" not in outcome and "observers" not in outcome
        for outcome in projected.values()
    )
    assert all(outcome["discovery"] == "none" for outcome in projected.values())
    assert all(outcome["failure_reason"] == "missed_opportunity" for outcome in projected.values())
    assert all(outcome["failure_reason"] == "contested_tie" for outcome in full.values())
    assert all(outcome["contest_awarded_to"] is None for outcome in projected.values())
    assert full["Alice"]["observers"] == ["Bob"]


def test_unresolved_attempt_quote_does_not_count_as_completed_result():
    result = candidate()
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        discovery_claims=[],
        partial_progress=[],
        exposure_results=[],
        regular_results=[
            RegularResultEvidence(
                actor=name,
                field_path=["player_resolutions", name],
                status="unresolved",
                evidence=text,
            )
            for name, text in result.player_resolutions.items()
        ],
    )
    checked = verify(result, verdict, planning=False)
    assert checked.accepted and len(checked.advisories) == 2
    resolved = result.model_copy(
        update={
            "player_resolutions": {
                "Alice": "Alice asks Bob and awaits his reply.",
                "Bob": "Bob finds no hidden compartment.",
            }
        }
    )
    valid = verdict.model_copy(
        update={
            "regular_results": [
                RegularResultEvidence(
                    actor="Alice",
                    field_path=["player_resolutions", "Alice"],
                    status="pending",
                    evidence="awaits his reply",
                ),
                RegularResultEvidence(
                    actor="Bob",
                    field_path=["player_resolutions", "Bob"],
                    status="completed",
                    evidence="finds no hidden compartment",
                ),
            ]
        }
    )
    assert verify(resolved, valid, planning=False).accepted


def test_exposure_requires_actor_and_witnessed_action_evidence():
    contract = {
        "Alice": {
            "outcome": "failure",
            "discovery": "exposed",
            "observers": ["Bob"],
        }
    }
    with pytest.raises(LLMResolutionError, match="identify the actor"):
        discovery_entries(
            {"Alice": "Bob sees a hand reach toward the key."}, contract, ("Alice", "Bob")
        )
    result = candidate().model_copy(
        update={"discoveries": {"Alice": "Bob sees Alice move toward the table."}}
    )
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        discovery_claims=[],
        regular_results=[
            RegularResultEvidence(
                actor=name,
                field_path=["player_resolutions", name],
                status="completed",
                evidence=text,
            )
            for name, text in result.player_resolutions.items()
        ],
        partial_progress=[],
        exposure_results=[
            ExposureEvidence(
                actor="Alice", status="insufficient", evidence="Alice move toward the table"
            )
        ],
    )
    checked = verify(result, verdict, planning=False, secret_contract=contract)
    assert checked.conclusive_rejection
    assert "actual witnessed secret attempt" in checked.corrections[0]
    missing = verdict.model_copy(update={"exposure_results": []})
    assert verify(result, missing, planning=False, secret_contract=contract).unsupported == 1
    fixed = result.model_copy(
        update={"discoveries": {"Alice": "Bob sees Alice reach for the key."}}
    )
    valid = verdict.model_copy(
        update={
            "exposure_results": [
                ExposureEvidence(
                    actor="Alice", status="witnessed_attempt", evidence="Alice reach for the key"
                )
            ]
        }
    )
    assert verify(fixed, valid, planning=False, secret_contract=contract).accepted


def test_shared_custody_discards_spurious_custodian():
    check = secret_check(True, ["Bob"], contest="key")
    normalized = type(check).model_validate({**check.model_dump(), "custodian": "Bob"})
    assert not normalized.custodian and not normalized.theft_victim


def test_regular_movement_is_not_a_grounded_secret_discovery():
    result = candidate().model_copy(
        update={
            "player_resolutions": {
                "Alice": "Alice turns away to inspect the window.",
                "Bob": "Bob watches the door.",
            }
        }
    )
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        partial_progress=[],
        exposure_results=[],
        regular_results=[
            RegularResultEvidence(
                actor=name,
                field_path=["player_resolutions", name],
                status="completed",
                evidence=text,
            )
            for name, text in result.player_resolutions.items()
        ],
        discovery_claims=[
            DiscoveryClaim(
                actor="Alice",
                observer="Bob",
                observed_action="inspect the window",
                field_path=["player_resolutions", "Alice"],
                evidence="Alice turns away to inspect the window.",
            ),
            DiscoveryClaim(
                actor="Bob",
                observer="Bob",
                observed_action="watches the door",
                field_path=["player_resolutions", "Bob"],
                evidence="Bob watches the door.",
            ),
        ],
    )
    contract = {"Alice": {"discovery": "none"}, "Bob": {"discovery": "none"}}
    assert verify(result, verdict, planning=False, secret_contract=contract).accepted


def test_partial_progress_is_a_hard_mechanical_check():
    result = candidate().model_copy(
        update={
            "secret_resolutions": {"Alice": "The attempt fails."},
            "global_narrative": "Bob finds no scratches.",
        }
    )
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        exposure_results=[],
        discovery_claims=[],
        regular_results=[
            RegularResultEvidence(
                actor="Alice",
                status="pending",
                field_path=["player_resolutions", "Alice"],
                evidence="Alice asks Bob what he saw.",
            ),
            RegularResultEvidence(
                actor="Bob",
                status="completed",
                field_path=["global_narrative"],
                evidence="Bob finds no scratches.",
            ),
        ],
        partial_progress=[
            PartialProgressEvidence(actor="Alice", status="missing", evidence="The attempt fails.")
        ],
    )
    contract = {"Alice": {"outcome": "partial_success", "discovery": "none"}}
    checked = verify(result, verdict, planning=False, secret_contract=contract)
    assert checked.conclusive_rejection and "concrete useful progress" in checked.corrections[0]
    improved = result.model_copy(
        update={"secret_resolutions": {"Alice": "You loosen the box latch without taking the key."}}
    )
    valid = verdict.model_copy(
        update={
            "partial_progress": [
                PartialProgressEvidence(
                    actor="Alice",
                    status="progress",
                    evidence="You loosen the box latch",
                    change_kind="world_state",
                    benefit="You loosen the box latch",
                )
            ]
        }
    )
    assert verify(improved, valid, planning=False, secret_contract=contract).accepted
    assert not verify(improved, valid, planning=False, secret_contract=contract).advisories


@pytest.mark.parametrize("bad_repair", [True, False])
def test_quality_repair_never_replaces_hard_approved_candidate_with_unsafe_one(
    monkeypatch, bad_repair
):
    import asyncio
    from core.config import settings
    from logic.llm_manager import LLMContextManager
    from support import FakeClient

    monkeypatch.setattr(settings.llm, "context_window_size", 65536)
    monkeypatch.setattr(settings.llm, "max_retries", 1)
    diagnostics = []
    generations = []

    def respond(call):
        schema = call["response_format"]
        if schema is EvidenceAuditVerdict:
            reject = len(generations) == 2 and bad_repair
            improved = len(generations) == 2 and not bad_repair
            return schema(
                preserved=not reject,
                exposure_results=[],
                discovery_claims=[],
                partial_progress=[],
                findings=(
                    [
                        AuditFinding(
                            field_path=["global_narrative"],
                            evidence="The key vanishes.",
                            violation="Unauthorized resource transfer",
                            correction="The key remains.",
                        )
                    ]
                    if reject
                    else []
                ),
                regular_results=[
                    RegularResultEvidence(
                        actor="Alice",
                        field_path=["player_resolutions", "Alice"],
                        status="pending" if improved else "unresolved",
                        evidence="awaits his reply" if improved else "Alice asks Bob a question.",
                    ),
                    RegularResultEvidence(
                        actor="Bob",
                        field_path=["player_resolutions", "Bob"],
                        status="completed" if improved else "unresolved",
                        evidence="finds no scratches" if improved else "Bob searches the table.",
                    ),
                ],
            )
        generations.append(call)
        return schema(
            global_narrative=(
                "The key vanishes."
                if len(generations) == 2 and bad_repair
                else "The watch continues."
            ),
            player_resolutions={
                "Alice": (
                    "Alice asks Bob and awaits his reply."
                    if len(generations) == 2 and not bad_repair
                    else "Alice asks Bob a question."
                ),
                "Bob": (
                    "Bob searches the table and finds no scratches."
                    if len(generations) == 2 and not bad_repair
                    else "Bob searches the table."
                ),
            },
            secret_resolutions={},
            discoveries={},
        )

    async def run():
        manager = LLMContextManager(FakeClient(respond), diagnostic_sink=diagnostics.append)
        manager.configure_secret_actions(True)
        manager.set_genesis("Alice and Bob guard a key.")
        actions = RoundActions({"Alice": "Ask Bob a question.", "Bob": "Search the table."}, {})
        staged = await manager.stage_resolution(actions, {}, set())
        assert staged.result.global_narrative == "The watch continues."
        assert len(generations) == 2
        assert any(event["event"] == "quality_advisory" for event in diagnostics)
        assert any(event["event"] == "quality_fallback" for event in diagnostics) == bad_repair
        assert ("finds no scratches" in staged.result.player_resolutions["Bob"]) != bad_repair
        manager.commit_resolution(staged)
        assert "The key vanishes." not in str(manager.history)
        await manager.close()

    asyncio.run(run())


def test_empty_nonrequired_exposure_assessments_are_ignored():
    result = candidate()
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        discovery_claims=[],
        partial_progress=[],
        regular_results=[
            RegularResultEvidence(
                actor=name,
                field_path=["player_resolutions", name],
                status="completed",
                evidence=text,
            )
            for name, text in result.player_resolutions.items()
        ],
        exposure_results=[
            ExposureEvidence(actor=name, status="insufficient", evidence="")
            for name in ("Alice", "Bob")
        ],
    )
    contract = {"Alice": {"outcome": "failure", "discovery": "none"}}
    assert verify(result, verdict, planning=False, secret_contract=contract).accepted
    contradicted = verdict.model_copy(
        update={
            "exposure_results": [
                ExposureEvidence(
                    actor="Alice", status="witnessed_attempt", evidence="Alice reached."
                )
            ]
        }
    )
    assert not verify(result, contradicted, planning=False, secret_contract=contract).accepted


def test_concealed_transfer_requires_public_observation():
    result = candidate().model_copy(
        update={
            "global_narrative": "The wooden box sits undisturbed, its velvet lining now empty.",
            "player_resolutions": {
                "Alice": "Alice watches the window.",
                "Bob": "Bob watches the door.",
            },
            "secret_resolutions": {"Alice": "You pocket the brass key."},
        }
    )
    contract = {
        "Alice": {"outcome": "perfect_success", "goal_completed": True, "discovery": "none"}
    }
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        exposure_results=[],
        discovery_claims=[],
        partial_progress=[],
        regular_results=[
            RegularResultEvidence(
                actor=name,
                field_path=["player_resolutions", name],
                status="completed",
                evidence=text,
            )
            for name, text in result.player_resolutions.items()
        ],
        concealed_changes=[
            ConcealedChangeEvidence(
                actor="Alice",
                status="unobserved",
                field_path=["global_narrative"],
                evidence="its velvet lining now empty",
                observer="",
                observation_path=[],
                observation_evidence="",
            )
        ],
    )
    rejected = verify(result, verdict, planning=False, secret_contract=contract)
    assert rejected.conclusive_rejection and "unobserved consequence" in rejected.corrections[0]
    missing = verdict.model_copy(update={"concealed_changes": []})
    assert verify(result, missing, planning=False, secret_contract=contract).unsupported
    observed = result.model_copy(
        update={
            "player_resolutions": {
                "Alice": "Alice watches the window.",
                "Bob": "Bob looks inside the box and sees it is empty.",
            }
        }
    )
    assessment = verdict.concealed_changes[0].model_copy(
        update={
            "status": "observed",
            "observer": "Bob",
            "observation_path": ["player_resolutions", "Bob"],
            "observation_evidence": "Bob looks inside the box and sees it is empty.",
        }
    )
    valid = verdict.model_copy(update={"concealed_changes": [assessment]})
    assert verify(observed, valid, planning=False, secret_contract=contract).accepted
    assert not verify(result, valid, planning=False, secret_contract=contract).accepted
    assert verify(result, valid, planning=False, secret_contract=contract).unsupported


def test_partial_progress_cannot_be_approved_without_a_useful_change():
    result = candidate().model_copy(
        update={"secret_resolutions": {"Alice": "Your hand brushes the edge of the box."}}
    )
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        discovery_claims=[],
        exposure_results=[],
        regular_results=[],
        partial_progress=[
            PartialProgressEvidence(
                actor="Alice",
                status="progress",
                evidence="Your hand brushes the edge of the box.",
                change_kind="none",
                benefit="",
            )
        ],
    )
    contract = {"Alice": {"outcome": "partial_success", "discovery": "none"}}
    assert verify(result, verdict, planning=False, secret_contract=contract).conclusive_rejection


@pytest.mark.parametrize("status", ["not_public", "observed", "unobserved"])
def test_empty_concealed_change_rows_for_ineligible_actors_are_ignored(status):
    result = candidate()
    assessment = ConcealedChangeEvidence(
        actor="Alice",
        status=status,
        field_path=["player_resolutions", "Alice"],
        evidence=" ",
        observer="",
        observation_path=[],
        observation_evidence="",
    )
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        exposure_results=[],
        discovery_claims=[],
        regular_results=[],
        partial_progress=[],
        concealed_changes=[assessment],
    )
    assert verify(result, verdict, planning=False, secret_contract={}).accepted
    nonempty = verdict.model_copy(
        update={
            "concealed_changes": [
                assessment.model_copy(update={"evidence": "Alice asks Bob what he saw."})
            ]
        }
    )
    assert not verify(result, nonempty, planning=False, secret_contract={}).accepted


def test_partial_benefit_must_be_quoted_from_private_outcome():
    result = candidate().model_copy(
        update={
            "secret_resolutions": {
                "Alice": "You reach toward the box but are distracted by the door."
            }
        }
    )
    verdict = EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        discovery_claims=[],
        exposure_results=[],
        regular_results=[],
        partial_progress=[
            PartialProgressEvidence(
                actor="Alice",
                status="progress",
                evidence="distracted by the door",
                change_kind="preparation",
                benefit="Maintains presence at the target location",
            )
        ],
    )
    contract = {"Alice": {"outcome": "partial_success", "discovery": "none"}}
    assert verify(result, verdict, planning=False, secret_contract=contract).conclusive_rejection
    improved = result.model_copy(
        update={
            "secret_resolutions": {
                "Alice": "You shift the box closer to the edge for easier access, "
                "without taking the key."
            }
        }
    )
    supported = verdict.model_copy(
        update={
            "partial_progress": [
                PartialProgressEvidence(
                    actor="Alice",
                    status="progress",
                    evidence="You shift the box closer to the edge",
                    change_kind="world_state",
                    benefit="closer to the edge for easier access",
                )
            ]
        }
    )
    assert verify(improved, supported, planning=False, secret_contract=contract).accepted
