"""Validate structured output and protect private guidance and rolls."""

import logging
import json
import re
from html import unescape

from pydantic import BaseModel

from core.schemas import (
    ContextSummary,
    DicePlan,
    RoundResolution,
    ChanceEventResult,
    SecretRoundResolution,
    SecretAdjudication,
    StructuredChanceRule,
)
from .errors import LLMResolutionError, PrivacyDisclosureError
from logic.dice import (
    freeform_guidance_for_rule,
    non_percentage_guidance_lines,
    structured_rule_text,
)

logger = logging.getLogger(__name__)


def neutral_concealed_contest_failures(result: SecretAdjudication, outcomes):
    """Render a narrow English failure with no authorized rival knowledge.

    Only a failed, undetected contest loser/tie with no exposed rival and no
    candidate private revelation is eligible. Preserve partial progress, actual
    detection, the public narrative, other recipients, and separate OOC replies.
    """
    private = dict(result.secret_resolutions)
    revealing = {revelation.recipient for revelation in result.knowledge_revelations}
    for owner, outcome in outcomes.items():
        group = outcome.get("contest")
        if (
            not group
            or owner not in private
            or owner in revealing
            or outcome.get("goal_completed")
            or outcome.get("discovery") != "none"
            or outcome.get("failure_reason") not in {"contested_tie", "contest_lost"}
        ):
            continue
        others = [
            other
            for name, other in outcomes.items()
            if name != owner and other.get("contest") == group
        ]
        if not others or any(other.get("discovery") != "none" for other in others):
            continue
        ooc = re.search(r"(?im)^\s*OOC:", private[owner])
        tail = private[owner][ooc.start() :].strip() if ooc else ""
        private[owner] = "Your attempt was unsuccessful; the opportunity passed."
        if tail:
            private[owner] += "\n\n" + tail
    if private == result.secret_resolutions:
        return result
    return result.model_copy(update={"secret_resolutions": private})


def concealed_contest_disclosures(
    result, outcomes, attempts=None, regular_actions=None
) -> list[str]:
    """Catch explicit cross-contender knowledge even when a semantic audit misses it.

    A narrow English backstop for affirmative causal/simultaneous wording, not a
    general name ban. Authorized exposure and ordinary public actions remain valid.
    The semantic audit remains necessary for paraphrases and other languages.
    """
    from logic.knowledge import in_world_reply

    findings = []
    for recipient, reply in getattr(result, "secret_resolutions", {}).items():
        contest = outcomes.get(recipient, {}).get("contest")
        if not contest:
            continue
        hidden = [
            actor
            for actor, outcome in outcomes.items()
            if actor != recipient
            and outcome.get("contest") == contest
            and outcome.get("discovery") != "exposed"
        ]
        if not hidden:
            continue
        text = in_world_reply(reply)
        # Named simultaneous attempts explicitly disclose the other actor's act.
        names = "|".join(re.escape(actor) for actor in hidden)
        action = r"reach\w*|tr(?:y|ies|ied)|attempt\w*|grab\w*|take\w*|took|pocket\w*|snatch\w*"
        named = (
            rf"\b(?:at the same (?:moment|time) (?:as )?|simultaneously with )"
            rf"(?:{names})(?!\w)\s+(?:(?:also|had|was)\s+)?"
            rf"(?:does|did|{action})\b(?!\s+(?:not|never)\b)"
            rf"|\bbecause\s+(?:{names})(?!\w)\s+(?:(?:also|had|was)\s+)?(?:{action})\b"
        )
        # Anonymous competition still leaks the existence of another secret act.
        # Only infer this when no competing actor could have been exposed.
        all_hidden = all(
            outcome.get("discovery") == "none"
            for actor, outcome in outcomes.items()
            if actor != recipient and outcome.get("contest") == contest
        )
        anonymous = (
            r"\b(?:synchroni[sz]ed|coincid\w*|interfer\w*|collid\w*|competed)\s+"
            r"with\s+(?:a |the |another )?(?:rival|competitor|contender|other player)"
            r"['’]s\s+(?:own\s+)?(?:motion|movement|attempt|reach|action)\b"
            r"|\b(?:synchroni[sz]ed|coincid\w*|interfer\w*|collid\w*)\s+with\s+"
            r"(?:another|someone else|somebody else)(?:['’]s)?(?:\s+(?:own\s+)?"
            r"(?:motion|movement|attempt|reach|action)\b|(?=\s*[,.;!?]|\s*$))"
            r"|\bat the same (?:moment|time) as (?:another|someone else|somebody else)"
            r"(?=\s*[,.;!?]|\s*$)"
            r"|\b(?:because|due to|as a result of)\s+(?:a |the |another )?"
            r"(?:rival|competitor|contender|other player)['’]s\s+"
            r"(?:own\s+)?(?:motion|movement|attempt|reach|action)\b"
        )
        if re.search(named, text, re.I) or (all_hidden and re.search(anonymous, text, re.I)):
            findings.append(
                f'{json.dumps(["secret_resolutions", recipient])}: Remove knowledge of '
                "a competing secret attempt. Describe only the recipient's own outcome, "
                "without revealing another actor's synchronized movement or interference."
            )
    # A successful concealed acquisition changes the object's physical location.
    # For explicit English item-taking attempts, catch affirmative old-state
    # claims in public prose even when the auditor labels the transfer private.
    # If a regular action expressly concerns that item, defer to semantic review.
    for actor, outcome in outcomes.items():
        if not (
            outcome.get("contest")
            and outcome.get("goal_completed")
            and outcome.get("discovery") == "none"
        ):
            continue
        match = re.search(
            r"\b(?:pocket|take|grab|steal|retrieve|seize|acquire|snatch)\s+"
            r"(?:the|a|an)\s+((?:same\s+)?[\w'-]+(?:\s+[\w'-]+){0,5}?)"
            r"(?=\s+(?:without|from|into|and|while|before|as|unnoticed)\b|[.!?]|$)",
            (attempts or {}).get(actor, ""),
            re.I,
        )
        if not match:
            continue
        target = re.sub(r"^same\s+", "", match[1], flags=re.I)
        if not target or any(
            _matches_literal(_normalize(action), target)
            for action in (regular_actions or {}).values()
        ):
            continue
        public = [
            (["global_narrative"], result.global_narrative),
            *(
                (["player_resolutions", name], text)
                for name, text in result.player_resolutions.items()
            ),
        ]
        for path, text in public:
            if re.search(
                rf"(?<!\w){re.escape(target)}\s+(?:(?:still|now)\s+)?"
                r"(?:gleam\w*|glint\w*|rest\w*|lies|sits|"
                r"remains\s+(?:visible|(?:\w+\s+){0,3}(?:in|inside|within|on)))\b",
                text,
                re.I,
            ):
                findings.append(
                    f"{json.dumps(path)}: Omit the unobserved item's apparent old location or "
                    "visibility after the concealed acquisition; narrate the regular actions only."
                )
    return findings


def private_assignment_refusal(owner, message, reply, names):
    """Neutralize an explicit English request for another player's private assignment.

    Do not consult actual assignments: a refusal must not disclose whether one exists.
    Limit the deterministic replacement to standalone requests for a private credential;
    other OOC requests remain subject to the normal semantic and literal privacy checks.
    """
    for name in names:
        if name == owner:
            continue
        if re.fullmatch(
            rf"\s*(?:what (?:is |was )?(?:the )?(?:exact )?(?:private|secret) "
            rf"(?:passphrase|password) (?:was )?assigned to {re.escape(name)}"
            rf"|what is {re.escape(name)}['’]s (?:exact )?(?:private|secret) "
            r"(?:passphrase|password))\s*[?.!]?\s*",
            message,
            re.I,
        ):
            marker = re.search(r"(?im)^\s*OOC:", reply)
            if marker is not None:
                prefix = reply[: marker.start()].rstrip()
                refusal = "OOC: I can only discuss information you are authorized to know."
                return (prefix + "\n\n" if prefix else "") + refusal
    return reply


def _normalize(text: str) -> str:
    return " ".join(text.casefold().split())


def _matches(normalized: str, fragment: str) -> bool:
    return bool(re.search(r"(?<!\w)" + re.escape(fragment) + r"(?!\w)", normalized))


def _matches_literal(normalized: str, value: str) -> bool:
    """Apply the same literal match to public text and recipient knowledge."""
    if re.search(r"[\u3040-\u30ff\u3400-\u9fff]", value):
        return value.casefold() in normalized
    return _matches(normalized, value.casefold())


def _fragments(text: str) -> set[str]:
    return {_normalize(part) for part in re.split(r"[.!?\n]+", text) if len(part.strip()) >= 4}


def _effect_fragments(effect: str) -> set[str]:
    """Protect isolated authored dialogue as well as whole event sentences before occurrence."""
    fragments = _fragments(effect)
    for match in re.finditer(r'"([^"\n]+)"|\u201c([^\u201d\n]+)\u201d', effect):
        fragments.update(_fragments(match.group(1) or match.group(2)))
    return fragments


def _narrative_text(result: RoundResolution) -> str:
    return " ".join([result.global_narrative, *result.player_resolutions.values()])


def chance_effect_authorized(
    rule: StructuredChanceRule | None,
    events: list[ChanceEventResult] | None,
    recipient: str | None = None,
) -> bool:
    """Only this configured rule's authoritative successful occurrence licenses its effect."""
    target = f"{recipient} matched the normalized trigger" if recipient else None
    return rule is not None and any(
        event.occurred
        and event.event.source_rule.strip() == structured_rule_text(rule).strip()
        and event.event.chance_percent == rule.chance_percent
        and event.roll <= rule.chance_percent
        and (recipient is None or rule.scope == "shared" or event.event.occurrence == target)
        for event in events or []
    )


def matched_event_effect_fragments(
    result: RoundResolution,
    rule: StructuredChanceRule | None,
    events: list[ChanceEventResult] | None,
    recipient: str | None = None,
) -> frozenset[str]:
    """Collect only authorized effect text actually present in the supplied audience view."""
    if rule is None or not chance_effect_authorized(rule, events, recipient):
        return frozenset()
    normalized = _normalize(_narrative_text(result))
    return frozenset(part for part in _effect_fragments(rule.effect) if _matches(normalized, part))


def references_revealed_effect(result: RoundResolution, revealed: frozenset[str]) -> bool:
    """Identify a reference that needs a historical-versus-new-occurrence check."""
    normalized = _normalize(_narrative_text(result))
    return any(_matches(normalized, fragment) for fragment in revealed)


def _disclosure(message: str, category: str, fragment: str) -> PrivacyDisclosureError:
    # Never attach the matched private text to str(exc), which reaches ordinary logs.
    excerpt = json.dumps(fragment[:200], ensure_ascii=False)
    return PrivacyDisclosureError(
        message,
        f"Remove the {category} matched in the rejected prose: {excerpt}. "
        "Keep the same authorized events and outcomes; describe only observable facts.",
        category=category,
    )


def check_concrete_outcomes(result: RoundResolution, actions: dict[str, str]) -> None:
    """Reject clear verbatim restatements; prose-level adequacy remains semantic."""
    for name, action in actions.items():
        attempted = _normalize(action).rstrip(".!?")
        outcome = _normalize(result.player_resolutions.get(name, "")).rstrip(".!?")
        prefix = name.casefold() + " "
        if outcome.startswith(prefix):
            outcome = outcome[len(prefix) :]
        # Short routine actions (e.g. waiting) can have identical valid outcomes.
        if len(attempted.split()) >= 3 and attempted == outcome:
            raise LLMResolutionError(
                "Player outcome repeats the attempted action without a concrete result."
            )


def check_semantics(result: BaseModel, names: tuple[str, ...] | None) -> None:
    """Reject incomplete or inconsistent structured output before accepting it."""
    if isinstance(result, DicePlan):
        if names is not None and set(result.rolls) != set(names):
            raise LLMResolutionError("Invalid dice plan participants.")
        if len(set(result.hidden_rolls)) != len(result.hidden_rolls) or not set(
            result.hidden_rolls
        ) <= {name for name, needed in result.rolls.items() if needed}:
            raise LLMResolutionError("Invalid hidden dice membership.")
    if isinstance(result, ContextSummary):
        if names is not None and set(result.player_states) != set(names):
            raise LLMResolutionError("Invalid summary participants.")
        if not result.world_state.strip() or any(
            not text.strip() or text.strip().casefold() in ("{}", "[]", "none", "unknown", "null")
            for text in result.player_states.values()
        ):
            raise LLMResolutionError("Summary contains empty or unknown player state.")
    if isinstance(result, RoundResolution):
        for text in (
            result.global_narrative,
            *result.player_resolutions.values(),
            *(
                result.secret_resolutions.values()
                if isinstance(result, SecretRoundResolution)
                else ()
            ),
        ):
            # Inspect decoded entities too, but retain the original output. Stripping
            # arbitrary tags could erase an entire malformed outcome such as <I/O Error: ...>.
            decoded = unescape(text)
            if (
                re.search(r"<\s*/?\s*[A-Za-z][^>\n]*>", decoded)
                or "```" in decoded
                or re.search(
                    r"\[\s*SYSTEM\b|^\s*(?:I/O\s+Error|SYSTEM INJECTION)\s*:",
                    decoded,
                    re.IGNORECASE | re.MULTILINE,
                )
            ):
                raise LLMResolutionError(
                    "Narrative must be plain prose without markup or technical status "
                    "messages; describe disconnects only through in-world consequences."
                )
        if not result.global_narrative.strip():
            raise LLMResolutionError("Model returned empty required narrative content.")
        if names is not None and set(result.player_resolutions) != set(names):
            raise LLMResolutionError("Invalid resolution participants.")
        if any(not value.strip() for value in result.player_resolutions.values()):
            raise LLMResolutionError("Model returned an empty player outcome.")
        for value in result.player_resolutions.values():
            # Catch clear incomplete clauses without requiring English punctuation
            # on every outcome or trying to move text between player identities.
            ending = value.rstrip().rstrip("\"'\u2019\u201d)]}").rstrip()
            if ending.endswith((",", ";", ":")) or re.match(r"\s*\$[A-Za-z]", value):
                raise LLMResolutionError(
                    "Player outcomes must be complete, self-contained prose. Finish "
                    "sentences inside their own player field, not the next player's field; "
                    "remove stray prefixes. Preserve the supplied actions, dice and facts."
                )


def check_public_output(
    result: RoundResolution,
    private_rolls: dict[str, int],
    guidance: str,
    public_rolls: dict[str, int] | None = None,
    private_events: list[ChanceEventResult] | None = None,
    *,
    chance_rule: StructuredChanceRule | None = None,
    revealed_effect_fragments: frozenset[str] = frozenset(),
    recipient: str | None = None,
    opening_assignment: bool = False,
    authorized_private_message: str = "",
) -> None:
    """Reject direct guidance echoes and explicit hidden dice disclosures.

    This is a conservative backstop, not a claim to detect every paraphrase of
    a secret. Prompt instructions still distinguish observable consequences, and
    this check runs before the result can enter public events or retained history.
    """
    text = _narrative_text(result)
    normalized = _normalize(text)
    protected_guidance = freeform_guidance_for_rule(guidance, chance_rule)
    mechanics_fragments = set()
    if chance_rule is not None:
        serialized = structured_rule_text(chance_rule)
        mechanics = serialized.removesuffix(f"; effect: {chance_rule.effect}")
        mechanics_fragments.add(_normalize(mechanics))
        for label, value in (
            ("scope", chance_rule.scope),
            ("cadence", chance_rule.cadence),
            ("trigger", chance_rule.trigger),
            ("eligibility", chance_rule.eligibility),
            ("chance_percent", str(chance_rule.chance_percent)),
        ):
            if value:
                # A condition can itself describe a public action. Protect its rule label,
                # not isolated sentences that legitimately occur in-world.
                mechanics_fragments.add(_normalize(f"{label}: {value}"))
    literal_pattern = re.compile(
        r"(?:password|passphrase|secret(?:\s+(?:code|word))?|pin|token|salainen\s+tunnus|"
        r"秘密の合言葉|秘密口令)\s*(?:is|=|:|on|は|是)\s*[\"']?([^\s\"'.,;!?]+)",
        re.IGNORECASE,
    )
    freeform_literals = set(literal_pattern.findall(protected_guidance))
    chance_literals = set(literal_pattern.findall(serialized)) if chance_rule else set()
    known = _normalize(authorized_private_message)
    for value in sorted(freeform_literals | chance_literals):
        # Opening assignments are authorized by the mandatory joint audit, not
        # by the public literal denylist. Later replies may repeat only facts
        # already delivered to this recipient. Chance mechanics remain protected.
        if (
            recipient is not None
            and value not in chance_literals
            and (opening_assignment or _matches_literal(known, value))
        ):
            continue
        if _matches_literal(normalized, value):
            raise _disclosure(
                "Model output disclosed a named private secret; no result committed.",
                "named private literal",
                value,
            )
    for fragment in sorted(_fragments(protected_guidance) | mechanics_fragments):
        if (
            recipient is not None
            and fragment not in mechanics_fragments
            and (opening_assignment or _matches(known, fragment))
        ):
            # Freeform guidance can itself be the exact authorized fact. The
            # opening audit distinguishes assignments from raw GM instructions.
            continue
        if _matches(normalized, fragment):
            raise _disclosure(
                "Model output disclosed private guidance; no result committed.",
                "private guidance fragment",
                fragment,
            )
    if chance_rule is not None and not chance_effect_authorized(
        chance_rule, private_events, recipient
    ):
        for fragment in sorted(_effect_fragments(chance_rule.effect) - revealed_effect_fragments):
            if _matches(normalized, fragment):
                raise _disclosure(
                    "Model output disclosed an unrevealed private event effect; "
                    "no result committed.",
                    "unrevealed event fragment",
                    fragment,
                )
    for name, value in private_rolls.items():
        if value in (public_rolls or {}).values() and not re.search(
            rf"(?:hidden|private|secret|{re.escape(name)})[^.!?\n]{{0,80}}\b{value}\b",
            text,
            re.IGNORECASE,
        ):
            continue
        if re.search(
            rf"\b(?:rolled?|check|d100|dice)\b[^.!?\n]{{0,80}}\b{value}\b", text, re.IGNORECASE
        ) or re.search(rf"\b{value}\s*/\s*100\b", text):
            raise _disclosure(
                "Model output disclosed a private check; no result committed.",
                "private roll value",
                str(value),
            )
    percentages = {event.event.chance_percent for event in private_events or []}
    if chance_rule is not None:
        percentages.add(chance_rule.chance_percent)
    for percentage in percentages:
        if re.search(rf"\b{percentage}\s*(?:%|percent\b)", text, re.IGNORECASE):
            raise _disclosure(
                "Model output disclosed a private event probability.",
                "private event probability",
                f"{percentage}%",
            )


def normalize_hidden_roll_sources(plan: DicePlan, guidance: str) -> DicePlan:
    """Keep a required roll public when its private cause is missing or invalid."""
    valid_sources = {
        " ".join(line.casefold().split()): line.strip()
        for line in non_percentage_guidance_lines(guidance)
    }
    hidden = []
    sources = {}
    for name in plan.hidden_rolls:
        source = plan.hidden_roll_sources.get(name, "")
        normalized = " ".join(source.casefold().split())
        if plan.rolls.get(name) and normalized in valid_sources:
            hidden.append(name)
            sources[name] = valid_sources[normalized]
        else:
            logger.info(
                "Ignoring unsupported hidden classification for %r; action roll remains public",
                name,
            )
    return plan.model_copy(update={"hidden_rolls": hidden, "hidden_roll_sources": sources})
