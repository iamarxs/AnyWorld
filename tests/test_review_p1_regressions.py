"""Regression coverage for the five priority-one review findings."""

import asyncio
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openai import LengthFinishReasonError

from api.server import create_app
from core.config import settings
from core.schemas import (
    AuditFinding,
    EvidenceAuditVerdict,
    ContextSummary,
    DicePlan,
    SecretStartResolution,
    SecretDicePlan,
    StructuredChanceRule,
    SummaryAudit,
)
from logic.dice import structured_rule_text
from logic.llm import prompts
from logic.llm.errors import LLMResolutionError
from logic.llm.request_kind import RequestKind
from logic.llm.response_schemas import participant_schema
from logic.llm_manager import LLMContextManager
from logic.models import RoundActions
from support import FakeClient, FakeResolver
from test_priority_one_transport import authenticate, receive_until


@pytest.mark.parametrize(
    "guidance,private_message",
    [
        ("Tell Alice privately that her password is ORCHID.", "Your password is ORCHID."),
        ("Alice's password is ORCHID.", "Alice's password is ORCHID."),
    ],
)
def test_opening_secret_can_reach_authorized_recipient_and_later_reply(
    monkeypatch, guidance, private_message
):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)
    monkeypatch.setattr(settings.llm, "max_retries", 0)

    def respond(call):
        schema = call["response_format"]
        if schema is EvidenceAuditVerdict:
            return EvidenceAuditVerdict(
                partial_progress=[],
                exposure_results=[],
                discovery_claims=[],
                regular_results=[],
                preserved=True,
                findings=[],
            )
        if issubclass(schema, SecretStartResolution):
            return schema(
                global_narrative="Alice and Bob meet at the gate.",
                player_resolutions={},
                private_messages={"Alice": private_message, "Bob": ""},
            )
        owner = next(
            iter(schema.model_json_schema()["properties"]["secret_resolutions"]["required"])
        )
        return schema(
            global_narrative="The gate stays closed.",
            player_resolutions={"Alice": "Alice waits.", "Bob": "Bob waits."},
            secret_resolutions={owner: "OOC: Your password is ORCHID."},
            discoveries={},
        )

    async def run():
        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("A gate.", guidance)
        manager.configure_secret_actions(True)
        start = await manager.stage_start_state(["Alice", "Bob"])
        assert start.result.private_messages == {"Alice": private_message, "Bob": ""}
        assert "ORCHID" not in start.result.global_narrative
        assert not manager.opening_private_messages
        manager.commit_resolution(start)
        actions = {"Alice": "Wait.", "Bob": "Wait."}
        reply = await manager.stage_resolution(
            RoundActions(actions, {}, {"Alice": "OOC: Remind me."}), {}, set()
        )
        assert "ORCHID" in reply.result.secret_resolutions["Alice"]
        refused = await manager.stage_resolution(
            RoundActions(actions, {}, {"Bob": "OOC: What is the password?"}), {}, set()
        )
        assert refused.result.secret_resolutions == {
            "Bob": "OOC: I can only discuss information you are authorized to know."
        }
        manager.commit_resolution(refused)
        assert "ORCHID" not in manager.history[-1]["content"]
        assert manager.opening_private_messages["Alice"] == private_message
        await manager.close()

    asyncio.run(run())


def test_opening_literal_does_not_bypass_recipient_audit_or_public_guard(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)
    monkeypatch.setattr(settings.llm, "max_retries", 0)

    async def run():
        for public in (False, True):

            def respond(call):
                schema = call["response_format"]
                if schema is EvidenceAuditVerdict:
                    return EvidenceAuditVerdict(
                        partial_progress=[],
                        exposure_results=[],
                        discovery_claims=[],
                        regular_results=[],
                        preserved=False,
                        findings=[
                            AuditFinding(
                                field_path=["private_messages", "Bob"],
                                evidence="Your password is ORCHID.",
                                violation="Wrong recipient.",
                                correction="Clear the message.",
                            )
                        ],
                    )
                return schema(
                    global_narrative="Alice and Bob arrive." + (" ORCHID." if public else ""),
                    player_resolutions={},
                    private_messages={"Alice": "", "Bob": "Your password is ORCHID."},
                )

            manager = LLMContextManager(FakeClient(respond))
            manager.set_genesis("A gate.", "Tell Alice privately that her password is ORCHID.")
            manager.configure_secret_actions(True)
            with pytest.raises(
                LLMResolutionError, match="private secret" if public else "Wrong recipient"
            ):
                await manager.stage_start_state(["Alice", "Bob"])
            assert manager.history == []
            assert manager.opening_private_messages == {}
            await manager.close()

    asyncio.run(run())


def test_round_audit_budget_rejects_before_generating_candidate(monkeypatch):
    monkeypatch.setattr(settings.llm, "max_retries", 0)

    async def run():
        client = FakeClient()
        manager = LLMContextManager(client)
        manager.configure_secret_actions(True)
        manager.set_genesis("A village mystery.")
        actions = RoundActions({"Alice": "Wait."}, {})
        prompt, schema = manager._build_round_request(RequestKind.ROUND, actions)
        prompt = prompts.prepare_request_prompt(prompt, True, "")
        count = await manager.budget.input_tokens(
            [*manager._fixed_messages("round"), prompt], schema, "round"
        )
        manager.context_window_size = (
            count + manager.budget.request_output_limit("round") + settings.llm.token_safety_margin
        )
        assert manager.budget.fits(count, "round")
        with pytest.raises(LLMResolutionError, match="audit context budget"):
            await manager.stage_resolution(actions, {}, set())
        assert client.calls == [] and manager.history == []
        with pytest.raises(LLMResolutionError, match="context budget"):
            await manager.preflight_round(actions)
        assert client.calls == []
        await manager.close()

    asyncio.run(run())


def test_repair_budget_is_rechecked_before_second_candidate(monkeypatch):
    from logic.llm.pipeline_budget import measure_pipeline

    monkeypatch.setattr(settings.llm, "max_retries", 1)

    async def run():
        def respond(call):
            schema = call["response_format"]
            if schema is EvidenceAuditVerdict:
                return EvidenceAuditVerdict(
                    partial_progress=[],
                    exposure_results=[],
                    discovery_claims=[],
                    regular_results=[],
                    preserved=False,
                    findings=[
                        AuditFinding(
                            field_path=["global_narrative"],
                            evidence="The gate stays locked.",
                            violation="Fix the public result.",
                            correction="The gate opens.",
                        )
                    ],
                )
            return schema(
                global_narrative="The gate stays locked.",
                player_resolutions={"Alice": "Alice waits."},
                secret_resolutions={},
                discoveries={},
            )

        client = FakeClient(respond)
        manager = LLMContextManager(client)
        manager.configure_secret_actions(True)
        manager.set_genesis("A gate.")
        actions = RoundActions({"Alice": "Wait."}, {})
        prompt, schema = manager._build_round_request(RequestKind.ROUND, actions)
        prompt = prompts.prepare_request_prompt(prompt, True, "")
        audits = manager._audit_reserves(schema, RequestKind.ROUND)
        count = await measure_pipeline(
            manager.budget, [*manager._fixed_messages("round"), prompt], schema, "round", audits
        )
        manager.context_window_size = (
            count + manager.budget.request_output_limit("round") + settings.llm.token_safety_margin
        )
        with pytest.raises(LLMResolutionError, match="mandatory audits exceed the context budget"):
            await manager.stage_resolution(actions, {}, set())
        assert len(client.calls) == 2  # one candidate, one audit, no unaffordable repair
        assert manager.history == []
        await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("kind", [RequestKind.INITIAL, RequestKind.DICE])
def test_other_secret_audits_are_budgeted_before_generation(monkeypatch, kind):
    monkeypatch.setattr(settings.llm, "max_retries", 0)

    async def run():
        client = FakeClient()
        manager = LLMContextManager(client)
        manager.configure_secret_actions(True)
        manager.set_genesis("A gate.")
        actions = RoundActions({"Alice": "Wait."}, {}, {"Alice": "Pocket the key."})
        if kind == RequestKind.INITIAL:
            schema = participant_schema(
                SecretStartResolution, ("Alice",), provider=settings.llm.provider
            )
            prompt = prompts.start_state_prompt(["Alice"], True)
        else:
            prompt, schema = manager._build_round_request(kind, actions)
            assert issubclass(schema, SecretDicePlan)
        prompt = prompts.prepare_request_prompt(prompt, kind == RequestKind.INITIAL, "")
        count = await manager.budget.input_tokens(
            [*manager._fixed_messages(kind), prompt], schema, kind
        )
        manager.context_window_size = (
            count + manager.budget.request_output_limit(kind) + settings.llm.token_safety_margin
        )
        assert manager.budget.fits(count, kind)
        with pytest.raises(LLMResolutionError, match="audit.*context budget"):
            if kind == RequestKind.INITIAL:
                await manager.stage_start_state(["Alice"])
            else:
                await manager.plan_dice(actions)
        assert client.calls == []
        await manager.close()

    asyncio.run(run())


def test_audit_only_budget_pressure_compacts_before_narrating(monkeypatch):
    from logic.llm.pipeline_budget import measure_pipeline

    monkeypatch.setattr(settings.llm, "max_retries", 0)

    async def run():
        def respond(call):
            schema = call["response_format"]
            if issubclass(schema, ContextSummary):
                return schema(
                    world_state="The gate is locked.",
                    player_states={"Alice": "Carries a key."},
                    important_npcs="",
                    unresolved_threads=[],
                )
            if schema is EvidenceAuditVerdict:
                return schema(
                    partial_progress=[],
                    exposure_results=[],
                    discovery_claims=[],
                    regular_results=[],
                    preserved=True,
                    findings=[],
                )
            if schema is SummaryAudit:
                return schema(preserved=True, corrections=[])
            return schema(
                global_narrative="The gate stays locked.",
                player_resolutions={"Alice": "Alice waits."},
                secret_resolutions={},
                discoveries={},
            )

        client = FakeClient(respond)
        manager = LLMContextManager(client)
        manager.configure_secret_actions(True)
        manager.set_genesis("A gate.")
        manager._known_player_names = ["Alice"]
        manager.history = [
            {"role": "user", "content": "Alice takes a key."},
            {
                "role": "assistant",
                "content": "The gate is locked. Alice carries a key. "
                + "Atmospheric description. " * 480,
            },
        ]
        actions = RoundActions({"Alice": "Wait."}, {})
        prompt, schema = manager._build_round_request(RequestKind.ROUND, actions)
        prompt = prompts.prepare_request_prompt(prompt, True, "")
        count = await manager.budget.input_tokens(
            [*manager._fixed_messages("round"), *manager.history, prompt], schema, "round"
        )
        # Keep this a budget-boundary test as audit schemas evolve: the compacted
        # request must fit, the uncompacted primary alone fits, but its audit does not.
        summary = ContextSummary(
            world_state="The gate is locked.",
            player_states={"Alice": "Carries a key."},
            important_npcs="",
            unresolved_threads=[],
        )
        compacted = [
            *manager._fixed_messages("round"),
            {"role": "user", "content": "Durable historical memory:\n" + summary.model_dump_json()},
            prompt,
        ]
        minimum = await measure_pipeline(
            manager.budget,
            compacted,
            schema,
            "round",
            manager._audit_reserves(schema, "round"),
        )
        while count < minimum + 128:
            manager.history[-1]["content"] += "Atmospheric description. " * 100
            count = await manager.budget.input_tokens(
                [*manager._fixed_messages("round"), *manager.history, prompt], schema, "round"
            )
        manager.context_window_size = (
            count + manager.budget.request_output_limit("round") + settings.llm.token_safety_margin
        )
        prepared = await manager.stage_resolution(actions, {}, set())
        assert issubclass(client.calls[0]["response_format"], ContextSummary)
        assert client.calls[1]["response_format"] is SummaryAudit
        assert client.calls[-1]["response_format"] is EvidenceAuditVerdict
        assert manager.memory is None  # no publication before the game commits
        manager.commit_resolution(prepared)
        assert "Carries a key." in manager.memory["content"]
        assert len(manager.history) == 2
        await manager.close()

    asyncio.run(run())


def test_real_sdk_truncation_gets_semantic_repair(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)
    monkeypatch.setattr(settings.llm, "max_retries", 1)

    async def run():
        def respond(call):
            if len(client.calls) == 1:
                return LengthFinishReasonError(completion=SimpleNamespace(usage=None))
            assert (
                "previous dice response reached its output limit" in call["messages"][-1]["content"]
            )
            return DicePlan(rolls={"Alice": False}, hidden_rolls=[])

        client = FakeClient(respond)
        manager = LLMContextManager(client)
        manager.set_genesis("A gate.")
        assert (await manager.plan_dice({"Alice": "Wait."})).rolls == {"Alice": False}
        assert len(client.calls) == 2
        await manager.close()

    asyncio.run(run())


def test_gateway_action_rejections_preserve_scope_and_retry(monkeypatch):
    from api import admission

    now = [100.0]
    monkeypatch.setattr(admission, "monotonic", lambda: now[0])
    monkeypatch.setattr(settings.server, "player_messages_per_window", 3)
    app = create_app(FakeResolver)
    host_id = str(uuid4())
    with TestClient(app) as client:
        with client.websocket_connect(f"/ws/{host_id}") as socket:
            authenticate(socket, host_id)
            snapshot = receive_until(socket, "auth_ok")["payload"]
            socket.send_json({"event_type": "scenario_init", "data": {"scenario": "A gate."}})
            receive_until(socket, "scenario_ready")
            socket.send_json({"event_type": "start_game", "data": {}})
            receive_until(socket, "turn_directive")
            socket.send_json({"event_type": "chat", "data": {"message": "Hello"}})
            receive_until(socket, "chat_echo")
            scope = {
                "session_id": snapshot["session_id"],
                "round_number": 1,
                "action_id": "draft-1",
            }
            data = {**scope, "action": "Wait.", "secret_action": "PRIVATE_DRAFT"}
            socket.send_json({"event_type": "action", "data": data})
            error = receive_until(socket, "error")["payload"]
            assert error == {
                **scope,
                "code": "action_rejected",
                "can_resubmit": True,
                "msg": "Message rate exceeded; please wait.",
            }
            now[0] += 11
            socket.send_json({"event_type": "action", "data": {**data, "action": 42}})
            error = receive_until(socket, "error")["payload"]
            assert error == {
                **scope,
                "code": "action_rejected",
                "can_resubmit": True,
                "msg": "Invalid message schema.",
            }
            socket.send_json({"event_type": "action", "data": {**scope, "action": "Wait."}})
            accepted = receive_until(socket, "action_accepted")["payload"]
            assert accepted["action_id"] == scope["action_id"]


@pytest.mark.parametrize("cadence", ["per_round", "condition"])
def test_per_player_chance_rules_do_not_reserve_player_names(monkeypatch, cadence):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)
    names = ["Round", "shared", "current round", "Alice  Smith"]

    async def run():
        from core.schemas import ChanceTriggerPlan

        def respond(call):
            if call["response_format"] is ChanceTriggerPlan:
                return ChanceTriggerPlan(occurrences=names)
            return DicePlan(rolls=dict.fromkeys(names, False), hidden_rolls=[])

        rule = StructuredChanceRule(
            chance_percent=50,
            cadence=cadence,
            scope="per_player",
            effect="A bell rings.",
            trigger="Each player waits" if cadence == "condition" else "",
        )
        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("A gate.", structured_rule_text(rule))
        manager.configure_chance_rule(rule)
        result = await manager.plan_dice(dict.fromkeys(names, "Wait."))
        assert [event.occurrence for event in result.chance_events] == [
            f"{name} matched the normalized trigger" for name in names
        ]
        await manager.close()

    asyncio.run(run())
