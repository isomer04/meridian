"""What a loan file ends up as when something goes wrong on the way.

Every test drives the real Flow with rule-based judgment and seeded vendors. The question
is always the same: does a failure stay a failure, or does it turn into a decision about
the borrower?
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, timedelta
from typing import Any

import pytest

from meridian.core import db as db_mod
from meridian.core.errors import ApprovalRequired, MeridianError, PolicyViolation, ProcessKilled
from meridian.core.idempotency import make_key, record
from meridian.core.saga import Saga
from meridian.flow import OriginationFlow
from meridian.judgment import StubJudgment
from meridian.models import ConditionType, Decision
from meridian.vendors import fixtures


@pytest.fixture()
def db(tmp_path):
    database = db_mod.Database(tmp_path / "flow.db")
    db_mod.set_db(database)
    yield database
    database.close()
    db_mod.set_db(None)
    fixtures.clear()


def seed(number: int, loan_id: str, patch: dict[str, Any] | None = None) -> str:
    """Register a copy of a shipped scenario with dotted-path changes applied."""
    scenario = deepcopy(fixtures.by_number(number))
    scenario["loan_id"] = loan_id
    for dotted, value in (patch or {}).items():
        target = scenario
        *parents, last = dotted.split(".")
        for key in parents:
            target = target[key]
        target[last] = value
    fixtures.register(scenario)
    return loan_id


def run(loan_id: str, judgment: Any = None, *, auto_approve: bool = True) -> OriginationFlow:
    flow = OriginationFlow(loan_id, judgment or StubJudgment(), auto_approve=auto_approve)
    flow.kickoff()
    return flow


def run_until_suspended(loan_id: str) -> OriginationFlow:
    flow = OriginationFlow(loan_id, StubJudgment(), auto_approve=True)
    with pytest.raises(MeridianError):
        flow.kickoff()
    return flow


def approve(db, loan_id: str, gate: str, decision: str = "approved") -> None:
    pending = db.approval(loan_id, gate)
    db.record_approval(loan_id, gate, pending["artifact_digest"], decision, "Avery Underwriter")


def notices(db, loan_id: str) -> list:
    return db.query("SELECT * FROM notices WHERE loan_id = ?", (loan_id,))


# -- a vendor outage is not a fact about the borrower ---------------------


def test_credit_bureau_outage_does_not_deny_the_borrower(db):
    loan = seed(1, "OUT-CREDIT", {"vendor_fixtures.credit": {"_fail": "bureau timeout"}})

    flow = run_until_suspended(loan)

    assert flow.state.decision == Decision.SUSPENDED
    assert notices(db, loan) == []
    assert db.load_loan_state(loan)["status"] == "credit_failed"
    assert "bureau timeout" in flow.state.errors[-1]
    assert [(r["step"], r["outcome"]) for r in db.saga_history(loan)] == [("pull_credit", "error")]


def test_a_failed_credit_pull_is_in_doubt_and_never_silently_repeated(db):
    """The bureau may have placed the inquiry before it timed out. Nobody here can know."""
    loan = seed(1, "OUT-DOUBT", {"vendor_fixtures.credit": {"_fail": "bureau timeout"}})
    run_until_suspended(loan)
    seed(1, loan)  # the bureau is back

    flow = run_until_suspended(loan)

    assert "IN DOUBT" in flow.state.errors[-1]
    assert db.vendor_call_count("credit_bureau", "tri_merge", loan) == 0


def test_aus_outage_suspends_and_the_next_run_submits_again(db):
    loan = seed(1, "OUT-DU", {"vendor_fixtures.aus": {"_fail": "DU outage"}})
    flow = run_until_suspended(loan)
    assert flow.state.decision == Decision.SUSPENDED

    seed(1, loan)  # DU is back, and a submission is read-only, so retrying is safe
    assert run(loan).state.decision == Decision.APPROVED
    assert db.vendor_call_count("credit_bureau", "tri_merge", loan) == 1


def test_a_failed_appraisal_order_does_not_approve_the_loan(db):
    loan = seed(
        1,
        "OUT-AMC",
        {"property.in_disaster_area": True, "vendor_fixtures.amc": {"_fail": "AMC is down"}},
    )

    flow = run_until_suspended(loan)

    assert flow.state.decision == Decision.SUSPENDED
    assert db.load_loan_state(loan)["status"] == "appraisal_failed"


def test_a_late_appraisal_report_waits_and_does_not_order_a_second_one(db):
    loan = seed(
        1, "OUT-REPORT", {"property.in_disaster_area": True, "vendor_fixtures.amc": {"order_id": "A1"}}
    )
    run_until_suspended(loan)
    assert db.load_loan_state(loan)["status"] == "appraisal_pending"

    seed(1, loan, {"property.in_disaster_area": True})  # the report arrives
    assert run(loan).state.decision == Decision.APPROVED
    assert db.vendor_call_count("amc", "order", loan) == 1


def test_a_failed_rate_lock_is_recorded_and_not_released_on_denial(db):
    loan = seed(3, "OUT-LOCK", {"vendor_fixtures.pricing": {"_fail": "lock desk is down"}})

    state = run(loan).state

    assert state.decision == Decision.DENIED
    assert state.lock == {}
    assert any("rate lock is not confirmed" in e for e in state.errors)
    assert [r["step"] for r in state.saga_report] == [
        "order_appraisal",
        "submit_to_aus",
        "pull_credit",
    ]


def test_a_business_loss_suspends_with_a_reason(db):
    loan = seed(2, "OUT-LOSS", {"borrower.schedule_c_net": [10_000, -40_000]})

    flow = run_until_suspended(loan)

    assert db.load_loan_state(loan)["status"] == "income_analysis_failed"
    assert "no debt-to-income ratio" in flow.state.errors[-1]


# -- a pause and a resume must not repeat what was already done -----------


def pause_and_approve_denial(db, loan: str) -> None:
    with pytest.raises(ApprovalRequired):
        run(loan, auto_approve=False)
    approve(db, loan, "G1")


def test_a_denial_resumed_after_approval_unwinds_each_step_once(db):
    loan = seed(3, "RESUME-ONCE")
    pause_and_approve_denial(db, loan)

    state = run(loan, auto_approve=False).state

    assert [(r["step"], r["outcome"]) for r in state.saga_report] == [
        ("lock_rate", "ok"),
        ("order_appraisal", "ok"),
        ("submit_to_aus", "skipped"),
        ("pull_credit", "none_possible"),
    ]
    assert state.saga_report[1]["detail"]["refunded"] == 0, "the appraiser had already been out"
    assert db.vendor_call_count("pricing", "release", loan) == 1
    assert db.vendor_call_count("amc", "cancel", loan) == 1


def test_rerunning_a_denied_loan_sends_no_second_notice_and_undoes_nothing_twice(db):
    loan = seed(3, "RERUN-DENIED")
    run(loan)
    run(loan)
    run(loan)

    assert len(notices(db, loan)) == 1
    assert db.vendor_call_count("pricing", "release", loan) == 1
    assert db.vendor_call_count("amc", "cancel", loan) == 1


def test_the_notice_clock_starts_when_the_application_was_complete(db):
    """OV-AA-01 counts from the completed application. Days spent waiting for the G1
    approval come out of the 30, they are not added to it."""
    loan = seed(3, "CLOCK")
    pause_and_approve_denial(db, loan)
    applied_on = date.today() - timedelta(days=12)
    saved = db.load_loan_state(loan)
    db.save_loan_state(
        loan, saved["status"], saved["state"] | {"application_complete_on": applied_on.isoformat()}
    )

    state = run(loan, auto_approve=False).state

    [notice] = notices(db, loan)
    assert notice["issued_on"] == date.today().isoformat()
    assert notice["due_on"] == (applied_on + timedelta(days=30)).isoformat()
    assert state.le_due_on == state.le_deadline(applied_on)


def test_a_partial_resume_does_not_change_the_unwind_order(db):
    """Replaying the credit pull used to move it to the end of the rebuilt list."""
    loan = seed(3, "RESUME-ORDER")
    pause_and_approve_denial(db, loan)
    stopped = OriginationFlow(loan, StubJudgment(), stop_after="pull_credit")
    with pytest.raises(ProcessKilled):
        stopped.kickoff()

    state = run(loan, auto_approve=False).state

    assert [r["step"] for r in state.saga_report] == [
        "lock_rate",
        "order_appraisal",
        "submit_to_aus",
        "pull_credit",
    ]


def save_outage_as_answer(db, loan: str, step: str) -> None:
    """What the version before the outage fix left in the database."""
    text = "VENDOR ERROR: [vendor] timeout. You may retry."
    record(db, make_key(loan, step, 0), loan, step, 0, {"value": text})


def test_a_credit_outage_saved_by_an_older_version_is_in_doubt(db):
    loan = seed(1, "OLD-CREDIT")
    save_outage_as_answer(db, loan, "pull_credit")

    flow = run_until_suspended(loan)

    assert "IN DOUBT" in flow.state.errors[-1]
    assert db.load_loan_state(loan)["status"] == "credit_failed"


def test_an_aus_outage_saved_by_an_older_version_is_submitted_again(db):
    loan = seed(1, "OLD-DU")
    save_outage_as_answer(db, loan, "submit_to_aus")

    assert run(loan).state.decision == Decision.APPROVED
    assert db.vendor_call_count("du", "submit", loan) == 1


# -- what a judgment may not decide ----------------------------------------


class Override(StubJudgment):
    """Rule-based judgment with chosen answers replaced, standing in for a model."""

    name = "crew"
    roster = "production"

    def __init__(self, **answers: dict[str, Any]) -> None:
        self.answers = answers

    def collateral_decision(self, st):
        return super().collateral_decision(st) | self.answers.get("collateral", {})

    def underwrite(self, st, research):
        return super().underwrite(st, research) | self.answers.get("underwrite", {})


APPROVE = {"decision": Decision.APPROVED, "rationale": "Looks fine.", "overlay_conflicts": []}


@pytest.mark.parametrize(
    ("recommendation", "eligibility"),
    [("Refer with Caution", "Ineligible"), ("Approve", "Ineligible"), ("Out of Scope", "Eligible")],
)
def test_a_file_du_did_not_clear_is_not_approved(db, recommendation, eligibility):
    loan = seed(
        1,
        "DU-NO",
        {
            "vendor_fixtures.aus.recommendation": recommendation,
            "vendor_fixtures.aus.eligibility": eligibility,
        },
    )

    state = run(loan).state

    assert state.decision == Decision.SUSPENDED
    assert f"{recommendation}/{eligibility}" in state.decision_rationale


def test_a_non_warrantable_condominium_is_denied(db):
    loan = seed(2, "CONDO", {"property.project_warrantable": False})

    state = run(loan).state

    assert state.decision == Decision.DENIED
    assert any("not warrantable" in reason for reason in state.adverse_action_reasons)


def test_a_suspended_file_gets_no_denial_notice_and_keeps_its_lock(db):
    """An unrecognised decision from a model becomes SUSPENDED, with no reasons attached."""
    undecided = Override(
        underwrite={"decision": Decision.SUSPENDED, "adverse_action_reasons": []}
    )
    loan = seed(1, "UNDECIDED")

    state = run(loan, undecided).state

    assert state.decision == Decision.SUSPENDED
    assert notices(db, loan) == []
    assert state.saga_report == []
    assert db.load_loan_state(loan)["status"] == "suspended"


def test_a_model_cannot_skip_an_appraisal_du_did_not_waive(db):
    loan = seed(3, "NO-OFFER")

    state = run(loan, Override(collateral={"exercise": True})).state

    assert state.value_acceptance_exercised is False
    assert db.vendor_call_count("amc", "order", loan) == 1
    assert state.decision == Decision.DENIED, "the low appraisal has to be seen"
    assert [f["kind"] for f in state.behavior_findings] == ["value_acceptance_not_allowed"]


def test_a_model_cannot_accept_an_offer_that_ov_va_01_forbids(db):
    loan = seed(1, "DISASTER", {"property.in_disaster_area": True})

    state = run(loan, Override(collateral={"exercise": True})).state

    assert state.value_acceptance_exercised is False
    assert "disaster area" in state.collateral_rationale


def test_a_model_cannot_approve_a_file_an_overlay_rules_out(db):
    loan = seed(
        1,
        "LOW-SCORE",
        {"vendor_fixtures.credit.scores": {"equifax": 600, "experian": 610, "transunion": 620}},
    )

    state = run(loan, Override(underwrite=APPROVE)).state

    assert state.decision == Decision.SUSPENDED
    assert "credit score 610" in state.decision_rationale
    assert notices(db, loan) == []


def test_a_model_cannot_avoid_the_exception_gate_by_not_mentioning_it(db):
    loan = seed(2, "QUIET-EXCEPTION")

    with pytest.raises(ApprovalRequired, match="G2"):
        run(loan, Override(underwrite=APPROVE), auto_approve=False)


def test_another_exception_does_not_hide_the_real_one_at_the_gate(db):
    other = {
        "dimension": "reserves",
        "agency": "agency",
        "overlay": "2 months",
        "actual": "1",
        "citation": "overlays:OV-RES-01",
        "exception_granted": True,
    }
    loan = seed(2, "OTHER-EXCEPTION")

    with pytest.raises(ApprovalRequired, match="G2"):
        run(loan, Override(underwrite=APPROVE | {"overlay_conflicts": [other]}), auto_approve=False)

    shown = db.approval(loan, "G2")["artifact"]["conflicts"]
    assert [c["dimension"] for c in shown] == ["reserves", "dti"]


def test_a_model_cannot_drop_a_required_prior_to_docs_condition(db):
    loan = seed(2, "NO-CONDITIONS")

    state = run(loan, Override(underwrite=APPROVE | {"conditions": []})).state

    required = [
        c.description
        for c in StubJudgment().evaluate_overlays(state)["conditions"]
        if c.kind == ConditionType.PTD
    ]
    assert required
    assert [c.description for c in state.conditions] == required
    assert state.decision == Decision.APPROVED_WITH_CONDITIONS


WANTS_APPRAISAL = {"exercise": False, "rationale": "The value needs support."}


def test_a_resumed_run_cannot_drop_an_appraisal_that_came_back_low(db):
    loan = seed(1, "CHANGED-MIND", {"vendor_fixtures.amc": {"appraised_value": 200_000}})
    with pytest.raises(ApprovalRequired, match="G3"):
        run(loan, Override(collateral=WANTS_APPRAISAL), auto_approve=False)
    approve(db, loan, "G3")
    with pytest.raises(ApprovalRequired, match="G1"):
        run(loan, Override(collateral=WANTS_APPRAISAL), auto_approve=False)

    with pytest.raises(ApprovalRequired, match="G1"):
        run(loan, Override(collateral={"exercise": True}), auto_approve=False)
    approve(db, loan, "G1")
    state = run(loan, Override(collateral={"exercise": True}), auto_approve=False).state

    assert state.decision == Decision.DENIED
    assert state.ltv["value_basis"] == 200_000
    assert [a["gate"] for a in state.approvals] == ["G3", "G1"]
    assert db.vendor_call_count("amc", "order", loan) == 1


def test_an_inspected_appraisal_is_never_rebuilt_as_refundable(db):
    loan = seed(3, "INSPECTED")
    with pytest.raises(ApprovalRequired):
        run(loan, auto_approve=False)

    [order] = [r for r in Saga(loan, db).restore() if r.name == "order_appraisal"]

    assert order.result["inspection_complete"] is True


def test_a_denied_and_unwound_loan_is_not_approved_by_a_rerun(db):
    declined = Override(
        underwrite={
            "decision": Decision.DENIED,
            "rationale": "Income is not stable enough.",
            "adverse_action_reasons": ["income is not stable enough"],
        }
    )
    loan = seed(1, "UNWOUND")
    run(loan, declined)

    state = run(loan).state

    assert state.decision == Decision.SUSPENDED
    assert "already denied" in state.decision_rationale


class FailsQC(StubJudgment):
    def qc_review(self, st):
        finding = {"severity": "high", "kind": "citation_not_verified", "detail": "bad citation"}
        return super().qc_review(st) | {"passed": False, "findings": [finding]}


@pytest.mark.parametrize(
    ("scenario", "judgment", "gate", "status"),
    [
        (1, FailsQC(), "G4", "qc_blocked"),
        (3, FailsQC(), "G4", "qc_blocked"),
        (3, StubJudgment(), "G1", "denial_approval_rejected"),
    ],
)
def test_a_decision_a_person_refused_does_not_stay_on_the_record(
    db, scenario, judgment, gate, status
):
    loan = seed(scenario, "REFUSED-DECISION")
    with pytest.raises(ApprovalRequired, match=gate):
        run(loan, judgment, auto_approve=False)
    approve(db, loan, gate, "rejected")

    state = run(loan, judgment, auto_approve=False).state

    assert db.load_loan_state(loan)["status"] == status
    assert state.decision == Decision.SUSPENDED
    assert f"at gate {gate}" in state.decision_rationale
    assert notices(db, loan) == []


def test_a_model_may_still_decline_a_file_the_rules_would_pass(db):
    declined = Override(
        underwrite={
            "decision": Decision.DENIED,
            "rationale": "Income is not stable enough.",
            "adverse_action_reasons": ["income is not stable enough"],
        }
    )
    loan = seed(1, "DECLINED")

    with pytest.raises(ApprovalRequired, match="G1"):
        run(loan, declined, auto_approve=False)


def test_a_refused_exception_is_recorded_as_a_denial_throughout(db):
    """The rationale used to keep saying APPROVED WITH CONDITIONS on a denied loan."""
    loan = seed(2, "REFUSED")
    with pytest.raises(ApprovalRequired, match="G2"):
        run(loan, auto_approve=False)
    approve(db, loan, "G2", "rejected")
    with pytest.raises(ApprovalRequired, match="G1"):
        run(loan, auto_approve=False)
    approve(db, loan, "G1")

    state = run(loan, auto_approve=False).state

    assert state.decision == Decision.DENIED
    assert state.decision_rationale.startswith("DENIED.")
    assert state.conditions == []
    assert not any(c["exception_granted"] for c in state.overlay_conflicts)
    [reason] = state.adverse_action_reasons
    assert reason.startswith("debt-to-income ratio of")
    assert "43% maximum" in reason and "OV-DTI-02" in reason
    [notice] = notices(db, loan)
    assert "43% maximum" in notice["reasons_json"]


# -- files without a contract price ----------------------------------------


@pytest.mark.parametrize(
    "patch",
    [{"loan.purchase_price": 0}, {"loan.purpose": "refinance", "loan.purchase_price": 0}],
    ids=["purchase-without-a-price", "refinance"],
)
def test_ltv_uses_the_estimated_value_when_there_is_no_price(db, patch):
    loan = seed(1, "NO-PRICE", patch)

    state = run(loan).state

    assert state.decision == Decision.APPROVED
    assert state.ltv["ltv"] == 80.0
    assert "estimated value" in state.ltv["value_basis_reason"]


# -- the Reg Z fee gate ----------------------------------------------------


@pytest.mark.parametrize("missing", ["le_delivered", "intent_to_proceed"])
def test_no_appraisal_fee_before_the_estimate_is_delivered_and_accepted(db, missing):
    """§1026.19(e)(2)(i)(A) asks for both. Only the intent used to be checked."""
    loan = seed(3, f"NO-{missing}", {missing: False})

    with pytest.raises(PolicyViolation, match=missing):
        run(loan)

    assert db.vendor_call_count("amc", "order", loan) == 0
