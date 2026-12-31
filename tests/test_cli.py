"""CLI behaviour: exit codes and the shape of the report.

A reviewer's first contact with this project is `python -m intently ...`, so
the entrypoint needs to behave like a proper command: distinct exit codes,
errors on stderr, and machine-readable output on request.
"""

from __future__ import annotations

import json

import pytest

from intently.cli import main

# 0 = a plan fits, 1 = the repo could not be read, 2 = bad usage or missing
# price table, 3 = classified fine but no design fits the cap.
FITS, UNREADABLE, BAD_USAGE, INFEASIBLE = 0, 1, 2, 3


def run(capsys, *argv) -> tuple[int, str, str]:
    code = main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_a_fitting_plan_exits_zero_and_reports_every_stage(capsys):
    code, out, _ = run(capsys, "sample-apps/shop", "--cap", "40", "--no-llm")
    assert code == FITS
    for section in ("1. SCAN", "2. INTENT", "3. DESIGN", "4. WHY", "5. ASSUMPTIONS"):
        assert section in out


def test_the_report_states_that_nothing_was_created(capsys):
    """The CLI must not imply it deployed something. It did not."""
    _, out, _ = run(capsys, "sample-apps/shop", "--cap", "40", "--no-llm")
    assert "Nothing has been created" in out


def test_an_impossible_cap_exits_three_and_names_the_minimum(capsys):
    code, out, _ = run(capsys, "sample-apps/shop", "--cap", "10", "--no-llm")
    assert code == INFEASIBLE
    assert "NO DESIGN FITS" in out
    assert "23.25" in out
    assert "nothing would be deployed" in out


def test_rejected_rungs_appear_in_the_report(capsys):
    """Seeing what the cap ruled out is the point of showing a cap at all."""
    _, out, _ = run(capsys, "sample-apps/shop", "--cap", "40", "--no-llm")
    assert "rejected" in out
    assert "reliable" in out and "balanced" in out


def test_evidence_citations_are_printed(capsys):
    _, out, _ = run(capsys, "sample-apps/shop", "--cap", "40", "--no-llm")
    assert "app/main.py" in out
    assert "requirements.txt" in out


def test_the_peak_column_is_what_the_budget_is_judged_against(capsys):
    _, out, _ = run(capsys, "sample-apps/shop", "--cap", "200", "--no-llm")
    assert "at peak" in out
    assert "judged against the peak column" in out


def test_a_missing_repo_exits_one_with_a_message_on_stderr(capsys):
    code, out, err = run(capsys, "sample-apps/does-not-exist", "--cap", "40", "--no-llm")
    assert code == UNREADABLE
    assert "error:" in err
    assert out == ""


def test_a_nonpositive_cap_is_rejected(capsys):
    for cap in ("0", "-5"):
        code, _, err = run(capsys, "sample-apps/shop", "--cap", cap, "--no-llm")
        assert code == BAD_USAGE
        assert "greater than zero" in err


def test_a_region_without_a_price_table_exits_two(capsys):
    """Better to refuse than to price Mumbai rates as if they were Irish."""
    code, _, err = run(capsys, "sample-apps/shop", "--cap", "40",
                       "--region", "eu-west-1", "--no-llm")
    assert code == BAD_USAGE
    assert "eu-west-1" in err


def test_json_mode_emits_the_whole_plan(capsys):
    code, out, _ = run(capsys, "sample-apps/blog", "--cap", "40", "--no-llm", "--json")
    assert code == FITS
    plan = json.loads(out)
    assert plan["feasible"] is True
    assert plan["rung"] == "lean"
    assert plan["modules"] == ["s3-cloudfront"]
    assert plan["estimate"]["within_cap"] is True
    assert plan["intent"]["intent"] == "blog"


def test_json_mode_also_signals_infeasibility_through_its_exit_code(capsys):
    code, out, _ = run(capsys, "sample-apps/shop", "--cap", "10", "--no-llm", "--json")
    assert code == INFEASIBLE
    assert json.loads(out)["feasible"] is False


def test_cap_is_required(capsys):
    with pytest.raises(SystemExit):
        main(["sample-apps/shop"])


@pytest.mark.parametrize("app,cap,expect", [
    ("sample-apps/shop", "200", "reliable"),
    ("sample-apps/shop", "80", "balanced"),
    ("sample-apps/shop", "40", "lean"),
    ("sample-apps/blog", "40", "lean"),
])
def test_the_budget_picks_the_rung(capsys, app, cap, expect):
    _, out, _ = run(capsys, app, "--cap", cap, "--no-llm")
    chosen = next(line for line in out.splitlines() if "CHOSEN" in line)
    assert expect in chosen
