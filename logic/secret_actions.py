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
            "obstacle": check.obstacle,
            "contest": check.contest,
        }
        if check.theft_victim:
            outcomes[name]["theft_victim"] = check.theft_victim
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
    for name, check in checks.items():
        if check.theft_victim and outcomes[name]["outcome"] == "failure":
            outcomes[name]["discovery"] = "exposed" if check.identifies_actor else "clue"
    return outcomes


def discovery_entries(discoveries, outcomes, names):
    """Validate explicit discoveries and select their public entry without guessing targets."""
    if set(discoveries) != set(outcomes):
        raise LLMResolutionError("Discoveries must exactly match secret submitters.")
    entries = {}
    for actor, outcome in outcomes.items():
        text = discoveries[actor]
        if outcome["discovery"] in {"clue", "optional_hint"} and re.search(
            r"(?<!\w)" + re.escape(actor) + r"(?!\w)", text, re.IGNORECASE
        ):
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
