"""Secret dice output allowances must agree across admission, inference and audits."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from openai import LengthFinishReasonError

from core.config import settings
from core.schemas import PlanningAuditVerdict, DicePlan, SecretCheck, SecretDicePlan
from logic.llm import prompts
from logic.llm.errors import LLMResolutionError
from logic.llm.pipeline_budget import measure_pipeline
from logic.llm.request_kind import RequestKind
from logic.llm.tokenization import TokenBudget
from logic.llm_manager import LLMContextManager
from logic.models import RoundActions
from support import FakeClient


def secret_actions(count):
    names = [f"Explorer {i}" for i in range(count)]
    return RoundActions(
        dict.fromkeys(names, "Wait."), {}, dict.fromkeys(names, "Search privately.")
    )


def test_secret_budget_scales_with_the_actual_plan_shape_and_resets():
    settings.llm.dice_output_tokens = 768
    budget = TokenBudget()
    actions = secret_actions(6)
    assert budget.output_limit("dice") == 768
    with budget.dice_participants(actions, ("Explorer 0",)):
        one = budget.output_limit("dice")
    with budget.dice_participants(actions, tuple(actions)[:3]):
        three = budget.output_limit("dice")
    with budget.dice_participants(actions, actions.secret_attempts):
        six = budget.output_limit("dice")
        assert 768 <= one < three < six
        assert budget.output_limit("dice_audit") == settings.llm.summary_output_tokens
        assert budget.output_limit("chance_trigger") == 768
        with budget.dice_participants(actions, ()):
            assert budget.output_limit("dice") == 768
        assert budget.output_limit("dice") == six
    assert budget.output_limit("dice") == 768
    settings.llm.dice_output_tokens = six + 100
    with budget.dice_participants(actions, actions.secret_attempts):
        assert budget.output_limit("dice") == six + 100


@pytest.mark.parametrize("provider", ["openai", "compatible"])
def test_preflight_provider_retry_and_metering_share_the_expanded_cap(
    monkeypatch, caplog, provider
):
    settings.llm.provider = provider
    settings.llm.context_window_size = 65_536
    settings.llm.max_retries = 1
    settings.llm.dice_output_tokens = 768
    caplog.set_level("INFO", logger="logic.llm_manager")

    async def run():
        actions = secret_actions(6)
        check = SecretCheck(
            mode="automatic_success",
            obstacle="",
            failure_cost="",
            observers=[],
            identifies_actor=False,
            contest="",
            custody="none",
            custodian="",
        )

        def respond(call):
            schema = call["response_format"]
            if schema is PlanningAuditVerdict:
                return PlanningAuditVerdict(findings=[])
            if len(client.calls) == 1:
                return LengthFinishReasonError(completion=SimpleNamespace(usage=None))
            return schema(
                rolls=dict.fromkeys(actions, False),
                hidden_rolls=[],
                hidden_roll_sources={},
                chance_events=[],
                secret_checks=dict.fromkeys(actions, check),
            )

        client = FakeClient(respond)
        manager = LLMContextManager(client)
        manager.budget._context_discovered = True  # no discovery request in offline tests
        manager.set_genesis("An old gate.")
        manager.configure_secret_actions(True)
        seen = []
        original = manager.budget.input_tokens

        async def measure(messages, schema, kind):
            if kind == RequestKind.DICE:
                seen.append(manager.budget.request_output_limit(kind))
            return await original(messages, schema, kind)

        monkeypatch.setattr(manager.budget, "input_tokens", measure)
        await manager.preflight_round(actions)
        assert client.calls == []
        assert seen and seen[0] > settings.llm.dice_output_tokens
        expected = seen[0]
        plan = await manager.plan_dice(actions)
        assert set(plan.secret_checks) == set(actions)
        assert all(cap == expected for cap in seen)
        cap_key = "max_tokens" if provider == "compatible" else "max_completion_tokens"
        assert [call[cap_key] for call in client.calls] == [
            expected,
            expected,
            settings.llm.summary_output_tokens,
        ]
        assert manager.budget.output_limit("dice") == settings.llm.dice_output_tokens
        await manager.close()

    asyncio.run(run())
    records = [
        json.loads(record.message.removeprefix("LLM usage "))
        for record in caplog.records
        if record.message.startswith("LLM usage ")
    ]
    dice_records = [record for record in records if record["kind"] == "dice"]
    assert len(dice_records) == 2
    assert all(record["configured_output_tokens"] == 768 for record in dice_records)
    assert all(record["request_output_tokens"] > 768 for record in dice_records)


def test_expanded_dice_cap_cannot_exceed_context_budget():
    settings.llm.dice_output_tokens = 768

    async def run():
        actions = secret_actions(6)
        client = FakeClient()
        manager = LLMContextManager(client)
        manager.set_genesis("An old gate.")
        prompt, schema = manager._build_round_request(RequestKind.DICE, actions)
        assert issubclass(schema, SecretDicePlan)
        prompt = prompts.prepare_request_prompt(prompt, False, "")
        audits = manager._audit_reserves(schema, RequestKind.DICE, expected_names=tuple(actions))
        count = await measure_pipeline(
            manager.budget, [*manager._fixed_messages("dice"), prompt], schema, "dice", audits
        )
        # A context that just fits the old fixed-size generation and audit must
        # reject the expanded pipeline before spending a model call.
        manager.context_window_size = (
            count + settings.llm.dice_output_tokens + settings.llm.token_safety_margin
        )
        with pytest.raises(LLMResolutionError, match="context budget"):
            await manager.plan_dice(actions)
        assert client.calls == []
        assert manager.budget.output_limit("dice") == settings.llm.dice_output_tokens
        await manager.close()

    asyncio.run(run())


def test_regular_and_ooc_only_plans_keep_configured_allowance():
    settings.llm.context_window_size = 32_768
    settings.llm.dice_output_tokens = 768

    async def run():
        actions = secret_actions(6)
        regular = dict(actions)
        ooc_only = RoundActions(regular, {}, dict.fromkeys(actions, "OOC: A question."))
        client = FakeClient(DicePlan(rolls=dict.fromkeys(actions, False), hidden_rolls=[]))
        manager = LLMContextManager(client)
        manager.set_genesis("An old gate.")
        await manager.plan_dice(regular)
        await manager.plan_dice(ooc_only)
        assert [call["max_completion_tokens"] for call in client.calls] == [768, 768]
        assert all(not issubclass(call["response_format"], SecretDicePlan) for call in client.calls)
        await manager.close()

    asyncio.run(run())
