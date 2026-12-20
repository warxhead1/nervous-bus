"""pytest plugin for test-overlap: one coverage context per test, and each phase's outcome and time.

Loaded with `-p testoverlap_pytest`. TEST_OVERLAP_CONTEXTS=1 switches coverage.py's context to
the test's node id. TEST_OVERLAP_OUTCOMES=<path> appends one JSON line per phase to that file.
"""
import json
import os


def _cov():
    if os.environ.get("TEST_OVERLAP_CONTEXTS") != "1":
        return None
    try:
        import coverage
    except ImportError:
        return None
    return coverage.Coverage.current()


def pytest_runtest_setup(item):
    os.environ["TEST_OVERLAP_CTX"] = item.nodeid
    c = _cov()
    if c:
        c.switch_context(item.nodeid)


def pytest_runtest_teardown(item):
    c = _cov()
    if c:
        c.switch_context(item.nodeid)


_ROOT = None


def pytest_configure(config):
    global _ROOT
    _ROOT = str(config.rootpath)


def pytest_runtest_logreport(report):
    path = os.environ.get("TEST_OVERLAP_OUTCOMES")
    if not path:
        return
    fs, line = report.location[0], report.location[1]
    rec = {"nodeid": report.nodeid, "when": report.when, "outcome": report.outcome,
           "seconds": round(report.duration, 4),
           "def": f"{os.path.join(_ROOT, fs) if _ROOT else fs}:{(line or 0) + 1}"}
    with open(path, "a") as fh:
        fh.write(json.dumps(rec) + "\n")


def pytest_sessionfinish(session):
    c = _cov()
    if c:
        c.switch_context("")
