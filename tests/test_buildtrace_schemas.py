"""Schema tests for bus.build.run.v1 and bus.build.summary.v1 (adapters/buildtrace).

The fixtures are real buildtrace output with host paths and session ids scrubbed.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

REPO = Path(__file__).resolve().parents[1]
FIXTURES = REPO / "adapters" / "buildtrace" / "fixtures"


def envelope(channel: str, data: dict) -> dict:
    return {"specversion": "1.0", "id": "01JTEST0000000000000000000", "source": "/buildtrace",
            "type": channel, "datacontenttype": "application/json", "time": "2026-12-20T04:13:00Z",
            "data": data}


def validator(channel: str) -> Draft202012Validator:
    schema = json.loads((REPO / "schemas" / f"{channel}.json").read_text())
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


RUN = json.loads((FIXTURES / "run.json").read_text())
SUMMARY = json.loads((FIXTURES / "summary.json").read_text())


def test_run_fixture_validates():
    validator("bus.build.run.v1").validate(envelope("bus.build.run.v1", RUN))


def test_summary_fixture_validates():
    validator("bus.build.summary.v1").validate(envelope("bus.build.summary.v1", SUMMARY))


def test_run_without_git_or_cache_validates():
    run = copy.deepcopy(RUN)
    run.pop("git")
    run.pop("cache")
    validator("bus.build.run.v1").validate(envelope("bus.build.run.v1", run))


@pytest.mark.parametrize("mutate", [
    lambda r: r.pop("wall_s"),
    lambda r: r.pop("who"),
    lambda r: r.update(v=2),
    lambda r: r.update(id="not-an-id"),
    lambda r: r.update(signal="TERM"),
    lambda r: r["git"].pop("canonical"),
    lambda r: r.update(argv=["x"] * 30),
])
def test_run_drift_fails(mutate):
    run = copy.deepcopy(RUN)
    mutate(run)
    assert list(validator("bus.build.run.v1").iter_errors(envelope("bus.build.run.v1", run)))


def test_summary_missing_totals_fails():
    s = copy.deepcopy(SUMMARY)
    s.pop("top_level_runs")
    assert list(validator("bus.build.summary.v1").iter_errors(envelope("bus.build.summary.v1", s)))


def test_events_fit_the_default_byte_guard():
    # nervous publish-batch refuses envelopes over 16384 bytes by default.
    assert len(json.dumps(envelope("bus.build.run.v1", RUN))) < 16384
    assert len(json.dumps(envelope("bus.build.summary.v1", SUMMARY))) < 16384
