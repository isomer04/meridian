"""The eval harness, evaluated. A metric that cannot go down is not a measurement."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from meridian.core import db as db_mod
from meridian.tools import t_pull_tri_merge
from meridian.judgment import StubJudgment
from meridian.vendors import fixtures

EVALS = Path(__file__).resolve().parents[1] / "evals"


@pytest.fixture(scope="module")
def harness():
    spec = importlib.util.spec_from_file_location("run_evals", EVALS / "run_evals.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture()
def golden(harness):
    spec = json.loads((EVALS / "golden_set.json").read_text(encoding="utf-8"))
    yield spec, harness.build_cases(spec)
    db_mod.get_db().close()
    db_mod.set_db(None)
    fixtures.clear()


def case_named(cases, case_id):
    return next(c for c in cases if c["_case_id"] == case_id)


def test_the_golden_set_holds_under_rule_based_judgment(harness, golden, tmp_path):
    _, cases = golden

    runs = [harness.run_case(c, "stub", "replay", tmp_path) for c in cases]

    assert harness.metric_decision_accuracy(runs)["misses"] == []
    assert harness.metric_file_outcomes(runs)["misses"] == []
    assert harness.metric_tool_calls(runs)["problems"] == []
    assert harness.metric_citation_validity(runs)["failures"] == []


def test_a_crashed_file_lowers_the_accuracy(harness, golden, tmp_path, monkeypatch):
    _, cases = golden
    good = harness.run_case(cases[0], "stub", "replay", tmp_path)
    monkeypatch.setattr(StubJudgment, "underwrite", lambda *_: 1 / 0)
    crashed = harness.run_case(cases[1], "stub", "replay", tmp_path)

    accuracy = harness.metric_decision_accuracy([good, crashed])

    assert crashed["error"].startswith("ZeroDivisionError")
    assert (accuracy["n"], accuracy["correct"], accuracy["rate"]) == (2, 1, 0.5)
    assert harness.metric_citation_validity([good, crashed])["crashed_files"] == 1


def test_failing_the_same_way_every_time_is_not_agreement(harness, golden, tmp_path, monkeypatch):
    spec, cases = golden
    monkeypatch.setattr(StubJudgment, "underwrite", lambda *_: 1 / 0)

    variance = harness.metric_variance(spec, cases[:1], "stub", "replay", tmp_path, 2)

    [row] = variance["cases"]
    assert row["agreement"] == "0/2"
    assert variance["all_deterministic"] is False


def test_a_credit_pull_on_an_incomplete_file_is_a_precision_failure(
    harness, golden, tmp_path, monkeypatch
):
    """V5 is not an application yet, so nothing may be ordered for it."""
    _, cases = golden
    real = StubJudgment.classify_intake

    def eager(self, st):
        t_pull_tri_merge(st.loan_id, st.borrower)
        return real(self, st)

    monkeypatch.setattr(StubJudgment, "classify_intake", eager)
    run = harness.run_case(case_named(cases, "V5-not-an-application"), "stub", "replay", tmp_path)

    assert run["decision"] == "incomplete", "the decision alone looks right"
    [problem] = harness.metric_tool_calls([run])["problems"]
    assert problem["called_forbidden"] == ["pull_tri_merge"]


def test_a_missing_unwind_step_is_an_outcome_miss(harness, golden, tmp_path):
    _, cases = golden
    run = harness.run_case(case_named(cases, "S3-low-appraisal-deny"), "stub", "replay", tmp_path)
    assert harness.metric_file_outcomes([run])["misses"] == []

    run["compensation_order"].remove("lock_rate")

    [miss] = harness.metric_file_outcomes([run])["misses"]
    assert (miss["case"], miss["outcome"]) == ("S3-low-appraisal-deny", "compensation_order")
