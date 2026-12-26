"""pytest plugin loaded by the buildtrace shim: each test's time, and which repo functions it was seen in.

One JSON line per pytest process goes to $BUILDTRACE_TESTS_DIR (see claude-hook-fast internal/buildtrace/tests.go).
A sampling thread looks at the main thread's stack 50 times a second and notes the repo functions on it, so
`seen` is evidence of what ran, weighted towards what takes time. It misses quick functions; it never guesses.
Stdlib only, any Python from 3.8. Every fault here is swallowed: a test run must not fail over its own record.
"""
import json
import os
import sys
import threading
import time

LIST_ALL, LIST_MS = 200, 5.0
PERIOD = 0.02


class Lens:
    def __init__(self, config):
        self.root = str(getattr(config, "rootpath", None) or config.rootdir)
        self.start, self.t0 = time.time(), time.perf_counter()
        self.ms, self.bad, self.order, self.seen = {}, {}, [], {}
        self.now, self.main, self.live = None, threading.main_thread().ident, True
        self.names = {}                      # code object -> "file:function", or None outside the repo
        threading.Thread(target=self.sample, name="bt-testlens", daemon=True).start()

    def label(self, code):
        if code not in self.names:
            f = code.co_filename
            inside = f.startswith(self.root + os.sep) and "site-packages" not in f and "/.venv/" not in f
            base = os.path.basename(f)
            test = base.startswith("test_") or base.endswith("_test.py") or base == "conftest.py"
            self.names[code] = (os.path.relpath(f, self.root) + ":" + code.co_name) if inside and not test else None
        return self.names[code]

    def sample(self):
        while self.live:
            time.sleep(PERIOD)
            test = self.now
            if test is None:
                continue
            try:
                frame = sys._current_frames().get(self.main)
                while frame is not None:
                    name = self.label(frame.f_code)
                    if name:
                        hits = self.seen.setdefault(test, {})
                        hits[name] = hits.get(name, 0) + 1
                    frame = frame.f_back
            except Exception:
                return

    def pytest_runtest_logstart(self, nodeid, location):
        self.now = nodeid

    def pytest_runtest_logfinish(self, nodeid, location):
        self.now = None

    def pytest_runtest_logreport(self, report):
        try:
            if report.nodeid not in self.ms:
                self.order.append(report.nodeid)
            self.ms[report.nodeid] = self.ms.get(report.nodeid, 0.0) + report.duration * 1000
            if report.outcome != "passed" and self.bad.get(report.nodeid) != "FAIL":
                self.bad[report.nodeid] = "FAIL" if report.outcome == "failed" else "ign"
        except Exception:
            pass

    def pytest_sessionfinish(self, session, exitstatus):
        self.live = False
        try:
            self.save(int(exitstatus))
        except Exception:
            pass

    def save(self, code):
        where = os.environ.get("BUILDTRACE_TESTS_DIR")
        if not where or not self.order:
            return
        t = os.times()
        run = {"v": 1, "run": os.environ.get("BUILDTRACE_RUN", ""), "lang": "python", "unit": os.path.basename(self.root),
               "start": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.start)), "args": sys.argv[1:][:12],
               "cwd": os.getcwd(), "root": self.root, "wall_s": round(time.perf_counter() - self.t0, 3),
               "cpu_s": round(sum(t[:4]), 3), "exit": code, "n": len(self.order), "fast_n": 0, "fast_ms": 0.0,
               "tests": [], "seen": {k: sorted(v, key=v.get, reverse=True)[:12] for k, v in self.seen.items()}}
        for n in self.order:
            ms, status = round(self.ms[n], 3), self.bad.get(n, "ok")
            if len(self.order) > LIST_ALL and ms < LIST_MS and status != "FAIL":
                run["fast_n"] += 1
                run["fast_ms"] = round(run["fast_ms"] + ms, 3)
            else:
                run["tests"].append([n, ms, status])
        os.makedirs(where, exist_ok=True)
        line = (json.dumps(run, separators=(",", ":")) + "\n").encode()
        fd = os.open(os.path.join(where, time.strftime("tests-%Y-%m-%d.jsonl", time.gmtime())),
                     os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)


def pytest_configure(config):
    # Under pytest-xdist the workers run the tests and each writes its own line. The controller only relays.
    if getattr(config.option, "numprocesses", None) or getattr(config.option, "tx", None):
        if not hasattr(config, "workerinput"):
            return
    try:
        config.pluginmanager.register(Lens(config), "bt-testlens-run")
    except Exception:
        pass
