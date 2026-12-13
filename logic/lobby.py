"""Authentication, scenario creation, chat, and lobby transitions."""

import asyncio
import hashlib
import hmac
import logging
from time import monotonic
from collections.abc import Callable
from contextvars import ContextVar
from typing import TYPE_CHECKING

from core.config import settings
from core.schemas import (
    ClientPayload,
    ServerEvent,
    StructuredChanceRule,
    ScenarioInput,
    TypingInput,
)
from logic.dice import combine_private_guidance
from logic.models import GameState, Player
from logic.journal import PrivateJournal
from logic.validation import clean_optional_text, clean_text

if TYPE_CHECKING:
    from logic.engine import GameEngine

LOGGER = logging.getLogger(__name__)
AUTH_PBKDF2_ITERATIONS = 600_000
CURRENT_OWNER: ContextVar[Callable[[], bool]] = ContextVar("socket_owner", default=lambda: True)


class LobbyMixin:
    """Lobby operations mixed into the engine's single-session state machine.

    The WebSocket layer supplies an ownership callback so a replaced socket can
    finish its receive loop without mutating the player or turn state.
    """

    async def process_payload(
        self: "GameEngine",
        client_id: str,
        payload: ClientPayload,
        *,
        authorize: Callable[[], bool] = lambda: True,
    ) -> None:
        """Route a validated post-auth payload and restore a rejected action's turn."""
        token = CURRENT_OWNER.set(authorize)
        try:
            if not authorize():
                return
            handler = getattr(self, self.PAYLOAD_HANDLERS[payload.event_type])
            await handler(client_id, payload.data)
        except ValueError as exc:
            if not authorize():
                return
            LOGGER.info("Client event rejected event=%s", payload.event_type)
            if payload.event_type == "action":
                error = await self.action_rejection(client_id, payload.data, str(exc))
                if not authorize():
                    return
                await self.sender.send_personal(client_id, ServerEvent(type="error", payload=error))
            else:
                await self._send_error(client_id, str(exc))
            if payload.event_type == "action":
                async with self.effects_lock:
                    async with self.lock:
                        directive = (
                            self._next_turn_locked()
                            if authorize() and self.active_player_id == client_id
                            else None
                        )
                    if directive is not None:
                        await self.sender.send_personal(client_id, directive)
        finally:
            CURRENT_OWNER.reset(token)

    async def action_rejection(
        self: "GameEngine", client_id: str, data: object, message: str
    ) -> dict[str, object]:
        """Return an owner-only, scoped rejection without reflecting submitted text."""
        error: dict[str, object] = {"msg": message}
        if not isinstance(data, dict):
            return error
        action_id = data.get("action_id")
        session_id = data.get("session_id")
        number = data.get("round_number")
        if (
            not isinstance(action_id, str)
            or not 1 <= len(action_id) <= 64
            or not isinstance(session_id, str)
            or len(session_id) > 36
            or type(number) is not int
        ):
            return error
        async with self.lock:
            can_resubmit = (
                session_id == self.session_id
                and number == self.round_counter + 1
                and (client_id, action_id) not in self.accepted_actions
            )
            try:
                self._action_allowed(client_id)
            except ValueError:
                can_resubmit = False
        return {
            **error,
            "code": "action_rejected",
            "action_id": action_id,
            "session_id": session_id,
            "round_number": number,
            "can_resubmit": can_resubmit,
        }

    async def _authenticate(
        self: "GameEngine",
        client_id: str,
        data: dict[str, object],
        *,
        activate: Callable[[], None] | None = None,
    ) -> bool:
        """Authenticate or reconnect a client, then atomically activate its socket.

        New players use a password digest bound to their client ID.  Existing
        players additionally need the reconnect token issued by their first
        successful authentication.
        """
        name = clean_text(data.get("name"), "name", 40)
        digest = clean_text(data.get("password_digest"), "password_digest", 64)
        if len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
            raise ValueError("'password_digest' must be a lowercase 256-bit hexadecimal proof")
        # Snapshot the expected role before performing expensive password derivation.
        # Recheck the role, password and reconnect proof under the state lock before
        # promotion: a concurrent join/new game must not authorize a stale result.
        initial_player = self.players.get(client_id)
        if initial_player is not None and not self.reconnect_proof_matches(
            client_id, data.get("reconnect_token")
        ):
            raise ValueError("Invalid reconnect token for this session.")
        if initial_player is None and self.state not in {
            GameState.AWAITING_HOST,
            GameState.AWAITING_PLAYERS,
        }:
            raise ValueError("The game is not accepting new players.")
        host = (
            initial_player.is_host
            if initial_player is not None
            else self.state is GameState.AWAITING_HOST
        )
        initial_password = (
            settings.server.host_password if host else settings.server.player_password
        )
        verified = await asyncio.to_thread(
            self._password_matches, digest, initial_password, client_id
        )
        directive = None
        actions = None
        async with self.lock:
            existing = self.players.get(client_id)
            if existing is not None:
                if not self.reconnect_proof_matches(client_id, data.get("reconnect_token")):
                    raise ValueError("Invalid reconnect token for this session.")
                expected = (
                    settings.server.host_password
                    if existing.is_host
                    else (settings.server.player_password)
                )
                if not verified or initial_password != expected:
                    raise ValueError("Invalid password for this session.")
            elif self.state is GameState.AWAITING_HOST:
                if not verified or initial_password != settings.server.host_password:
                    raise ValueError("The host must join first with the host password.")
            else:
                if self.state is not GameState.AWAITING_PLAYERS:
                    raise ValueError("The game is not accepting new players.")
                if not verified or initial_password != settings.server.player_password:
                    raise ValueError("Invalid player password.")
                if len(self.players) >= settings.server.max_players:
                    raise ValueError("Server is at maximum capacity.")
                if any(p.name.casefold() == name.casefold() for p in self.players.values()):
                    raise ValueError("That player name is already in use.")

            # Synchronous callback: socket promotion and domain authentication share the
            # same critical section. Invalid credentials never replace the old socket.
            if activate is not None:
                activate()
            rejoined = existing is not None
            if existing is not None:
                if not existing.is_connected:
                    existing.connection_version += 1
                    if self.state in {GameState.ACTIVE_TURN, GameState.AWAITING_LLM}:
                        existing.return_pending = True
                existing.is_connected = True
                name = existing.name
                player = existing
            else:
                player = Player(
                    client_id,
                    name,
                    self.state is GameState.AWAITING_HOST,
                    join_index=len(self.join_order),
                )
                self.players[client_id] = player
                self.join_order.append(client_id)
                self.turn_queue.append(client_id)
                if player.is_host:
                    self.state = GameState.SCENARIO_INJECTION
            if self.state is GameState.ACTIVE_TURN and (
                self.active_player_id is None
                or not self.players[self.active_player_id].is_connected
            ):
                directive = self._next_turn_locked()
                actions = self._take_complete_round_locked()
                if actions is not None:
                    self._launch_round_locked(actions)
            snapshot = self._snapshot_locked(player)
        await self.sender.send_personal(client_id, ServerEvent(type="auth_ok", payload=snapshot))
        LOGGER.info("Player authenticated reconnect=%s host=%s", rejoined, player.is_host)
        verb = "rejoined" if rejoined else "connected"
        await self._broadcast(ServerEvent(type="system_msg", payload={"msg": f"{name} {verb}."}))
        await self.sender.broadcast_except(client_id, self._player_roster_event())
        if directive is not None:
            await self._broadcast(directive)
        return True

    @staticmethod
    def _password_matches(digest: str, password: str | None, client_id: str) -> bool:
        """Return whether a digest matches the password bound to a client."""
        if not password:
            return False
        expected = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            client_id.encode("utf-8"),
            AUTH_PBKDF2_ITERATIONS,
            dklen=32,
        ).hex()
        return hmac.compare_digest(digest, expected)

    def reconnect_proof_matches(self: "GameEngine", client_id: str, token: object) -> bool:
        """A known identity alone is not proof; authenticate the private token first."""
        player = self.players.get(client_id)
        return (
            player is not None
            and isinstance(token, str)
            and hmac.compare_digest(token.encode("utf-8"), player.reconnect_token.encode("ascii"))
        )

    async def _chat(self: "GameEngine", client_id: str, data: dict[str, object]) -> None:
        """Broadcast a player's chat message to all connections."""
        message = clean_text(data.get("message"), "message", 1_000)
        async with self.lock:
            if not CURRENT_OWNER.get()():
                return
            player = self.players.get(client_id)
            if player is None or not player.is_connected:
                raise ValueError("Authenticate before chatting.")
        await self._broadcast(
            ServerEvent(type="chat_echo", payload={"name": player.name, "chat": message})
        )

    async def _typing(self: "GameEngine", client_id: str, data: dict[str, object]) -> None:
        """Relay short-lived, rate-limited activity, never input text or journal events."""
        request = TypingInput.model_validate(data)
        async with self.lock:
            player = self.players.get(client_id)
            if not CURRENT_OWNER.get()() or player is None or not player.is_connected:
                return
            if request.channel == "action" and (
                self.state is not GameState.ACTIVE_TURN
                or self.active_player_id != client_id
                or client_id in self.round_buffer
                or request.round_number != self.round_counter + 1
            ):
                return
            key = (client_id, request.channel)
            now = monotonic()
            if now - self.typing_last.get(key, float("-inf")) < 0.75:
                return
            self.typing_last[key] = now
            event = ServerEvent(
                type="typing",
                payload={
                    "session_id": self.session_id,
                    "name": player.name,
                    "channel": request.channel,
                    **(
                        {"round_number": request.round_number}
                        if request.channel == "action"
                        else {}
                    ),
                },
            )
        await self.sender.broadcast_except(client_id, event)

    async def _initialize_scenario(
        self: "GameEngine", client_id: str, data: dict[str, object]
    ) -> None:
        """Accept the host's scenario and launch its preparation job."""
        scenario = clean_text(data.get("scenario"), "scenario", 20_000)
        secret_actions_enabled = ScenarioInput.model_validate(data).secret_actions_enabled
        guidance = clean_optional_text(data.get("guidance"), "guidance", 5_000)
        rule = (
            StructuredChanceRule.model_validate(data["chance_rule"])
            if data.get("chance_rule")
            else None
        )
        private_guidance = combine_private_guidance(guidance, rule)
        async with self.lock:
            if not CURRENT_OWNER.get()():
                return
            player = self.players.get(client_id)
            if player is None or not player.is_host:
                raise ValueError("Only the host can initialize the scenario.")
            if self.state is not GameState.SCENARIO_INJECTION:
                raise ValueError("The scenario cannot be changed in the current state.")
            self._launch_job_locked(
                lambda epoch: self._prepare_scenario(
                    epoch,
                    client_id,
                    scenario,
                    private_guidance,
                    rule,
                    freeform_guidance=guidance,
                    secret_actions_enabled=secret_actions_enabled,
                ),
                GameState.SCENARIO_INJECTION,
            )

    async def _prepare_scenario(
        self: "GameEngine",
        epoch: int,
        client_id: str,
        scenario: str,
        guidance: str,
        rule: StructuredChanceRule | None = None,
        *,
        freeform_guidance: str = "",
        secret_actions_enabled: bool = False,
    ) -> None:
        """Generate only the title and open the lobby for players."""
        self.resolver.set_genesis(scenario, guidance)
        self.resolver.configure_secret_actions(secret_actions_enabled)
        self.resolver.configure_chance_rule(rule)
        await self.resolver.prepare_chance_rule()
        title = await self.resolver.generate_scenario_title()
        async with self.effects_lock:
            async with self.lock:
                if not self._job_current(epoch):
                    return
                self.original_scenario = scenario
                self.private_guidance = guidance
                self.freeform_guidance = freeform_guidance
                self.chance_rule = rule
                self.secret_actions_enabled = secret_actions_enabled
                self.scenario_title = title
                self.state = GameState.AWAITING_PLAYERS
            await self.sender.send_personal(
                client_id,
                ServerEvent(
                    type="scenario_ready",
                    payload={
                        "title": self.scenario_title,
                        "original_scenario": scenario,
                        "secret_actions_enabled": self.secret_actions_enabled,
                    },
                ),
            )
            LOGGER.info("Scenario title ready; lobby accepting players")

    async def _start_game(self: "GameEngine", client_id: str, data: dict[str, object]) -> None:
        """Accept the host's start command and launch the start job."""
        del data
        async with self.lock:
            if not CURRENT_OWNER.get()():
                return
            player = self.players.get(client_id)
            if player is None or not player.is_host:
                raise ValueError("Only the host can start the game.")
            if self.state is not GameState.AWAITING_PLAYERS:
                raise ValueError("The game cannot be started in the current state.")
            names = [self.players[item].name for item in self.join_order]
            self._launch_job_locked(
                lambda epoch: self._prepare_start(epoch, names), GameState.AWAITING_PLAYERS
            )

    async def _prepare_start(self: "GameEngine", epoch: int, names: list[str]) -> None:
        """Introduce the players and transition the game to its active turn."""
        prepared = await self.resolver.stage_start_state(names)
        resolution = prepared.result
        async with self.effects_lock:
            async with self.lock:
                if not self._job_current(epoch):
                    return
            committed = False
            try:
                await self.transcript.start(
                    self.scenario_title or "Untitled Session",
                    resolution.global_narrative,
                    opening_scenario=self.original_scenario,
                    private_guidance=self.freeform_guidance,
                    chance_rule=self.chance_rule,
                    secret_actions_enabled=self.secret_actions_enabled,
                    private_messages=getattr(resolution, "private_messages", {}),
                )
                async with self.lock:
                    if not self._job_current(epoch):
                        return
                    self.resolver.commit_resolution(prepared)
                    private_events = []
                    for player_id in self.join_order:
                        player = self.players[player_id]
                        message = getattr(resolution, "private_messages", {}).get(player.name)
                        if message:
                            journal = self.private_journals.setdefault(
                                player_id, PrivateJournal(self.session_id)
                            )
                            private_events.append(
                                (
                                    player_id,
                                    journal.append({"round_number": 0, "resolution": message}),
                                )
                            )
                    self.current_scenario_state = resolution.global_narrative
                    self.opening_scenario = resolution.global_narrative
                    # The opening establishes in-world presence. Earlier transport
                    # reconnects are not departures or returns within the story.
                    for player in self.players.values():
                        player.departure_pending = not player.is_connected
                        player.return_pending = False
                    self.state = GameState.ACTIVE_TURN
                    directive = self._next_turn_locked()
                    committed = True
            finally:
                if not committed:
                    await self.transcript.discard_uncommitted()
            payload = resolution.model_dump(exclude={"private_messages"})
            payload.update(
                scenario_title=self.scenario_title, original_scenario=self.original_scenario
            )
            self.pending_delivery.append(ServerEvent(type="state_update", payload=payload))
            self.pending_delivery.extend(private_events)
            self.pending_delivery.append(
                ServerEvent(type="system_msg", payload={"msg": "The game has started."})
            )
            self.pending_delivery.append(
                ServerEvent(type="round_start", payload={"round_number": 1})
            )
            if directive is not None:
                self.pending_delivery.append(directive)
            await self._deliver_pending()
            LOGGER.info("Game started players=%d", len(names))

    async def _end_game(self: "GameEngine", client_id: str, data: dict[str, object]) -> None:
        """Validate the host's end command and shut down the session."""
        del data
        async with self.lock:
            if not CURRENT_OWNER.get()():
                return
            player = self.players.get(client_id)
            if player is None or not player.is_host:
                raise ValueError("Only the host can end the game.")
            if self.state not in {GameState.ACTIVE_TURN, GameState.AWAITING_LLM}:
                raise ValueError("The game cannot be ended in the current state.")
        await self.shutdown(close_resolver=False)

    def _player_roster_event(self: "GameEngine") -> ServerEvent:
        """Build a player roster event from the current players."""
        return ServerEvent(
            type="player_roster",
            payload={
                "session_id": self.session_id,
                "players": [
                    {
                        "name": self.players[player_id].name,
                        "connected": self.players[player_id].is_connected,
                        "is_host": self.players[player_id].is_host,
                    }
                    for player_id in self.join_order
                ],
            },
        )

    def _snapshot_locked(self: "GameEngine", player: Player) -> dict[str, object]:
        """Build the reconnect snapshot for an authenticated player."""
        return {
            "client_id": player.client_id,
            "secret_actions_enabled": self.secret_actions_enabled,
            "latest_private_event_id": (
                self.private_journals[player.client_id].cursor
                if player.client_id in self.private_journals
                else 0
            ),
            "session_id": self.session_id,
            "latest_event_id": self.journal.cursor,
            "latest_round": self.latest_round,
            "accepted_actions": [
                value
                for (owner, _), value in self.accepted_actions.items()
                if owner == player.client_id
            ],
            "reconnect_token": player.reconnect_token,
            "round_paused": self.round_paused,
            "name": player.name,
            "is_host": player.is_host,
            "state": self.state.name,
            "scenario_title": self.scenario_title,
            "opening_scenario": self.opening_scenario,
            "original_scenario": self.original_scenario,
            "scenario_state": self.current_scenario_state,
            "completed_round_number": self.round_counter or None,
            "active_player_id": self.active_player_id,
            "active_player_name": (
                self.players[self.active_player_id].name
                if self.active_player_id is not None
                else None
            ),
            "round_number": (
                self.round_counter + 1
                if self.state in {GameState.ACTIVE_TURN, GameState.AWAITING_LLM}
                else None
            ),
            "submitted_actions": self._submitted_actions_locked(),
            "player_order": [self.players[client_id].name for client_id in self.join_order],
            "players": self._player_roster_event().payload["players"],
        }
