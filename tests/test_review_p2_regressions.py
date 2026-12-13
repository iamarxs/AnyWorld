"""Regression tests for medium-priority correctness and resource fixes."""

import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from api import admission
from api.server import create_app
from core.config import settings
from core.schemas import AuditVerdict, ChanceEvent, ChanceEventResult, DicePlan, RoundResolution
from logic.llm import auditing, prompts
from logic.llm.errors import LLMRepairError
from logic.llm.tokenization import TokenBudget
from logic.llm_manager import LLMContextManager
from logic.secret_actions import secret_outcomes
from logic.transcript import GameTranscript
from support import FakeClient, FakeResolver, secret_check
from test_priority_one_transport import authenticate, receive_until


def test_secret_transcript_uses_authoritative_labels_including_contest(tmp_path):
    async def run():
        rolls = {"Alice": 35, "Bob": 50, "Cara": 86, "Dave": 90, "Eve": 95}
        checks = {
            name: secret_check(True, contest="key" if name in {"Dave", "Eve"} else "")
            for name in rolls
        }
        outcomes = {
            name: result["outcome"] for name, result in secret_outcomes(checks, rolls).items()
        }
        transcript = GameTranscript(tmp_path)
        await transcript.start("Quest", "Opening", secret_actions_enabled=True)
        await transcript.append_round(
            1,
            dict.fromkeys(rolls, "Wait."),
            RoundResolution(
                global_narrative="The party waits.",
                player_resolutions=dict.fromkeys(rolls, "Waits."),
            ),
            {"Alice": 35},
            secret_dice_results=rolls,
            secret_check_outcomes=outcomes,
        )
        html = transcript.path.read_text(encoding="utf-8")
        public, secret = html.split("Secret-action checks", 1)
        assert "Alice: 35/100 (mediocre success)" in public
        assert "Alice: 35/100 (failure)" in secret
        assert "Bob: 50/100 (partial success)" in secret
        assert "Cara: 86/100 (perfect success)" in secret
        assert "Dave: 90/100 (failure)" in secret  # higher raw roll still loses the contest
        assert "Eve: 95/100 (perfect success)" in secret
        await transcript.finalize()

    asyncio.run(run())


@pytest.mark.parametrize(
    "method", ["backend template/tokenizer", "conservative UTF-8 estimate", "exception"]
)
def test_tokenizer_measurement_is_released_after_all_waiters_cancel(monkeypatch, method):
    async def run():
        budget = TokenBudget()
        started = asyncio.Event()
        release = asyncio.Event()
        attempts = 0

        async def measure(messages, kind):
            nonlocal attempts
            attempts += 1
            started.set()
            await release.wait()
            if method == "exception":
                raise RuntimeError("Injected measurement failure")
            return 12, method

        monkeypatch.setattr(budget, "_measure", measure)
        messages = [{"role": "user", "content": "Private fact."}]
        waiter = asyncio.create_task(budget.input_tokens(messages, None))
        await started.wait()
        task = next(iter(budget._inflight.values()))
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert not task.done() and len(budget._inflight) == 1
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        assert budget._inflight == {}
        if method == "backend template/tokenizer":
            assert await budget.input_tokens(messages, None) == 12
            assert attempts == 1
        else:
            assert budget._request_counts == {}
            if method == "exception":
                with pytest.raises(RuntimeError, match="Injected measurement failure"):
                    await budget.input_tokens(messages, None)
            else:
                assert await budget.input_tokens(messages, None) == 12
            assert attempts == 2
            assert budget._inflight == {}
        await budget.close()

    asyncio.run(run())


def test_malformed_authenticated_frames_charge_quota_and_raw_cap(monkeypatch):
    monkeypatch.setattr(settings.server, "player_messages_per_window", 2)
    monkeypatch.setattr(admission, "monotonic", lambda: 100.0)
    parse_calls = []

    def loads(text):
        parse_calls.append(text)
        return json.loads(text)

    monkeypatch.setattr(admission, "json", SimpleNamespace(loads=loads))
    app = create_app(FakeResolver)
    identity = str(uuid4())
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/{identity}") as socket:
            authenticate(socket, identity)
            receive_until(socket, "auth_ok")
            app.state.raw_messages.capacity = 4
            socket.send_text("{")
            assert "rate exceeded" not in receive_until(socket, "error")["payload"]["msg"]
            socket.send_text("[" * 9 + "0" + "]" * 9)
            assert "nesting" in receive_until(socket, "error")["payload"]["msg"]
            socket.send_text('{"event_type":"chat","data":{"message":"\\ud800"}}')
            assert "rate exceeded" in receive_until(socket, "error")["payload"]["msg"]
            socket.send_json({"event_type": "chat", "data": {"message": "No quota left."}})
            assert "rate exceeded" in receive_until(socket, "error")["payload"]["msg"]
            before = len(parse_calls)
            socket.send_json({"event_type": "chat", "data": {"message": "Never parsed."}})
            with pytest.raises(WebSocketDisconnect) as exc:
                socket.receive_json()
            assert exc.value.code == 1013
            assert len(parse_calls) == before


def test_proven_reconnect_survives_exhausted_public_login_budgets(monkeypatch):
    monkeypatch.setattr(settings.server, "failed_logins_per_source", 2)
    monkeypatch.setattr(settings.server, "failed_logins_global", 2)
    app = create_app(FakeResolver)
    host_id = str(uuid4())
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/{host_id}") as host:
            authenticate(host, host_id)
            token = receive_until(host, "auth_ok")["payload"]["reconnect_token"]
            for _ in range(2):
                identity = str(uuid4())
                with client.websocket_connect(f"/ws/{identity}") as stranger:
                    authenticate(stranger, identity, password="wrong")
                    receive_until(stranger, "error")
            assert app.state.global_failures.blocked("global")
            with pytest.raises(WebSocketDisconnect):
                with client.websocket_connect(f"/ws/{uuid4()}"):
                    pass
            for _ in range(3):
                with client.websocket_connect(f"/ws/{host_id}") as impostor:
                    authenticate(impostor, host_id)  # even the right password is not proof
                    with pytest.raises(WebSocketDisconnect) as exc:
                        impostor.receive_json()
                    assert exc.value.code == 1013
            assert host_id not in app.state.reconnect_failures.records
            with client.websocket_connect(f"/ws/{host_id}") as reconnected:
                authenticate(reconnected, host_id, reconnect_token=token)
                assert receive_until(reconnected, "auth_ok")["payload"]["reconnect_token"] == token
                reconnected.send_json({"event_type": "chat", "data": {"message": "I'm back."}})
                assert receive_until(reconnected, "chat_echo")["payload"]["chat"] == "I'm back."


def test_proof_holder_password_guesses_have_independent_bounded_budget(monkeypatch):
    monkeypatch.setattr(settings.server, "failed_logins_per_source", 2)
    monkeypatch.setattr(settings.server, "failed_logins_global", 1)
    app = create_app(FakeResolver)
    host_id = str(uuid4())
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/{host_id}") as host:
            authenticate(host, host_id)
            token = receive_until(host, "auth_ok")["payload"]["reconnect_token"]
            for _ in range(2):
                with client.websocket_connect(f"/ws/{host_id}") as reconnect:
                    authenticate(reconnect, host_id, password="wrong", reconnect_token=token)
                    assert "Invalid password" in receive_until(reconnect, "error")["payload"]["msg"]
            assert not app.state.global_failures.blocked("global")
            assert app.state.reconnect_failures.blocked(host_id)
            with client.websocket_connect(f"/ws/{host_id}") as reconnect:
                authenticate(reconnect, host_id, reconnect_token=token)
                with pytest.raises(WebSocketDisconnect) as exc:
                    reconnect.receive_json()
                assert exc.value.code == 1013
            host.send_json({"event_type": "chat", "data": {"message": "Still authenticated."}})
            assert receive_until(host, "chat_echo")["payload"]["chat"] == "Still authenticated."


def test_configured_prompt_remains_in_secret_round_but_not_dice_planner(monkeypatch):
    monkeypatch.setattr(settings.llm, "system_prompt", "Use a dry, understated tone.")
    manager = LLMContextManager(FakeClient())
    manager.configure_secret_actions(True)
    system = manager._fixed_messages("round")[0]["content"]
    assert system.startswith(prompts.SECRET_ADJUDICATION_SYSTEM)
    assert "Use a dry, understated tone." in system
    assert "Mandatory adjudication and privacy rules take precedence" in system
    assert manager._fixed_messages("dice")[0]["content"] == prompts.DICE_PLANNER_SYSTEM_PROMPT
    manager.configure_secret_actions(False)
    assert manager._fixed_messages("round")[0]["content"] == settings.llm.system_prompt


@pytest.mark.parametrize(
    "preserved,corrections,accepted",
    [
        (True, [], True),
        (True, ["No corrections required."], True),
        (True, ["No corrections required.", "The secret obstacle is unsupported."], False),
        (False, ["None"], False),
    ],
)
def test_positive_audits_require_no_substantive_corrections(preserved, corrections, accepted):
    async def run():
        verdict = AuditVerdict(preserved=preserved, corrections=corrections)

        async def parse(*args, **kwargs):
            return verdict

        plan = DicePlan(
            rolls={"Alice": True},
            hidden_rolls=["Alice"],
            hidden_roll_sources={"Alice": "A private obstacle."},
        )
        classified = await auditing.classify_hidden_checks(parse, plan, {}, repair_attempt=0)
        assert classified.rolls == {"Alice": True}
        assert classified.hidden_rolls == (["Alice"] if accepted else [])
        event = ChanceEventResult(
            event=ChanceEvent(
                source_rule="50% per round: a bell rings",
                trigger="per_round",
                occurrence="round",
                chance_percent=50,
            ),
            roll=1,
            occurred=True,
        )
        result = RoundResolution(
            global_narrative="A bell rings.", player_resolutions={"Alice": "Waits."}
        )
        if accepted:
            await auditing.audit_chance_outcomes(parse, result, [event], repair_attempt=0)
        else:
            with pytest.raises(LLMRepairError):
                await auditing.audit_chance_outcomes(parse, result, [event], repair_attempt=0)

    asyncio.run(run())
