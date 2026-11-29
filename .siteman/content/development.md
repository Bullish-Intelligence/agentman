---
title: "Development"
description: "Set up the repository, run checks, and preserve the client/server boundary."
weight: 50
draft: false
---

Run project commands from the repository root through devenv. This checkout uses Python 3.13 or newer and a uv workspace.

The devenv module imports public `Bullish-Intelligence/siteman` at tag `v0.2.2`. The committed `devenv.lock` pins the source commit.

## Publish the documentation site

From the repository root, create or refresh the managed workflow:

```sh
devenv shell -- siteman-init --deploy=github-pages
```

The command creates or refreshes the managed workflow and configures the repository Pages source as **GitHub Actions**. It requires an authenticated GitHub CLI session with permission to change Pages settings. The workflow uses `GITHUB_TOKEN` to fetch the pinned public module.

The workflow runs `siteman-check`, builds with GitHub Pages' base URL, and uploads `.siteman/public/`. If init detects edits to the managed workflow, it keeps your file and writes a `.siteman-new` sidecar. Review that file before you use `--force` to restore the template.

## Set up the environment

```sh
devenv shell
uv sync --all-extras
```

Keep `uv.lock` and `devenv.lock` in version control. Update a lock in the same change as the input that requires it.

## Run repository checks

```sh
devenv shell -- uv run ruff check src tests packages
devenv shell -- uv run ruff format --check src tests packages
devenv shell -- uv run ty check src packages/agentman-client/src
devenv shell -- uv run pytest
devenv shell -- uv run python tests/support/lint_imports.py
devenv shell -- siteman-check
```

The default pytest run is hermetic. Integration tests require `AGENTMAN_RUN_INTEGRATION=1` and an explicit `AGENTMAN_TEST_DATABASE_URL`.

## Keep the package boundary

`packages/agentman-client/` and `structured_agents` must not import a server module or package. The daemon receives JSON Schema, not repository Python output types. Keep PostgreSQL access in the daemon.

The canonical run id is the DBOS workflow id, pydantic-ai run id, harness run id, and `agentman.run.id`. Do not add an id translation table. Do not serialize turns behind a daemon-wide lock or queue.

## Documentation changes

Edit the authored site pages in `.siteman/content/`. Preview them with:

```sh
devenv shell -- siteman-serve
```

Update the detailed source document under `docs/` when behavior changes. `siteman-check` builds the site and checks its Markdown and internal links. The [contributor guide](https://github.com/Bullish-Intelligence/agentman/blob/main/docs/development.md) defines package, migration, and release rules.
