"""Comparator tests: grading must be strict and type-aware."""

from decimal import Decimal

from pophealth.evalrun import _compare


def test_scalar_exact_int():
    ok, _ = _compare("scalar", [(98,)], [(98,)])
    assert ok


def test_scalar_decimal_vs_float():
    ok, _ = _compare("scalar", [(Decimal("1.00"),)], [(1.0,)])
    assert ok


def test_scalar_float_noise_tolerated():
    ok, _ = _compare("scalar", [(0.1 + 0.2,)], [(0.3,)])
    assert ok


def test_scalar_int_vs_str_rejected():
    ok, _ = _compare("scalar", [("98",)], [(98,)])
    assert not ok


def test_scalar_none_vs_text_none_rejected():
    ok, _ = _compare("scalar", [(None,)], [("None",)])
    assert not ok


def test_scalar_extra_rows_rejected():
    ok, reason = _compare("scalar", [(98,), (1,)], [(98,)])
    assert not ok
    assert "one row" in reason


def test_scalar_extra_columns_rejected():
    ok, _ = _compare("scalar", [(98, "junk")], [(98,)])
    assert not ok


def test_set_multiplicity_matters():
    truth = [("a", 1), ("b", 2)]
    duplicated = [("a", 1), ("a", 1), ("b", 2)]
    ok, _ = _compare("set", duplicated, truth)
    assert not ok


def test_set_order_ignored():
    ok, _ = _compare("set", [("b", 2), ("a", 1)], [("a", 1), ("b", 2)])
    assert ok


def test_set_numeric_normalization():
    ok, _ = _compare("set", [("a", 1.0)], [("a", 1)])
    assert ok


def test_rowcount():
    ok, _ = _compare("rowcount", [(1,), (2,)], [("x",), ("y",)])
    assert ok
    ok, _ = _compare("rowcount", [(1,)], [("x",), ("y",)])
    assert not ok


def test_unknown_mode():
    ok, reason = _compare("fuzzy", [(1,)], [(1,)])
    assert not ok
    assert "unknown match mode" in reason


def test_duplicate_case_ids_rejected():
    import pytest

    from pophealth.evalrun import _validate_case_ids

    with pytest.raises(ValueError, match="Duplicate eval case id"):
        _validate_case_ids([{"id": "a"}, {"id": "b"}, {"id": "a"}])
    _validate_case_ids([{"id": "a"}, {"id": "b"}])


def test_snowflake_readonly_role_fails_closed():
    import pytest

    from pophealth.config import Settings
    from pophealth.db.connect import resolve_snowflake_role

    s = Settings(sf_role="LOADER", sf_runtime_role="")
    with pytest.raises(ValueError, match="SNOWFLAKE_RUNTIME_ROLE"):
        resolve_snowflake_role(s, read_only=True)
    assert resolve_snowflake_role(s, read_only=False) == "LOADER"
    s2 = Settings(sf_role="LOADER", sf_runtime_role="READONLY")
    assert resolve_snowflake_role(s2, read_only=True) == "READONLY"