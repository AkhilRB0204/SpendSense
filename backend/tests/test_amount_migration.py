"""migrate_amounts_to_numeric: normal rows, out-of-range rows, and running it twice.

Tables are created with a FLOAT amount, the way old databases have them.
SQLite always runs; Postgres runs against a throwaway local cluster when pg_ctl is installed.
"""
import logging
import shutil
import socket
import subprocess
import tempfile
from decimal import Decimal

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.sql import sqltypes

from database.migrations import migrate_amounts_to_numeric

OLD_SCHEMA = [
    "CREATE TABLE expenses (expense_id INTEGER PRIMARY KEY, user_id INTEGER, amount FLOAT NOT NULL, description TEXT)",
    "CREATE TABLE budgets (budget_id INTEGER PRIMARY KEY, user_id INTEGER, amount FLOAT NOT NULL)",
]


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture(scope="module")
def pg_url(tmp_path_factory):
    if not (shutil.which("initdb") and shutil.which("pg_ctl")):
        pytest.skip("local Postgres not installed")
    root = tmp_path_factory.mktemp("pg")
    # Unix socket paths are capped at ~104 chars on macOS, so the socket gets a short dir
    data, sock, port = root / "data", tempfile.mkdtemp(prefix="pg", dir="/tmp"), _free_port()
    subprocess.run(["initdb", "-D", str(data), "-U", "postgres", "-A", "trust"],
                   check=True, capture_output=True)
    subprocess.run(["pg_ctl", "-D", str(data), "-l", str(root / "log"), "-w", "start",
                    "-o", f"-p {port} -k {sock} -c listen_addresses=''"], check=True, capture_output=True)
    try:
        yield f"postgresql+psycopg2://postgres@/postgres?host={sock}&port={port}"
    finally:
        subprocess.run(["pg_ctl", "-D", str(data), "-m", "immediate", "stop"], capture_output=True)
        shutil.rmtree(sock, ignore_errors=True)


@pytest.fixture(params=["sqlite", "postgresql"])
def engine(request, tmp_path):
    if request.param == "sqlite":
        eng = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    else:
        eng = create_engine(request.getfixturevalue("pg_url"))
        with eng.begin() as c:
            c.execute(text("DROP TABLE IF EXISTS expenses, budgets"))
    with eng.begin() as c:
        for stmt in OLD_SCHEMA:
            c.execute(text(stmt))
    yield eng
    eng.dispose()


def _insert(engine, expenses=(), budgets=()):
    with engine.begin() as c:
        for i, amt in expenses:
            c.execute(text("INSERT INTO expenses VALUES (:i, 1, :a, 'x')"), {"i": i, "a": amt})
        for i, amt in budgets:
            c.execute(text("INSERT INTO budgets VALUES (:i, 1, :a)"), {"i": i, "a": amt})


def _amounts(engine, table, id_col):
    with engine.connect() as c:
        rows = c.execute(text(f"SELECT {id_col}, amount FROM {table} ORDER BY {id_col}")).all()
    return {i: Decimal(str(a)) for i, a in rows}


def _is_numeric(engine, table):
    col = next(c for c in inspect(engine).get_columns(table) if c["name"] == "amount")
    return not isinstance(col["type"], sqltypes.Float)


def test_normal_rows_are_rounded_and_converted(engine, caplog):
    _insert(engine, expenses=[(1, 12.345), (2, 10.5), (3, 9999999999.99)], budgets=[(1, 100.0)])
    caplog.set_level(logging.INFO, logger="database.migrations")

    report = migrate_amounts_to_numeric(engine)

    assert report["expenses"] == {"changed": 1, "skipped_ids": []}
    assert report["budgets"] == {"changed": 0, "skipped_ids": []}
    amounts = _amounts(engine, "expenses", "expense_id")
    assert amounts[2] == Decimal("10.5") and amounts[3] == Decimal("9999999999.99")
    assert amounts[1] in (Decimal("12.35"), Decimal("12.34"))  # float 12.345 is really 12.34499...
    if engine.dialect.name == "postgresql":
        assert _is_numeric(engine, "expenses") and _is_numeric(engine, "budgets")
    assert "expenses.amount to exact cents: 1 row(s) changed" in caplog.text


def test_out_of_range_rows_are_reported_not_crashed(engine, caplog):
    _insert(engine, expenses=[(1, 12.345), (2, 15000000000.0), (3, -9999999999.999)],
            budgets=[(1, 50.555)])
    before = _amounts(engine, "expenses", "expense_id")

    report = migrate_amounts_to_numeric(engine)  # must not raise

    # expenses is left completely untouched, ids reported
    assert report["expenses"] == {"changed": 0, "skipped_ids": [2, 3]}
    assert _amounts(engine, "expenses", "expense_id") == before
    assert "Skipped converting expenses.amount" in caplog.text and "[2, 3]" in caplog.text
    # budgets has no bad rows, so it still migrates
    assert report["budgets"] == {"changed": 1, "skipped_ids": []}
    if engine.dialect.name == "postgresql":
        assert not _is_numeric(engine, "expenses") and _is_numeric(engine, "budgets")


def test_nan_is_out_of_range_on_postgres(engine):
    if engine.dialect.name != "postgresql":
        pytest.skip("SQLite cannot store NaN")
    with engine.begin() as c:
        c.execute(text("INSERT INTO expenses VALUES (7, 1, 'NaN'::float8, 'x')"))
    assert migrate_amounts_to_numeric(engine)["expenses"]["skipped_ids"] == [7]


def test_running_twice_is_a_no_op(engine):
    _insert(engine, expenses=[(1, 12.345), (2, 20.0)], budgets=[(1, 7.777)])
    migrate_amounts_to_numeric(engine)
    after_first = _amounts(engine, "expenses", "expense_id"), _amounts(engine, "budgets", "budget_id")

    second = migrate_amounts_to_numeric(engine)

    assert all(r["changed"] == 0 for r in second.values())
    assert (_amounts(engine, "expenses", "expense_id"), _amounts(engine, "budgets", "budget_id")) == after_first


def test_fixed_rows_migrate_on_next_run(engine):
    _insert(engine, expenses=[(1, 15000000000.0), (2, 3.333)])
    assert migrate_amounts_to_numeric(engine)["expenses"]["skipped_ids"] == [1]

    with engine.begin() as c:  # owner corrects the typo
        c.execute(text("UPDATE expenses SET amount = 150.0 WHERE expense_id = 1"))
    report = migrate_amounts_to_numeric(engine)

    assert report["expenses"] == {"changed": 1, "skipped_ids": []}
    assert _amounts(engine, "expenses", "expense_id") == {1: Decimal("150"), 2: Decimal("3.33")}
