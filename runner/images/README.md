# Toolchain images

Ready-made sandbox images on top of `taskpod-runner`, published with every release as
`ghcr.io/csstk/taskpod-runner-<name>:<version>`. Use one for all tasks (`image.runner`) or per
repository (`sandbox.repoImages`). Each needs its package registry in `egress.extraHosts`.

| Image | Adds | `egress.extraHosts` |
| --- | --- | --- |
| `taskpod-runner-node` | Node.js 26 LTS, npm, corepack (pnpm, yarn) | `registry.npmjs.org` |
| `taskpod-runner-python` | Python 3.12 with venv and pip, uv | `pypi.org`, `files.pythonhosted.org` |
| `taskpod-runner-jvm` | OpenJDK 21, Maven | `repo.maven.apache.org` (plus `services.gradle.org`, `plugins.gradle.org` for Gradle wrappers) |
| `taskpod-runner-go` | Go 1.27 | `proxy.golang.org`, `sum.golang.org` |

For anything else, build your own image `FROM ghcr.io/csstk/taskpod-runner:<version>` and keep
the user `runner` (uid 10001) and `/entrypoint.sh`; or install per repository with a
`.taskpod/setup.sh` (README, "Per-repository setup").
