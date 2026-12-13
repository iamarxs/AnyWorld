"""Internal game domain types and dependency protocols."""

from dataclasses import dataclass, field
import secrets
import re
from enum import Enum, auto
from typing import Any, Protocol

from core.schemas import (
    ChanceEventResult,
    DicePlan,
    SecretCheck,
    RoundResolution,
    ServerEvent,
    StructuredChanceRule,
)
from logic.knowledge import KnowledgeFact


@dataclass(frozen=True, slots=True)
class Participant:
    name: str
    departed: bool
    returned: bool
    connection_version: int
    is_host: bool = False


class RoundActions(dict[str, str]):
    """Untrusted attempts with separately owned server presence metadata."""

    def __init__(
        self,
        actions: dict[str, str],
        presence: dict[str, Participant],
        secret_actions: dict[str, str] | None = None,
    ):
        super().__init__(actions)
        self.presence = dict(presence)
        self.secret_actions = dict(secret_actions or {})
        self.secret_dice: dict[str, int] = {}
        self.secret_checks: dict[str, SecretCheck] = {}
        if not self.secret_actions.keys() <= self.keys():
            raise ValueError("Secret actions require a participating player.")
        self.secret_attempts: dict[str, str] = {}
        self.ooc_messages: dict[str, str] = {}
        for name, text in self.secret_actions.items():
            marker = re.search(r"(?<!\S)OOC:", text, re.IGNORECASE)
            if marker is None:
                self.secret_attempts[name] = text
                continue
            attempt = text[: marker.start()].strip()
            message = text[marker.end() :].strip()
            if not message:
                raise ValueError("OOC: requires a message to the AI.")
            if attempt:
                self.secret_attempts[name] = attempt
            self.ooc_messages[name] = message


@dataclass(slots=True)
class PendingRound:
    actions: dict[str, str]
    participants: dict[str, Participant]
    previous_state: str
    dice: dict[str, int] | None = None
    hidden: set[str] = field(default_factory=set)
    chance_events: list[ChanceEventResult] = field(default_factory=list)
    secret_actions: dict[str, str] = field(default_factory=dict)
    secret_dice: dict[str, int] = field(default_factory=dict)
    secret_checks: dict[str, SecretCheck] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class PreparedResolution:
    result: RoundResolution
    memory: dict[str, str] | None = None
    history: tuple[dict[str, str], ...] = ()
    names: tuple[str, ...] = ()
    revision: int = 0
    revealed_effect_fragments: frozenset[str] = frozenset()
    private_effect_fragments: tuple[tuple[str, frozenset[str]], ...] = ()
    knowledge_ledger: tuple[KnowledgeFact, ...] = ()


class GameState(Enum):
    """States of the game session lifecycle."""

    AWAITING_HOST = auto()
    AWAITING_PLAYERS = auto()
    SCENARIO_INJECTION = auto()
    ACTIVE_TURN = auto()
    AWAITING_LLM = auto()
    ENDED = auto()


@dataclass(slots=True)
class Player:
    """A participant in the session, tracked across disconnects and returns."""

    client_id: str
    name: str
    is_host: bool
    join_index: int = 0
    is_connected: bool = True
    departure_pending: bool = False
    return_pending: bool = False
    connection_version: int = 0
    reconnect_token: str = field(default_factory=lambda: secrets.token_urlsafe(32))


class EventSender(Protocol):
    """Protocol for broadcasting and personal server events."""

    async def broadcast_global(self, event: ServerEvent) -> None:
        """Broadcast an event to all active connections."""
        ...

    async def send_personal(self, client_id: str, event: ServerEvent) -> None:
        """Send an event to a single client."""
        ...

    async def broadcast_except(self, client_id: str, event: ServerEvent) -> None:
        """Broadcast an event to all connections except one client."""
        ...


class ResolutionManager(Protocol):
    """Protocol for the LLM resolution backend."""

    def begin_round_usage(self, number: int) -> None:
        """Group inference consumption, retaining totals across host retries."""
        ...

    def usage_snapshot(self) -> dict[str, Any]:
        """Return prompt-free round/game totals and estimated context occupancy."""
        ...

    def finish_round_usage(self, error: str | None = None) -> None:
        """Finish timing round work, excluding the human wait before a retry."""
        ...

    async def complete_round_debug(self, number: int, engine_summary: dict[str, Any]) -> None:
        """Persist the private full-round diagnostic after a committed round."""
        ...

    def set_genesis(self, scenario: str, guidance: str = "") -> None:
        """Set the initial scenario and optional guidance."""
        ...

    async def prepare_chance_rule(self) -> None:
        """Normalize the private conditional percentage rule before the first action."""
        ...

    async def generate_scenario_title(self) -> str:
        """Generate only the scenario title before players join."""
        ...

    async def plan_dice(self, round_buffer: dict[str, str], current_state: str = "") -> DicePlan:
        """Plan which actions need a d100 check."""
        ...

    async def preflight_round(self, actions: dict[str, str], current_state: str = "") -> None:
        """Reject actions that exceed the context budget."""
        ...

    async def refresh_usage(self) -> None: ...

    async def stage_start_state(self, player_names: list[str]) -> PreparedResolution: ...

    async def stage_resolution(
        self,
        actions: dict[str, str],
        dice_results: dict[str, int],
        hidden_rolls: set[str],
        chance_events: list[ChanceEventResult] | None = None,
    ) -> PreparedResolution: ...

    def commit_resolution(self, prepared: PreparedResolution) -> None: ...

    def configure_chance_rule(self, rule: StructuredChanceRule | None) -> None: ...
    def configure_secret_actions(self, enabled: bool) -> None: ...

    async def close(self) -> None:
        """Release backend resources."""
        ...
