"""Strict WebSocket and LLM data contracts."""

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator


class StrictModel(BaseModel):
    """Base model that forbids coercion and unknown fields."""

    model_config = ConfigDict(strict=True, extra="forbid")
    _provider_response_text: str | None = PrivateAttr(default=None)


class ClientPayload(StrictModel):
    """Envelope for a client-to-server WebSocket message."""

    event_type: Literal[
        "auth",
        "chat",
        "typing",
        "action",
        "scenario_init",
        "start_game",
        "end_game",
        "new_game",
        "retry_round",
        "journal_request",
        "private_journal_request",
    ]
    data: dict[str, Any]


class ServerEvent(StrictModel):
    """Envelope for a server-to-client WebSocket message."""

    type: Literal[
        "state_update",
        "chat_echo",
        "typing",
        "turn_directive",
        "error",
        "system_msg",
        "auth_ok",
        "scenario_ready",
        "round_start",
        "action_echo",
        "player_roster",
        "dm_thinking",
        "game_ended",
        "token_usage",
        "journal_page",
        "action_accepted",
        "secret_result",
        "private_journal_page",
    ]
    payload: dict[str, Any]


class ChanceEvent(StrictModel):
    """One applicable occurrence of a percentage rule from private guidance."""

    source_rule: str = Field(min_length=1, max_length=1_400)
    trigger: Literal["per_round", "condition"]
    occurrence: str = Field(min_length=1, max_length=240)
    chance_percent: int = Field(ge=0, le=100)


class ChanceEventResult(StrictModel):
    """Private authoritative event outcome, separate from action-quality dice."""

    event: ChanceEvent
    roll: int = Field(ge=1, le=100)
    occurred: bool


class ChanceRuleDecision(StrictModel):
    """One authoritative list of occurrences for a private rule this round."""

    trigger: Literal["per_round", "condition"]
    occurrences: list[str] = Field(max_length=100)


class ChanceRuleInterpretation(StrictModel):
    """Private normalized meaning of a host-authored chance rule."""

    trigger_type: Literal["action", "world_transition"]
    trigger_description: str = Field(min_length=1, max_length=240)
    occurrence_scope: Literal["per_player", "shared"]
    effect: str = Field(min_length=1, max_length=500)
    eligibility: str = Field(default="", max_length=500)
    cadence: Literal["per_round", "condition"] = "condition"
    structured: bool = False


class StructuredChanceRule(StrictModel):
    chance_percent: int = Field(ge=0, le=100)
    cadence: Literal["per_round", "condition"]
    trigger: str = Field(default="", max_length=240)
    eligibility: str = Field(default="", max_length=500)
    effect: str = Field(min_length=1, max_length=500)
    scope: Literal["shared", "per_player"]

    @model_validator(mode="after")
    def explicit_semantics(self):
        import re

        if self.cadence == "condition" and not self.trigger.strip():
            raise ValueError("Conditional cadence requires an explicit occurrence trigger.")
        if self.cadence == "per_round" and self.trigger.strip():
            raise ValueError("A per-round rule cannot also specify an occurrence trigger.")
        for value in (self.trigger, self.eligibility, self.effect):
            if re.search(r"%|\bpercent\b|[\x00-\x1f\x7f-\x9f]", value, re.IGNORECASE):
                raise ValueError("Rule text must be a single line without extra percentages.")
        if not self.effect.strip():
            raise ValueError("A chance rule requires an effect.")
        return self


class ChanceTriggerPlan(StrictModel):
    """Exact participant matches for the normalized private chance rule this round."""

    occurrences: list[str] = Field(max_length=100)


class DicePlan(StrictModel):
    """LLM-selected checks; hidden names are never disclosed to clients."""

    rolls: dict[str, bool]
    hidden_rolls: list[str]
    hidden_roll_sources: dict[str, str] = Field(default_factory=dict)
    chance_events: list[ChanceEvent] = Field(default_factory=list, max_length=100)


CONTEST_OBSTACLE = "Simultaneous competition for a unique resource."
CONTEST_FAILURE_COST = "The acquisition opportunity is lost."


class SecretCheck(StrictModel):
    """Grounded circumstances, decided before any secret dice are sampled."""

    mode: Literal["automatic_success", "check", "unavailable"]
    obstacle: str = Field(max_length=512)
    failure_cost: str = Field(max_length=512)
    observers: list[str] = Field(max_length=100)
    identifies_actor: bool
    contest: str = Field(max_length=128)
    custody: Literal["none", "shared", "individual"]
    custodian: str = Field(max_length=128)

    @property
    def theft_victim(self) -> str:
        """Only direct, perceptible individual custody forces discovery on failure."""
        if (
            self.custody == "individual"
            and self.mode == "check"
            and self.custodian in self.observers
        ):
            return self.custodian
        return ""

    @model_validator(mode="after")
    def coherent_decision(self):
        if self.mode == "check" and self.contest:
            self.obstacle = CONTEST_OBSTACLE
            self.failure_cost = CONTEST_FAILURE_COST
        if self.mode == "automatic_success" and (
            self.obstacle
            or self.failure_cost
            or self.observers
            or self.contest
            or self.identifies_actor
        ):
            raise ValueError("Automatic success must have no obstacle, cost, observers or contest.")
        if self.mode == "check" and any(
            value.strip().casefold().rstrip(".")
            in {
                "",
                "none",
                "n/a",
                "na",
                "null",
                "not applicable",
                "automatic_success",
                "check",
                "unavailable",
            }
            for value in (self.obstacle, self.failure_cost)
        ):
            raise ValueError(
                "A check needs an established obstacle and meaningful failure cost. "
                "For an unobstructed attempt use mode=automatic_success and empty fields; "
                "never invent a hazard or use placeholders."
            )
        if self.mode == "unavailable" and (
            not self.obstacle.strip()
            or self.failure_cost
            or self.observers
            or self.contest
            or self.identifies_actor
        ):
            raise ValueError("An unavailable action needs only its established factual obstacle.")
        if any(not name.strip() for name in self.observers) or len(set(self.observers)) != len(
            self.observers
        ):
            raise ValueError("Observers must be nonempty and unique.")
        if self.identifies_actor and not self.observers:
            raise ValueError("Identification requires an established observer.")
        if self.custody != "individual":
            self.custodian = ""
        elif not self.custodian.strip():
            raise ValueError("Individual custody requires a named custodian.")
        return self


class SecretDicePlan(DicePlan):
    """Separate grounded decisions for submitted secret attempts."""

    secret_checks: dict[str, SecretCheck]

    @model_validator(mode="before")
    @classmethod
    def enforce_contest_checks(cls, data):
        """Competition is an independent classification, not a physical obstacle."""
        if not isinstance(data, dict) or not isinstance(data.get("secret_checks"), dict):
            return data
        checks = data["secret_checks"]
        normalized = {}
        for name, check in checks.items():
            # With only one submitted secret attempt, observers and defenders
            # cannot be competing secret actors. Strip the spurious group
            # before SecretCheck canonicalizes away its independent obstacle.
            if len(checks) == 1:
                if isinstance(check, SecretCheck):
                    check = check.model_dump()
                if (
                    isinstance(check, dict)
                    and isinstance(check.get("contest"), str)
                    and check["contest"]
                    and check.get("mode") in {"automatic_success", "check"}
                ):
                    check = {**check, "contest": ""}
                    if check.get("observers"):
                        check["mode"] = "check"
                        if check.get("obstacle") in ("", CONTEST_OBSTACLE):
                            check["obstacle"] = "Potential detection by the planned observers."
                        if check.get("failure_cost") in ("", CONTEST_FAILURE_COST):
                            check["failure_cost"] = (
                                "The attempt fails to achieve its goal unnoticed."
                            )
                    elif check.get("obstacle") == CONTEST_OBSTACLE:
                        # No independent risk was supplied. Require a corrected
                        # plan instead of inventing one or granting success.
                        check["obstacle"] = ""
            if (
                isinstance(check, dict)
                and check.get("contest")
                and check.get("mode") in {"automatic_success", "check"}
            ):
                check = {**check, "mode": "check"}
                if check.get("obstacle") == "":
                    check["obstacle"] = CONTEST_OBSTACLE
                if check.get("failure_cost") == "":
                    check["failure_cost"] = CONTEST_FAILURE_COST
            normalized[name] = check
        return {**data, "secret_checks": normalized}

    @model_validator(mode="after")
    def valid_contests(self):
        if any(name in check.observers for name, check in self.secret_checks.items()):
            raise ValueError("An actor observing their own attempt is not discovery.")
        contests = [check.contest for check in self.secret_checks.values() if check.contest]
        if any(contests.count(contest) < 2 for contest in contests):
            raise ValueError("A secret contest needs at least two competing attempts.")
        return self

    @property
    def secret_rolls(self) -> dict[str, bool]:
        return {name: check.mode == "check" for name, check in self.secret_checks.items()}


class ContextSummary(StrictModel):
    """Structured memory retained after older round history is compacted."""

    world_state: str
    player_states: dict[str, str]
    important_npcs: str
    unresolved_threads: list[str]


class SecretContextSummary(ContextSummary):
    """Optional references to server-owned facts, not new knowledge assignments."""

    knowledge_refs: dict[str, list[str]] = Field(default_factory=dict)


class RoundResolution(StrictModel):
    """Structured outcome of a resolved round."""

    player_resolutions: dict[str, str]
    global_narrative: str


class SecretRoundResolution(RoundResolution):
    """Joint resolution whose private outcomes must never enter public payloads."""

    secret_resolutions: dict[str, str]


class KnowledgeRevelation(StrictModel):
    """New evidence about a historical private fact, supported by current prose."""

    fact_id: str = Field(min_length=1, max_length=64)
    recipient: str = Field(max_length=40)  # empty means publicly observable
    evidence: str = Field(min_length=1, max_length=2000)


class SecretAdjudication(SecretRoundResolution):
    """Public outcomes and private outcomes, audited together before publication."""

    global_narrative: str
    discoveries: dict[str, str]
    knowledge_revelations: list[KnowledgeRevelation] = Field(default_factory=list, max_length=100)


class SecretStartResolution(RoundResolution):
    """Opening narrative plus optional player-only messages."""

    private_messages: dict[str, str]


class ScenarioTitle(StrictModel):
    """Title-only preparation before the party has joined."""

    title: str = Field(min_length=1, max_length=80)


class SummaryAudit(StrictModel):
    """Private check of a proposed memory checkpoint against its source context."""

    preserved: bool
    corrections: list[str]


class AuditVerdict(StrictModel):
    """Private yes/no verdict for hidden-check and chance-outcome validation."""

    preserved: bool
    corrections: list[str] = Field(default_factory=list)

    @property
    def actionable_corrections(self) -> list[str]:
        """Only exact no-op placeholders are non-actionable, never substantive findings."""
        placeholders = {
            "",
            "none",
            "no corrections",
            "no corrections needed",
            "no corrections required",
            "no corrections necessary",
        }
        return [
            text
            for text in self.corrections
            if text.strip().casefold().rstrip(".").strip() not in placeholders
        ]

    @model_validator(mode="after")
    def normalize_positive_verdict(self):
        if self.preserved and not self.actionable_corrections:
            self.corrections = []
        return self

    @property
    def accepted(self) -> bool:
        """A positive verdict is valid only when no substantive correction remains."""
        return self.preserved and not self.actionable_corrections


class AuditFinding(StrictModel):
    """A finding must cite an exact candidate field and its actual value or text."""

    field_path: list[str]
    evidence: str
    violation: str
    correction: str
    severity: Literal["hard", "advisory"] = "hard"


class DiscoveryClaim(StrictModel):
    """An actual witness/detection claim about a current secret attempt."""

    actor: str
    observer: str
    observed_action: str
    field_path: list[str]
    evidence: str
    observer_path: list[str] = Field(default_factory=list)
    observer_evidence: str = ""


class RegularResultEvidence(StrictModel):
    """Distinguish a completed result from pending interaction or mere attempt."""

    actor: str
    status: Literal["completed", "pending", "unresolved"]
    evidence: str
    field_path: list[str]


class ExposureEvidence(StrictModel):
    """An independent assessment of the actual witnessed act in an exposed discovery."""

    actor: str
    status: Literal["witnessed_attempt", "insufficient"]
    evidence: str


class PartialProgressEvidence(StrictModel):
    """Concrete useful progress in the current actor's private outcome."""

    actor: str
    status: Literal["progress", "missing"]
    evidence: str
    change_kind: Literal["world_state", "knowledge", "preparation", "none"] = "none"
    benefit: str = ""


class ConcealedChangeEvidence(StrictModel):
    """Separate a private physical consequence from a publicly grounded observation."""

    actor: str
    status: Literal["not_public", "observed", "unobserved"]
    field_path: list[str]
    evidence: str
    observer: str
    observation_path: list[str]
    observation_evidence: str


class EvidenceAuditVerdict(StrictModel):
    """Secret planning/narrative audits use verifiable findings, not loose strings."""

    preserved: bool
    findings: list[AuditFinding]
    discovery_claims: list[DiscoveryClaim]
    regular_results: list[RegularResultEvidence]
    exposure_results: list[ExposureEvidence]
    partial_progress: list[PartialProgressEvidence] = Field(default_factory=list)
    concealed_changes: list[ConcealedChangeEvidence] = Field(default_factory=list)


class PlanningFinding(StrictModel):
    """Native typed values remove JSON-in-JSON ambiguity."""

    field_path: list[str]
    evidence: str | bool | list[str]
    violation: str
    correction: str | bool | list[str]
    context_evidence: str = ""


class PlanningAuditVerdict(StrictModel):
    """Planning is rejected only for verified actionable field changes."""

    findings: list[PlanningFinding]


class AuthInput(StrictModel):
    name: str = Field(min_length=1, max_length=40)
    password_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    reconnect_token: str | None = Field(default=None, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class ChatInput(StrictModel):
    message: str = Field(min_length=1, max_length=1000)


class TypingInput(StrictModel):
    channel: Literal["chat", "action"]
    round_number: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def action_round_required(self):
        if (self.channel == "action") != (self.round_number is not None):
            raise ValueError("Only action typing requires a round number.")
        return self


class ActionInput(StrictModel):
    action: str = Field(min_length=1, max_length=4000)
    secret_action: str = Field(default="", max_length=4000)
    action_id: str | None = Field(default=None, min_length=1, max_length=64)
    session_id: str | None = Field(default=None, max_length=36)
    round_number: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def regular_action_required(self):
        if not self.action.strip():
            raise ValueError("A regular action is required.")
        return self


class ScenarioInput(StrictModel):
    scenario: str = Field(min_length=1, max_length=20000)
    secret_actions_enabled: bool = False
    guidance: str = Field(default="", max_length=5000)
    chance_rule: StructuredChanceRule | None = None


class JournalInput(StrictModel):
    after: int = Field(default=0, ge=0)
    limit: int = Field(default=100, ge=1, le=100)
    search: str = Field(default="", max_length=200)
    mode: Literal["replay", "history", "export"] = "history"


def validate_client_data(payload: ClientPayload) -> None:
    schema = {
        "auth": AuthInput,
        "chat": ChatInput,
        "typing": TypingInput,
        "action": ActionInput,
        "scenario_init": ScenarioInput,
        "journal_request": JournalInput,
        "private_journal_request": JournalInput,
    }.get(payload.event_type, StrictModel)
    schema.model_validate(payload.data)
