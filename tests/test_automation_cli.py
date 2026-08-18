from __future__ import annotations

from types import SimpleNamespace

import pytest

from distillation_kol import cli
from distillation_kol import automation
from distillation_kol.automation import RunOutcome, RunStatus


def _result(outcome, status, *, retryable=False):
    return SimpleNamespace(
        outcome=outcome,
        status=status,
        retryable=retryable,
    )


def test_youtube_daily_action_parser_calls_coordinator_once(monkeypatch, capsys):
    calls = []

    def run_once():
        calls.append(True)
        return _result(RunOutcome.COMPLETED, RunStatus.SUCCESS)

    monkeypatch.setattr(automation, "run_youtube_daily", run_once)

    assert cli.main(["automate", "youtube-daily"]) == 0
    assert calls == [True]
    assert capsys.readouterr().out == "youtube-daily: completed\n"


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            _result(
                RunOutcome.CONFIGURATION_ERROR,
                RunStatus.FAILURE,
                retryable=False,
            ),
            1,
        ),
        (
            _result(
                RunOutcome.RETRYABLE_FAILURE,
                RunStatus.FAILURE,
                retryable=True,
            ),
            0,
        ),
        (
            _result(
                RunOutcome.COMPLETED_WITH_ERRORS,
                RunStatus.SUCCESS,
                retryable=False,
            ),
            0,
        ),
    ],
)
def test_youtube_daily_action_exit_code(monkeypatch, capsys, result, expected):
    monkeypatch.setattr(automation, "run_youtube_daily", lambda: result)

    assert cli.main(["automate", "youtube-daily"]) == expected
    assert capsys.readouterr().out == f"youtube-daily: {result.outcome}\n"


def test_youtube_daily_action_hides_unexpected_error(monkeypatch, capsys):
    def fail():
        raise RuntimeError("secret unexpected detail")

    monkeypatch.setattr(automation, "run_youtube_daily", fail)

    assert cli.main(["automate", "youtube-daily"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "youtube-daily: unexpected failure\n"
    assert "secret" not in captured.err
