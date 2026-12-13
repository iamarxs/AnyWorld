"""Secret-mode privacy across real in-process ASGI WebSocket serialization."""

import json
from uuid import uuid4

from fastapi.testclient import TestClient

from api.server import create_app
from core.config import settings
from core.schemas import SecretRoundResolution
from logic.models import PreparedResolution
from support import FakeResolver
from test_priority_one_transport import authenticate, receive_until


class SecretResolver(FakeResolver):
    async def stage_resolution(self, actions, dice_results, hidden_rolls, **kwargs):
        return PreparedResolution(
            SecretRoundResolution(
                player_resolutions={name: "Waits at the gate." for name in actions},
                global_narrative="A bell rings.",
                secret_resolutions={
                    name: "You conceal the brass key." for name in actions.secret_actions
                },
            )
        )


def test_secret_socket_delivery_reconnect_history_and_new_game():
    app = create_app(SecretResolver)
    host_id, player_id = str(uuid4()), str(uuid4())
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/{host_id}") as host:
            authenticate(host, host_id)
            receive_until(host, "auth_ok")
            host.send_json(
                {
                    "event_type": "scenario_init",
                    "data": {
                        "scenario": "A locked gate.",
                        "secret_actions_enabled": True,
                    },
                }
            )
            assert receive_until(host, "scenario_ready")["payload"]["secret_actions_enabled"]
            with client.websocket_connect(f"/ws/{player_id}") as player:
                authenticate(player, player_id, "Player", settings.server.player_password)
                snapshot = receive_until(player, "auth_ok")["payload"]
                token = snapshot["reconnect_token"]
                assert snapshot["secret_actions_enabled"]
                host.send_json({"event_type": "start_game", "data": {}})
                receive_until(host, "turn_directive")
                host.send_json({"event_type": "action", "data": {"action": "Wait."}})
                receive_until(
                    player,
                    "turn_directive",
                    lambda e: e["payload"]["active_player_id"] == player_id,
                )
                player.send_json(
                    {
                        "event_type": "action",
                        "data": {
                            "action": "Wait.",
                            "secret_action": "SECRET_PLAYER: take the key.",
                        },
                    }
                )
                private = receive_until(player, "secret_result")
                assert private["payload"]["resolution"] == "You conceal the brass key."
                # A chat sentinel follows committed round delivery on the host socket.
                host.send_json({"event_type": "chat", "data": {"message": "SENTINEL"}})
                seen = []
                while True:
                    event = host.receive_json()
                    seen.append(event)
                    if event["type"] == "chat_echo" and event["payload"]["chat"] == "SENTINEL":
                        break
                assert "SECRET_PLAYER" not in json.dumps(seen)
                assert "conceal the brass key" not in json.dumps(seen)
                host.send_json({"event_type": "private_journal_request", "data": {}})
                assert receive_until(host, "private_journal_page")["payload"]["events"] == []
                host.send_json({"event_type": "journal_request", "data": {"mode": "export"}})
                public = receive_until(host, "journal_page")
                assert "SECRET_PLAYER" not in json.dumps(public)
                assert "secret_result" not in json.dumps(public)
            with client.websocket_connect(f"/ws/{player_id}") as replacement:
                authenticate(
                    replacement,
                    player_id,
                    "Player",
                    settings.server.player_password,
                    reconnect_token=token,
                )
                restored = receive_until(replacement, "auth_ok")["payload"]
                assert restored["latest_private_event_id"] == 1
                replacement.send_json(
                    {"event_type": "private_journal_request", "data": {"mode": "replay"}}
                )
                page = receive_until(replacement, "private_journal_page")
                assert page["payload"]["events"] == [private]
            host.send_json({"event_type": "end_game", "data": {}})
            receive_until(host, "game_ended")
            host.send_json({"event_type": "new_game", "data": {}})
            fresh = receive_until(host, "auth_ok")["payload"]
            assert not fresh["secret_actions_enabled"]
            assert fresh["latest_private_event_id"] == 0
            assert app.state.engine.private_journals == {}
