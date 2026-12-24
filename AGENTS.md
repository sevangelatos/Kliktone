- Run tests with plain `pytest` from the repo root; no flags or environment
  setup are needed. The root conftest pins all test scratch outside the repo,
  and the suite deletes its own temp dirs at session end.
- Create temporary files only via `tempfile` or `tmp_path`. Never hand-make
  scratch directories in the tree.
- `.shutterbox-tmp` and `.Shutterbox` beside the repo are working fallbacks
  (scratch and app settings), not leftover clutter — leave them alone.