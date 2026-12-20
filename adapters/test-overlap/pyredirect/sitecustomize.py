"""Loaded from PYTHONPATH inside a test-overlap mutant worker.

A worker symlinks every file but the mutated one back to the real tree. Code that calls
Path(__file__).resolve() and puts the real tree on sys.path would import the unmutated
module. TEST_OVERLAP_REDIRECT maps each real source path to the worker's mutated copy, and
the source loader reads the copy instead.
"""
import json
import os

_raw = os.environ.get("TEST_OVERLAP_REDIRECT")
if _raw:
    import importlib.machinery as _machinery

    _map = json.loads(_raw)
    _get_data = _machinery.SourceFileLoader.get_data
    _path_stats = _machinery.SourceFileLoader.path_stats

    def _redirected_get_data(self, path):
        return _get_data(self, _map.get(path, path))

    def _redirected_path_stats(self, path):
        return _path_stats(self, _map.get(path, path))

    _machinery.SourceFileLoader.get_data = _redirected_get_data
    _machinery.SourceFileLoader.path_stats = _redirected_path_stats
