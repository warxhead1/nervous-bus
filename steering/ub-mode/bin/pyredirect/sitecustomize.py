"""Loaded from PYTHONPATH inside a mutant worker run by `ub-gate mutate`.

A worker under target/mutation-workers/run-*/worker-* symlinks every file but the mutated one
back to the real tree. Code that calls Path(__file__).resolve() and puts the real tree on
sys.path would import the unmutated module. Here the source loader reads the worker's own
copy whenever it holds a regular file at the same relative path.
"""
import os
from pathlib import Path


def _worker_home(cwd):
    for cand in [cwd, *cwd.parents]:
        if cand.name.startswith("worker-") and cand.parent.name.startswith("run-") \
                and cand.parent.parent.name == "mutation-workers" and cand.parent.parent.parent.name == "target":
            return cand
    return None


_worker = _worker_home(Path.cwd())
if _worker:
    import importlib.machinery as _machinery

    _project = _worker.parents[3]
    _worker = str(_worker)
    _roots = tuple({str(_project) + os.sep, os.path.realpath(_project) + os.sep})
    _skip = os.path.join(os.path.realpath(_project), "target", "mutation-workers")

    def _mutant(path):
        if not isinstance(path, str) or path.startswith(_worker) or path.startswith(_skip):
            return path
        for root in _roots:
            if path.startswith(root):
                copy = os.path.join(_worker, path[len(root):])
                if os.path.isfile(copy) and not os.path.islink(copy):
                    return copy
        return path

    _get_data = _machinery.SourceFileLoader.get_data
    _path_stats = _machinery.SourceFileLoader.path_stats
    _machinery.SourceFileLoader.get_data = lambda self, path: _get_data(self, _mutant(path))
    _machinery.SourceFileLoader.path_stats = lambda self, path: _path_stats(self, _mutant(path))
