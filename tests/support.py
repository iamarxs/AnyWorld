"""Shared deterministic clients and resolver contracts for offline tests."""

from types import SimpleNamespace
import json

from core.schemas import (
    AuditVerdict,
    EvidenceAuditVerdict,
    PlanningAuditVerdict,
    RegularResultEvidence,
    ExposureEvidence,
    PartialProgressEvidence,
    ConcealedChangeEvidence,
    ContextSummary,
    DicePlan,
    SecretDicePlan,
    SecretCheck,
    SecretRoundResolution,
    SecretAdjudication,
    RoundResolution,
    ScenarioTitle,
    ServerEvent,
    SummaryAudit,
)
from logic.models import PreparedResolution
from logic.presentation import name_resolution


def secret_check(required=False, observers=(), contest="", theft_victim=""):
    return SecretCheck(
        mode="check" if required else "automatic_success",
        obstacle="A guarded obstacle." if required else "",
        failure_cost="The attempt consumes the round." if required else "",
        observers=list(observers),
        identifies_actor=bool(observers),
        contest=contest,
        custody="individual" if theft_victim else "shared" if contest else "none",
        custodian=theft_victim,
    )


class FakeSender:
    """In-memory event sender that records sent events."""

    def __init__(self) -> None:
        """Initialize the event recorder."""
        self.events: list[tuple[str | None, ServerEvent]] = []

    async def broadcast_global(self, event: ServerEvent) -> None:
        """Record a global event."""
        self.events.append((None, event))

    async def send_personal(self, client_id: str, event: ServerEvent) -> None:
        """Record a personal event."""
        self.events.append((client_id, event))

    async def broadcast_except(self, client_id: str, event: ServerEvent) -> None:
        """Record a broadcast-except event."""
        self.events.append((f"except:{client_id}", event))

    def events_of_type(self, event_type: str) -> list[ServerEvent]:
        """Return recorded events of a given type."""
        return [event for _, event in self.events if event.type == event_type]


class FakeResolver:
    """Deterministic resolution backend for tests."""

    def configure_chance_rule(self, rule) -> None:
        self.chance_rule = rule

    def configure_secret_actions(self, enabled) -> None:
        self.secret_actions_enabled = enabled

    def __init__(self) -> None:
        """Initialize the fake resolver state."""
        self.scenario = ""
        self.rounds = 0
        self.start_names = []

    def set_genesis(self, scenario: str, guidance: str = "") -> None:
        """Record the scenario."""
        self.scenario = scenario

    async def generate_scenario_title(self) -> str:
        """Return only a fixed title."""
        return "The Test Quest"

    async def generate_start_state(self, player_names: list[str]) -> RoundResolution:
        """Return a fixed start state."""
        self.start_names.append(list(player_names))
        return RoundResolution(
            global_narrative=f"{', '.join(player_names)} stand at a gate.",
            player_resolutions={},
        )

    async def generate_resolution(
        self, round_buffer: dict[str, str], dice_results=None, hidden_rolls=None, chance_events=None
    ) -> RoundResolution:
        """Return a fixed resolution for the given actions."""
        self.rounds += 1
        return RoundResolution(
            global_narrative=f"State after round {self.rounds}.",
            player_resolutions={
                name: f"Resolved: {action}" for name, action in round_buffer.items()
            },
        )

    async def prepare_chance_rule(self):
        pass

    async def preflight_round(self, actions, current_state=""):
        pass

    async def plan_dice(self, actions, current_state=""):
        if getattr(actions, "secret_attempts", {}):
            return SecretDicePlan(
                rolls={name: False for name in actions},
                hidden_rolls=[],
                secret_checks={name: secret_check() for name in actions.secret_attempts},
            )
        return DicePlan(rolls={name: False for name in actions}, hidden_rolls=[])

    async def stage_start_state(self, names):
        return PreparedResolution(await self.generate_start_state(names))

    async def stage_resolution(self, actions, dice_results, hidden_rolls, chance_events=None):
        result = await self.generate_resolution(
            actions,
            dice_results,
            hidden_rolls,
            **({"chance_events": chance_events} if chance_events else {}),
        )
        result = result.model_copy(
            update={
                "player_resolutions": {
                    name: name_resolution(name, text)
                    for name, text in result.player_resolutions.items()
                }
            }
        )
        return PreparedResolution(result)

    def commit_resolution(self, prepared):
        pass

    def begin_round_usage(self, number):
        pass

    def finish_round_usage(self, error=None):
        pass

    async def complete_round_debug(self, number, summary):
        pass

    async def refresh_usage(self):
        pass

    def usage_snapshot(self):
        return {
            "retained_context_tokens": getattr(self, "last_token_usage", 0),
            "context_window_size": 8192,
            "counting_method": "estimate",
        }

    async def close(self):
        pass


class FakeClient:
    """Fake OpenAI client that returns a configured result."""

    def __init__(self, result=None, finish_reason="stop"):
        """Initialize the fake client."""
        self.calls = []
        self.result = result
        self.finish_reason = finish_reason
        self.closed = False
        self.beta = SimpleNamespace(
            chat=SimpleNamespace(completions=SimpleNamespace(parse=self.parse))
        )

    async def parse(self, **kwargs):
        """Record the call and return a configured result."""
        self.calls.append(kwargs)
        result = self.result
        if callable(result):
            result = result(kwargs)
        elif kwargs["response_format"] is PlanningAuditVerdict:
            result = PlanningAuditVerdict(findings=[])
        elif kwargs["response_format"] is EvidenceAuditVerdict:
            result = EvidenceAuditVerdict(
                partial_progress=[],
                exposure_results=[],
                discovery_claims=[],
                regular_results=[],
                preserved=True,
                findings=[],
            )
        elif kwargs["response_format"] is AuditVerdict:
            result = AuditVerdict(preserved=True, corrections=[])
        elif isinstance(result, DicePlan) and kwargs["response_format"] in (
            AuditVerdict,
            SummaryAudit,
        ):
            result = kwargs["response_format"](preserved=True, corrections=[])
        if isinstance(result, Exception):
            raise result
        if result is None:
            schema = kwargs["response_format"]
            if issubclass(schema, DicePlan):
                names = schema.model_json_schema()["properties"]["rolls"].get("required", ["Alice"])
                result = DicePlan(
                    rolls={name: True for name in names},
                    hidden_rolls=[],
                )
            elif schema is ScenarioTitle:
                result = ScenarioTitle(title="The gate")
            elif schema in (AuditVerdict, SummaryAudit):
                result = schema(preserved=True, corrections=[])
            elif issubclass(schema, ContextSummary):
                result = memory()
            else:
                result = RoundResolution(
                    global_narrative="A breeze rises.",
                    player_resolutions={
                        name: f"{name} waits."
                        for name in schema.model_json_schema()["properties"][
                            "player_resolutions"
                        ].get("required", ["Alice"])
                    },
                )
        schema = kwargs["response_format"]
        if isinstance(result, EvidenceAuditVerdict):
            contract = {}
            for message in reversed(kwargs["messages"]):
                marker = "Authoritative secret outcomes: "
                if marker in message["content"]:
                    contract, _ = json.JSONDecoder().raw_decode(
                        message["content"].split(marker, 1)[1]
                    )
                    break
            for message in reversed(kwargs["messages"]):
                if message["role"] != "assistant":
                    continue
                try:
                    candidate = json.loads(message["content"])
                except ValueError:
                    continue
                if isinstance(candidate, dict) and "player_resolutions" in candidate:
                    result = result.model_copy(
                        update={
                            "regular_results": result.regular_results
                            or [
                                RegularResultEvidence(
                                    actor=name,
                                    field_path=["player_resolutions", name],
                                    status="completed",
                                    evidence=text,
                                )
                                for name, text in candidate["player_resolutions"].items()
                            ],
                            "partial_progress": result.partial_progress
                            or [
                                PartialProgressEvidence(
                                    actor=name,
                                    status="progress",
                                    evidence=text,
                                    change_kind="preparation",
                                    benefit=text,
                                )
                                for name, text in candidate.get("secret_resolutions", {}).items()
                                if contract.get(name, {}).get("outcome") == "partial_success"
                            ],
                            "concealed_changes": result.concealed_changes
                            or [
                                ConcealedChangeEvidence(
                                    actor=name,
                                    status="not_public",
                                    field_path=[],
                                    evidence="",
                                    observer="",
                                    observation_path=[],
                                    observation_evidence="",
                                )
                                for name, outcome in contract.items()
                                if outcome.get("goal_completed")
                                and outcome.get("discovery") in {"none", "optional_hint"}
                            ],
                            "exposure_results": result.exposure_results
                            or [
                                ExposureEvidence(
                                    actor=name, status="witnessed_attempt", evidence=text
                                )
                                for name, text in candidate.get("discoveries", {}).items()
                                if text and name.casefold() in text.casefold()
                            ],
                        }
                    )
                    break
        if (
            issubclass(schema, SecretAdjudication)
            and isinstance(result, RoundResolution)
            and not isinstance(result, SecretAdjudication)
        ):
            result = SecretAdjudication(
                **result.model_dump(),
                **({} if isinstance(result, SecretRoundResolution) else {"secret_resolutions": {}}),
                discoveries={
                    name: ""
                    for name in schema.model_json_schema()["properties"]["discoveries"]["required"]
                },
            )
        elif (
            issubclass(schema, RoundResolution)
            and not issubclass(schema, SecretRoundResolution)
            and isinstance(result, SecretRoundResolution)
        ):
            result = RoundResolution(
                global_narrative=result.global_narrative,
                player_resolutions=result.player_resolutions,
            )
        return SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(parsed=result), finish_reason=self.finish_reason
                )
            ],
            usage=SimpleNamespace(total_tokens=100),
        )

    async def close(self):
        """Record the close."""
        self.closed = True


def memory():
    """Return a sample durable memory summary."""
    return ContextSummary(
        world_state="The north gate remains locked. The vial was consumed.",
        player_states={"Alice": "Broken wrist; carries the brass key; at the north gate."},
        important_npcs="Guard Mira trusts Alice.",
        unresolved_threads=["Return Mira's key before dusk."],
    )
