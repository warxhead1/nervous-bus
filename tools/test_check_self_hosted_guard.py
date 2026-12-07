import contextlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path

try:
    import yaml  # noqa: F401  runner-guard.yml runs the guard itself first, which fails without it
except ImportError:
    raise unittest.SkipTest("PyYAML is not installed")

spec = importlib.util.spec_from_file_location("guard", Path(__file__).with_name("check_self_hosted_guard.py"))
guard = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guard)

WF = """name: x
on:
  {trigger}
jobs:
  hosted:
    runs-on: ubuntu-latest
  ours:
{cond}    runs-on: [self-hosted, linux]
    steps:
      - run: make
"""
REPO_WORKFLOWS = sorted((Path(__file__).resolve().parents[1] / ".github" / "workflows").glob("*.y*ml"))
COND = "    if: github.event_name != 'pull_request' || github.event.pull_request.head.repo.full_name == github.repository\n"


class Guard(unittest.TestCase):
    def test_unguarded_self_hosted_job_on_pull_request_is_reported(self):
        self.assertEqual(len(guard.problems(WF.format(trigger="pull_request:", cond=""))), 1)

    def test_guarded_job_passes(self):
        self.assertEqual(guard.problems(WF.format(trigger="pull_request:", cond=COND)), [])

    def test_no_pull_request_trigger_passes(self):
        self.assertEqual(guard.problems(WF.format(trigger="workflow_dispatch:", cond="")), [])

    def test_pull_request_target_fails_even_with_the_condition(self):
        self.assertEqual(len(guard.problems(WF.format(trigger="pull_request_target:", cond=COND))), 1)

    def test_other_spellings_of_a_fork_trigger_and_our_runner_are_reported(self):
        job = "jobs:\n  ours:  # note\n    runs-on: [self-hosted]\n"
        block = "jobs:\n  ours:\n    runs-on:\n      - self-hosted\n      - linux\n"
        for name, text in {
            "inline triggers": "on: [push, pull_request]\n" + job,
            "list of triggers": "on:\n  - push\n  - pull_request\n" + job,
            "runs-on as a block list": "on:\n  pull_request:\n" + block,
        }.items():
            with self.subTest(name):
                self.assertEqual(len(guard.problems(text)), 1)

    def test_comments_and_quotes_do_not_hide_a_fork_job(self):
        job = "  ours:\n    runs-on: [self-hosted]\n"
        for name, text in {
            "comment on jobs": "on:\n  pull_request:\njobs: # note\n" + job,
            "quoted trigger key": 'on:\n  "pull_request":\njobs:\n' + job,
            "quoted trigger item": 'on:\n  - "pull_request"\njobs:\n' + job,
            "condition only in a step": "on: pull_request\njobs:\n" + job
                                        + "    steps:\n      - if: " + guard.GUARD + "\n        run: make\n",
        }.items():
            with self.subTest(name):
                self.assertEqual(len(guard.problems(text)), 1)

    def test_a_called_workflow_needs_the_condition_too(self):
        job = "jobs:\n  call:\n    uses: ./.github/workflows/other.yml\n"
        guarded = job + "    if: " + guard.GUARD + "\n"
        self.assertEqual(len(guard.problems("on: pull_request\n" + job)), 1)
        self.assertEqual(len(guard.problems("on: pull_request_target\n" + guarded)), 1)
        self.assertEqual(guard.problems("on: pull_request\n" + guarded), [])
        self.assertEqual(guard.problems("on: push\n" + job), [])

    def test_the_condition_must_be_required_not_just_mentioned(self):
        job = 'on: pull_request\njobs:\n  ours:\n    runs-on: [self-hosted]\n    if: "{}"\n'
        either = guard.UNLESS_PULL_REQUEST
        for condition in (f"always() || {guard.GUARD}", f"!({guard.GUARD})", f"!({either})",
                          f"a && ({either}) || b", f"always() || ({either})", "a && b", f"'{guard.GUARD}'",
                          f"{guard.GUARD} && x || y", f"x == '&& {guard.GUARD} &&'"):
            with self.subTest(condition):
                self.assertEqual(len(guard.problems(job.format(condition))), 1)
        for condition in (guard.GUARD, either, f"({either})", f"github.actor != 'a && b' && ({either})",
                          f"${{{{ a && {guard.GUARD} }}}}", f"(a || b) && ({either})"):
            with self.subTest(condition):
                self.assertEqual(guard.problems(job.format(condition)), [])

    def test_other_fork_triggers_need_the_repository_check_itself(self):
        job = "jobs:\n  ours:\n    runs-on: [self-hosted]\n"
        for trigger in ("pull_request_review", "issue_comment", "workflow_run"):
            with self.subTest(trigger):
                head = f"on: [push, {trigger}]\n" + job
                self.assertEqual(len(guard.problems(head)), 1)
                self.assertEqual(len(guard.problems(head + f"    if: {guard.UNLESS_PULL_REQUEST}\n")), 1)
                self.assertEqual(guard.problems(head + f"    if: {guard.GUARD}\n"), [])

    def test_a_trigger_name_counts_in_any_letter_case(self):
        job = "jobs:\n  ours:\n    runs-on: [self-hosted]\n"
        for on in ("Pull_Request", "[push, PULL_REQUEST]", "\n  Issue_Comment:"):
            with self.subTest(on):
                self.assertEqual(len(guard.problems(f"on: {on}\n" + job)), 1)
        guarded = job + f"    if: {guard.GUARD}\n"
        self.assertEqual(len(guard.problems("on: Pull_Request_Target\n" + guarded)), 1)

    def test_this_repo_is_clean(self):
        self.assertTrue(REPO_WORKFLOWS)
        for p in REPO_WORKFLOWS:
            self.assertEqual(guard.problems(p.read_text(encoding="utf-8")), [], p.name)


HOSTED_FAULTS = {
    "plain": "    runs-on: ubuntu-latest\n",
    "quoted": "    runs-on: 'ubuntu-22.04'\n",
    "inline list": "    runs-on: [macos-14]\n",
    "block list": "    runs-on:\n      - windows-latest\n    steps: []\n",
    "block list at the key's indent": "    runs-on:\n    - ubuntu-latest\n    steps: []\n",
    "mixed with ours": "    runs-on: [self-hosted, ubuntu-latest]\n",
    "matrix expression": "    runs-on: ${{ matrix.os }}\n",
    "expression naming ours": "    runs-on: ${{ vars.X || 'self-hosted' }}\n",
    "ours beside a matrix label": '    runs-on: [self-hosted, "${{ matrix.os }}"]\n',
    "runner group": "    runs-on:\n      group: larger\n",
    "group named like our label": "    runs-on:\n      group: self-hosted\n",
    "label that only contains ours": "    runs-on: not-self-hosted\n",
    "comment naming ours": "    runs-on: ubuntu-latest  # not self-hosted\n",
}
OURS = {
    "inline list": "    runs-on: [self-hosted, linux]\n    steps:\n      - run: echo ubuntu-latest\n",
    "block list": "    runs-on:\n      - self-hosted\n      - linux\n    steps: []\n",
    "group with our label": "    runs-on:\n      group: g\n      labels: [self-hosted]\n",
    "a script that mentions a hosted runner":
        "    runs-on: [self-hosted]\n    steps:\n      - run: |\n          runs-on: ubuntu-latest\n",
}


class SelfHostedOnly(unittest.TestCase):
    def test_each_planted_hosted_runner_is_reported(self):
        for name, job in HOSTED_FAULTS.items():
            with self.subTest(name):
                self.assertEqual(len(guard.not_self_hosted("jobs:\n  j:\n" + job)), 1)

    def test_our_runner_passes(self):
        for name, job in OURS.items():
            with self.subTest(name):
                self.assertEqual(guard.not_self_hosted("jobs:\n  j:\n" + job), [])

    def test_the_command_fails_on_a_planted_workflow(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "x.yml").write_text("on:\n  push:\njobs:\n  j:\n    runs-on: ubuntu-latest\n")
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertEqual(guard.main(["guard", d]), 1)
        self.assertIn("x.yml: j: runs-on", out.getvalue())

    def test_the_command_fails_when_it_finds_no_workflow(self):
        with tempfile.TemporaryDirectory() as d:
            for root in (d, d + "/missing"):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(guard.main(["guard", root]), 1, root)

    def test_this_repo_has_only_our_runners(self):
        self.assertTrue(REPO_WORKFLOWS)
        for p in REPO_WORKFLOWS:
            self.assertEqual(guard.not_self_hosted(p.read_text(encoding="utf-8")), [], p.name)


if __name__ == "__main__":
    unittest.main()
