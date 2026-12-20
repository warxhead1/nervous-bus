# gate-receipt

Lets CI skip a job when the same tree already passed the local gate on this box.
Agents run the gate CI would run, on the same machine, so CI rerunning it on the
push to the trunk doubles the work. See `skills/gate-receipt/SKILL.md` for usage.

- Store: `$GATE_RECEIPT_STORE` or `~/.cache/gate-receipts/<repo>/<suite>/<tree>.json`.
  The runners are user units with `HOME=/home/eric` and no filesystem hardening, so
  they read the same store.
- Key: `git rev-parse HEAD^{tree}`. A squash merge has the PR head's tree.
- Tests: `python3 -m unittest discover -s adapters/gate-receipt -p 'test_*.py'`.
