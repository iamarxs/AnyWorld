"""Secret-action contracts preserve ownership before delivery is introduced."""

import json
import asyncio

import pytest
from pydantic import ValidationError

from core.schemas import (
    DicePlan,
    RoundResolution,
    SecretRoundResolution,
    SecretDicePlan,
    SecretStartResolution,
)
from core.config import settings
from logic.llm.prompts import (
    action_record,
    dice_prompt,
    round_memory_prompt,
    resolution_prompt,
    start_state_prompt,
)
from logic.llm.response_schemas import participant_schema
from logic.models import RoundActions
from logic.models import PreparedResolution
from logic.llm_manager import LLMContextManager, LLMResolutionError
from logic.llm.request_kind import RequestKind
from support import FakeClient, secret_check
from support import memory
from core.schemas import ContextSummary, SummaryAudit
from core.schemas import ActionInput, ScenarioInput
from core.schemas import AuditFinding, EvidenceAuditVerdict
from test_engine import build_started_game, payload
from test_engine import authenticate
from logic.engine import GameEngine
from logic.transcript import GameTranscript
from support import FakeSender, FakeResolver


def test_secret_input_boundaries_and_old_scenario_default():
    assert ScenarioInput(scenario="A gate.").secret_actions_enabled is False
    assert ActionInput(action="Wait.").secret_action == ""
    with pytest.raises(ValidationError):
        ScenarioInput(scenario="A gate.", secret_actions_enabled="true")
    with pytest.raises(ValidationError):
        ActionInput(action=" \n ", secret_action="Steal.")
    with pytest.raises(ValidationError):
        ActionInput(action="Wait.", secret_action="x" * 4001)


def test_disabled_mode_uses_regular_prompts_schemas_and_round_memory():
    manager = LLMContextManager(FakeClient())
    actions = RoundActions({"Alice": "Wait here."}, {})
    round_prompt, round_schema = manager._build_round_request(RequestKind.ROUND, actions)
    dice_request, dice_schema = manager._build_round_request(RequestKind.DICE, actions)
    prompts = [
        round_prompt["content"],
        dice_request["content"],
        resolution_prompt(actions)["content"],
        dice_prompt(actions)["content"],
        round_memory_prompt(actions)["content"],
        start_state_prompt(["Alice"])["content"],
    ]

    assert not manager.secret_actions_enabled
    assert issubclass(round_schema, RoundResolution)
    assert not issubclass(round_schema, SecretRoundResolution)
    assert issubclass(dice_schema, DicePlan)
    assert not issubclass(dice_schema, SecretDicePlan)
    assert manager._fixed_messages("round")[0]["content"] == settings.llm.system_prompt
    for prompt in prompts:
        for marker in (
            "secret_attempt",
            "secret_actions",
            "secret_checks",
            "secret_dice",
            "secret_resolutions",
            "secret attempt",
            "private records",
            "authoritative secret-action",
        ):
            assert marker not in prompt


def test_private_start_message_is_delivered_only_to_selected_player(tmp_path, monkeypatch):
    schema = participant_schema(SecretStartResolution, ("Host", "Player"))
    valid = {
        "global_narrative": "The group arrives.",
        "player_resolutions": {},
        "private_messages": {"Host": "You are the witch.", "Player": ""},
    }
    schema(**valid)
    with pytest.raises(ValidationError):
        schema(**{**valid, "private_messages": {"Intruder": "A secret."}})

    async def run():
        sender, resolver = FakeSender(), FakeResolver()
        engine = GameEngine(sender, resolver)
        engine.transcript = GameTranscript(tmp_path / "logs")
        await authenticate(engine, "host", name="Host", password=settings.server.host_password)
        await engine.process_payload(
            "host",
            payload(
                "scenario_init",
                scenario="A village mystery.",
                guidance="Choose a witch privately.",
                secret_actions_enabled=True,
            ),
        )
        await engine.wait_for_inference()
        await authenticate(
            engine, "player", name="Player", password=settings.server.player_password
        )

        async def start(names):
            return PreparedResolution(
                SecretStartResolution(
                    global_narrative="Host and Player arrive in a village.",
                    player_resolutions={},
                    private_messages={
                        "Host": "You are the witch.",
                        "Player": "",
                    },
                )
            )

        monkeypatch.setattr(resolver, "stage_start_state", start)
        await engine.process_payload("host", payload("start_game"))
        await engine.wait_for_inference()
        private = [
            (recipient, event)
            for recipient, event in sender.events
            if event.type == "secret_result"
        ]
        assert [recipient for recipient, _ in private] == ["host"]
        assert private[0][1].payload["resolution"] == "You are the witch."
        public = [
            event.model_dump_json() for recipient, event in sender.events if recipient is None
        ]
        assert all("witch" not in event for event in public)
        assert "private_messages" not in sender.events_of_type("state_update")[-1].payload
        await engine.shutdown()

    asyncio.run(run())


def test_start_assignments_remain_authoritative_in_later_round_prompts():
    opening_prompt = start_state_prompt(["Host", "Player"], private_messages=True)
    assert "send messages only to selected players" in opening_prompt["content"]

    manager = LLMContextManager(FakeClient())
    opening = SecretStartResolution(
        global_narrative="Host and Player arrive.",
        player_resolutions={},
        private_messages={"Host": "You are the witch.", "Player": ""},
    )
    manager.commit_resolution(PreparedResolution(opening))
    actions = RoundActions({"Player": "Wait."}, {}, {"Player": "Check if I am the witch."})
    prompt, _ = manager._build_round_request(RequestKind.ROUND, actions)
    assert '"Host": "You are the witch."' in prompt["content"]
    assert "Do not contradict them" in prompt["content"]


def test_start_audit_rejects_telling_unselected_player_about_secret(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)
    monkeypatch.setattr(settings.llm, "max_retries", 0)

    def respond(call):
        schema = call["response_format"]
        if schema is EvidenceAuditVerdict:
            audit = call["messages"][-1]["content"]
            assert "Empty strings are required" in audit
            assert "reveals that the secret assignment exists" in audit
            return EvidenceAuditVerdict(
                partial_progress=[],
                exposure_results=[],
                discovery_claims=[],
                regular_results=[],
                preserved=False,
                findings=[
                    AuditFinding(
                        field_path=["private_messages", "Bob"],
                        evidence="You are not the witch.",
                        violation="An unselected player was told about the witch assignment.",
                        correction="Clear the message.",
                    )
                ],
            )
        return schema(
            global_narrative="Alice and Bob arrive in Salem.",
            player_resolutions={},
            private_messages={
                "Alice": "You are the witch.",
                "Bob": "You are not the witch.",
            },
        )

    async def run():
        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis(
            "A Salem mystery.",
            "Select one player, in secret, to be a witch. "
            "Only communicate this in secret messages.",
        )
        manager.configure_secret_actions(True)
        with pytest.raises(LLMResolutionError, match="unselected player"):
            await manager.generate_start_state(["Alice", "Bob"])
        assert manager.history == []
        await manager.close()

    asyncio.run(run())


def test_privacy_audit_rejection_preserves_history_on_later_regular_round(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)

    async def run():
        def respond(call):
            if call["response_format"] is EvidenceAuditVerdict:
                return EvidenceAuditVerdict(
                    partial_progress=[],
                    exposure_results=[],
                    discovery_claims=[],
                    regular_results=[],
                    preserved=False,
                    findings=[
                        AuditFinding(
                            field_path=["player_resolutions", "Alice"],
                            evidence="Alice conceals the stolen key.",
                            violation="Public prose exposes theft.",
                            correction="Describe waiting.",
                        )
                    ],
                )
            return RoundResolution(
                player_resolutions={"Alice": "Alice conceals the stolen key."},
                global_narrative="The bell rings.",
            )

        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("A gate.")
        manager.configure_secret_actions(True)
        original = [{"role": "user", "content": "Alice alone knows she took the key."}]
        manager.history = list(original)
        with pytest.raises(LLMResolutionError, match="privacy/consistency audit"):
            await manager.stage_resolution({"Alice": "Wait."}, {}, set())
        assert manager.history == original
        await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("disclose", [True, False])
def test_secret_dice_disclosure_checked_before_memory_commit(monkeypatch, disclose):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)

    async def run():
        result = SecretRoundResolution(
            player_resolutions={"Alice": "Alice waits."},
            global_narrative="Alice rolled 73/100." if disclose else "The bell rings.",
            secret_resolutions={"Alice": "Your secret check rolled 73/100; the key is yours."},
        )
        manager = LLMContextManager(FakeClient(result))
        manager.set_genesis("A gate.")
        actions = RoundActions({"Alice": "Wait."}, {}, {"Alice": "Take the key."})
        actions.secret_checks = {"Alice": secret_check(True)}
        actions.secret_dice = {"Alice": 73}
        if disclose:
            with pytest.raises(LLMResolutionError, match="private check"):
                await manager.stage_resolution(actions, {}, set())
        else:
            prepared = await manager.stage_resolution(actions, {}, set())
            assert "73/100" in prepared.result.secret_resolutions["Alice"]
        assert manager.history == []
        await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("provider", ["compatible", "openai"])
def test_secret_outcomes_require_exact_submitters(provider):
    schema = participant_schema(
        SecretRoundResolution, ("A", "B"), provider=provider, secret_names=("B",)
    )
    public = {
        "player_resolutions": {"A": "Waits.", "B": "Walks."},
        "global_narrative": "The door opens.",
    }
    result = schema(**public, secret_resolutions={"B": "You pocket the key."})
    assert result.secret_resolutions == {"B": "You pocket the key."}
    for outcomes in ({}, {"A": "A secret."}, {"B": "  "}, {"B": "Done.", "A": "Done."}):
        with pytest.raises(ValidationError):
            schema(**public, secret_resolutions=outcomes)
    properties = schema.model_json_schema()["properties"]["secret_resolutions"]
    assert properties["required"] == ["B"]
    assert properties["additionalProperties"] is False


def test_no_secret_submission_requires_empty_private_output():
    schema = participant_schema(SecretRoundResolution, ("A",))
    with pytest.raises(ValidationError):
        schema(
            player_resolutions={"A": "Waits."},
            global_narrative="Dawn.",
            secret_resolutions={"A": "Invented secret."},
        )
    assert (
        "secret_resolutions"
        not in participant_schema(RoundResolution, ("A",)).model_json_schema()["properties"]
    )


def test_secret_dice_schema_and_manager_preserve_separate_checks(monkeypatch):
    # Reserve the entire planning/audit pipeline rather than only its first request.
    monkeypatch.setattr(settings.llm, "context_window_size", 16_384)

    async def run():
        plan = SecretDicePlan(
            rolls={"Alice": True}, hidden_rolls=[], secret_checks={"Alice": secret_check(True)}
        )
        manager = LLMContextManager(FakeClient(plan))
        manager.set_genesis("A gate.")
        actions = RoundActions({"Alice": "Force the gate."}, {}, {"Alice": "Steal the key."})
        _, schema = manager._build_round_request(RequestKind.DICE, actions)
        assert issubclass(schema, SecretDicePlan)
        assert schema.model_json_schema()["properties"]["secret_checks"]["required"] == ["Alice"]
        with pytest.raises(ValidationError):
            schema(
                rolls={"Alice": True},
                hidden_rolls=[],
                chance_events=[],
                hidden_roll_sources={},
                secret_checks={"Bob": secret_check(True)},
            )
        result = await manager.plan_dice(actions)
        assert result.rolls == {"Alice": True}
        assert result.secret_rolls == {"Alice": True}
        assert manager.history == []
        await manager.close()

    asyncio.run(run())


@pytest.mark.parametrize("preserved", [True, False])
def test_forced_compaction_retains_private_ownership_and_discovery(monkeypatch, preserved):
    monkeypatch.setattr(settings.llm, "context_window_size", 20_000)
    monkeypatch.setattr(settings.llm, "compaction_target_fraction", 0.2)
    monkeypatch.setattr(settings.llm, "history_round_limit", 1)

    async def run():
        summary = memory().model_copy(
            update={
                "player_states": {"Alice": "Author-only: stole the brass key; Bob does not know."},
                "unresolved_threads": [
                    "Alice concealed the theft; Bob may discover the missing key."
                ],
            }
        )

        def respond(call):
            schema = call["response_format"]
            if issubclass(schema, ContextSummary):
                assert "who knows each secret" in str(
                    call["messages"]
                ) or "knowledge boundaries" in str(call["messages"])
                return summary
            if schema is SummaryAudit:
                assert "private facts common knowledge" in str(call["messages"])
                assert "Bob does not know" in str(call["messages"])
                return SummaryAudit(
                    preserved=preserved,
                    corrections=[] if preserved else ["Private ownership lost."],
                )
            return RoundResolution(
                player_resolutions={"Alice": "Alice waits."}, global_narrative="Dawn arrives."
            )

        manager = LLMContextManager(FakeClient(respond))
        manager.set_genesis("A gate.")
        manager.history = [
            {
                "role": "user",
                "content": "Alice secretly steals the brass key; Bob does not know. " * 40,
            },
            {"role": "assistant", "content": "Author-only Alice: key concealed. " * 60},
        ]
        manager.history *= 2
        original_history = list(manager.history)
        await manager._request(
            {"role": "user", "content": "Wait. " * 350}, RoundResolution, remember=True
        )
        if preserved:
            assert "Author-only" in manager.memory["content"]
            assert "Bob does not know" in manager.memory["content"]
            assert "may discover" in manager.memory["content"]
        else:
            assert manager.memory is None
            assert manager.history[:-2] == original_history
        await manager.close()

    asyncio.run(run())


def test_secret_attempts_reach_adjudication_and_retained_memory():
    secrets = {"B": "Pocket the key."}
    actions = RoundActions({"A": "Wait.", "B": "Walk."}, {}, secrets)
    secrets.clear()
    records = json.loads(action_record(actions))
    assert "secret_attempt" not in records[0]
    assert records[1]["secret_attempt"] == "Pocket the key."
    assert "Pocket the key." in round_memory_prompt(actions)["content"]
    with pytest.raises(ValueError, match="participating"):
        RoundActions({"A": "Wait."}, {}, {"B": "Steal."})


def test_joint_resolution_uses_private_contract_and_stages_secret_memory(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)

    async def run():
        result = SecretRoundResolution(
            player_resolutions={"Alice": "Alice waits at the door."},
            global_narrative="The bell rings.",
            secret_resolutions={"Alice": "You pocket the brass key unseen."},
        )
        client = FakeClient(result)
        manager = LLMContextManager(client)
        manager.set_genesis("A castle gate.")
        actions = RoundActions({"Alice": "Wait."}, {}, {"Alice": "Pocket the key."})
        actions.secret_checks = {"Alice": secret_check()}
        prompt, schema = manager._build_round_request(
            RequestKind.ROUND, actions, dice_results={"Alice": 70}
        )
        assert issubclass(schema, SecretRoundResolution)
        assert "share the same time" in prompt["content"]
        assert "70/100" in prompt["content"]
        prepared = await manager.stage_resolution(actions, {"Alice": 70}, set())
        assert manager.history == []
        assert prepared.result.secret_resolutions == result.secret_resolutions
        manager.commit_resolution(prepared)
        assert "Pocket the key." in manager.history[-2]["content"]
        assert "brass key unseen" in manager.history[-1]["content"]
        await manager.close()

    asyncio.run(run())


def test_private_reply_cannot_echo_host_guidance(monkeypatch):
    monkeypatch.setattr(settings.llm, "context_window_size", 32_768)

    async def run():
        client = FakeClient(
            SecretRoundResolution(
                player_resolutions={"Alice": "Alice waits."},
                global_narrative="The bell rings.",
                secret_resolutions={"Alice": "The password is hawthorn."},
            )
        )
        manager = LLMContextManager(client)
        manager.set_genesis("A gate.", "The password is hawthorn.")
        actions = RoundActions({"Alice": "Wait."}, {}, {"Alice": "Pocket the key."})
        actions.secret_checks = {"Alice": secret_check()}
        with pytest.raises(LLMResolutionError, match="private secret"):
            await manager.stage_resolution(actions, {}, set())
        assert manager.history == []
        await manager.close()

    asyncio.run(run())


def test_secret_pair_admission_and_public_echo(tmp_path, monkeypatch):
    async def run():
        engine, sender, resolver = await build_started_game(tmp_path)
        observed = []

        async def preflight(actions, current_state):
            observed.append(actions)

        monkeypatch.setattr(resolver, "preflight_round", preflight)
        pair = payload(
            "action",
            action="Wait.",
            secret_action="Pocket the key.",
            action_id="pair",
            session_id=engine.session_id,
            round_number=1,
        )
        await engine.process_payload("host", pair)
        assert not engine.round_buffer
        assert not engine.secret_buffer
        engine.secret_actions_enabled = True
        await engine.process_payload("host", pair)
        assert engine.secret_buffer == {"host": "Pocket the key."}
        assert observed[-1].secret_actions == {"Host": "Pocket the key."}
        echoes = sender.events_of_type("action_echo")
        assert len(echoes) == 1
        assert "Pocket the key" not in echoes[0].model_dump_json()
        await engine.process_payload("host", pair)
        assert len(sender.events_of_type("action_echo")) == 1
        changed = pair.model_copy(deep=True)
        changed.data["secret_action"] = "Hide the key."
        await engine.process_payload("host", changed)
        assert "cannot be reused" in sender.events_of_type("error")[-1].payload["msg"]
        assert engine._snapshot_locked(engine.players["host"])["secret_actions_enabled"]
        await engine.shutdown()

    asyncio.run(run())


def test_secret_preflight_rejection_keeps_both_buffers_empty(tmp_path, monkeypatch):
    async def run():
        engine, sender, resolver = await build_started_game(tmp_path)
        engine.secret_actions_enabled = True

        async def reject(actions, current_state):
            assert actions.secret_actions == {"Host": "Pocket the key."}
            raise LLMResolutionError("Input does not fit.")

        monkeypatch.setattr(resolver, "preflight_round", reject)
        await engine.process_payload(
            "host", payload("action", action="Wait.", secret_action="Pocket the key.")
        )
        assert not engine.round_buffer
        assert not engine.secret_buffer
        await engine.shutdown()

    asyncio.run(run())


def test_committed_secret_is_private_replayable_and_in_html(tmp_path, monkeypatch):
    async def run():
        engine, sender, resolver = await build_started_game(tmp_path, secret_actions_enabled=True)

        async def plan(actions, current_state):
            return SecretDicePlan(
                rolls={name: False for name in actions},
                hidden_rolls=[],
                secret_checks={"Host": secret_check(True)},
            )

        monkeypatch.setattr(resolver, "plan_dice", plan)
        monkeypatch.setattr("logic.engine.roll_d100", lambda: 73)

        async def stage(actions, dice_results, hidden_rolls, **kwargs):
            assert actions.secret_dice == {"Host": 73}
            return PreparedResolution(
                SecretRoundResolution(
                    player_resolutions={name: "Waits at the gate." for name in actions},
                    global_narrative="The bell rings.",
                    secret_resolutions={"Host": "You pocket <the key> unseen."},
                )
            )

        monkeypatch.setattr(resolver, "stage_resolution", stage)
        await engine.process_payload(
            "host", payload("action", action="Wait.", secret_action="Pocket <the key>.")
        )
        await engine.process_payload("player", payload("action", action="Wait."))
        await engine.wait_for_inference()
        assert engine.round_counter == 1
        private = [
            (owner, event) for owner, event in sender.events if event.type == "secret_result"
        ]
        assert len(private) == 1 and private[0][0] == "host"
        assert private[0][1].payload["resolution"] == "You pocket <the key> unseen."
        assert private[0][1].payload["dice_result"] == 73
        types = [event.type for _, event in sender.events]
        private_index = types.index("secret_result")
        assert types[private_index - 1] == "state_update"
        assert types[private_index + 1] == "round_start"
        assert engine.latest_round["dice_results"] == {}
        for owner, event in sender.events:
            if owner is None or owner == "player":
                assert "Pocket <the key>" not in event.model_dump_json()
                assert "pocket <the key>" not in event.model_dump_json()
        await engine.process_payload("host", payload("private_journal_request"))
        host_page = sender.events_of_type("private_journal_page")[-1]
        assert host_page.payload["events"][0] == private[0][1].model_dump()
        await engine.process_payload("player", payload("private_journal_request"))
        assert sender.events_of_type("private_journal_page")[-1].payload["events"] == []
        public_page = await engine.journal.page(0, 100, "")
        assert "secret_result" not in json.dumps(public_page)
        html = engine.transcript.path.read_text(encoding="utf-8")
        assert "Secret actions" in html and "Author-only outcomes" in html
        assert "Secret-action checks" in html
        assert "Host: 73/100 (success)" in html
        assert "Pocket &lt;the key&gt;." in html
        assert "You pocket &lt;the key&gt; unseen." in html
        assert "<the key>" not in html
        await engine.shutdown()

    asyncio.run(run())


def test_end_prevents_late_secret_commit_even_if_resolver_ignores_cancel(tmp_path, monkeypatch):
    async def run():
        engine, sender, resolver = await build_started_game(tmp_path)
        engine.secret_actions_enabled = True
        entered = asyncio.Event()

        async def stage(actions, dice_results, hidden_rolls, **kwargs):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return PreparedResolution(
                    SecretRoundResolution(
                        player_resolutions={name: "Waits." for name in actions},
                        global_narrative="An unpublished future.",
                        secret_resolutions={"Host": "Unpublished secret."},
                    )
                )

        monkeypatch.setattr(resolver, "stage_resolution", stage)
        await engine.process_payload(
            "host", payload("action", action="Wait.", secret_action="Take key.")
        )
        await engine.process_payload("player", payload("action", action="Wait."))
        await asyncio.wait_for(entered.wait(), 1)
        await engine.process_payload("host", payload("end_game"))
        await engine.wait_for_inference()
        assert engine.state.name == "ENDED"
        assert engine.round_counter == 0
        assert engine.private_journals == {}
        assert not sender.events_of_type("secret_result")
        assert "Unpublished secret" not in engine.transcript.path.read_text(encoding="utf-8")
        await engine.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("owners", [("player",), ("host", "player")])
def test_opposing_secrets_retry_once_without_reroll_or_publication(tmp_path, monkeypatch, owners):
    async def run():
        engine, sender, resolver = await build_started_game(tmp_path)
        engine.secret_actions_enabled = True
        names = {item: engine.players[item].name for item in owners}
        calls = []
        rolls = []

        def roll():
            rolls.append(61)
            return 61

        async def plan(actions, current_state):
            return SecretDicePlan(
                rolls={name: False for name in actions},
                hidden_rolls=[],
                secret_checks={name: secret_check(True) for name in names.values()},
            )

        async def stage(actions, dice_results, hidden_rolls, **kwargs):
            calls.append(dict(actions.secret_dice))
            assert all(check.mode == "check" for check in actions.secret_checks.values())
            if len(calls) == 1:
                # A failed resolver must not mutate the retry's frozen planning decisions.
                for check in actions.secret_checks.values():
                    check.obstacle = "MUTATED"
                raise LLMResolutionError("Try again.")
            assert all(check.obstacle != "MUTATED" for check in actions.secret_checks.values())
            return PreparedResolution(
                SecretRoundResolution(
                    player_resolutions={name: "Waits at the gate." for name in actions},
                    global_narrative="The locked box remains on the table.",
                    secret_resolutions={
                        name: f"Only {name} knows their attempt failed." for name in names.values()
                    },
                )
            )

        monkeypatch.setattr("logic.engine.roll_d100", roll)
        monkeypatch.setattr(resolver, "plan_dice", plan)
        monkeypatch.setattr(resolver, "stage_resolution", stage)
        for item in ("host", "player"):
            await engine.process_payload(
                item,
                payload(
                    "action",
                    action="Wait.",
                    secret_action=f"Secret {item} attempt on the box." if item in owners else "",
                ),
            )
        await engine.wait_for_inference()
        assert engine.round_counter == 1
        assert len(calls) == 2 and calls[0] == calls[1]
        assert len(rolls) == len(owners)
        for item in ("host", "player"):
            events = [
                event
                for recipient, event in sender.events
                if recipient == item and event.type == "secret_result"
            ]
            assert len(events) == (1 if item in owners else 0)
            if events:
                assert (
                    events[0].payload["resolution"]
                    == f"Only {names[item]} knows their attempt failed."
                )
                assert engine.private_journals[item].cursor == 1
        for recipient, event in sender.events:
            if recipient is None:
                assert "Secret host attempt" not in event.model_dump_json()
                assert "Secret player attempt" not in event.model_dump_json()
                assert "Only Player knows" not in event.model_dump_json()
        await engine.shutdown()

    asyncio.run(run())


def test_paused_secret_round_survives_disconnect_and_host_retry(tmp_path, monkeypatch):
    async def run():
        engine, sender, resolver = await build_started_game(tmp_path, secret_actions_enabled=True)
        failing = True
        seen = []
        rolls = []

        async def plan(actions, current_state):
            return SecretDicePlan(
                rolls={name: False for name in actions},
                hidden_rolls=[],
                secret_checks={"Player": secret_check(True)},
            )

        def roll():
            rolls.append(45)
            return 45

        async def stage(actions, dice_results, hidden_rolls, **kwargs):
            seen.append((dict(actions.secret_actions), dict(actions.secret_dice)))
            if failing:
                raise LLMResolutionError("SECRET_PLAYER_DIAGNOSIS: player concealed the key.")
            return PreparedResolution(
                SecretRoundResolution(
                    player_resolutions={name: "Waits." for name in actions},
                    global_narrative="The bell rings.",
                    secret_resolutions={"Player": "The key stays hidden."},
                )
            )

        monkeypatch.setattr(resolver, "plan_dice", plan)
        monkeypatch.setattr(resolver, "stage_resolution", stage)
        monkeypatch.setattr("logic.engine.roll_d100", roll)
        await engine.process_payload("host", payload("action", action="Wait."))
        await engine.process_payload(
            "player", payload("action", action="Wait.", secret_action="Hide key.")
        )
        await engine.wait_for_inference()
        assert engine.round_paused and engine.round_counter == 0
        for _, event in sender.events:
            assert "SECRET_PLAYER_DIAGNOSIS" not in event.model_dump_json()
        await engine.handle_disconnect("player")
        failing = False
        await engine.process_payload("host", payload("retry_round"))
        await engine.wait_for_inference()
        assert engine.round_counter == 1
        assert rolls == [45]
        assert all(item == ({"Player": "Hide key."}, {"Player": 45}) for item in seen)
        assert engine.private_journals["player"].cursor == 1
        assert "The key stays hidden." in engine.transcript.path.read_text(encoding="utf-8")
        await engine.shutdown()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["transcript", "delivery"])
def test_secret_commit_survives_archive_or_personal_delivery_failure(
    tmp_path, monkeypatch, failure
):
    async def run():
        engine, sender, resolver = await build_started_game(tmp_path)
        engine.secret_actions_enabled = True

        async def stage(actions, dice_results, hidden_rolls, **kwargs):
            return PreparedResolution(
                SecretRoundResolution(
                    player_resolutions={name: "Waits." for name in actions},
                    global_narrative="The bell rings.",
                    secret_resolutions={"Host": "You retain the key."},
                )
            )

        async def broken_archive(*args, **kwargs):
            raise OSError("Disk unavailable.")

        original_send = sender.send_personal

        async def broken_delivery(owner, event):
            if event.type == "secret_result":
                raise OSError("Socket unavailable.")
            await original_send(owner, event)

        monkeypatch.setattr(resolver, "stage_resolution", stage)
        if failure == "transcript":
            monkeypatch.setattr(engine.transcript, "append_round", broken_archive)
        else:
            monkeypatch.setattr(sender, "send_personal", broken_delivery)
        await engine.process_payload(
            "host", payload("action", action="Wait.", secret_action="Take key.")
        )
        await engine.process_payload("player", payload("action", action="Wait."))
        await engine.wait_for_inference()
        assert engine.round_counter == 1
        assert engine.pending_resolution is None
        assert engine.private_journals["host"].cursor == 1
        await engine.process_payload("host", payload("private_journal_request", mode="replay"))
        events = sender.events_of_type("private_journal_page")[-1].payload["events"]
        assert len(events) == 1
        assert events[0]["payload"]["resolution"] == "You retain the key."
        assert "secret_resolutions" not in engine.latest_round
        await engine.shutdown()

    asyncio.run(run())
