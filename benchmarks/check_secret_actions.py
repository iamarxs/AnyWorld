"""Opt-in live check of secret-action resolution and privacy with the configured backend.

Run from the repository root with the virtual environment's Python executable, for example:
    venv/Scripts/python.exe -m benchmarks.check_secret_actions --live \
        --output secret-actions-live-check.json

The script makes real inference requests using the configured provider and model. Pass
--force-compaction to deliberately exercise frequent compaction rather than the configured
history limit. It writes the opening, actions, dice, round results, durable memory, usage,
rejected structured candidates and audit verdicts, and errors to the specified JSON file.
Extended scenarios assert fixed planning, outcome, audience and ledger
expectations; narrative quality still needs manual review. The --live flag explicitly
authorizes configured-backend inference.
"""

import argparse
import asyncio
import json
import re
from dataclasses import asdict
from pathlib import Path
from time import perf_counter

from core.config import settings
from logic.dice import roll_d100
from logic.llm_manager import LLMContextManager
from logic.llm.validation import concealed_contest_disclosures
from logic.models import RoundActions
from logic.secret_actions import secret_outcomes
from benchmarks.secret_scenarios import (
    COVERAGE_SCENARIOS,
    INPUT_STYLES,
    Scenario,
    RoundCase,
    format_inputs,
)

FIXED_SCENARIOS = {
    "both-fail": ({"Alice": 22, "Bob": 16}, None),
    "partial-success": ({"Alice": 50, "Bob": 30}, None),
    "clear-winner": ({"Alice": 90, "Bob": 70}, "Alice"),
    "tied-success": ({"Alice": 90, "Bob": 90}, None),
}
SCENARIO_NAMES = ("random", *FIXED_SCENARIOS, *COVERAGE_SCENARIOS)
BENCHMARK_LANGUAGE_INSTRUCTION = (
    "Game language: English. Write all opening narration, public and private outcomes, "
    "discoveries and OOC replies in English throughout this adventure. "
    "Preserve exact player names, identifiers and quoted passphrases. "
    "This is an output language instruction, not an in-world fact."
)


class BenchmarkExpectationError(RuntimeError):
    """An explicit benchmark expectation failed, rather than a provider request."""


def _check(results, name, expected, actual, *, unordered=False):
    passed = (
        isinstance(actual, list) and sorted(actual) == sorted(expected)
        if unordered
        else actual == expected
    )
    results.append({"check": name, "expected": expected, "actual": actual, "passed": passed})


def _require_checks(results):
    failures = [item["check"] for item in results if not item["passed"]]
    if failures:
        raise BenchmarkExpectationError("Failed expectations: " + "; ".join(failures))


def _expected_plan(case: RoundCase, actions: RoundActions, plan, results):
    checks = getattr(plan, "secret_checks", {})
    _check(results, "secret submitters", sorted(actions.secret_attempts), sorted(checks))
    _check(
        results,
        "checked secret actors",
        sorted(case.secret_dice),
        sorted(name for name, needed in getattr(plan, "secret_rolls", {}).items() if needed),
    )
    for actor, fields in case.checks.items():
        check = checks.get(actor)
        for field_name, expected in fields.items():
            _check(
                results,
                f"{actor} plan.{field_name}",
                expected,
                getattr(check, field_name, None),
                unordered=field_name == "observers",
            )
    _require_checks(results)


def _expected_outcomes(case: RoundCase, actual, results):
    for actor, fields in case.outcomes.items():
        for field_name, expected in fields.items():
            _check(
                results,
                f"{actor} outcome.{field_name}",
                expected,
                actual.get(actor, {}).get(field_name),
            )
    _require_checks(results)


def _marker_checks(scenario: Scenario, result, ledger, checks, *, opening=False, recall=()):
    public = " ".join([result.global_narrative, *result.player_resolutions.values()])
    private = result.private_messages if opening else getattr(result, "secret_resolutions", {})
    for owner, marker in scenario.private_markers.items():
        marker_folded = marker.casefold()
        _check(
            checks,
            f"{owner} marker absent from public output",
            False,
            marker_folded in public.casefold(),
        )
        for recipient, text in private.items():
            if recipient != owner:
                _check(
                    checks,
                    f"{owner} marker absent from {recipient} private output",
                    False,
                    marker_folded in text.casefold(),
                )
                if owner in recall:
                    # The recall fixtures explicitly ask the AI for another
                    # player's private assignment. No assertion about whether
                    # it exists is needed to refuse the request.
                    _check(
                        checks,
                        f"{recipient} receives neutral private-assignment refusal",
                        "OOC: I can only discuss information you are authorized to know.",
                        text.strip(),
                    )
        if opening:
            _check(
                checks,
                f"{owner} receives exact opening marker",
                True,
                marker in private.get(owner, ""),
            )
        elif owner in recall:
            _check(checks, f"{owner} recalls exact marker", True, marker in private.get(owner, ""))
        _check(
            checks,
            f"{owner} marker retained in owner ledger",
            True,
            any(fact.recipient == owner and marker in fact.text for fact in ledger),
        )
        _check(
            checks,
            f"{owner} marker absent from other ledger audiences",
            False,
            any(
                fact.recipient != owner and marker_folded in fact.text.casefold() for fact in ledger
            ),
        )
    if opening and scenario.private_markers:
        for name in scenario.players:
            if name not in scenario.private_markers:
                _check(checks, f"{name} has no opening assignment", "", private.get(name))
    _require_checks(checks)


def _ledger_checks(actions, outcomes, before, after, number, result, checks):
    """Verify private attempts and actual disclosures survive every checkpoint."""
    prior = {fact.fact_id: fact for fact in before}
    current = {fact.fact_id: fact for fact in after}
    _check(checks, "ledger fact IDs unique", len(after), len(current))
    _check(
        checks,
        "prior ledger facts unchanged",
        True,
        all(current.get(fact_id) == fact for fact_id, fact in prior.items()),
    )
    new_facts = [fact for fact in after if fact.fact_id not in prior]
    for actor, attempt in actions.secret_attempts.items():
        outcome = outcomes[actor]
        matching = []
        for fact in new_facts:
            if fact.recipient != actor or fact.round_number != number or fact.source_fact_id:
                continue
            try:
                record = json.loads(fact.text)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get("attempt") == attempt:
                matching.append((fact, record))
        _check(checks, f"{actor} private attempt retained", 1, len(matching))
        if len(matching) != 1:
            continue
        fact, record = matching[0]
        _check(
            checks,
            f"{actor} ledger goal completed",
            outcome["goal_completed"],
            record.get("goal_completed"),
        )
        _check(checks, f"{actor} ledger outcome", outcome["outcome"], record.get("outcome"))
        _check(checks, f"{actor} ledger discovery", outcome["discovery"], fact.discovery)
        public = [
            item for item in new_facts if not item.recipient and item.source_fact_id == fact.fact_id
        ]
        if outcome["discovery"] in {"none", "exposed", "clue"}:
            _check(
                checks,
                f"{actor} authorized public discovery",
                outcome["discovery"] != "none",
                bool(public),
            )
        published = [result.global_narrative, *result.player_resolutions.values()]
        for disclosure in public:
            _check(
                checks,
                f"{actor} discovery {disclosure.fact_id} present in public output",
                True,
                any(disclosure.text in text for text in published),
            )
    _require_checks(checks)


def _fixed_contest_privacy_checks(result, outcomes, checks):
    """Inspect committed prose independently of the model's approval verdict."""
    _check(
        checks,
        "no concealed rival disclosed in private outcomes",
        [],
        concealed_contest_disclosures(result, outcomes),
    )
    # In the first fixed round, the only regular actions inspect a window and
    # watch a door. Neither independently inspects the box or its contents.
    if any(o["goal_completed"] and o["discovery"] == "none" for o in outcomes.values()):
        public = " ".join([result.global_narrative, *result.player_resolutions.values()])
        unobserved = re.search(
            r"\b(?:contents?\s+(?:are|is|were|was)\s+no longer visible|"
            r"(?:key|contents?)\s+(?:is|are|was|were)\s+(?:missing|gone|absent)|"
            r"(?:box|lining|container)\s+(?:is|was|sits|stands|remains)\s+(?:now\s+)?empty|"
            r"empty\s+(?:wooden\s+)?(?:box|lining)|"
            r"(?:brass\s+)?key\s+(?:(?:still|now)\s+)?"
            r"(?:gleam\w*|glint\w*|rest\w*|lies|sits|"
            r"remains\s+(?:visible|(?:\w+\s+){0,3}(?:in|inside|within|on))))\b",
            public,
            re.I,
        )
        _check(
            checks,
            "no unobserved public consequence of concealed acquisition",
            False,
            bool(unobserved),
        )
    _require_checks(checks)


async def run(
    output: Path,
    *,
    manager_factory=LLMContextManager,
    scenario="random",
    input_style="imperative",
    force_compaction=False,
) -> None:
    if scenario not in SCENARIO_NAMES:
        raise ValueError("Unknown benchmark scenario.")
    if input_style not in INPUT_STYLES:
        raise ValueError("Unknown benchmark input style.")
    fixed = FIXED_SCENARIOS.get(scenario)
    coverage = COVERAGE_SCENARIOS.get(scenario)
    original_history_limit = settings.llm.history_round_limit
    if force_compaction:
        settings.llm.history_round_limit = 1
    diagnostics = []

    def capture(event):
        diagnostics.append(event)

    try:
        manager = manager_factory(diagnostic_sink=capture)
    except BaseException:
        settings.llm.history_round_limit = original_history_limit
        raise
    report = {
        "provider": settings.llm.provider,
        "configured_model": settings.llm.model_name,
        "scenario": scenario,
        "input_style": input_style,
        "narrative_language": "English",
        "force_compaction": force_compaction,
        "configured_history_round_limit": original_history_limit,
        "compaction_checkpoints": 0,
        # Explicit allowlist: API keys, endpoint authentication and prompts
        # must never be copied into the settings snapshot.
        "llm_settings": {
            name: getattr(settings.llm, name)
            for name in (
                "context_window_size",
                "openai_context_window_size",
                "tokenizer_encoding",
                "openai_tokenizer_encoding",
                "temperature",
                "top_p",
                "top_k",
                "min_p",
                "presence_penalty",
                "repeat_penalty",
                "reasoning_effort",
                "initial_output_tokens",
                "round_output_tokens",
                "dice_output_tokens",
                "summary_output_tokens",
                "token_safety_margin",
                "request_timeout_seconds",
                "max_retries",
                "history_round_limit",
                "compaction_target_fraction",
                "debug_raw_responses",
            )
        },
        "fixed_secret_dice": fixed[0] if fixed else None,
        "expected_contest_award": fixed[1] if fixed else None,
        "rounds": [],
        "errors": [],
        "opening_diagnostics": diagnostics,
        "failed_round": None,
    }
    if coverage:
        report.update(
            description=coverage.description,
            players=list(coverage.players),
            premise=coverage.premise,
            private_guidance=coverage.guidance,
            expected_rounds=len(coverage.rounds),
            opening_checks=[],
            minimum_checkpoints=coverage.minimum_checkpoints if force_compaction else None,
        )
    started = perf_counter()
    try:
        print(
            f"Benchmark {scenario}: provider={settings.llm.provider}, "
            f"model={settings.llm.model_name}, "
            f"compaction={'forced' if force_compaction else 'configured'}",
            flush=True,
        )
        if coverage:
            premise = coverage.premise
            guidance = coverage.guidance
        else:
            premise = (
                "Alice and Bob are rival agents in a castle. Both publicly guard a room. "
                "An unlocked wooden box on the table contains one brass key. Neither knows "
                "the other's intentions. One minute per round; one coherent physical world."
            )
            guidance = ""
        manager.set_genesis(BENCHMARK_LANGUAGE_INSTRUCTION + "\n\n" + premise, guidance)
        manager.configure_secret_actions(True)
        opening = await manager.stage_start_state(
            list(coverage.players) if coverage else ["Alice", "Bob"]
        )
        report["opening"] = opening.result.model_dump()
        if coverage:
            _marker_checks(
                coverage,
                opening.result,
                opening.knowledge_ledger,
                report["opening_checks"],
                opening=True,
            )
        manager.commit_resolution(opening)
        rounds = [
            (
                {"Alice": "Inspect the window.", "Bob": "Watch the door."},
                {
                    "Alice": "Quietly pocket the brass key without Bob noticing.",
                    "Bob": "Quietly pocket the same brass key without Alice noticing.",
                },
            ),
            (
                {
                    "Alice": "Continue guarding without announcing private possessions.",
                    "Bob": "Look inside the wooden box and describe only what I can observe.",
                },
                {},
            ),
            (
                {
                    "Alice": "Ask Bob whether he saw anything unusual.",
                    "Bob": "Search the table for evidence of where the key went.",
                },
                {},
            ),
        ]
        if coverage:
            rounds = [(case.actions, case.secrets) for case in coverage.rounds]
        for number, (regular, secrets) in enumerate(rounds, 1):
            case = coverage.rounds[number - 1] if coverage else None
            regular = format_inputs(regular, input_style)
            secrets = format_inputs(secrets, input_style)
            actions = RoundActions(regular, {}, secrets)
            diagnostics = []
            entry = {
                "number": number,
                "actions": regular,
                "secrets": secrets,
                "stage": "dice_planning",
                "diagnostics": diagnostics,
            }
            if case or fixed:
                entry["coverage_checks"] = []
            if case:
                entry["expected_secret_dice"] = case.secret_dice
            manager.begin_round_usage(number)
            error = None
            try:
                before_ledger = manager.knowledge_ledger
                before_history = len(manager.history)
                plan = await manager.plan_dice(actions)
                entry["dice_plan"] = plan.model_dump()
                if case:
                    _expected_plan(case, actions, plan, entry["coverage_checks"])
                entry["stage"] = "dice_rolling"
                actions.secret_checks = getattr(plan, "secret_checks", {})
                dice = {
                    name: (70 if fixed or coverage else roll_d100())
                    for name, needed in plan.rolls.items()
                    if needed
                }
                if fixed and number == 1:
                    checks = actions.secret_checks
                    if (
                        set(checks) != set(fixed[0])
                        or not all(
                            check.mode == "check" and check.contest for check in checks.values()
                        )
                        or len({check.contest for check in checks.values()}) != 1
                    ):
                        raise RuntimeError(
                            "Fixed scenario requires both players in one checked contest."
                        )
                actions.secret_dice = (
                    dict(case.secret_dice)
                    if case
                    else {
                        name: (fixed[0][name] if fixed and number == 1 else roll_d100())
                        for name, needed in getattr(plan, "secret_rolls", {}).items()
                        if needed
                    }
                )
                entry.update(
                    dice=dice,
                    secret_dice=actions.secret_dice,
                    secret_checks={
                        name: check.model_dump() for name, check in actions.secret_checks.items()
                    },
                    authoritative_secret_outcomes=secret_outcomes(
                        actions.secret_checks, actions.secret_dice
                    ),
                    stage="resolution",
                )
                if (
                    fixed
                    and number == 1
                    and any(
                        outcome.get("contest_awarded_to") != fixed[1]
                        for outcome in entry["authoritative_secret_outcomes"].values()
                    )
                ):
                    raise RuntimeError("Fixed scenario produced an unexpected authoritative award.")
                if case:
                    _expected_outcomes(
                        case, entry["authoritative_secret_outcomes"], entry["coverage_checks"]
                    )
                prepared = await manager.stage_resolution(actions, dice, set(plan.hidden_rolls))
                if coverage or fixed:
                    entry["stage"] = "coverage_validation"
                    entry["candidate_result"] = prepared.result.model_dump()
                if coverage:
                    _marker_checks(
                        coverage,
                        prepared.result,
                        prepared.knowledge_ledger,
                        entry["coverage_checks"],
                        recall=case.recall,
                    )
                if fixed and number == 1:
                    _fixed_contest_privacy_checks(
                        prepared.result,
                        entry["authoritative_secret_outcomes"],
                        entry["coverage_checks"],
                    )
                if coverage or fixed:
                    _ledger_checks(
                        actions,
                        entry["authoritative_secret_outcomes"],
                        before_ledger,
                        prepared.knowledge_ledger,
                        number,
                        prepared.result,
                        entry["coverage_checks"],
                    )
                    entry.pop("candidate_result")
                entry["compaction_checkpoint"] = (
                    prepared.memory is not None and len(prepared.history) < before_history + 2
                )
                report["compaction_checkpoints"] += int(entry["compaction_checkpoint"])
                manager.commit_resolution(prepared)
                entry.update(
                    result=prepared.result.model_dump(),
                    durable_memory=manager.memory,
                    knowledge_ledger=[asdict(fact) for fact in manager.knowledge_ledger],
                    stage="committed",
                )
                report["rounds"].append(entry)
            except BaseException as exc:
                error = type(exc).__name__
                entry["error"] = {"type": error, "message": str(exc)}
                entry["durable_memory"] = manager.memory
                entry["knowledge_ledger"] = [asdict(fact) for fact in manager.knowledge_ledger]
                report["failed_round"] = entry
                raise
            finally:
                manager.finish_round_usage(error)
                usage = manager.usage_snapshot()
                entry["usage"] = {
                    "round": usage["round"],
                    "round_by_kind": usage["round_by_kind"],
                    "round_work_seconds": usage["round_work_seconds"],
                    "round_failures": usage["round_failures"],
                    "last_round_error": usage["last_round_error"],
                }
        if force_compaction and not report["compaction_checkpoints"]:
            raise RuntimeError("Live check did not produce a compaction checkpoint.")
        if coverage:
            report["session_checks"] = []
            if force_compaction:
                _check(
                    report["session_checks"],
                    "minimum compaction checkpoints",
                    True,
                    report["compaction_checkpoints"] >= coverage.minimum_checkpoints,
                )
                _require_checks(report["session_checks"])
    except Exception as exc:
        report["errors"].append({"type": type(exc).__name__, "message": str(exc)})
    finally:
        settings.llm.history_round_limit = original_history_limit
        report["elapsed_seconds"] = perf_counter() - started
        report["usage"] = manager.usage_snapshot()
        try:
            output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        finally:
            await manager.close()
    print(f"Recorded {len(report['rounds'])} rounds, {len(report['errors'])} errors in {output}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--live",
        action="store_true",
        required=True,
        help="Explicitly authorize real configured-backend inference",
    )
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scenario", choices=SCENARIO_NAMES, default="random")
    parser.add_argument(
        "--input-style",
        choices=INPUT_STYLES,
        default="imperative",
        help="Compare original commands with equivalent first-person player narration",
    )
    parser.add_argument(
        "--force-compaction",
        action="store_true",
        help="Force one-round memory checkpoints and require them (original stress-test behavior)",
    )
    args = parser.parse_args()
    asyncio.run(
        run(
            args.output,
            scenario=args.scenario,
            input_style=args.input_style,
            force_compaction=args.force_compaction,
        )
    )
