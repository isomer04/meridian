"""The command line runner's database handling."""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from meridian.core import db as db_mod


@pytest.fixture()
def cli(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location(
        "run_cli", Path(__file__).resolve().parents[1] / "run_cli.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(db_mod, "DEFAULT_DB_PATH", tmp_path / "configured.db")
    db_mod.set_db(None)
    yield module
    db_mod.get_db().close()
    db_mod.set_db(None)


def test_fresh_empties_the_configured_database_and_no_other(cli, tmp_path):
    other = db_mod.Database(tmp_path / "meridian.db")
    other.save_loan_state("KEEP", "decided", {})
    other.close()
    db_mod.get_db().save_loan_state("STALE", "decided", {})

    cli.run_scenario(1, quiet=True, fresh=True)

    assert db_mod.get_db().path == tmp_path / "configured.db"
    assert db_mod.get_db().load_loan_state("STALE") is None
    other = db_mod.Database(tmp_path / "meridian.db")
    assert other.load_loan_state("KEEP") is not None
    other.close()


def test_the_ledger_counts_credit_pulls_for_the_named_loan_only(cli, capsys):
    cli.run_scenario(1, quiet=True)
    cli.run_scenario(4, quiet=True)
    capsys.readouterr()

    cli.show_ledger("MER-1001")

    assert "tri-merge calls: 1" in capsys.readouterr().out
