"""Private out-of-character messages share delivery but not action adjudication."""

import asyncio
import json

import pytest
from pydantic import ValidationError

from core.config import settings
from core.schemas import (
    EvidenceAuditVerdict,
    PlanningAuditVerdict,
    DicePlan,
    SecretAdjudication,
    SecretDicePlan,
    SecretRoundResolution,
)
from logic.engine import GameEngine
from logic.llm.prompts import action_record, dice_prompt, round_memory_prompt
from logic.llm.request_kind import RequestKind
from logic.llm_manager import LLMContextManager
from logic.models import RoundActions, PreparedResolution, Participant
from logic.transcript import GameTranscript
from support import FakeClient, FakeResolver, FakeSender, secret_check
from test_engine import authenticate, payload


def test_ooc_parsing_and_planning_exclusion():
    actions = RoundActions(
        {"Alice": "Wait.", "Bob": "Walk."},
        {
            "Alice": Participant("Alice", False, False, 0, True),
            "Bob": Participant("Bob", False, False, 0),
        },
        {"Alice": "OOC: PRIVATE_QUESTION", "Bob": "Pocket the key. ooc: PRIVATE_COMMENT"},
    )
    assert actions.secret_attempts == {"Bob": "Pocket the key."}
    assert actions.ooc_messages == {"Alice": "PRIVATE_QUESTION", "Bob": "PRIVATE_COMMENT"}
    records = json.loads(action_record(actions))
    assert "secret_attempt" not in records[0]
    assert records[0]["ooc_message"] == "PRIVATE_QUESTION"
    assert records[0]["ooc_role"] == "host"
    assert records[1]["secret_attempt"] == "Pocket the key."
    assert records[1]["ooc_message"] == "PRIVATE_COMMENT"
    assert records[1]["ooc_role"] == "player"
    planning = dice_prompt(actions)["content"]
    assert "PRIVATE_QUESTION" not in planning and "PRIVATE_COMMENT" not in planning
    assert "Pocket the key." in planning
    assert "PRIVATE_QUESTION" in round_memory_prompt(actions)["content"]
    with pytest.raises(ValueError, match="requires a message"):
        RoundActions({"Alice": "Wait."}, {}, {"Alice": "OOC: "})


@pytest.mark.parametrize("mixed", [False, True])
def test_ooc_resolution_schema_and_audit(monkeypatch, mixed):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)

    async def run():
        proposal = SecretAdjudication(
            global_narrative="The party waits.",
            player_resolutions={"Alice": "Alice waits."},
            secret_resolutions={
                "Alice": ("You pocket the key.\n\n" if mixed else "")
                + "OOC: I can clarify what your character knows."
            },
            discoveries={"Alice": ""} if mixed else {},
        )

        def respond(call):
            schema = call["response_format"]
            if schema is PlanningAuditVerdict:
                return schema(findings=[])
            if schema is EvidenceAuditVerdict:
                return schema(
                    partial_progress=[],
                    exposure_results=[],
                    discovery_claims=[],
                    regular_results=[],
                    preserved=True,
                    findings=[],
                )
            if issubclass(schema, DicePlan):
                data = {
                    "rolls": {"Alice": False},
                    "hidden_rolls": [],
                    "hidden_roll_sources": {},
                    "chance_events": [],
                }
                if mixed:
                    return schema(**data, secret_checks={"Alice": secret_check()})
                return schema(**data)
            assert issubclass(schema, SecretAdjudication)
            return schema.model_validate(proposal.model_dump())

        manager = LLMContextManager(FakeClient(respond))
        manager.configure_secret_actions(True)
        manager.set_genesis("A gate with a key.")
        actions = RoundActions(
            {"Alice": "Wait."},
            {},
            {"Alice": ("Pocket the key. " if mixed else "") + "OOC: What do I know?"},
        )
        await manager.preflight_round(actions)
        plan = await manager.plan_dice(actions)
        assert isinstance(plan, SecretDicePlan) == mixed
        actions.secret_checks = getattr(plan, "secret_checks", {})
        assert not getattr(plan, "secret_rolls", {}).get("Alice", False)
        prompt, schema = manager._build_round_request(RequestKind.ROUND, actions)
        assert "What do I know?" in prompt["content"]
        assert "in your own voice" in prompt["content"]
        assert "follow compatible host requests" in prompt["content"]
        fields = schema.model_json_schema()["properties"]
        assert fields["secret_resolutions"]["required"] == ["Alice"]
        assert fields["discoveries"]["required"] == (["Alice"] if mixed else [])
        with pytest.raises(ValidationError, match="OOC"):
            schema.model_validate(
                {**proposal.model_dump(), "secret_resolutions": {"Alice": "You wait."}}
            )
        staged = await manager.stage_resolution(actions, {}, set())
        assert staged.result.secret_resolutions == proposal.secret_resolutions
        assert "OOC" not in json.dumps(staged.result.player_resolutions)
        manager.commit_resolution(staged)
        assert "What do I know?" in manager.history[-2]["content"]
        assert "OOC: I can clarify" in manager.history[-1]["content"]
        await manager.close()

    asyncio.run(run())


def test_ooc_reply_is_owner_only_and_does_not_roll(tmp_path, monkeypatch):
    async def run():
        sender, resolver = FakeSender(), FakeResolver()
        engine = GameEngine(sender, resolver)
        engine.transcript = GameTranscript(tmp_path / "logs")
        await authenticate(engine, "host", name="Host", password=settings.server.host_password)
        await engine.process_payload(
            "host", payload("scenario_init", scenario="A gate.", secret_actions_enabled=True)
        )
        await engine.wait_for_inference()
        await authenticate(
            engine, "player", name="Player", password=settings.server.player_password
        )
        await engine.process_payload("host", payload("start_game"))
        await engine.wait_for_inference()

        def unexpected_roll():
            raise AssertionError("OOC text must not require a roll")

        async def stage(actions, dice_results, hidden_rolls, **kwargs):
            assert actions.ooc_messages == {"Player": "PRIVATE_QUESTION"}
            assert actions.presence["Host"].is_host and not actions.presence["Player"].is_host
            assert actions.secret_attempts == actions.secret_checks == actions.secret_dice == {}
            return PreparedResolution(
                SecretRoundResolution(
                    global_narrative="The party waits.",
                    player_resolutions={name: "Waits." for name in actions},
                    secret_resolutions={"Player": "OOC: PRIVATE_ANSWER"},
                )
            )

        monkeypatch.setattr("logic.engine.roll_d100", unexpected_roll)
        monkeypatch.setattr(resolver, "stage_resolution", stage)
        await engine.process_payload("host", payload("action", action="Wait."))
        await engine.process_payload(
            "player", payload("action", action="Wait.", secret_action="OOC: PRIVATE_QUESTION")
        )
        await engine.wait_for_inference()
        assert engine.round_counter == 1
        replies = [
            (owner, event) for owner, event in sender.events if event.type == "secret_result"
        ]
        assert len(replies) == 1 and replies[0][0] == "player"
        assert replies[0][1].payload["dice_result"] is None
        assert replies[0][1].payload["resolution"] == "OOC: PRIVATE_ANSWER"
        for owner, event in sender.events:
            if owner != "player":
                assert "PRIVATE_QUESTION" not in event.model_dump_json()
                assert "PRIVATE_ANSWER" not in event.model_dump_json()
        archive = engine.transcript.path.read_text(encoding="utf-8")
        assert "OOC: PRIVATE_QUESTION" in archive and "OOC: PRIVATE_ANSWER" in archive
        await engine.shutdown()

    asyncio.run(run())
