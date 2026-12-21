"""Settings parsing: anything a user can type into config.yaml or the Desktop form falls back safely."""

import pytest
from fledge.settings import Settings, build_settings


def _build(**config):
    warnings = []
    settings = build_settings(lambda key, default=None: config.get(key, default), warnings.append)
    return settings, warnings


@pytest.mark.parametrize("bad", ["nan", "NaN", float("nan"), "inf", float("inf"), "-1", 0, True, "soon"])
def test_settle_hours_rejects_values_that_would_stop_runs_from_settling(bad):
    settings, warnings = _build(settle_hours=bad)
    assert settings.settle_hours == Settings().settle_hours
    assert any("settle_hours" in w for w in warnings)


@pytest.mark.parametrize("good, expected", [("2", 2.0), (0.5, 0.5), (" 12.5 ", 12.5), (720, 720.0)])
def test_settle_hours_accepts_numbers_and_numeric_text(good, expected):
    settings, warnings = _build(settle_hours=good)
    assert settings.settle_hours == expected and not warnings


@pytest.mark.parametrize("bad", [2.5, "2.5", True, 0, 101, "many"])
def test_counts_reject_fractions_bools_and_out_of_range(bad):
    settings, _ = _build(graduate_after=bad, ground_after=bad)
    assert settings.graduate_after == 3 and settings.ground_after == 2


@pytest.mark.parametrize("good, expected", [(4, 4), ("5", 5), (6.0, 6)])
def test_counts_accept_whole_numbers(good, expected):
    settings, warnings = _build(graduate_after=good)
    assert settings.graduate_after == expected and not warnings


def test_choices_and_booleans_are_case_and_space_tolerant():
    settings, warnings = _build(mode=" Watch ", notify="OFF", strictness="STRICT")
    assert (settings.mode, settings.notify, settings.strictness) == ("watch", False, "strict") and not warnings


def test_a_getter_that_raises_falls_back_to_defaults():
    def broken(key, default=None):
        raise RuntimeError("config unreadable")
    assert build_settings(broken) == Settings()
