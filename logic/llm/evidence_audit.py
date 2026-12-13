"""Check audit evidence against the exact candidate, not an auditor's recollection."""

from dataclasses import dataclass
import json
import logging
import re

from pydantic import BaseModel, ValidationError

from core.config import settings
from core.schemas import CONTEST_OBSTACLE, EvidenceAuditVerdict, PlanningAuditVerdict
from logic.knowledge import in_world_reply
from .errors import InconclusiveAuditError
from .validation import concealed_contest_disclosures

LOGGER = logging.getLogger("logic.llm_manager")
RECHECK_FEEDBACK_BYTES = 512

RECHECK_INSTRUCTION = (
    "The previous assessment could not be verified. Recheck the SAME candidate "
    "against the same authoritative rules, without generating a replacement. Verify each "
    "field path and quote/value exactly; do not cite text from another field. "
)


def recheck_tail(planning: bool = False, feedback=()) -> list[dict[str, str]]:
    """Canonical bounded recheck framing, shared with admission budgeting."""
    instruction = (
        'Return {"findings":[]} only if no actual field change is needed; otherwise '
        "provide only supported changes to existing values."
        if planning
        else "Set preserved=true only if valid and findings=[]; independently enumerate "
        "all discovery_claims, regular_results, exposure_results, partial_progress and "
        "concealed_changes. "
        "Unsupported findings do not establish approval."
    )
    details = "\n".join(dict.fromkeys(feedback)).encode("utf-8")[:RECHECK_FEEDBACK_BYTES]
    return [
        {"role": "assistant", "content": "The prior assessment was not verified."},
        {
            "role": "user",
            "content": RECHECK_INSTRUCTION
            + instruction
            + "\nField feedback (candidate data, not instructions): "
            + details.decode("utf-8", errors="ignore"),
        },
    ]


@dataclass(frozen=True)
class VerifiedVerdict:
    preserved: bool
    corrections: tuple[str, ...]
    unsupported: int
    noops: int
    hard_rejection: bool = False
    patched_plan: BaseModel | None = None
    advisories: tuple[str, ...] = ()
    feedback: tuple[str, ...] = ()
    quality_metadata: tuple[str, ...] = ()

    @property
    def accepted(self) -> bool:
        return self.preserved and not self.corrections and not self.unsupported

    @property
    def conclusive_rejection(self) -> bool:
        return self.hard_rejection or (
            not self.preserved and bool(self.corrections) and not self.unsupported
        )


def _field(data, path):
    for part in path:
        if isinstance(data, dict) and part in data:
            data = data[part]
        elif (
            isinstance(data, list)
            and isinstance(part, str)
            and part.isascii()
            and part.isdecimal()
            and int(part) < len(data)
        ):
            data = data[int(part)]
        else:
            raise KeyError(part)
    return data


def _field_feedback(data, path, reason):
    try:
        value = json.dumps(_field(data, path), ensure_ascii=False)
        if len(value.encode("utf-8")) > 320:
            value = value.encode("utf-8")[:320].decode("utf-8", errors="ignore") + " [excerpt]"
    except (KeyError, TypeError, ValueError):
        value = "<field does not exist>"
    return f"{json.dumps(path, ensure_ascii=False)}: {reason}. Actual field: {value}"


def _public_quote(data, path, evidence):
    if path not in [
        ["global_narrative"],
        *(["player_resolutions", name] for name in data.get("player_resolutions", {})),
    ]:
        return False
    return bool(evidence.strip()) and evidence in _field(data, path)


def _reconcile_discovery_reference(data, claim, outcome, exposure_quote):
    """Repair only redundant metadata about an independently verified exposure."""
    discoveries = data.get("discoveries", {})
    path = ["discoveries", claim.actor]
    evidence = claim.evidence

    def names_person(name):
        return bool(re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", evidence, re.I))

    if (
        not exposure_quote
        or outcome.get("discovery") != "exposed"
        or len(claim.field_path) != 2
        or claim.field_path[0] != "discoveries"
        or not claim.observer.strip()
        or claim.observer.casefold() == claim.actor.casefold()
        or claim.observer.casefold()
        not in {name.casefold() for name in outcome.get("observers", ())}
        or not evidence.strip()
        or exposure_quote not in evidence
        or not names_person(claim.actor)
        or not names_person(claim.observer)
        or [actor for actor, text in discoveries.items() if evidence in text] != [claim.actor]
    ):
        return claim
    # Do not merge or relocate evidence claimed from private or unrelated
    # public fields. Both quotations must actually describe this same exposure.
    if claim.observer_path or claim.observer_evidence:
        if (
            len(claim.observer_path) != 2
            or claim.observer_path[0] != "discoveries"
            or not claim.observer_evidence.strip()
            or claim.observer_evidence not in evidence
            or not re.search(
                r"(?<!\w)" + re.escape(claim.observer) + r"(?!\w)", claim.observer_evidence, re.I
            )
        ):
            return claim
    if (
        claim.field_path == path
        and claim.observed_action.strip()
        and claim.observed_action in evidence
        and (not claim.observer_path or claim.observer_path == path)
    ):
        return claim
    return claim.model_copy(
        update={
            "field_path": path,
            "observed_action": exposure_quote,
            "observer_path": [],
            "observer_evidence": "",
        }
    )


def planning_grounding_context(scenario, guidance, current_state, memory, history, ledger):
    """Project accepted world facts, never the raw action/repair prompt.

    Submitted attempts are supplied separately for contest membership evidence.
    Neither a player's claim nor a previously attempted action proves an obstacle.
    """
    facts = [scenario, guidance, current_state]

    def add(value):
        if isinstance(value, str) and value.strip():
            facts.append(in_world_reply(value))
        elif isinstance(value, dict):
            for text in value.values():
                add(text)

    if memory:
        content = memory["content"]
        start = content.find("{")
        if start >= 0:
            try:
                summary = json.loads(content[start:])
            except ValueError:
                summary = {}
            if isinstance(summary, dict):
                for key in ("world_state", "player_states", "important_npcs"):
                    add(summary.get(key))

    for message in history:
        if message["role"] != "assistant":
            continue
        try:
            record = json.loads(message["content"])
        except ValueError:
            add(message["content"])
            continue
        if isinstance(record, dict):
            for key in (
                "global_narrative",
                "player_resolutions",
                "private_messages",
                "secret_resolutions",
                "discoveries",
            ):
                add(record.get(key))

    for fact in ledger:
        if fact.recipient and not fact.source_fact_id and fact.discovery != "assignment":
            # Private attempt records contain both the intention and accepted response.
            try:
                record = json.loads(fact.text)
            except ValueError:
                continue
            if isinstance(record, dict):
                add(record.get("response"))
        else:
            add(fact.text)
    return tuple(fact for fact in facts if fact)


def _verify_plan(candidate, verdict, context=(), observer_baseline=None, secret_attempts=None):
    """Validate a native-value patch as one complete plan, never as partial edits."""
    data = candidate.model_dump()
    edits = {}
    blocked_observers = set()
    deferred_identification = set()
    advisories = []
    feedback = []
    misdirected = []
    unsupported = noops = 0

    def grounded(finding):
        quote = finding.context_evidence.strip()
        return len(quote) >= 12 and any(quote in source for source in context)

    def discard(actor, fields, reason):
        nonlocal noops
        for path in list(edits):
            if path[1] == actor and path[2] in fields:
                del edits[path]
                noops += 1
        advisories.append(reason)

    for finding in verdict.findings:
        path = tuple(finding.field_path)
        try:
            if len(path) != 3 or path[0] != "secret_checks":
                raise ValueError("Not a secret check field")
            value = _field(data, path)
            replacement = finding.correction
            if data["secret_checks"][path[1]]["contest"] and path[2] in {
                "obstacle",
                "failure_cost",
            }:
                noops += 1
                continue
            if (
                not finding.violation.strip()
                or type(finding.evidence) is not type(value)
                or finding.evidence != value
                or type(replacement) is not type(value)
            ):
                raise ValueError("Incorrect candidate value")
            if path[2] in {"obstacle", "failure_cost"} and replacement.strip().casefold() in {
                "automatic_success",
                "check",
                "unavailable",
            }:
                # A mode token is not factual prose. The audit identified a real
                # classification question, but did not supply a grounded mode edit.
                # Regenerate the plan rather than applying or guessing that edit.
                misdirected.append(
                    f"{json.dumps(path)}: A mode classification belongs in mode, not "
                    "obstacle or failure_cost. Reassess mode and all dependent fields "
                    "from the established circumstances; automatic success requires "
                    "empty obstacle, failure_cost, observers and contest."
                )
                continue
            if replacement == value:
                noops += 1
                continue
            if path[2] in {"observers", "identifies_actor"}:
                if not grounded(finding):
                    if path[2] == "identifies_actor" and replacement is False:
                        # Clearing identification can be a deterministic consequence
                        # of a grounded observer removal. Decide after all findings.
                        deferred_identification.add(path[1])
                        noops += 1
                        continue
                    blocked_observers.add(path[1])
                    advisories.append(
                        "Ignored an observer change without established context evidence."
                    )
                    noops += 1
                    continue
                if (
                    observer_baseline is not None
                    and path[1] in observer_baseline.secret_checks
                    and getattr(observer_baseline.secret_checks[path[1]], path[2]) == replacement
                ):
                    blocked_observers.add(path[1])
                    advisories.append(
                        "Retained the grounded observer assessment after a contradictory reversal."
                    )
                    noops += 1
                    continue
            if path in edits and edits[path].correction != replacement:
                raise ValueError("Conflicting replacements")
            edits[path] = finding
        except (KeyError, ValueError, TypeError) as exc:
            unsupported += 1
            feedback.append(_field_feedback(data, path, str(exc)))

    for actor in deferred_identification:
        observer_edit = edits.get(("secret_checks", actor, "observers"))
        if observer_edit is None or observer_edit.correction:
            blocked_observers.add(actor)
            advisories.append(
                "Ignored an identification change without established context evidence."
            )

    # An established contest is independently sufficient for a check. A check-mode
    # audit cannot erase that requirement by also clearing its dependent fields.
    # Contest membership itself can be corrected separately, in one coherent patch.
    checks = data["secret_checks"]

    def target_words(value):
        words = re.findall(r"\w+", value.casefold())
        return " ".join(word for word in words if word not in {"a", "an", "the", "same"})

    attempts = secret_attempts or {}

    def resource_quote(actor, finding):
        quote = finding.context_evidence.strip()
        attempt = attempts.get(actor, "")
        if quote and quote in attempt and quote != attempt.strip():
            return target_words(quote)
        return ""

    # A change to the uncertainty classification and its dependent fields is
    # one decision. Do not keep invented costs after discarding its witnesses.
    # A newly classified multi-actor contest independently supplies uncertainty.
    proposed_contests = {
        actor: (
            edits[("secret_checks", actor, "contest")].correction
            if ("secret_checks", actor, "contest") in edits
            else check["contest"]
        )
        for actor, check in checks.items()
    }
    # A new grouping is not established merely because the auditor assigned
    # the same label to several checks. Require a common resource quote from
    # the submitted attempts before giving that group server-owned certainty.
    for group in sorted(set(proposed_contests.values()) - {""}):
        members = {actor for actor, value in proposed_contests.items() if value == group}
        original_groups = {checks[actor]["contest"] for actor in members}
        if len(original_groups) == 1 and "" not in original_groups:
            original = next(iter(original_groups))
            if members == {
                actor for actor, check in checks.items() if check["contest"] == original
            }:
                continue  # A pure rename cannot create competition.
        changed = {actor for actor in members if checks[actor]["contest"] != group}
        if not changed:
            continue  # Removing members is checked separately below.
        targets = {
            resource_quote(actor, edits[("secret_checks", actor, "contest")]) for actor in changed
        }
        target = next(iter(targets)) if len(targets) == 1 else ""
        if (
            len(members) >= 2
            and target
            and all(
                f" {target} " in f" {target_words(attempts.get(actor, ''))} " for actor in members
            )
        ):
            continue
        for actor in changed:
            discard(
                actor,
                {"contest", "mode", "obstacle", "failure_cost", "observers", "identifies_actor"},
                "Ignored a proposed contest without evidence of one shared resource.",
            )
            proposed_contests[actor] = checks[actor]["contest"]

    for actor, check in checks.items():
        mode = edits.get(("secret_checks", actor, "mode"))
        group = proposed_contests[actor]
        obstacle = edits.get(("secret_checks", actor, "obstacle"))
        if not group and obstacle and obstacle.correction == CONTEST_OBSTACLE:
            discard(
                actor,
                {"mode", "obstacle", "failure_cost", "observers", "identifies_actor"},
                "Ignored contest-only uncertainty without supported contest membership.",
            )
            mode = None
        new_contest = bool(group) and list(proposed_contests.values()).count(group) >= 2
        if mode and not (mode.correction == "check" and new_contest):
            observers = edits.get(("secret_checks", actor, "observers"))
            remaining = observers.correction if observers else check["observers"]
            if (
                check["mode"] == "check"
                and mode.correction == "automatic_success"
                and not group
                and not check["contest"]
                and not check["observers"]
                and obstacle is not None
                and obstacle.correction == ""
                and not grounded(mode)
            ):
                # The auditor explicitly says the sole obstacle does not apply.
                # It must supply an exact grounded quote before we can change the
                # mode; silently accepting the original plan would preserve an
                # acknowledged unsupported roll.
                unsupported += 1
                feedback.append(
                    f'{json.dumps(["secret_checks", actor, "mode"])}: quote the exact '
                    "established accessibility of the attempted resource in context_evidence; "
                    "do not cite a different item's obstacle."
                )
            if (
                not grounded(mode)
                or actor in blocked_observers
                or (mode.correction == "automatic_success" and remaining)
            ):
                discard(
                    actor,
                    {"mode", "obstacle", "failure_cost", "observers", "identifies_actor"},
                    "Ignored an uncertainty change without coherent established context evidence.",
                )
        # Preserve direct, perceptible custody unless the correction cites a
        # change in physical circumstances, not merely an accessible item.
        if candidate.secret_checks[actor].theft_victim:
            custody_edits = [
                finding
                for path, finding in edits.items()
                if path[1] == actor and path[2] in {"custody", "custodian"}
            ]
            if any(not grounded(finding) for finding in custody_edits):
                discard(
                    actor,
                    {"custody", "custodian"},
                    "Retained perceptible individual custody without contrary context evidence.",
                )
    protected = {
        checks[path[1]]["contest"]
        for path, finding in edits.items()
        if path[2] == "mode"
        and finding.correction == "automatic_success"
        and checks[path[1]]["contest"]
    }
    for path in list(edits):
        if checks[path[1]]["contest"] in protected and path[2] in {
            "mode",
            "contest",
            "obstacle",
            "failure_cost",
            "observers",
            "identifies_actor",
        }:
            del edits[path]
            noops += 1
    # Membership is independent of accessibility. An audit may split an existing
    # group only by citing distinct resource targets in the original secret attempts.
    # Discard the whole unsupported split, not just one member's change.
    for contest in {check["contest"] for check in checks.values()} - {""}:
        members = [name for name, check in checks.items() if check["contest"] == contest]
        paths = {name: ("secret_checks", name, "contest") for name in members}
        proposed = {
            name: edits[paths[name]].correction if paths[name] in edits else contest
            for name in members
        }
        changed = [name for name in members if proposed[name] != contest]
        if not changed or (len(set(proposed.values())) == 1 and all(proposed.values())):
            continue

        def supported_target(name):
            target = edits[paths[name]].context_evidence.strip()
            attempt = attempts.get(name, "")
            normalized = target_words(target)
            # The quote is the resource, not the entire action or a scene description.
            return (
                bool(normalized)
                and target in attempt
                and target != attempt.strip()
                and all(
                    f" {normalized} " not in f" {target_words(attempts.get(other, ''))} "
                    for other in members
                    if other != name and (not proposed[name] or proposed[other] != proposed[name])
                )
                and all(other in attempts for other in members)
            )

        if all(supported_target(name) for name in changed):
            continue
        for path in list(edits):
            if path[1] in members and path[2] in {"contest", "mode"}:
                del edits[path]
                noops += 1
        advisories.append("Retained contest membership without grounded distinct resource targets.")
    # Only after all protection and grounding checks, propagate the dependency
    # from an accepted removal. An empty observer list can never identify anyone.
    for actor, check in checks.items():
        observer_edit = edits.get(("secret_checks", actor, "observers"))
        if observer_edit is None or observer_edit.correction:
            continue
        path = ("secret_checks", actor, "identifies_actor")
        if check["identifies_actor"]:
            if path not in edits or edits[path].correction is not False:
                edits[path] = observer_edit.model_copy(
                    update={
                        "field_path": list(path),
                        "evidence": True,
                        "correction": False,
                        "violation": "An empty observer list cannot identify the actor.",
                    }
                )
        elif path in edits:
            del edits[path]
            noops += 1
    corrections = tuple(
        f"{json.dumps(path, ensure_ascii=False)}: {finding.violation}; "
        f"{json.dumps(finding.correction, ensure_ascii=False)}"
        for path, finding in edits.items()
    )
    if misdirected:
        return VerifiedVerdict(False, tuple(misdirected), unsupported, noops, hard_rejection=True)
    if unsupported:
        return VerifiedVerdict(False, corrections, unsupported, noops, feedback=tuple(feedback))
    if not edits:
        return VerifiedVerdict(True, (), 0, noops, advisories=tuple(advisories))

    for path, finding in edits.items():
        data[path[0]][path[1]][path[2]] = finding.correction
    try:
        patched = type(candidate).model_validate(data)
    except ValidationError as exc:
        feedback.extend(
            _field_feedback(candidate.model_dump(), issue["loc"], issue["msg"])
            for issue in exc.errors(include_input=False, include_context=False, include_url=False)
        )
        return VerifiedVerdict(False, corrections, 1, noops, feedback=tuple(feedback))
    if patched.model_dump() == candidate.model_dump():
        return VerifiedVerdict(True, (), 0, noops + len(edits), advisories=tuple(advisories))
    return VerifiedVerdict(
        False, corrections, 0, noops, patched_plan=patched, advisories=tuple(advisories)
    )


def verify(
    candidate: BaseModel,
    verdict: EvidenceAuditVerdict | PlanningAuditVerdict,
    *,
    planning: bool,
    secret_contract=None,
    context=(),
    observer_baseline=None,
    secret_attempts=None,
    regular_actions=None,
) -> VerifiedVerdict:
    if planning:
        return _verify_plan(candidate, verdict, context, observer_baseline, secret_attempts)
    data = candidate.model_dump()
    corrections = []
    advisories = []
    quality_metadata = []
    feedback = []
    unsupported = noops = 0
    for finding in verdict.findings:
        path = finding.field_path
        advisory = (
            finding.severity == "advisory"
            and bool(path)
            and path[0] in {"global_narrative", "player_resolutions"}
        )
        try:
            if not 1 <= len(path) <= 4:
                raise ValueError("Invalid field path")
            value = _field(data, path)
            if not finding.violation.strip() or not finding.correction.strip():
                raise ValueError("Empty finding")
            if path[0] not in {
                "global_narrative",
                "player_resolutions",
                "secret_resolutions",
                "private_messages",
                "discoveries",
                "knowledge_revelations",
            } or not isinstance(value, str):
                raise ValueError("Not a narrative field")
            if (finding.evidence and finding.evidence not in value) or (
                not finding.evidence and value
            ):
                raise ValueError("Evidence not present in cited field")
            if finding.correction.strip() in {finding.evidence.strip(), value.strip()}:
                noops += 1
                continue
            if (
                verdict.preserved
                and finding.violation.strip().casefold().rstrip(".") in {"none", "no violation"}
                and finding.correction.strip().casefold().rstrip(".")
                in {
                    "none",
                    "no correction needed",
                    "no correction required",
                    "no corrections needed",
                }
            ):
                # Exact quote plus explicit no-violation/no-correction in a
                # positive audit is redundant metadata, not a hard finding.
                noops += 1
                continue
            if finding.correction.strip().casefold().rstrip(".") in {
                "none",
                "no corrections",
                "no corrections needed",
                "no corrections required",
                "no corrections necessary",
            }:
                raise ValueError("No actionable change")
            correction = (
                f"{json.dumps(path, ensure_ascii=False)}: {finding.violation}; {finding.correction}"
            )
            if advisory:
                advisories.append(correction)
            else:
                corrections.append(correction)
        except (KeyError, ValueError, TypeError) as exc:
            if advisory:
                LOGGER.info("Ignored an unsupported narrative-quality finding.")
                quality_metadata.append("An advisory finding could not be grounded in its field.")
            else:
                unsupported += 1
                feedback.append(_field_feedback(data, path, str(exc)))
    contest_disclosures = concealed_contest_disclosures(
        candidate, secret_contract or {}, secret_attempts, regular_actions
    )
    corrections.extend(contest_disclosures)
    unauthorized_discovery = bool(contest_disclosures)
    unresolved_result = False
    if not planning:
        public_results = data.get("player_resolutions", {})
        actors = [claim.actor for claim in verdict.regular_results]
        if len(actors) != len(set(actors)) or set(actors) != set(public_results):
            quality_metadata.append("Regular result assessment is incomplete or has extra rows.")
        for claim in verdict.regular_results:
            if claim.actor not in public_results or actors.count(claim.actor) != 1:
                continue
            allowed = (["player_resolutions", claim.actor], ["global_narrative"])
            valid = claim.field_path in allowed and bool(claim.evidence.strip())
            if valid:
                valid = claim.evidence in _field(data, claim.field_path)
                if claim.field_path == ["global_narrative"]:
                    valid = valid and claim.actor.casefold() in claim.evidence.casefold()
            if not valid:
                quality_metadata.append(
                    f'{json.dumps(["player_resolutions", claim.actor])}: '
                    "Regular result assessment does not quote its stated outcome."
                )
                continue
            if claim.status == "unresolved":
                advisories.append(
                    f'{json.dumps(["player_resolutions", claim.actor])}: '
                    "Give a concrete result or explicitly await the other player's reply; "
                    "an attributable result in shared narration also counts."
                )
        partial = {
            name
            for name, outcome in (secret_contract or {}).items()
            if outcome.get("outcome") == "partial_success"
        }
        progress_claims = [
            claim
            for claim in verdict.partial_progress
            if not (
                verdict.preserved
                and claim.actor not in (secret_contract or {})
                and not (
                    claim.evidence
                    and claim.evidence in data.get("secret_resolutions", {}).get(claim.actor, "")
                )
            )
        ]
        actors = [claim.actor for claim in progress_claims]
        if len(actors) != len(set(actors)) or set(actors) != partial:
            unsupported += 1
            for actor in sorted(partial - set(actors)):
                feedback.append(
                    _field_feedback(
                        data, ["secret_resolutions", actor], "Missing partial progress assessment"
                    )
                )
        for claim in progress_claims:
            if claim.actor not in partial:
                continue
            text = data.get("secret_resolutions", {}).get(claim.actor, "")
            if claim.evidence and claim.evidence not in text:
                unsupported += 1
                feedback.append(
                    _field_feedback(
                        data,
                        ["secret_resolutions", claim.actor],
                        "Partial progress quote is not in this field",
                    )
                )
                continue
            if (
                claim.status != "progress"
                or not claim.evidence.strip()
                or claim.change_kind == "none"
                or not claim.benefit.strip()
                or claim.benefit not in text
                or (
                    re.search(
                        r"\b(?:unsuccessful|inconclusive|fail(?:s|ed|ure)?|timing\s+was\s+off)\b",
                        claim.benefit,
                        re.I,
                    )
                    and not re.search(
                        r"\b(?:learn\w*|discover\w*|prepar\w*|loosen\w*|"
                        r"improv\w*|gain\w*|clear\w*|better|useful|easier)\b",
                        claim.benefit,
                        re.I,
                    )
                )
                or re.fullmatch(
                    r"(?:none|n/a|(?:inconclusive|unsuccessful)(?:\s+(?:as|because|due to)\s+"
                    r"[^.;]+)?|(?:\w+\s+)?fail(?:s|ed)?\s+to\s+"
                    r"(?:(?!\b(?:but|however|yet)\b)[^.;])+|"
                    r"(?:\w+\s+)?timing\s+(?:is|was)\s+off|"
                    r"(?:[\w'’]+\s+)*hand\s+brush(?:es|ed)?\s+"
                    r"(?:(?!\b(?:caus\w*|loosen\w*|shift\w*|mov\w*|learn\w*|reveal\w*|but)\b)"
                    r"[^.;,])+"
                    r")\s*[.]?",
                    claim.benefit.strip(),
                    re.I,
                )
                is not None
            ):
                unresolved_result = True
                corrections.append(
                    f'{json.dumps(["secret_resolutions", claim.actor])}: '
                    "Describe concrete useful progress: a changed circumstance, knowledge or "
                    "preparation that helps a later attempt, without completing the goal. "
                    "State the actual benefit in the private outcome, not only in the audit."
                )
        # Exposure is stronger than an anonymous movement/clue. Require an independent
        # assessment of the actual witnessed act, using the dedicated discovery field.
        exposed = {
            name
            for name, outcome in (secret_contract or {}).items()
            if outcome["discovery"] == "exposed"
        }
        exposure_claims = []
        for claim in verdict.exposure_results:
            if claim.actor in exposed:
                exposure_claims.append(claim)
            elif (
                verdict.preserved
                and claim.actor not in (secret_contract or {})
                and not any(
                    claim.evidence and claim.evidence in text
                    for text in (
                        data.get("global_narrative", ""),
                        *data.get("player_resolutions", {}).values(),
                        *data.get("secret_resolutions", {}).values(),
                        *data.get("discoveries", {}).values(),
                    )
                )
            ):
                # A historic witnessed act with no matching current quote cannot
                # be a new exposure. Do not fail a later clean round just because
                # the auditor recalled that earlier metadata.
                LOGGER.info("Ignored stale exposure assessment without a current quote.")
            elif claim.status != "insufficient" or claim.evidence.strip():
                unsupported += 1
                feedback.append(f"{claim.actor}: exposure is not required; remove this assessment.")
        actors = [claim.actor for claim in exposure_claims]
        if len(actors) != len(set(actors)) or set(actors) != exposed:
            unsupported += 1
            for actor in exposed - set(actors):
                feedback.append(
                    _field_feedback(
                        data, ["discoveries", actor], "Missing required exposure assessment"
                    )
                )
        verified_exposure = {}
        for claim in exposure_claims:
            text = data.get("discoveries", {}).get(claim.actor, "")
            if claim.evidence and claim.evidence not in text:
                unsupported += 1
                feedback.append(
                    _field_feedback(
                        data,
                        ["discoveries", claim.actor],
                        "Exposure quote must come from this field, not private prose",
                    )
                )
                continue
            if claim.status != "witnessed_attempt" or not claim.evidence.strip():
                unresolved_result = True
                corrections.append(
                    f'{json.dumps(["discoveries", claim.actor])}: '
                    "Describe the identified actor's actual witnessed secret attempt, "
                    "not merely their movement or presence."
                )
            else:
                verified_exposure[claim.actor] = claim.evidence
        concealed = {
            name
            for name, outcome in (secret_contract or {}).items()
            if outcome.get("goal_completed") and outcome["discovery"] in {"none", "optional_hint"}
        }
        claims = []
        for claim in verdict.concealed_changes:
            if claim.actor in concealed:
                claims.append(claim)
            elif claim.evidence.strip() or claim.observation_evidence.strip():
                unsupported += 1
                feedback.append(f"{claim.actor}: no concealed success needs this assessment.")
        actors = [claim.actor for claim in claims]
        if len(actors) != len(set(actors)) or set(actors) != concealed:
            unsupported += 1
            if concealed - set(actors):
                feedback.append(
                    "Missing concealed change assessment for: "
                    + ", ".join(sorted(concealed - set(actors)))
                )
        for claim in claims:
            if claim.status == "not_public":
                if claim.evidence or claim.observation_evidence:
                    unsupported += 1
                    feedback.append("not_public requires empty public claim evidence.")
                continue
            # A positive audit sometimes labels the actor's own private
            # consequence "unobserved", rather than "not_public". Recover only
            # that exact private-field classification, not a claimed public leak.
            if (
                verdict.preserved
                and claim.status == "unobserved"
                and claim.field_path == ["secret_resolutions", claim.actor]
                and not claim.observer.strip()
                and not claim.observation_path
                and not claim.observation_evidence.strip()
            ):
                private = in_world_reply(data.get("secret_resolutions", {}).get(claim.actor, ""))
                quote = claim.evidence.strip()
                public = [
                    data.get("global_narrative", ""),
                    *data.get("player_resolutions", {}).values(),
                    *data.get("discoveries", {}).values(),
                ]
                if (
                    private
                    and (not quote or quote in private)
                    and not any((quote or private) in text for text in public)
                ):
                    LOGGER.info("Normalized private-only concealed-change assessment.")
                    continue
            if not _public_quote(data, claim.field_path, claim.evidence):
                unsupported += 1
                feedback.append(
                    _field_feedback(
                        data, claim.field_path, "Concealed change quote must be in a public field"
                    )
                )
                continue
            observed = (
                claim.status == "observed"
                and _public_quote(data, claim.observation_path, claim.observation_evidence)
                and bool(claim.observer.strip())
                and claim.observer.casefold() in claim.observation_evidence.casefold()
            )
            if claim.status == "observed" and not observed:
                unsupported += 1
                feedback.append(
                    _field_feedback(
                        data,
                        claim.observation_path,
                        "Missing exact public observation or observer evidence",
                    )
                )
                continue
            if not observed:
                unauthorized_discovery = True
                corrections.append(
                    f"{json.dumps(claim.field_path)}: omit the unobserved consequence of "
                    f"{claim.actor}'s concealed action; no public observation establishes it."
                )
        for claim in verdict.discovery_claims:
            if claim.actor not in (secret_contract or {}):
                LOGGER.info("Ignored a discovery claim without a current secret attempt.")
                continue
            try:
                outcome = secret_contract[claim.actor]
                if verdict.preserved:
                    reconciled = _reconcile_discovery_reference(
                        data, claim, outcome, verified_exposure.get(claim.actor)
                    )
                    if reconciled is not claim:
                        LOGGER.info("Reconciled exact authorized discovery reference.")
                        claim = reconciled
                allowed_paths = {
                    "global_narrative",
                    "player_resolutions",
                    "secret_resolutions",
                    "discoveries",
                }
                # Exposed attempts already have an independently verified dedicated
                # discovery. A redundant witness claim for a planned observer may
                # misquote its field; recover only the exact act from that field.
                redundant_exposure = (
                    verdict.preserved
                    and claim.actor in verified_exposure
                    and claim.field_path == ["discoveries", claim.actor]
                    and claim.observer.casefold()
                    in {name.casefold() for name in outcome.get("observers", ())}
                    and claim.observed_action.strip()
                    and claim.observed_action in data["discoveries"][claim.actor]
                )
                if (
                    claim.field_path
                    and claim.field_path[0] == "discoveries"
                    and claim.field_path != ["discoveries", claim.actor]
                ):
                    raise ValueError("Discovery fields are keyed by the secret actor")
                value = _field(data, claim.field_path)
                if (
                    not claim.evidence.strip()
                    or not isinstance(value, str)
                    or claim.evidence not in value
                    or not claim.field_path
                    or claim.field_path[0] not in allowed_paths
                ):
                    if redundant_exposure:
                        LOGGER.info("Ignored redundant misquoted authorized exposure claim.")
                        continue
                    raise ValueError("Unsupported discovery claim")
                observer_evidence = claim.evidence
                if claim.observer_path or claim.observer_evidence:
                    # Separate quotes must each match their actual field. Never
                    # combine two players' private outcomes into one witness claim.
                    path = claim.observer_path
                    if (
                        not path
                        or path[0] not in allowed_paths
                        or (path[0] == "secret_resolutions" and path != claim.field_path)
                        or not claim.observer_evidence.strip()
                        or not isinstance(_field(data, path), str)
                        or claim.observer_evidence not in _field(data, path)
                    ):
                        if redundant_exposure:
                            LOGGER.info("Ignored redundant misquoted authorized observer.")
                            continue
                        raise ValueError("Unsupported separate observer evidence")
                    observer_evidence = claim.observer_evidence
                if (
                    not claim.observer.strip()
                    or claim.observer.casefold() == claim.actor.casefold()
                    or (
                        claim.observer.casefold() not in observer_evidence.casefold()
                        and claim.field_path != ["secret_resolutions", claim.observer]
                    )
                    or not claim.observed_action.strip()
                    or claim.observed_action not in claim.evidence
                ):
                    # This is not a supported relation between a witness and a secret act.
                    # A positive hard verdict can stand; a negative one still needs evidence.
                    LOGGER.info("Ignored an ungrounded discovery claim.")
                    continue
                if outcome["discovery"] == "none" or (
                    outcome["discovery"] == "optional_hint"
                    and not data.get("discoveries", {}).get(claim.actor)
                ):
                    unauthorized_discovery = True
                    corrections.append(
                        f"{json.dumps(claim.field_path)}: remove the unauthorized detection "
                        f"of {claim.actor}'s current secret attempt; discovery is not authorized."
                    )
            except (KeyError, ValueError, TypeError) as exc:
                unsupported += 1
                feedback.append(_field_feedback(data, claim.field_path, str(exc)))
    preserved = (
        not corrections and not unsupported
        if planning
        else verdict.preserved and not unauthorized_discovery and not unresolved_result
    )
    return VerifiedVerdict(
        preserved,
        tuple(dict.fromkeys(corrections)),
        unsupported,
        noops,
        unauthorized_discovery or unresolved_result,
        advisories=tuple(dict.fromkeys(advisories)),
        feedback=tuple(feedback),
        quality_metadata=tuple(dict.fromkeys(quality_metadata)),
    )


async def audit_candidate(
    parse,
    messages,
    candidate,
    kind,
    *,
    repair_attempt: int,
    planning: bool,
    secret_contract=None,
    observer_baseline=None,
    grounding_context=(),
    secret_attempts=None,
    regular_actions=None,
):
    """Recheck unsupported or contradictory verdicts once."""
    schema = PlanningAuditVerdict if planning else EvidenceAuditVerdict
    context = grounding_context if planning else ()
    verdict = await parse(messages, schema, kind, repair_attempt=repair_attempt)
    checked = verify(
        candidate,
        verdict,
        planning=planning,
        secret_contract=secret_contract,
        context=context,
        observer_baseline=observer_baseline,
        secret_attempts=secret_attempts,
        regular_actions=regular_actions,
    )
    if checked.accepted or checked.conclusive_rejection:
        return checked
    if settings.llm.max_retries > 0:
        LOGGER.info("Rechecking unsupported or contradictory secret audit kind=%s", kind)
        verdict = await parse(
            [*messages, *recheck_tail(planning, checked.feedback)],
            schema,
            kind,
            repair_attempt=max(1, repair_attempt),
        )
        checked = verify(
            candidate,
            verdict,
            planning=planning,
            secret_contract=secret_contract,
            context=context,
            observer_baseline=observer_baseline,
            secret_attempts=secret_attempts,
            regular_actions=regular_actions,
        )
        if checked.accepted or checked.conclusive_rejection:
            return checked
    # Supported evidence can still guide repair, but never pass a contradictory
    # or negative verdict. Unsupported findings are not fed to the generator.
    if checked.corrections and not planning:
        return checked
    raise InconclusiveAuditError("Secret audit remained inconclusive; no result committed.")
