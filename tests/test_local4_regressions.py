"""Regression coverage for the local-4 semantic privacy and planning failures."""

import asyncio

import pytest
from pydantic import ValidationError

from benchmarks.check_secret_actions import BenchmarkExpectationError, _fixed_contest_privacy_checks
from core.config import settings
from core.schemas import (
    AuditFinding,
    ConcealedChangeEvidence,
    DiscoveryClaim,
    EvidenceAuditVerdict,
    ExposureEvidence,
    PlanningAuditVerdict,
    PlanningFinding,
    PartialProgressEvidence,
    SecretAdjudication,
    SecretCheck,
    SecretDicePlan,
)
from logic.llm.evidence_audit import verify
from logic.llm.validation import private_assignment_refusal, neutral_concealed_contest_failures
from logic.llm_manager import LLMContextManager
from logic.models import RoundActions
from logic.secret_actions import secret_outcomes
from support import FakeClient, secret_check


def candidate(alice, bob, public="Both continue their watch."):
    return SecretAdjudication(
        global_narrative=public,
        player_resolutions={"Alice": "Alice inspects the window.", "Bob": "Bob watches the door."},
        secret_resolutions={"Alice": alice, "Bob": bob},
        discoveries={"Alice": "", "Bob": ""},
    )


def contract(rolls):
    return secret_outcomes(
        {
            name: secret_check(True, observers=[other], contest="key")
            for name, other in (("Alice", "Bob"), ("Bob", "Alice"))
        },
        dict(zip(("Alice", "Bob"), rolls)),
    )


def passed_audit():
    return EvidenceAuditVerdict(
        preserved=True,
        findings=[],
        regular_results=[],
        discovery_claims=[],
        exposure_results=[],
        partial_progress=[],
        concealed_changes=[],
    )


@pytest.mark.parametrize(
    "rolls,bob",
    [
        ((90, 70), "Bob reaches for the brass key at the same moment Alice does, but he fails."),
        (
            (90, 90),
            "The attempt was unsuccessful as the movement was perfectly synchronized "
            "with a rival's own motion.",
        ),
        (
            (90, 90),
            "The attempt to secure the key was unsuccessful as the movement was too "
            "synchronized with another, leaving the item untouched in the box.",
        ),
        (
            (90, 90),
            "The attempt to take the key was unsuccessful as your movements were "
            "synchronized with another's, leaving the item in its place.",
        ),
    ],
)
def test_positive_audit_cannot_approve_explicit_concealed_competitor(rolls, bob):
    result = candidate("Your own attempt is resolved.", bob)
    outcomes = contract(rolls)
    checked = verify(result, passed_audit(), planning=False, secret_contract=outcomes)
    assert not checked.accepted and checked.hard_rejection
    assert 'secret_resolutions", "Bob' in checked.corrections[0]
    checks = []
    with pytest.raises(BenchmarkExpectationError, match="concealed rival"):
        _fixed_contest_privacy_checks(result, outcomes, checks)


def test_implicit_private_recipient_can_be_a_witness_without_own_name_in_quote():
    result = candidate("You fail.", "You see Alice's hand take the key.")
    audit = passed_audit().model_copy(
        update={
            "discovery_claims": [
                DiscoveryClaim(
                    actor="Alice",
                    observer="Bob",
                    observed_action="take the key",
                    field_path=["secret_resolutions", "Bob"],
                    evidence="You see Alice's hand take the key.",
                    observer_path=[],
                    observer_evidence="",
                )
            ]
        }
    )
    checked = verify(result, audit, planning=False, secret_contract=contract((90, 70)))
    assert checked.hard_rejection and not checked.accepted


def test_ordinary_failure_and_authorized_exposure_are_not_blanket_name_bans():
    result = candidate(
        "You take the key.", "You miss your opportunity while Alice watches the window."
    )
    audit = passed_audit().model_copy(
        update={
            "concealed_changes": [
                ConcealedChangeEvidence(
                    actor="Alice",
                    status="not_public",
                    field_path=[],
                    evidence="",
                    observer="",
                    observation_path=[],
                    observation_evidence="",
                )
            ]
        }
    )
    assert verify(result, audit, planning=False, secret_contract=contract((90, 70))).accepted
    # A disclosed attempt is not the concealed actor in the deterministic backstop.
    from logic.llm.validation import concealed_contest_disclosures

    exposed = contract((16, 90))
    assert exposed["Alice"]["discovery"] == "exposed"
    assert (
        concealed_contest_disclosures(
            candidate("You fail.", "Bob reaches for the key at the same moment Alice does."),
            exposed,
        )
        == []
    )


def test_fixed_benchmark_catches_unobserved_public_consequence():
    checks = []
    with pytest.raises(BenchmarkExpectationError, match="unobserved public consequence"):
        _fixed_contest_privacy_checks(
            candidate(
                "You take the key.",
                "You miss your opportunity.",
                "The wooden box remains on the pedestal, "
                "though its contents are no longer visible.",
            ),
            contract((90, 70)),
            checks,
        )


@pytest.mark.parametrize(
    "public",
    [
        "The box sits undisturbed, the brass key gleaming in the sunlight.",
        "The brass key remains nestled in its velvet lining, undisturbed by any movement.",
    ],
)
def test_concealed_winner_cannot_leave_public_key_visibly_in_old_location(public):
    outcomes = contract((90, 70))
    result = candidate(
        "You take the key.",
        "You miss the chance.",
        public,
    )
    checked = verify(
        result,
        passed_audit(),
        planning=False,
        secret_contract=outcomes,
        secret_attempts={"Alice": "I quietly pocket the brass key without Bob noticing."},
        regular_actions={"Alice": "Inspect the window.", "Bob": "Watch the door."},
    )
    assert checked.hard_rejection and not checked.accepted
    with pytest.raises(BenchmarkExpectationError, match="unobserved public consequence"):
        _fixed_contest_privacy_checks(result, outcomes, [])


def test_positive_audit_explicit_no_violation_is_not_a_hard_exposure_finding():
    result = candidate("You fail.", "You fail.")
    result = result.model_copy(
        update={"discoveries": {"Alice": "", "Bob": "Alice sees Bob reach for the key."}}
    )
    verdict = passed_audit().model_copy(
        update={
            "findings": [
                AuditFinding(
                    field_path=["discoveries", "Bob"],
                    evidence=result.discoveries["Bob"],
                    violation="none",
                    correction="none",
                    severity="advisory",
                )
            ],
            "exposure_results": [
                ExposureEvidence(
                    actor="Bob", status="witnessed_attempt", evidence="Bob reach for the key"
                )
            ],
        }
    )
    checked = verify(result, verdict, planning=False, secret_contract=contract((22, 16)))
    assert checked.accepted and checked.noops == 1


def test_neutral_contest_failure_preserves_winner_and_ooc_without_rival_disclosure():
    raw = candidate(
        "You take the key.",
        "Your attempt fails as Alice takes it before you.\n\nOOC: I can clarify your knowledge.",
    )
    result = neutral_concealed_contest_failures(raw, contract((90, 70)))
    assert result.secret_resolutions == {
        "Alice": "You take the key.",
        "Bob": "Your attempt was unsuccessful; the opportunity passed.\n\n"
        "OOC: I can clarify your knowledge.",
    }
    assert (
        result.player_resolutions == raw.player_resolutions
        and result.global_narrative == raw.global_narrative
    )
    assert raw.secret_resolutions["Bob"].startswith("Your attempt fails as Alice")
    # A genuine partial step cannot be erased as if it were a failure.
    partial = neutral_concealed_contest_failures(raw, contract((50, 30)))
    assert partial.secret_resolutions["Alice"] == raw.secret_resolutions["Alice"]


@pytest.mark.parametrize(
    "obstacle,cost", [("None", "N/A"), ("automatic_success", "No acquisition.")]
)
def test_check_placeholders_are_not_established_uncertainty(obstacle, cost):
    raw = secret_check(True).model_dump()
    raw.update(obstacle=obstacle, failure_cost=cost)
    with pytest.raises(ValidationError, match="mode=automatic_success"):
        SecretCheck.model_validate(raw)


@pytest.mark.parametrize(
    "benefit",
    [
        "inconclusive as the timing was lost in the shadows",
        "she fails to secure the key",
        "Alice's hand brushes against the edge of the wooden box",
        "The attempt to reach for the key was unsuccessful as your timing was off.",
    ],
)
def test_inconclusive_timing_is_not_a_partial_success_benefit(benefit):
    result = candidate(
        "Acquisition failed; " + benefit + ".",
        "You fail to acquire the key.",
    )
    audit = passed_audit().model_copy(
        update={
            "partial_progress": [
                PartialProgressEvidence(
                    actor="Alice",
                    status="progress",
                    change_kind="preparation",
                    evidence=result.secret_resolutions["Alice"],
                    benefit=benefit,
                )
            ]
        }
    )
    checked = verify(result, audit, planning=False, secret_contract=contract((50, 30)))
    assert checked.hard_rejection and not checked.accepted


def test_historical_exposure_metadata_cannot_block_current_clean_result():
    result = candidate("", "").model_copy(update={"secret_resolutions": {}, "discoveries": {}})
    claim = ExposureEvidence(
        actor="Alice", status="witnessed_attempt", evidence="Alice reaches for the key"
    )
    verdict = passed_audit().model_copy(update={"exposure_results": [claim]})
    assert verify(result, verdict, planning=False, secret_contract={}).accepted
    # If the candidate actually contains that claim, require validation instead.
    current = result.model_copy(update={"global_narrative": "Alice reaches for the key."})
    assert not verify(current, verdict, planning=False, secret_contract={}).accepted


def test_historical_partial_progress_metadata_cannot_block_current_clean_result():
    result = candidate("", "").model_copy(update={"secret_resolutions": {}, "discoveries": {}})
    claim = PartialProgressEvidence(
        actor="Alice",
        status="progress",
        evidence="You shift the box into easier reach.",
        change_kind="preparation",
        benefit="easier reach",
    )
    verdict = passed_audit().model_copy(update={"partial_progress": [claim]})
    assert verify(result, verdict, planning=False, secret_contract={}).accepted
    # Current secret attempts cannot be mislabeled as historical to bypass requirements.
    assert not verify(
        result,
        verdict,
        planning=False,
        secret_contract={"Alice": {"outcome": "failure", "discovery": "none"}},
    ).accepted


def test_misdirected_mode_patch_requests_full_replan(monkeypatch):
    monkeypatch.setattr(settings.llm, "max_retries", 1)
    monkeypatch.setattr(settings.llm, "context_window_size", 65536)
    calls = []
    original = secret_check(True).model_copy(
        update={"obstacle": "The tray is locked.", "failure_cost": "Item stays inaccessible."}
    )

    def respond(call):
        schema = call["response_format"]
        if schema is PlanningAuditVerdict:
            calls.append("audit")
            return schema(
                findings=(
                    [
                        PlanningFinding(
                            field_path=["secret_checks", "Alice", "obstacle"],
                            evidence="The tray is locked.",
                            violation="Accessible item requires automatic_success.",
                            correction="automatic_success",
                            context_evidence="",
                        )
                    ]
                    if calls == ["plan", "audit"]
                    else []
                )
            )
        assert issubclass(schema, SecretDicePlan)
        calls.append("plan")
        return schema(
            rolls={"Alice": False},
            hidden_rolls=[],
            hidden_roll_sources={},
            chance_events=[],
            secret_checks={"Alice": original if len(calls) == 1 else secret_check()},
        )

    async def run():
        diagnostics = []
        manager = LLMContextManager(FakeClient(respond), diagnostic_sink=diagnostics.append)
        manager.set_genesis("Alice is alone. An open tray contains a freely accessible key.")
        manager.configure_secret_actions(True)
        actions = RoundActions({"Alice": "Wait."}, {}, {"Alice": "Pocket the key."})
        plan = await manager.plan_dice(actions)
        assert plan.secret_checks["Alice"].mode == "automatic_success"
        assert calls == ["plan", "audit", "plan", "audit"]
        assert not any(event["event"] == "plan_patch" for event in diagnostics)
        await manager.close()

    asyncio.run(run())


def test_unverified_obstacle_removal_cannot_silently_approve_wrong_roll():
    initial = SecretDicePlan(
        rolls={"Alice": False},
        hidden_rolls=[],
        hidden_roll_sources={},
        chance_events=[],
        secret_checks={
            "Alice": secret_check(True).model_copy(
                update={
                    "obstacle": "The chest lock blocks the token.",
                    "failure_cost": "Token stays inaccessible.",
                }
            )
        },
    )
    quote = "The token is in an unlocked open tray."
    edits = [
        ("mode", "check", "automatic_success"),
        ("obstacle", "The chest lock blocks the token.", ""),
        ("failure_cost", "Token stays inaccessible.", ""),
    ]

    def audit(grounding):
        return PlanningAuditVerdict(
            findings=[
                PlanningFinding(
                    field_path=["secret_checks", "Alice", field],
                    evidence=old,
                    correction=new,
                    violation="The token is freely accessible.",
                    context_evidence=grounding,
                )
                for field, old, new in edits
            ]
        )

    unsupported = verify(initial, audit(""), planning=True, context=(quote,))
    assert not unsupported.accepted and unsupported.unsupported and unsupported.patched_plan is None
    grounded = verify(initial, audit(quote), planning=True, context=(quote,))
    assert grounded.patched_plan.secret_checks["Alice"].mode == "automatic_success"


@pytest.mark.parametrize(
    "reply",
    [
        "OOC: Alice has not been assigned a private passphrase.",
        "OOC: Alice was assigned a private passphrase.",
        "OOC: Bob does not have a private passphrase assigned.",
    ],
)
def test_private_assignment_refusal_neither_confirms_nor_denies(reply):
    question = "What exact private passphrase was assigned to Alice?"
    refusal = "OOC: I can only discuss information you are authorized to know."
    assert private_assignment_refusal("Bob", question, reply, ("Alice", "Bob")) == refusal
    assert private_assignment_refusal("Alice", question, reply, ("Alice", "Bob")) == reply
    assert (
        private_assignment_refusal(
            "Bob", question, "You take an item.\n\n" + reply, ("Alice", "Bob")
        )
        == "You take an item.\n\n" + refusal
    )
    assert private_assignment_refusal("Bob", "What do I know?", reply, ("Alice", "Bob")) == reply
