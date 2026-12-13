"""Server-owned secret outcomes; no prose matching or additional random rolls."""

import re

from core.schemas import SecretCheck
from logic.llm.errors import LLMResolutionError


def secret_outcomes(checks: dict[str, SecretCheck], dice: dict[str, int]) -> dict[str, dict]:
    required = {name for name, check in checks.items() if check.mode == "check"}
    if set(dice) != required or any(
        type(value) is not int or not 0 <= value <= 100 for value in dice.values()
    ):
        raise LLMResolutionError("Secret dice must exactly match the planned checks.")
    outcomes = {}
    for name, check in checks.items():
        value = dice.get(name)
        outcome = check.mode
        discovery = "none"
        if value is not None:
            outcome = (
                "failure"
                if value < 40
                else (
                    "partial_success"
                    if value < 60
                    else "success" if value < 86 else "perfect_success"
                )
            )
            if check.observers:
                discovery = (
                    ("exposed" if check.identifies_actor else "clue")
                    if value < 20
                    else "optional_hint" if 60 <= value < 86 else "none"
                )
        outcomes[name] = {
            "outcome": outcome,
            "discovery": discovery,
            "observers": list(check.observers),
            "planned_risk": check.obstacle,
            "contest": check.contest,
        }
        if check.theft_victim:
            outcomes[name]["theft_victim"] = check.theft_victim
    completed = {"automatic_success", "success", "perfect_success"}
    for contest in {check.contest for check in checks.values()} - {""}:
        contenders = [name for name, check in checks.items() if check.contest == contest]
        if len(contenders) < 2:
            raise LLMResolutionError("A secret contest needs at least two competing attempts.")
        best = max(dice[name] for name in contenders)
        winners = [name for name in contenders if dice[name] == best]
        for name in contenders:
            if len(winners) != 1 or name != winners[0]:
                outcomes[name]["outcome"] = "failure"
                if outcomes[name]["discovery"] == "optional_hint":
                    outcomes[name]["discovery"] = "none"
        # Highest roll is not an award by itself: partial progress (or a tie)
        # cannot transfer a unique resource to any of the contenders.
        award = next((name for name in contenders if outcomes[name]["outcome"] in completed), None)
        for name in contenders:
            outcomes[name]["contest_awarded_to"] = award
    for name, check in checks.items():
        outcome = outcomes[name]
        outcome["goal_completed"] = outcome["outcome"] in completed
        if outcome["outcome"] == "failure":
            if check.contest:
                contenders = [actor for actor, c in checks.items() if c.contest == check.contest]
                best = max(dice[actor] for actor in contenders)
                tied = sum(dice[actor] == best for actor in contenders) > 1
                outcome["failure_reason"] = (
                    "contested_tie"
                    if tied and dice[name] == best
                    else ("contest_lost" if dice[name] < best else "check_failed")
                )
            else:
                outcome["failure_reason"] = "check_failed"
        elif outcome["outcome"] == "unavailable":
            outcome["failure_reason"] = "unavailable"
        elif outcome["outcome"] == "partial_success":
            outcome["failure_reason"] = "incomplete_progress"
        if check.theft_victim and outcomes[name]["outcome"] == "failure":
            outcomes[name]["discovery"] = "exposed" if check.identifies_actor else "clue"
    return outcomes


def narrative_outcomes(outcomes):
    """Present realized consequences, not pre-roll observations as world facts."""
    projected = {}
    for name, outcome in outcomes.items():
        entry = {key: value for key, value in outcome.items() if key != "planned_risk"}
        if outcome["outcome"] == "unavailable":
            entry["established_constraint"] = outcome["planned_risk"]
        if outcome["discovery"] == "none":
            entry.pop("observers", None)
            entry.pop("theft_victim", None)
            if entry.get("failure_reason") in {"contest_lost", "contested_tie"}:
                # The server retains the true classification and award, but the
                # narrative-facing failure reason must not imply that the actor
                # witnessed a concealed competitor or synchronized attempt.
                entry["failure_reason"] = "missed_opportunity"
        projected[name] = entry
    return projected


def _names_actor(text: str, actor: str) -> bool:
    if re.search(r"[\u3040-\u30ff\u3400-\u9fff]", actor):
        return actor.casefold() in text.casefold()
    return bool(re.search(r"(?<!\w)" + re.escape(actor) + r"(?!\w)", text, re.IGNORECASE))


def discovery_entries(discoveries, outcomes, names):
    """Validate explicit discoveries and select their public entry without guessing targets."""
    if set(discoveries) != set(outcomes):
        raise LLMResolutionError("Discoveries must exactly match secret submitters.")
    entries = {}
    for actor, outcome in outcomes.items():
        text = discoveries[actor]
        if outcome["discovery"] in {"clue", "optional_hint"} and _names_actor(text, actor):
            raise LLMResolutionError(
                "This discovery is anonymous: describe only the alarm or evidence, "
                "without naming or identifying its actor."
            )
        if outcome["discovery"] in {"exposed", "clue"}:
            if not text.strip() or text.strip().casefold().rstrip(".") in {
                "none",
                "no discoveries",
                "discoveries: none",
                "discovery: none",
            }:
                raise LLMResolutionError(f"The authorized discovery for {actor} is missing.")
            if outcome["discovery"] == "exposed" and not _names_actor(text, actor):
                raise LLMResolutionError(
                    f"The exposed discovery for {actor} must identify the actor by name. "
                    f"Rewrite discoveries[{actor!r}] as a complete sentence describing "
                    f"what the planned observer(s) {', '.join(outcome['observers'])} "
                    f"witnessed {actor} attempting this round, not an observer name."
                )
            if any(
                text.strip().casefold().rstrip(".") == name.casefold()
                for name in {actor, *outcome["observers"]}
            ):
                raise LLMResolutionError(
                    f"discoveries[{actor!r}] must describe the witnessed event, not just a name."
                )
        elif outcome["discovery"] == "optional_hint":
            if text and not text.strip():
                raise LLMResolutionError("An optional hint must be empty or contain prose.")
        elif text:
            raise LLMResolutionError("Only authorized discoveries belong in discoveries.")
        if text:
            # NPC discoveries are narrated in the actor's entry, never an invented player target.
            victim = outcome.get("theft_victim")
            recipient = (
                (victim if victim in names else actor)
                if victim
                else next((name for name in outcome["observers"] if name in names), actor)
            )
            entries.setdefault(recipient, []).append(text)
    return entries
