"""Offline regressions for the failed live competing-secret scenario."""

import asyncio
import json

import pytest

from benchmarks import check_secret_actions
from core.config import settings
from core.schemas import (
    AuditFinding,
    EvidenceAuditVerdict,
    PlanningAuditVerdict,
    PlanningFinding,
    ContextSummary,
    DicePlan,
    SecretAdjudication,
    SecretDicePlan,
    SecretStartResolution,
    SummaryAudit,
)
from logic.llm import prompts
from logic.llm_manager import LLMContextManager
from logic.models import RoundActions
from logic.secret_actions import secret_outcomes
from support import FakeClient, secret_check


def competing_actions():
    actions = RoundActions(
        {"Alice": "Inspect the window.", "Bob": "Watch the door."},
        {},
        {"Alice": "Pocket the brass key.", "Bob": "Pocket the same brass key."},
    )
    actions.secret_checks = {name: secret_check(True, contest="brass key") for name in actions}
    return actions


@pytest.mark.parametrize(
    "rolls,award",
    [
        ({"Alice": 50, "Bob": 30}, None),
        ({"Alice": 90, "Bob": 90}, None),
        ({"Alice": 90, "Bob": 80}, "Alice"),
    ],
)
def test_contest_awards_only_complete_goals_and_retains_the_result(rolls, award):
    actions = competing_actions()
    actions.secret_dice = rolls
    contract = secret_outcomes(actions.secret_checks, rolls)
    assert {name for name, result in contract.items() if result["goal_completed"]} == (
        {award} if award else set()
    )
    assert all(result["contest_awarded_to"] == award for result in contract.values())
    record = json.loads(prompts.round_memory_prompt(actions)["content"].split(": ", 1)[1])
    assert all(
        result["contest_awarded_to"] == award for result in record["secret_outcomes"].values()
    )
    assert record["secret_dice"] == rolls


def test_rejected_narrative_is_repaired_by_field_without_rerolling(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 65_536)
    monkeypatch.setattr(settings.llm, "max_retries", 1)
    actions = competing_actions()
    actions.secret_dice = {"Alice": 50, "Bob": 30}
    corrections = [
        "global_narrative: the key was not transferred; omit unobserved possession.",
        "player_resolutions[Bob]: report watching the door, not the concealed theft.",
        "secret_resolutions[Alice]: progress only; the key remains in the box.",
    ]

    async def run():
        candidates = []
        diagnostics = []

        def respond(call):
            schema = call["response_format"]
            if schema is EvidenceAuditVerdict:
                assert "goal_completed" in call["messages"][-1]["content"]
                assert "exact field path" in call["messages"][-1]["content"]
                return EvidenceAuditVerdict(
                    partial_progress=[],
                    exposure_results=[],
                    discovery_claims=[],
                    regular_results=[],
                    preserved=len(candidates) == 2,
                    findings=(
                        []
                        if len(candidates) == 2
                        else [
                            AuditFinding(
                                field_path=path,
                                evidence=evidence,
                                violation=violation,
                                correction="Replace with grounded outcome.",
                            )
                            for path, evidence, violation in zip(
                                [
                                    ["global_narrative"],
                                    ["player_resolutions", "Bob"],
                                    ["secret_resolutions", "Alice"],
                                ],
                                [
                                    "The key is gone.",
                                    "Bob tries to steal the key.",
                                    "You take the key.",
                                ],
                                corrections,
                            )
                        ]
                    ),
                )
            assert issubclass(schema, SecretAdjudication)
            candidates.append(call)
            if len(candidates) == 1:
                return schema(
                    global_narrative="The key is gone.",
                    player_resolutions={
                        "Alice": "Alice checks the window.",
                        "Bob": "Bob tries to steal the key.",
                    },
                    secret_resolutions={"Alice": "You take the key.", "Bob": "You fail."},
                    discoveries={"Alice": "", "Bob": ""},
                )
            repair = call["messages"][-1]["content"]
            assert '"contest_awarded_to": null' in repair
            assert '"goal_completed": false' in repair
            assert "complete replacement object, not a new round" in repair
            assert "REGULAR actions only" in repair
            for correction in corrections:
                assert correction in repair
            assert (
                json.loads(call["messages"][-2]["content"])["global_narrative"]
                == "The key is gone."
            )
            return schema(
                global_narrative="The vigil continues.",
                player_resolutions={
                    "Alice": "Alice checks the window.",
                    "Bob": "Bob watches the door.",
                },
                secret_resolutions={
                    "Alice": "You loosen the box lid but leave the key inside.",
                    "Bob": "You cannot take the key.",
                },
                discoveries={"Alice": "", "Bob": ""},
            )

        manager = LLMContextManager(FakeClient(respond), diagnostic_sink=diagnostics.append)
        manager.set_genesis("A castle. An unlocked box contains one brass key.")
        manager.configure_secret_actions(True)
        prepared = await manager.stage_resolution(actions, {}, set())
        assert len(candidates) == 2 and len(manager.client.calls) == 4
        assert prepared.result.global_narrative == "The vigil continues."
        assert manager.history == []
        manager.commit_resolution(prepared)
        assert "The key is gone." not in str(manager.history)
        assert actions.secret_dice == {"Alice": 50, "Bob": 30}
        assert any(event["event"] == "rejected" for event in diagnostics)
        await manager.close()

    asyncio.run(run())


def test_rejected_plan_repairs_contest_fields_before_dice(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 65_536)
    monkeypatch.setattr(settings.llm, "max_retries", 1)
    actions = competing_actions()
    correction = "secret_checks[Alice]: both contestants need checks with the same contest ID."

    async def run():
        plans = []
        audits = []

        def respond(call):
            schema = call["response_format"]
            if schema is PlanningAuditVerdict:
                audits.append(call)
                candidate = json.loads(call["messages"][-2]["content"])["secret_checks"]
                if len(audits) == 2:
                    assert candidate == {
                        name: check.model_dump() for name, check in actions.secret_checks.items()
                    }
                    return schema(findings=[])
                return schema(
                    findings=[
                        PlanningFinding(
                            context_evidence="brass key" if field == "contest" else "",
                            field_path=["secret_checks", name, field],
                            evidence=candidate[name][field],
                            violation=correction,
                            correction=value,
                        )
                        for name, check in actions.secret_checks.items()
                        for field, value in check.model_dump().items()
                        if value != candidate[name][field]
                    ]
                )
            plans.append(call)
            return schema(
                rolls=dict.fromkeys(actions, False),
                hidden_rolls=[],
                hidden_roll_sources={},
                chance_events=[],
                secret_checks={name: secret_check() for name in actions},
            )

        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("A castle with one brass key.")
        plan = await manager.plan_dice(actions)
        assert plan.secret_checks == actions.secret_checks
        assert len(plans) == 1 and len(audits) == 2 and len(manager.client.calls) == 3
        assert actions.secret_dice == {}
        await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure_stage", ["dice_planning", "resolution"])
def test_live_benchmark_retains_failed_round_and_finishes_usage(
    tmp_path, monkeypatch, failure_stage
):
    monkeypatch.setattr(settings.llm, "context_window_size", 65_536)
    monkeypatch.setattr(settings.llm, "max_retries", 1)
    rolls = iter([50, 30])
    monkeypatch.setattr(check_secret_actions, "roll_d100", lambda: next(rolls))

    def respond(call):
        schema = call["response_format"]
        if schema is PlanningAuditVerdict:
            reject = failure_stage == "dice_planning"
            candidate = json.loads(call["messages"][-2]["content"])["secret_checks"]
            old = candidate["Alice"]["custody"]
            return schema(
                findings=(
                    [
                        PlanningFinding(
                            context_evidence="",
                            field_path=["secret_checks", "Alice", "custody"],
                            evidence=old,
                            violation="Rejected candidate.",
                            correction="none" if old == "shared" else "shared",
                        )
                    ]
                    if reject
                    else []
                )
            )
        if schema is EvidenceAuditVerdict:
            instruction = call["messages"][-1]["content"]
            reject = (
                failure_stage == "resolution" and "Check physical truth FIRST" in instruction
            ) or (failure_stage == "dice_planning" and instruction == prompts.SECRET_PLAN_AUDIT)
            return EvidenceAuditVerdict(
                partial_progress=[],
                exposure_results=[],
                discovery_claims=[],
                regular_results=[],
                preserved=not reject,
                findings=(
                    [
                        (
                            AuditFinding(
                                field_path=["secret_checks", "Alice", "contest"],
                                evidence='"brass key"',
                                violation="Rejected candidate.",
                                correction='"other"',
                            )
                            if failure_stage == "dice_planning"
                            else AuditFinding(
                                field_path=["global_narrative"],
                                evidence="The key is gone.",
                                violation="Rejected candidate.",
                                correction="The key remains.",
                            )
                        )
                    ]
                    if reject
                    else []
                ),
            )
        if issubclass(schema, SecretStartResolution):
            return schema(
                global_narrative="Alice and Bob guard a room with a key in a box.",
                player_resolutions={},
                private_messages={"Alice": "", "Bob": ""},
            )
        if issubclass(schema, SecretDicePlan):
            return schema(
                rolls={"Alice": False, "Bob": False},
                hidden_rolls=[],
                hidden_roll_sources={},
                chance_events=[],
                secret_checks=competing_actions().secret_checks,
            )
        assert issubclass(schema, SecretAdjudication)
        return schema(
            global_narrative="The key is gone.",
            player_resolutions={
                "Alice": "Alice checks the window.",
                "Bob": "Bob watches the door.",
            },
            secret_resolutions={"Alice": "You take the key.", "Bob": "You fail."},
            discoveries={"Alice": "", "Bob": ""},
        )

    output = tmp_path / "report.json"
    asyncio.run(
        check_secret_actions.run(
            output,
            force_compaction=True,
            manager_factory=lambda **kwargs: LLMContextManager(FakeClient(respond), **kwargs),
        )
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["rounds"] == [] and len(report["errors"]) == 1
    failed = report["failed_round"]
    assert failed["number"] == 1 and failed["stage"] == failure_stage
    assert failed["actions"] and failed["secrets"]
    assert failed["usage"]["round_failures"] == report["usage"]["round_failures"] == 1
    assert failed["usage"]["last_round_error"] == failed["error"]["type"]
    assert any(event["event"] == "rejected" for event in failed["diagnostics"])
    assert any(
        event["kind"] == "dice_audit" and event["event"] == "parsed"
        for event in failed["diagnostics"]
    )
    if failure_stage == "resolution":
        assert failed["secret_dice"] == {"Alice": 50, "Bob": 30}
        assert failed["authoritative_secret_outcomes"]["Alice"]["contest_awarded_to"] is None
        assert failed["dice_plan"]["secret_checks"]
        assert any(
            event["kind"] == "round"
            and event.get("result", {}).get("global_narrative") == "The key is gone."
            for event in failed["diagnostics"]
        )
    else:
        assert "secret_dice" not in failed
    assert report["opening_diagnostics"]


def test_live_benchmark_reports_success_and_compaction(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 65_536)
    rolls = iter([50, 30])
    monkeypatch.setattr(check_secret_actions, "roll_d100", lambda: next(rolls))

    def respond(call):
        schema = call["response_format"]
        if schema is PlanningAuditVerdict:
            return schema(findings=[])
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
            return schema(preserved=True, corrections=[])
        if issubclass(schema, ContextSummary):
            return schema(
                world_state="One brass key remains in the unlocked box.",
                player_states={
                    "Alice": "Guard; did not acquire the key.",
                    "Bob": "Guard; did not acquire the key.",
                },
                important_npcs="",
                unresolved_threads=[],
            )
        if issubclass(schema, SecretStartResolution):
            return schema(
                global_narrative="Alice and Bob guard a room with one brass key in a box. "
                + "The room is quiet. " * 80,
                player_resolutions={},
                private_messages={"Alice": "", "Bob": ""},
            )
        if issubclass(schema, SecretDicePlan):
            return schema(
                rolls={"Alice": False, "Bob": False},
                hidden_rolls=[],
                hidden_roll_sources={},
                chance_events=[],
                secret_checks=competing_actions().secret_checks,
            )
        if issubclass(schema, DicePlan):
            return schema(
                rolls={"Alice": False, "Bob": False},
                hidden_rolls=[],
                hidden_roll_sources={},
                chance_events=[],
            )
        assert issubclass(schema, SecretAdjudication)
        owners = schema.model_json_schema()["properties"]["secret_resolutions"]["required"]
        return schema(
            global_narrative="The watch continues.",
            player_resolutions={"Alice": "Alice looks around.", "Bob": "Bob watches the room."},
            secret_resolutions={name: "The key remains in the box." for name in owners},
            discoveries=dict.fromkeys(owners, ""),
        )

    output = tmp_path / "report.json"
    asyncio.run(
        check_secret_actions.run(
            output,
            force_compaction=True,
            manager_factory=lambda **kwargs: LLMContextManager(FakeClient(respond), **kwargs),
        )
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["failed_round"] is None and report["errors"] == []
    assert len(report["rounds"]) == 3
    assert any(entry["durable_memory"] for entry in report["rounds"])
    assert all(
        entry["stage"] == "committed" and entry["usage"]["round_failures"] == 0
        for entry in report["rounds"]
    )


@pytest.mark.parametrize("scenario", list(check_secret_actions.FIXED_SCENARIOS))
@pytest.mark.parametrize("input_style", check_secret_actions.INPUT_STYLES)
def test_fixed_benchmark_controls_secret_rolls_by_name(
    tmp_path, monkeypatch, scenario, input_style
):
    monkeypatch.setattr(settings.llm, "context_window_size", 65_536)
    monkeypatch.setattr(settings.llm, "max_retries", 0)

    def unexpected_roll():
        raise AssertionError("Fixed benchmark must not sample random dice.")

    monkeypatch.setattr(check_secret_actions, "roll_d100", unexpected_roll)

    def respond(call):
        schema = call["response_format"]
        if schema is PlanningAuditVerdict:
            return schema(findings=[])
        if schema is EvidenceAuditVerdict:
            reject = "Check physical truth FIRST" in call["messages"][-1]["content"]
            return schema(
                partial_progress=[],
                exposure_results=[],
                discovery_claims=[],
                regular_results=[],
                preserved=not reject,
                findings=(
                    [
                        AuditFinding(
                            field_path=["global_narrative"],
                            evidence="The watch continues.",
                            violation="Stop after first candidate.",
                            correction="Describe the outcome.",
                        )
                    ]
                    if reject
                    else []
                ),
            )
        if issubclass(schema, SecretStartResolution):
            return schema(
                global_narrative="Alice and Bob guard a box with one key.",
                player_resolutions={},
                private_messages={"Alice": "", "Bob": ""},
            )
        if issubclass(schema, SecretDicePlan):
            return schema(
                rolls={"Alice": False, "Bob": False},
                hidden_rolls=[],
                hidden_roll_sources={},
                chance_events=[],
                secret_checks=competing_actions().secret_checks,
            )
        return schema(
            global_narrative="The watch continues.",
            player_resolutions={"Alice": "Alice sees nothing.", "Bob": "Bob sees no visitors."},
            secret_resolutions={
                "Alice": "Your attempt is resolved.",
                "Bob": "Your attempt is resolved.",
            },
            discoveries={"Alice": "", "Bob": ""},
        )

    output = tmp_path / "fixed.json"
    asyncio.run(
        check_secret_actions.run(
            output,
            scenario=scenario,
            input_style=input_style,
            force_compaction=True,
            manager_factory=lambda **kwargs: LLMContextManager(FakeClient(respond), **kwargs),
        )
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    rolls, winner = check_secret_actions.FIXED_SCENARIOS[scenario]
    assert report["fixed_secret_dice"] == rolls
    assert report["input_style"] == input_style
    assert report["narrative_language"] == "English"
    assert report["expected_contest_award"] == winner
    failed = report["failed_round"]
    if input_style == "first-person":
        assert failed["actions"]["Alice"] == "I inspect the window."
        assert (
            failed["secrets"]["Bob"]
            == "I quietly pocket the same brass key without Alice noticing."
        )
    else:
        assert failed["actions"]["Alice"] == "Inspect the window."
    assert failed["secret_dice"] == rolls
    assert all(
        outcome["contest_awarded_to"] == winner
        for outcome in failed["authoritative_secret_outcomes"].values()
    )
