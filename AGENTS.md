- Run tests with plain `pytest` from the repo root; no flags or environment
  setup are needed. The root conftest pins all test scratch outside the repo,
  and the suite deletes its own temp dirs at session end.
- Create temporary files only via `tempfile` or `tmp_path`. Never hand-make
  scratch directories in the tree.
- `.shutterbox-tmp` and `.Shutterbox` beside the repo are working fallbacks
  (scratch and app settings), not leftover clutter — leave them alone.
- Commit a test only when it pins durable behavior: a public/API contract, a
  bug regression, or an invariant. Do not commit tests that are flaky
  (timing/render dependent), expensive to run, or brittle — ones asserting
  exact pixels, layout positions, or internal call sequences instead of
  behavior through the public API.
- Scratch tests — bug repros, environment probes, appearance checks,
  dev-tool harnesses — go in `.scratch-tests/` at the repo root: gitignored,
  never collected by plain `pytest`; run one with
  `pytest .scratch-tests/test_x.py`. Delete them when the task ends, unless
  they harden into a contract test worth committing.