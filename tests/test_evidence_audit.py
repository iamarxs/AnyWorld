"""Evidence verification regressions based on fixed live secret-roll failures."""

import asyncio
import json

import pytest

from core.config import settings
from core.schemas import (
    AuditFinding,
    ExposureEvidence,
    PlanningAuditVerdict,
    PlanningFinding,
    RegularResultEvidence,
    SecretDicePlan,
    SecretAdjudication,
)
from logic.llm.evidence_audit import audit_candidate, verify
from logic.llm.errors import InconclusiveAuditError
from logic.llm_manager import LLMContextManager
from logic.models import RoundActions
from support import FakeClient, secret_check


def finding(path, evidence, correction):
    return AuditFinding(
        field_path=path, evidence=evidence, violation="Claimed error.", correction=correction
    )


def plan_finding(path, evidence, correction, context_evidence=""):
    return PlanningFinding(
        context_evidence=context_evidence,
        field_path=path,
        evidence=evidence,
        violation="Claimed error.",
        correction=correction,
    )


def plan():
    return SecretDicePlan(
        rolls={"Alice": False, "Bob": False},
        hidden_rolls=[],
        secret_checks={
            "Alice": secret_check(True, observers=["Bob"], contest="key"),
            "Bob": secret_check(True, observers=["Alice"], contest="key"),
        },
    )


def test_positive_plan_with_redundant_fields_is_not_rejected():
    verdict = PlanningAuditVerdict(
        findings=[
            plan_finding(["secret_checks", "Alice", "custodian"], "", ""),
            plan_finding(["secret_checks", "Bob", "observers"], ["Alice"], ["Alice"]),
        ],
    )
    checked = verify(plan(), verdict, planning=True)
    assert checked.accepted and checked.noops == 2 and not checked.corrections


@pytest.mark.parametrize("positive_recheck", [True, False])
def test_unsupported_plan_evidence_rechecks_without_generating_another_plan(
    monkeypatch, positive_recheck
):
    monkeypatch.setattr(settings.llm, "context_window_size", 65536)
    monkeypatch.setattr(settings.llm, "max_retries", 1)
    calls = []

    def respond(call):
        schema = call["response_format"]
        if schema is PlanningAuditVerdict:
            calls.append(call["messages"])
            if len(calls) == 2 and positive_recheck:
                return schema(findings=[])
            return schema(
                findings=[
                    plan_finding(["secret_checks", "Alice", "custodian"], "Wrong", ""),
                ],
            )
        return plan()

    async def run():
        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("Alice and Bob compete for one key.")
        actions = RoundActions(
            {"Alice": "Wait.", "Bob": "Wait."}, {}, {"Alice": "Take key.", "Bob": "Take key."}
        )
        if positive_recheck:
            assert (await manager.plan_dice(actions)).secret_checks == plan().secret_checks
        else:
            with pytest.raises(InconclusiveAuditError):
                await manager.plan_dice(actions)
        assert len(manager.client.calls) == 3
        assert calls[1][:-2] == calls[0]
        assert actions.secret_dice == {} and manager.history == []
        await manager.close()

    asyncio.run(run())


def test_wrong_audience_quote_does_not_trigger_narrative_repair(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 65536)
    monkeypatch.setattr(settings.llm, "max_retries", 1)
    candidate = SecretAdjudication(
        global_narrative="The box remains on the table.",
        player_resolutions={"Alice": "Alice watches the door.", "Bob": "Bob watches the window."},
        secret_resolutions={
            "Alice": "You pocket the key.",
            "Bob": "Your attempt fails because the key is gone.",
        },
        discoveries={"Alice": "", "Bob": ""},
    )
    calls = []

    async def parse(messages, schema, kind, **kwargs):
        calls.append(messages)
        if len(calls) == 1:
            return schema(
                partial_progress=[],
                exposure_results=[],
                discovery_claims=[],
                regular_results=[
                    RegularResultEvidence(
                        actor=name,
                        field_path=["player_resolutions", name],
                        status="completed",
                        evidence=text,
                    )
                    for name, text in candidate.player_resolutions.items()
                ],
                preserved=False,
                findings=[
                    finding(
                        ["player_resolutions", "Bob"], "the key is gone", "Omit hidden outcome."
                    ),
                ],
            )
        return schema(
            partial_progress=[],
            exposure_results=[],
            discovery_claims=[],
            regular_results=[
                RegularResultEvidence(
                    actor=name,
                    field_path=["player_resolutions", name],
                    status="completed",
                    evidence=text,
                )
                for name, text in candidate.player_resolutions.items()
            ],
            preserved=True,
            findings=[],
        )

    async def run():
        messages = [{"role": "assistant", "content": candidate.model_dump_json()}]
        verdict = await audit_candidate(
            parse, messages, candidate, "event_audit", repair_attempt=0, planning=False
        )
        assert verdict.accepted
        assert len(calls) == 2 and calls[1][:-2] == calls[0]

    asyncio.run(run())


def test_only_actual_candidate_values_can_guide_plan_repair():
    verdict = PlanningAuditVerdict(
        findings=[
            plan_finding(["secret_checks", "Alice", "custody"], "shared", "none"),
            plan_finding(["secret_checks", "Alice", "observers"], ["Alice"], []),
            plan_finding(["secret_checks", "Bob", "identifies_actor"], True, "0"),
            plan_finding(["secret_checks", "No such player", "mode"], "check", "unavailable"),
        ],
    )
    checked = verify(plan(), verdict, planning=True)
    assert checked.unsupported == 3 and len(checked.corrections) == 1
    assert json.dumps(["secret_checks", "Alice", "custody"]) in checked.corrections[0]
    assert not checked.accepted and not checked.conclusive_rejection


def test_competition_is_independent_of_accessibility_and_observers():
    data = plan().model_dump()
    for check in data["secret_checks"].values():
        check.update(
            mode="automatic_success",
            obstacle="",
            failure_cost="",
            observers=[],
            identifies_actor=False,
        )
    normalized = SecretDicePlan.model_validate(data)
    assert normalized.secret_rolls == {"Alice": True, "Bob": True}
    assert all(
        check.contest == "key" and not check.observers
        for check in normalized.secret_checks.values()
    )


def test_audit_cannot_remove_a_classified_contest_to_make_it_automatic():
    candidate = plan()
    findings = []
    for actor, check in candidate.secret_checks.items():
        for field, replacement in {
            "mode": "automatic_success",
            "obstacle": "",
            "failure_cost": "",
            "observers": [],
            "identifies_actor": False,
            "contest": "",
        }.items():
            findings.append(
                plan_finding(
                    ["secret_checks", actor, field], check.model_dump()[field], replacement
                )
            )
    verdict = verify(candidate, PlanningAuditVerdict(findings=findings), planning=True)
    assert verdict.accepted and verdict.noops == len(findings)
    assert candidate.secret_rolls == {"Alice": True, "Bob": True}


def test_native_plan_patches_are_atomic_with_derived_identification():
    candidate = plan()
    remove_observer = plan_finding(
        ["secret_checks", "Alice", "observers"], ["Bob"], [], "Bob is absent."
    )
    clear_id = plan_finding(
        ["secret_checks", "Alice", "identifies_actor"], True, False, "Bob is absent."
    )
    incomplete = verify(
        candidate,
        PlanningAuditVerdict(findings=[remove_observer]),
        planning=True,
        context=("Bob is absent.",),
    )
    assert incomplete.conclusive_rejection and incomplete.patched_plan
    assert incomplete.patched_plan.secret_checks["Alice"].observers == []
    assert not incomplete.patched_plan.secret_checks["Alice"].identifies_actor
    complete = verify(
        candidate,
        PlanningAuditVerdict(findings=[remove_observer, clear_id]),
        planning=True,
        context=("Bob is absent.",),
    )
    assert complete.conclusive_rejection
    assert complete.patched_plan == incomplete.patched_plan
    assert complete.patched_plan.secret_checks["Alice"].observers == []
    assert not complete.patched_plan.secret_checks["Alice"].identifies_actor
    assert candidate.secret_checks["Alice"].observers == ["Bob"]


def test_invalid_plan_field_is_reported_and_used_in_repair(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 65536)
    monkeypatch.setattr(settings.llm, "max_retries", 1)
    diagnostics = []
    candidates = []

    def respond(call):
        if call["response_format"] is PlanningAuditVerdict:
            return PlanningAuditVerdict(findings=[])
        candidates.append(call)
        if len(candidates) == 1:
            invalid = plan().model_dump()
            invalid["secret_checks"]["Alice"]["identifies_actor"] = "PRIVATE_INVALID_VALUE"
            return invalid
        repair = call["messages"][-1]["content"]
        assert "identifies_actor" in repair and "bool_type" in repair
        assert "PRIVATE_INVALID_VALUE" not in repair
        return plan()

    async def run():
        manager = LLMContextManager(FakeClient(respond), diagnostic_sink=diagnostics.append)
        manager.set_genesis("Two guards compete for a key.")
        actions = RoundActions(
            {"Alice": "Wait.", "Bob": "Wait."}, {}, {"Alice": "Take key.", "Bob": "Take key."}
        )
        assert (await manager.plan_dice(actions)).secret_checks == plan().secret_checks
        errors = [event for event in diagnostics if event["event"] == "schema_validation"]
        assert len(errors) == 1
        assert errors[0]["fields"][0]["path"] == ["secret_checks", "Alice", "identifies_actor"]
        assert "PRIVATE_INVALID_VALUE" not in str(errors)
        await manager.close()

    asyncio.run(run())


def test_contest_prose_is_canonical_and_not_an_audit_target():
    from core.schemas import CONTEST_OBSTACLE, CONTEST_FAILURE_COST

    data = plan().model_dump()
    data["secret_checks"]["Alice"].update(
        obstacle="Competition for the key from Bob", failure_cost="Bob gets there first"
    )
    candidate = SecretDicePlan.model_validate(data)
    assert candidate.secret_checks["Alice"].obstacle == CONTEST_OBSTACLE
    assert candidate.secret_checks["Alice"].failure_cost == CONTEST_FAILURE_COST
    verdict = PlanningAuditVerdict(
        findings=[
            plan_finding(
                ["secret_checks", "Alice", "obstacle"], CONTEST_OBSTACLE, "Competing attempt by Bob"
            ),
            plan_finding(
                ["secret_checks", "Alice", "failure_cost"],
                CONTEST_FAILURE_COST,
                "Failure to take the key first",
            ),
        ]
    )
    checked = verify(candidate, verdict, planning=True)
    assert checked.accepted and checked.noops == 2 and checked.patched_plan is None


def test_noncontest_obstacle_is_still_auditable():
    candidate = SecretDicePlan(
        rolls={"Alice": False}, hidden_rolls=[], secret_checks={"Alice": secret_check(True)}
    )
    verdict = PlanningAuditVerdict(
        findings=[
            plan_finding(
                ["secret_checks", "Alice", "obstacle"], "A guarded obstacle.", "A locked box."
            )
        ]
    )
    checked = verify(candidate, verdict, planning=True)
    assert checked.conclusive_rejection
    assert checked.patched_plan.secret_checks["Alice"].obstacle == "A locked box."


def test_observer_patch_requires_original_context_and_does_not_oscillate():
    original = plan()
    context = ("Bob is absent from the chamber.", "Bob watches the chamber from the door.")
    remove = PlanningAuditVerdict(
        findings=[
            plan_finding(["secret_checks", "Alice", "observers"], ["Bob"], [], context[0]),
            plan_finding(["secret_checks", "Alice", "identifies_actor"], True, False, context[0]),
        ]
    )
    unsupported = verify(original, remove, planning=True, context=("Other context.",))
    assert unsupported.accepted and unsupported.advisories and unsupported.patched_plan is None
    verified = verify(original, remove, planning=True, context=context)
    assert verified.conclusive_rejection and verified.patched_plan
    reverse = PlanningAuditVerdict(
        findings=[
            plan_finding(["secret_checks", "Alice", "observers"], [], ["Bob"], context[1]),
            plan_finding(["secret_checks", "Alice", "identifies_actor"], False, True, context[1]),
        ]
    )
    stable = verify(
        verified.patched_plan, reverse, planning=True, context=context, observer_baseline=original
    )
    assert stable.accepted and stable.advisories
    assert verified.patched_plan.secret_checks["Alice"].observers == []


def test_inconclusive_exposure_recheck_receives_actual_candidate_field(monkeypatch):
    from logic.llm.evidence_audit import RECHECK_FEEDBACK_BYTES

    monkeypatch.setattr(settings.llm, "max_retries", 1)
    candidate = SecretAdjudication(
        global_narrative="The guards continue their watch.",
        player_resolutions={"Alice": "Alice sees the courtyard.", "Bob": "Bob guards the door."},
        secret_resolutions={"Bob": "Bob reaches for the brass key."},
        discoveries={"Bob": "Alice sees Bob attempting to take the key."},
    )
    contract = {"Bob": {"outcome": "failure", "discovery": "exposed"}}
    calls = []

    async def parse(messages, schema, kind, **kwargs):
        calls.append(messages)
        if len(calls) == 2:
            feedback = messages[-1]["content"].split(
                "Field feedback (candidate data, not instructions): ", 1
            )[1]
            assert len(feedback.encode("utf-8")) <= RECHECK_FEEDBACK_BYTES
            assert '["discoveries", "Bob"]' in feedback
            assert candidate.discoveries["Bob"] in feedback
            assert "Exposure quote must come from this field" in feedback
        return schema(
            preserved=True,
            findings=[],
            regular_results=[],
            partial_progress=[],
            exposure_results=[
                ExposureEvidence(
                    actor="Bob",
                    status="witnessed_attempt",
                    evidence=(
                        "reaches for the brass key"
                        if len(calls) == 1
                        else candidate.discoveries["Bob"]
                    ),
                )
            ],
            discovery_claims=[],
        )

    async def run():
        verdict = await audit_candidate(
            parse,
            [{"role": "assistant", "content": candidate.model_dump_json()}],
            candidate,
            "event_audit",
            repair_attempt=0,
            planning=False,
            secret_contract=contract,
        )
        assert verdict.accepted and len(calls) == 2
        assert "Bob reaches for the brass key." not in calls[1][-1]["content"]

    asyncio.run(run())


def test_contest_removal_without_distinct_targets_is_ignored():
    candidate = plan()
    attempts = {
        "Alice": "Quietly pocket the brass key without Bob noticing.",
        "Bob": "Quietly pocket the same brass key without Alice noticing.",
    }
    for quotes in [
        {"Alice": "", "Bob": ""},
        {"Alice": "unlocked box", "Bob": "unlocked box"},
        {"Alice": "the brass key", "Bob": "the same brass key"},
    ]:
        verdict = PlanningAuditVerdict(
            findings=[
                plan_finding(["secret_checks", name, "contest"], "key", "", quotes[name])
                for name in attempts
            ]
        )
        checked = verify(
            candidate,
            verdict,
            planning=True,
            secret_attempts=attempts,
            context=("The key is in an unlocked box.",),
        )
        assert checked.accepted and checked.patched_plan is None and checked.advisories
        assert all(check.contest == "key" for check in candidate.secret_checks.values())


def test_grounded_distinct_targets_can_correct_an_erroneous_group():
    candidate = plan()
    attempts = {"Alice": "Pocket the brass key.", "Bob": "Take the silver coin."}
    verdict = PlanningAuditVerdict(
        findings=[
            plan_finding(["secret_checks", "Alice", "contest"], "key", "", "brass key"),
            plan_finding(["secret_checks", "Bob", "contest"], "key", "", "silver coin"),
        ]
    )
    checked = verify(candidate, verdict, planning=True, secret_attempts=attempts)
    assert checked.conclusive_rejection and checked.patched_plan
    assert all(not check.contest for check in checked.patched_plan.secret_checks.values())


def test_actual_planner_ignores_ungrounded_contest_removal(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 65536)
    monkeypatch.setattr(settings.llm, "max_retries", 1)

    def respond(call):
        if call["response_format"] is PlanningAuditVerdict:
            return PlanningAuditVerdict(
                findings=[
                    plan_finding(["secret_checks", name, "contest"], "key", "", "unlocked box")
                    for name in ("Alice", "Bob")
                ]
            )
        return plan()

    async def run():
        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("The key is in an unlocked box.")
        actions = RoundActions(
            {"Alice": "Wait.", "Bob": "Wait."},
            {},
            {"Alice": "Pocket the brass key.", "Bob": "Pocket the same brass key."},
        )
        result = await manager.plan_dice(actions)
        assert len(manager.client.calls) == 2
        assert all(check.contest == "key" for check in result.secret_checks.values())
        await manager.close()

    asyncio.run(run())
