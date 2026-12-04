"""#7855 — the names of versions elitea_core can no longer name, read from the usage rows (PR elitea_core#839 review).

The lookup is one SELECT with a `LIMIT 1` per version, bounded in time. It is checked against a fake fetch that
records the statement, so the SQL is read, not run; the name parsing is checked on the rows it returns.
"""
import datetime

import pytest
from sqlalchemy.dialects import postgresql

from usage.methods import _version_names as vn

UTC = datetime.timezone.utc
NOW = datetime.datetime(2026, 12, 4, 12, tzinfo=UTC)


@pytest.fixture
def lookup(monkeypatch):
    """Runs the lookup with usage rows given as {version_id: entity_name}; returns (run, statements)."""
    statements = []

    def run(rows, *args, **kwargs):
        def fake_fetch_one(statement):
            statements.append(statement)
            return {f"v{version_id}": name for version_id, name in rows.items()}

        monkeypatch.setattr(vn.an, "fetch_one", fake_fetch_one)
        return vn.ledger_version_names(*args, **kwargs)

    return run, statements


def _sql(statement):
    return str(statement.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))


@pytest.mark.parametrize("entity_name, expected", [
    ("RH Runner (v3)", "v3"),
    ("Digest (EU) (v3)", "v3"),
    ("Agent ( spaced )", "spaced"),
    ("Agent ()", None),
    ("Agent without a version", None),
    ("Agent (unclosed", None),
    ("", None),
    (None, None),
])
def test_the_version_name_is_the_last_bracket_pair_of_the_usage_name(lookup, entity_name, expected):
    run, _ = lookup
    assert run({3: entity_name}, 6, 63, [3]) == ({3: expected} if expected else {})


def test_each_version_is_one_limit_one_lookup_scoped_to_the_project_and_agent_and_bounded_in_time(lookup):
    run, statements = lookup
    run({3: "A (v3)", 4: "A (v4)"}, 6, 63, [4, 3], dt_from=NOW)

    sql = _sql(statements[0])
    assert sql.count("LIMIT 1") == 2
    assert sql.count("usage_event.project_id = 6") == 2
    assert sql.count("usage_event.entity_id = 63") == 2
    assert sql.count("usage_event.entity_type = 'application'") == 2
    assert sql.count("usage_event.ts >= '2026-12-04 12:00:00+00:00'") == 2
    assert "ORDER BY" not in sql  # a version has one name for good: any row will do


def test_the_window_defaults_to_the_retention_period(lookup, monkeypatch):
    run, statements = lookup
    run({}, 6, 63, [3])

    assert "usage_event.ts >=" in _sql(statements[0])


def test_no_version_ids_reads_nothing(lookup):
    run, statements = lookup
    assert run({}, 6, 63, []) == {}
    assert run({}, 6, 63, None) == {}
    assert run({}, 6, 63, [None]) == {}
    assert statements == []


def test_the_ids_are_capped_deduplicated_and_cast_to_numbers(lookup):
    run, statements = lookup
    run({}, 6, 63, [str(number) for number in range(1, 80)] + [5, 5])

    sql = _sql(statements[0])
    assert sql.count("LIMIT 1") == vn.MAX_LEDGER_VERSIONS
    assert "'1; DROP TABLE x'" not in sql


def test_a_version_id_that_is_not_a_number_is_refused(lookup):
    run, _ = lookup
    with pytest.raises(ValueError):
        run({}, 6, 63, ["1; DROP TABLE x"])
