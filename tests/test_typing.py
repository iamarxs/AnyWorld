"""Typing signals are authenticated, transient, rate-limited and content-free."""

import asyncio

import pytest
from pydantic import ValidationError

from core.schemas import ClientPayload, validate_client_data
from test_engine import build_started_game, payload


@pytest.mark.parametrize(
    "data",
    [
        {"channel": "secret"},
        {"channel": "chat", "message": "private draft"},
        {"channel": "action"},
        {"channel": "action", "round_number": True},
        {"channel": "chat", "round_number": 1},
    ],
)
def test_typing_requires_only_a_channel_and_action_round(data):
    with pytest.raises(ValidationError):
        validate_client_data(ClientPayload(event_type="typing", data=data))


def test_typing_relay_is_ephemeral_and_only_active_player_can_signal_action(tmp_path, monkeypatch):
    async def run():
        engine, sender, resolver = await build_started_game(tmp_path)
        cursor = engine.journal.cursor
        clock = [100.0]
        monkeypatch.setattr("logic.lobby.monotonic", lambda: clock[0])
        chat = payload("typing", channel="chat")
        action = payload("typing", channel="action", round_number=1)
        await engine.process_payload("unknown", chat)
        await engine.process_payload("player", action)
        await engine.process_payload("host", chat, authorize=lambda: False)
        assert not sender.events_of_type("typing")
        await engine.process_payload("host", chat)
        await engine.process_payload("host", chat)
        await engine.process_payload("host", action)
        await engine.process_payload("host", payload("typing", channel="action", round_number=2))
        events = [
            (owner, event.payload) for owner, event in sender.events if event.type == "typing"
        ]
        assert events == [
            ("except:host", {"session_id": engine.session_id, "channel": "chat", "name": "Host"}),
            (
                "except:host",
                {
                    "session_id": engine.session_id,
                    "channel": "action",
                    "name": "Host",
                    "round_number": 1,
                },
            ),
        ]
        assert engine.journal.cursor == cursor
        assert not engine.round_buffer and not engine.secret_buffer
        clock[0] += 1
        await engine.process_payload("host", chat)
        assert len(sender.events_of_type("typing")) == 3
        await engine.process_payload("host", payload("action", action="Wait."))
        await engine.process_payload("host", action)
        await engine.process_payload("player", action)
        assert len(sender.events_of_type("typing")) == 4
        assert sender.events_of_type("typing")[-1].payload["name"] == "Player"
        assert "typing" not in str(await engine.journal.page(0, 100, ""))
        await engine.shutdown()

    asyncio.run(run())
