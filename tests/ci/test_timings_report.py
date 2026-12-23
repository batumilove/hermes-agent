"""Tests for scripts/ci/timings_report.py — generate_review_status().

The review status is a JSON array in the unified nested format consumed
by the review comment assembler. It classifies the CI timings result as
info/warning (never error — timings is an observability job, not a gate)
and provides a one-line summary plus optional per-job delta detail.
"""

from __future__ import annotations

import importlib.util
import re
from datetime import datetime, timezone, UTC
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "ci" / "timings_report.py"
_spec = importlib.util.spec_from_file_location("timings_report", _PATH)
if _spec is None or _spec.loader is None:
    raise ImportError("Failed to load timings_report.py")
_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_mod)

_T0 = datetime(2025, 1, 1, 0, 0, 0, tzinfo=UTC)


def _ts(seconds: float) -> str:
    """ISO timestamp `seconds` after T0."""
    dt = _T0.timestamp() + seconds
    return datetime.fromtimestamp(dt, tz=UTC).isoformat().replace("+00:00", "Z")


def _job(name: str, dur_s: float, start_s: float = 0.0, conclusion: str = "success") -> dict:
    """Build a normalized job dict with realistic timestamps for wall-time math."""
    return {
        "name": name,
        "duration_s": dur_s,
        "conclusion": conclusion,
        "started_at": _ts(start_s),
        "completed_at": _ts(start_s + dur_s),
    }


def _timings(jobs: list[dict]) -> dict:
    return {"run_id": "123", "head_sha": "abc", "created_at": "", "jobs": jobs}


def _result(statuses: list[dict]) -> dict:
    """Extract the single result dict from the nested format."""
    assert len(statuses) == 1
    assert statuses[0]["source"] == "ci timing"
    results = statuses[0]["results"]
    assert len(results) == 1
    return results[0]


def test_collect_timings_preserves_actual_head_branch(monkeypatch):
    def api(path, _token, params=None, list_key=None):
        if path.endswith("/actions/runs/123"):
            return {"created_at": "2026-11-06T00:00:00Z", "head_branch": "batumi/live", "event": "push"}
        if list_key in {"jobs", "workflow_runs"}:
            return []
        raise AssertionError(path)

    monkeypatch.setattr(_mod, "api_get", api)
    result = _mod.collect_timings("test-token", "batumilove/hermes-agent", "123", "a" * 40)
    assert result["head_branch"] == "batumi/live"


@pytest.mark.parametrize("branch,label", [
    ("batumi/live", "batumi/live"),
    ("<branch>", "&lt;branch&gt;"),
    (None, "unknown branch"),
])
def test_html_baseline_labels_actual_branch_or_unknown(branch, label):
    current = _timings([_job("tests", 60)])
    baseline = _timings([_job("tests", 50)])
    baseline["head_sha"] = "a" * 40
    if branch is not None:
        baseline["head_branch"] = branch
    html = _mod.generate_html(current, baseline)
    assert f"Baseline: <code>aaaaaaa</code> ({label})" in html
    assert "Baseline: <code>aaaaaaa</code> (main)" not in html


def test_no_baseline_is_debug():
    t = _timings([_job("tests", 60.0)])
    result = _result(_mod.generate_review_status(t, None))
    assert result["kind"] == "debug"
    assert "no baseline" in result["summary"].lower()
    assert "link" not in result  # no report_url → no link field


def test_no_regression_is_debug():
    cur = _timings([_job("tests", 60.0)])
    bl = _timings([_job("tests", 60.0)])
    result = _result(_mod.generate_review_status(cur, bl))
    assert result["kind"] == "debug"
    assert "+0.0%" in result["summary"]


def test_small_regression_is_debug():
    cur = _timings([_job("tests", 65.0)])
    bl = _timings([_job("tests", 60.0)])
    result = _result(_mod.generate_review_status(cur, bl))
    # +8.3% — well under the 25% warning threshold
    assert result["kind"] == "debug"


def test_large_regression_is_warning():
    cur = _timings([_job("tests", 80.0)])
    bl = _timings([_job("tests", 60.0)])
    result = _result(_mod.generate_review_status(cur, bl))
    # +33% — above the 25% threshold
    assert result["kind"] == "warning"
    assert "+33" in result["summary"]


def test_detail_shows_top_deltas():
    cur = _timings([_job("slow-job", 120.0), _job("fast-job", 30.0, start_s=120.0)])
    bl = _timings([_job("slow-job", 60.0), _job("fast-job", 60.0, start_s=60.0)])
    result = _result(_mod.generate_review_status(cur, bl))
    assert "slow-job" in result["detail"]
    assert "fast-job" in result["detail"]
    # Sorted by abs delta — slow-job (+60) before fast-job (-30)
    assert result["detail"].index("slow-job") < result["detail"].index("fast-job")


def test_fmt_dur_rounds_and_carries_seconds_into_minutes():
    # The remaining 59.9 seconds round up to the next minute.
    assert _mod.fmt_dur(119.9) == "2m"
    assert _mod.fmt_dur(119.6) == "2m"
    # A zero seconds suffix is omitted, including when it rounds away.
    assert _mod.fmt_dur(60.4) == "1m"
    assert _mod.fmt_dur(180.4) == "3m"
    # None and sub-minute behavior is unchanged.
    assert _mod.fmt_dur(None) == "—"
    assert _mod.fmt_dur(59.9) == "59.9s"


def test_regressions_table_skips_steps_with_missing_durations():
    """An unmeasured step duration is unknown, not zero.

    A missing current duration must not read as an improvement against a
    measured baseline, nor a missing baseline duration as a regression.
    A measured zero still compares, and the one-second noise threshold is
    unchanged.
    """
    def job(steps: list[dict]) -> dict:
        return {"name": "tests", "conclusion": "success", "duration_s": 100.0,
                "started_at": _ts(0), "completed_at": _ts(100), "steps": steps}

    current = _timings([job([
        {"name": "cur-unmeasured"},                     # duration_s absent
        {"name": "bl-unmeasured", "duration_s": 45.0},
        {"name": "real-zero", "duration_s": 0.0},
        {"name": "noise", "duration_s": 30.4},
    ])])
    baseline = _timings([job([
        {"name": "cur-unmeasured", "duration_s": 30.0},
        {"name": "bl-unmeasured", "duration_s": None},  # duration_s None
        {"name": "real-zero", "duration_s": 8.0},
        {"name": "noise", "duration_s": 30.0},
    ])])
    html = _mod._regressions(current, baseline)

    # Unknown durations are excluded, not reported as a -30.0s improvement
    # or a +45.0s regression.
    assert "cur-unmeasured" not in html
    assert "bl-unmeasured" not in html
    # A measured zero is a real measurement and still compares.
    assert "real-zero" in html
    assert '<span class="tag fast">-8.0s</span>' in html
    # The one-second threshold still filters sub-second noise.
    assert "noise" not in html


def test_step_details_summary_dash_when_duration_missing():
    """An unmeasured current job (absent or None duration_s) shows an em dash,
    not 0.0s or a delta against a measured 10 s baseline; a real measured 0.0s
    stays comparable. Per-step rows are kept in every case."""
    def with_step(job: dict, step_dur: float) -> dict:
        return {**job, "steps": [{
            "name": "run", "number": 1, "status": "completed", "conclusion": "success",
            "started_at": _ts(0), "completed_at": _ts(step_dur), "duration_s": step_dur,
        }]}

    baseline = _timings([with_step(_job("tests", 10.0), 4.0)])

    # (label, has_key, value): key removed entirely, key present but None, real 0.0.
    for label, has_key, value in [("absent", False, None), ("none", True, None), ("zero", True, 0.0)]:
        cur_job = with_step(_job("tests", 10.0), 5.0)
        if has_key:
            cur_job["duration_s"] = value
        else:
            del cur_job["duration_s"]

        html = _mod._step_details(_timings([cur_job]), baseline)
        summary = html.split("<summary>", 1)[1].split("</summary>", 1)[0]

        if value is None:
            assert "—" in summary, label
            assert "0.0s" not in summary, label
            assert "-10.0s" not in summary, label
            assert "-100.0%" not in summary, label
        else:
            assert "0.0s" in summary, label
            assert "-10.0s (-100.0%)" in summary, label
        # Per-step table is unaffected by the job-level duration.
        assert "<td>run</td>" in html, label
        assert '<td class="num">5.0s</td>' in html, label
        assert '<td class="num">4.0s</td>' in html, label
        assert "+1.0s (+25.0%)" in html, label


def test_unmeasured_duration_counts_as_no_baseline():
    """Missing/None duration_s on either side is no_baseline, not a speed change."""
    cur = _timings([
        _job("measured", 60.0),    # measured on both sides -> unchanged
        _job("cur-null", 90.0),    # current None -> no_baseline (was "faster")
        _job("bl-null", 60.0),     # baseline None -> no_baseline (was "slower")
        _job("cur-absent", 90.0),  # current key absent -> no_baseline (was "faster")
        _job("bl-absent", 60.0),   # baseline key absent -> no_baseline (was "slower")
        _job("both-null", 90.0),   # both None -> no_baseline (was "unchanged")
        _job("cur-zero", 0.0),     # measured 0.0 vs 30 -> faster (zero is comparable)
        _job("bl-zero", 30.0),     # 30 vs measured 0.0 -> slower
        _job("zero-both", 0.0),    # measured 0.0 vs 0.0 -> unchanged
    ])
    cur["jobs"][1]["duration_s"] = None
    cur["jobs"][3].pop("duration_s")
    cur["jobs"][5]["duration_s"] = None

    bl = _timings([
        _job("measured", 60.0),
        _job("cur-null", 60.0),
        _job("bl-null", 90.0),
        _job("cur-absent", 60.0),
        _job("bl-absent", 90.0),
        _job("both-null", 90.0),
        _job("cur-zero", 30.0),
        _job("bl-zero", 0.0),
        _job("zero-both", 0.0),
    ])
    bl["jobs"][2]["duration_s"] = None
    bl["jobs"][4].pop("duration_s")
    bl["jobs"][5]["duration_s"] = None

    stats = _mod.compute_stats(cur, bl)
    assert stats["no_baseline"] == 5
    assert stats["unchanged"] == 2
    assert stats["faster"] == 1
    assert stats["slower"] == 1
    # Total compute still treats an unmeasured job as 0 seconds.
    assert stats["compute"] == 210.0
    assert stats["bl_compute"] == 210.0


def test_detail_omits_unmeasured_durations_and_keeps_measured_zero():
    # A job with no measured duration on either side (key absent or None)
    # must not produce a delta; a measured 0.0 is a real duration and does.
    cur = _timings([
        _job("baseline-absent", 120.0),
        _job("baseline-none", 110.0, start_s=10.0),
        _job("current-absent", 90.0, start_s=20.0),
        _job("current-none", 80.0, start_s=30.0),
        _job("zero-current", 0.0, start_s=40.0),
        _job("zero-baseline", 40.0, start_s=50.0),
    ])
    bl = _timings([
        _job("baseline-absent", 0.0),
        _job("baseline-none", 30.0, start_s=10.0),
        _job("current-absent", 60.0, start_s=20.0),
        _job("current-none", 70.0, start_s=30.0),
        _job("zero-current", 30.0, start_s=40.0),
        _job("zero-baseline", 0.0, start_s=50.0),
    ])
    del bl["jobs"][0]["duration_s"]      # baseline: duration_s absent
    bl["jobs"][1]["duration_s"] = None   # baseline: duration_s None
    del cur["jobs"][2]["duration_s"]     # current: duration_s absent
    cur["jobs"][3]["duration_s"] = None  # current: duration_s None
    result = _result(_mod.generate_review_status(cur, bl))
    assert result["detail"] == "- zero-baseline: +40.0s\n- zero-current: -30.0s"


def _gantt_bar_geometry(html: str) -> list[tuple[float, float]]:
    """(left, width) in percent of every gantt bar, in render order."""
    return [(float(left), float(width)) for left, width in re.findall(
        r'class="gantt-bar[^"]*" style="left:([\d.]+)%;width:([\d.]+)%"', html)]


def test_gantt_axis_scales_to_aligned_baseline_end():
    """The axis covers every bar, aligned baseline bars included.

    A baseline bar starts at its current job's start and keeps its real
    duration, so it can end after the last current completion: with a
    current early job 0-20 s, a late job 15-20 s and its 20 s baseline,
    the aligned bar ends at 35 s. An axis scaled to the current 20 s end
    let it overflow to 175%.
    """
    current = _timings([_job("early", 20.0), _job("late", 5.0, start_s=15.0)])
    baseline = _timings([_job("early", 20.0), _job("late", 20.0, start_s=15.0)])
    html = _mod._gantt_bars(current, baseline)

    bars = _gantt_bar_geometry(html)
    assert len(bars) == 4  # early + late, one baseline and one current bar each
    for left, width in bars:
        assert left + width <= 100.0 + 1e-6, (left, width)

    # Durations and start offsets stay real on the 35 s axis: the late job
    # starts at 15/35, its 20 s baseline bar ends at the axis end and its
    # 5 s current bar at 20/35.
    assert ('<div class="gantt-bar baseline" style="left:42.86%;width:57.14%" '
            'title="baseline: 20.0s">') in html
    assert ('<div class="gantt-bar current" style="left:42.86%;width:14.29%" '
            'title="late: 5.0s — -15.0s (-75.0%)">') in html
    assert '<span class="gantt-tick" style="left:100.0%">35s</span>' in html


def test_gantt_axis_ignores_unmatched_and_skipped_baseline_jobs():
    """Unmatched and skipped baseline jobs draw no bar, so they don't scale the axis."""
    current = _timings([_job("only", 20.0)])
    baseline = _timings([
        _job("only", 20.0),
        _job("unmatched", 600.0),
        _job("skipped-base", 900.0, conclusion="skipped"),
    ])
    html = _mod._gantt_bars(current, baseline)

    # The axis is 20 s: the matched baseline bar spans it exactly, with no
    # headroom from the 600 s unmatched or 900 s skipped baseline.
    assert ('<div class="gantt-bar baseline" style="left:0.00%;width:100.00%" '
            'title="baseline: 20.0s">') in html
    assert '<span class="gantt-tick" style="left:100.0%">20s</span>' in html
