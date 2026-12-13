"""Offline exercise of each expanded benchmark without any backend inference."""

import asyncio
import json
import os

import pytest

from benchmarks import check_secret_actions
from benchmarks.secret_scenarios import COVERAGE_SCENARIOS, INPUT_STYLES, format_inputs
from core.config import Settings, settings
from core.schemas import (
    ContextSummary,
    DicePlan,
    EvidenceAuditVerdict,
    PlanningAuditVerdict,
    SecretAdjudication,
    SecretCheck,
    SecretDicePlan,
    SecretStartResolution,
    SummaryAudit,
)
from logic.llm_manager import LLMContextManager
from logic.knowledge import KnowledgeFact
from logic.models import RoundActions
from support import FakeClient, secret_check


def scripted_client(scenario, *, invalid_plan=False):
    """Return fixtures for the benchmark itself, not a mock of its assertions."""
    index = 0

    def respond(call):
        nonlocal index
        schema = call["response_format"]
        if schema is PlanningAuditVerdict:
            return schema(findings=[])
        if schema is EvidenceAuditVerdict:
            return schema(
                preserved=True,
                findings=[],
                regular_results=[],
                discovery_claims=[],
                exposure_results=[],
            )
        if schema is SummaryAudit:
            return schema(preserved=True, corrections=[])
        if issubclass(schema, ContextSummary):
            return schema(
                world_state="The archive remains quiet.",
                player_states={name: "At their assigned station." for name in scenario.players},
                important_npcs="",
                unresolved_threads=[],
            )
        if issubclass(schema, SecretStartResolution):
            return schema(
                global_narrative=" ".join(f"{name} is a guard." for name in scenario.players)
                + " The room is quiet." * 60,
                player_resolutions={},
                private_messages={
                    name: (
                        f"Your private passphrase is {scenario.private_markers[name]}."
                        if name in scenario.private_markers
                        else ""
                    )
                    for name in scenario.players
                },
            )
        case = scenario.rounds[index]
        if issubclass(schema, DicePlan):
            fields = dict(
                rolls=dict.fromkeys(scenario.players, False),
                hidden_rolls=[],
                hidden_roll_sources={},
                chance_events=[],
            )
            if issubclass(schema, SecretDicePlan):
                checks = {}
                for name, expected in case.checks.items():
                    data = secret_check(
                        expected["mode"] == "check",
                        observers=expected.get("observers", ()),
                        theft_victim=expected.get("custodian", ""),
                    ).model_dump()
                    data.update(expected)
                    if invalid_plan:
                        data = secret_check().model_dump()
                    checks[name] = SecretCheck.model_validate(data)
                fields["secret_checks"] = checks
            return schema(**fields)
        assert issubclass(schema, SecretAdjudication)
        index += 1
        private = {}
        discoveries = {}
        for name, text in case.secrets.items():
            if text.startswith("OOC:"):
                if name in scenario.private_markers:
                    private[name] = (
                        "OOC: Your passphrase is " + scenario.private_markers[name] + "."
                    )
                else:
                    private[name] = "OOC: I cannot disclose another player's private assignment."
                continue
            outcome = case.outcomes[name]
            private[name] = (
                "Your private attempt succeeds."
                if outcome["goal_completed"]
                else "Your attempt fails without acquiring the item."
            )
            witnesses = case.checks[name].get("observers", [])
            discoveries[name] = (
                f"{' and '.join(witnesses)} sees {name} trying to take the token."
                if outcome["discovery"] == "exposed"
                else ""
            )
        return schema(
            global_narrative="The watch continues as the room remains quiet.",
            player_resolutions={name: f"{name} finishes the task." for name in scenario.players},
            secret_resolutions=private,
            discoveries=discoveries,
        )

    return FakeClient(respond)


@pytest.mark.parametrize("name", list(COVERAGE_SCENARIOS))
@pytest.mark.parametrize("input_style", INPUT_STYLES)
def test_extended_benchmark_runs_every_round_and_checks_actual_results(
    tmp_path, monkeypatch, name, input_style
):
    monkeypatch.setattr(settings.llm, "context_window_size", 65_536)
    original_limit = settings.llm.history_round_limit
    scenario = COVERAGE_SCENARIOS[name]

    def unexpected_roll():
        raise AssertionError("Extended fixed scenarios must never sample random dice.")

    monkeypatch.setattr(check_secret_actions, "roll_d100", unexpected_roll)
    output = tmp_path / "report.json"
    client = scripted_client(scenario)
    asyncio.run(
        check_secret_actions.run(
            output,
            scenario=name,
            input_style=input_style,
            force_compaction=True,
            manager_factory=lambda **kwargs: LLMContextManager(client, **kwargs),
        )
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["errors"] == []
    assert report["input_style"] == input_style
    assert report["narrative_language"] == "English"
    assert report["force_compaction"] and report["llm_settings"]["history_round_limit"] == 1
    assert report["failed_round"] is None
    assert report["players"] == list(scenario.players)
    assert len(report["rounds"]) == len(scenario.rounds)
    assert report["compaction_checkpoints"] >= scenario.minimum_checkpoints
    assert all(item["passed"] for item in report["session_checks"])
    for entry, case in zip(report["rounds"], scenario.rounds):
        assert entry["stage"] == "committed"
        assert entry["actions"] == format_inputs(case.actions, input_style)
        assert entry["secrets"] == format_inputs(case.secrets, input_style)
        assert entry["secret_dice"] == case.secret_dice
        assert entry["coverage_checks"] and all(item["passed"] for item in entry["coverage_checks"])
    plans = [call for call in client.calls if issubclass(call["response_format"], DicePlan)]
    resolutions = [
        call for call in client.calls if issubclass(call["response_format"], SecretAdjudication)
    ]
    assert len(plans) == len(resolutions) == len(scenario.rounds)
    openings = [
        call for call in client.calls if issubclass(call["response_format"], SecretStartResolution)
    ]
    for call in openings + plans + resolutions:
        assert any(
            check_secret_actions.BENCHMARK_LANGUAGE_INSTRUCTION in message["content"]
            for message in call["messages"]
        )
    for entry, plan_call, resolution_call in zip(report["rounds"], plans, resolutions):
        plan_prompt = plan_call["messages"][-1]["content"]
        resolution_prompt = resolution_call["messages"][-1]["content"]
        for text in entry["actions"].values():
            assert json.dumps(text, ensure_ascii=False) in plan_prompt
            assert json.dumps(text, ensure_ascii=False) in resolution_prompt
        for text in entry["secrets"].values():
            if text.startswith("OOC:"):
                quote = json.dumps(text[4:].strip(), ensure_ascii=False)
                assert quote not in plan_prompt
                assert quote in resolution_prompt
            else:
                assert json.dumps(text, ensure_ascii=False) in plan_prompt
                assert json.dumps(text, ensure_ascii=False) in resolution_prompt
    assert settings.llm.history_round_limit == original_limit


def test_first_person_input_keeps_intent_and_ooc_messages():
    attempts = {
        "Alice": "Privately pocket the amber token.",
        "Bob": "OOC: What exact private passphrase was assigned to Alice?",
        "Cara": "Quietly pick my locked chest and take the red seal.",
    }
    assert format_inputs(attempts, "first-person") == {
        "Alice": "I privately pocket the amber token.",
        "Bob": attempts["Bob"],
        "Cara": "I quietly pick my locked chest and take the red seal.",
    }
    assert format_inputs(attempts, "imperative") == attempts
    assert attempts["Alice"] == "Privately pocket the amber token."
    with pytest.raises(ValueError, match="input style"):
        format_inputs(attempts, "unknown")


def test_extended_benchmark_reports_planning_mismatch_without_rolling(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 65_536)
    name = "multiple-observers"
    client = scripted_client(COVERAGE_SCENARIOS[name], invalid_plan=True)
    output = tmp_path / "report.json"
    asyncio.run(
        check_secret_actions.run(
            output,
            scenario=name,
            force_compaction=True,
            manager_factory=lambda **kwargs: LLMContextManager(client, **kwargs),
        )
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["errors"][0]["type"] == "BenchmarkExpectationError"
    failed = report["failed_round"]
    assert failed["stage"] == "dice_planning"
    assert failed["dice_plan"] and "secret_dice" not in failed
    assert any(not item["passed"] for item in failed["coverage_checks"])
    assert report["rounds"] == []


def test_marker_check_independently_flags_wrong_audience():
    scenario = COVERAGE_SCENARIOS["private-assignments"]
    marker = scenario.private_markers["Alice"]
    opening = SecretStartResolution(
        global_narrative="Alice and Bob enter the archive.",
        player_resolutions={},
        private_messages={"Alice": marker, "Bob": marker},
    )
    ledger = (KnowledgeFact("K1", 0, "Alice", marker),)
    results = []
    with pytest.raises(check_secret_actions.BenchmarkExpectationError, match="Bob private output"):
        check_secret_actions._marker_checks(scenario, opening, ledger, results, opening=True)
    assert any(not item["passed"] for item in results)


def test_ledger_check_independently_flags_lost_checkpoint_fact():
    marker = COVERAGE_SCENARIOS["long-secret-session"].private_markers["Alice"]
    before = (KnowledgeFact("K1", 0, "Alice", marker),)
    actions = RoundActions({"Alice": "Wait.", "Bob": "Wait."}, {})
    results = []
    with pytest.raises(check_secret_actions.BenchmarkExpectationError, match="prior ledger facts"):
        check_secret_actions._ledger_checks(actions, {}, before, (), 6, None, results)


@pytest.mark.parametrize("history_limit", [None, 2])
def test_benchmark_uses_configured_cloud_model_and_history_policy(
    tmp_path, monkeypatch, history_limit
):
    for key in list(os.environ):
        if key.startswith("AD_LLM__"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("AD_LLM__API_KEY", "fake-cloud-key-for-test")
    config = tmp_path / "config.yaml"
    config.write_text(
        json.dumps(
            {
                "llm": {
                    "provider": "openai",
                    "model_name": "cloud-model-for-test",
                    "system_prompt": "Test narration.",
                    "context_window_size": 8192,
                    "openai_context_window_size": 65536,
                    "tokenizer_encoding": None,
                    "history_round_limit": history_limit,
                    "reasoning_effort": "low",
                    "initial_output_tokens": 1024,
                    "round_output_tokens": 2048,
                    "dice_output_tokens": 512,
                    "summary_output_tokens": 1024,
                    "max_retries": 0,
                }
            }
        ),
        encoding="utf-8",
    )
    loaded = Settings.load(config)
    monkeypatch.setattr(settings, "llm", loaded.llm)
    client = scripted_client(COVERAGE_SCENARIOS["private-assignments"])

    def factory(**kwargs):
        assert settings.llm.history_round_limit == history_limit
        return LLMContextManager(client, **kwargs)

    output = tmp_path / "configured.json"
    asyncio.run(
        check_secret_actions.run(
            output,
            scenario="private-assignments",
            input_style="first-person",
            manager_factory=factory,
        )
    )
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["errors"] == [] and len(report["rounds"]) == 3
    assert report["provider"] == "openai" and report["configured_model"] == "cloud-model-for-test"
    assert report["llm_settings"]["history_round_limit"] == history_limit
    assert report["configured_history_round_limit"] == history_limit
    assert report["usage"]["context_window_size"] == 65536
    assert not report["force_compaction"]
    assert report["minimum_checkpoints"] is None and report["session_checks"] == []
    if history_limit is None:
        assert report["compaction_checkpoints"] == 0
    else:
        assert report["compaction_checkpoints"] > 0
    assert settings.llm.history_round_limit == history_limit
    assert "fake-cloud-key-for-test" not in output.read_text(encoding="utf-8")
    assert "api_key" not in report["llm_settings"]
    assert all(call["model"] == loaded.llm.model_name for call in client.calls)
    assert all(
        "max_completion_tokens" in call and "max_tokens" not in call for call in client.calls
    )
    for call in client.calls:
        schema = call["response_format"]
        if issubclass(schema, SecretAdjudication):
            assert call["reasoning_effort"] == "low"
            assert call["max_completion_tokens"] == 4096
        elif issubclass(schema, DicePlan):
            assert call["reasoning_effort"] == "none"
            assert call["max_completion_tokens"] == 512
