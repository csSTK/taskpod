# Factory packages

Each directory here is a factory package (`factory.json`, optionally `factory.sh`), copied into the
runner image at `/usr/local/lib/taskpod/factories/<name>/`. See [docs/factories.md](../../docs/factories.md).

- `example`: plan, implement, review in three sessions. Ships in `taskpod-runner`; enable it with
  `factories: {example: {}}` and `git.repoPipelines: {"owner/name": example}`.
