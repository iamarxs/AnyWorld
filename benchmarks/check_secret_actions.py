"""Opt-in live check of secret-action resolution and privacy with the configured backend.

Run from the repository root with the virtual environment's Python executable, for example:
    venv/Scripts/python.exe benchmarks/check_secret_actions.py --live \
        --output secret-actions-live-check.json

The script makes real inference requests, forces a short history limit to exercise compaction,
and writes the opening, actions, dice, round results, durable memory, usage, and errors to the
specified JSON file. Review the report manually; this is a synthetic quality check, not a
deterministic pass/fail benchmark. The --live flag is required to make backend use explicit.
"""

import argparse
import asyncio
import json
from pathlib import Path
from time import perf_counter

from core.config import settings
from logic.dice import roll_d100
from logic.llm_manager import LLMContextManager
from logic.models import RoundActions


async def run(output: Path) -> None:
    original_history_limit = settings.llm.history_round_limit
    settings.llm.history_round_limit = 1
    manager = LLMContextManager()
    report = {
        "provider": settings.llm.provider,
        "configured_model": settings.llm.model_name,
        "rounds": [],
        "errors": [],
    }
    started = perf_counter()
    try:
        manager.set_genesis(
            "Alice and Bob are rival agents in a castle. Both publicly guard a room. "
            "An unlocked wooden box on the table contains one brass key. Neither knows "
            "the other's intentions. One minute per round; one coherent physical world."
        )
        manager.configure_secret_actions(True)
        opening = await manager.stage_start_state(["Alice", "Bob"])
        manager.commit_resolution(opening)
        report["opening"] = opening.result.model_dump()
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
        for number, (regular, secrets) in enumerate(rounds, 1):
            actions = RoundActions(regular, {}, secrets)
            manager.begin_round_usage(number)
            plan = await manager.plan_dice(actions)
            actions.secret_checks = getattr(plan, "secret_checks", {})
            dice = {name: roll_d100() for name, needed in plan.rolls.items() if needed}
            actions.secret_dice = {
                name: roll_d100()
                for name, needed in getattr(plan, "secret_rolls", {}).items()
                if needed
            }
            prepared = await manager.stage_resolution(actions, dice, set(plan.hidden_rolls))
            manager.commit_resolution(prepared)
            manager.finish_round_usage()
            report["rounds"].append(
                {
                    "number": number,
                    "actions": regular,
                    "secrets": secrets,
                    "dice": dice,
                    "secret_dice": actions.secret_dice,
                    "secret_checks": {
                        name: check.model_dump() for name, check in actions.secret_checks.items()
                    },
                    "result": prepared.result.model_dump(),
                    "durable_memory": manager.memory,
                }
            )
        if not any(item["durable_memory"] for item in report["rounds"]):
            raise RuntimeError("Live check did not produce a compaction checkpoint.")
    except Exception as exc:
        report["errors"].append({"type": type(exc).__name__, "message": str(exc)})
    finally:
        settings.llm.history_round_limit = original_history_limit
        report["elapsed_seconds"] = perf_counter() - started
        report["usage"] = manager.usage_snapshot()
        output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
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
    args = parser.parse_args()
    asyncio.run(run(args.output))
