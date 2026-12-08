"""CI runs the suite in two parallel jobs: the fast lane and the slow lane (browser + CPU-budget tests)."""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _collect(marker: str) -> list[str]:
    out = subprocess.run([sys.executable, "-m", "pytest", "--collect-only", "-q", "-o", "addopts=", "-p", "no:cacheprovider",
                          "-p", "no:xdist", "-m", marker, "tests/test_round8_dyn.py", "tests/test_fix10_trends.py",
                          "tests/test_r10_trends.py"],
                         cwd=ROOT, capture_output=True, text=True, env={**os.environ, "DIARY_TEST_LANE": ""})
    return [line for line in out.stdout.splitlines() if "::" in line]


def test_slow_lane_holds_browser_and_cpu_budget_tests_and_fast_lane_none_of_them():
    slow, fast = _collect("slow_lane"), _collect("not slow_lane")
    assert any("test_round8_dyn.py" in t for t in slow)                       # CPU budget
    assert sum("test_fix10_trends.py" in t for t in slow) >= 5                 # browser layout
    assert sum("test_r10_trends.py" in t for t in slow) >= 3
    assert not set(slow) & set(fast)
    assert any("test_fix10_trends.py" in t for t in fast)                     # non-browser tests stay fast


def test_browser_helper_fails_loudly_in_the_fast_lane(monkeypatch):
    from tests.test_fix10_trends import _browser
    monkeypatch.setenv("DIARY_TEST_LANE", "fast")
    with pytest.raises(pytest.fail.Exception, match="fast CI lane"):
        _browser(None, 390)


def test_ci_runs_both_lanes_in_parallel_jobs():
    ci = (ROOT / ".github/workflows/ci.yml").read_text()
    assert '-m "not slow_lane"' in ci and "-m slow_lane" in ci
    assert "DIARY_TEST_LANE: fast" in ci and "DIARY_REQUIRE_BROWSER" in ci
    assert "needs:" not in ci.split("jobs:", 1)[1]                            # no job waits for the other
