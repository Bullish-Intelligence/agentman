# Source evidence and verification

## Dependency and layout

- The compatible local siteman source is revision `f492c42` in the adjacent `../siteman` checkout.
- The only remote tag is `v0.1.0` at `d4d762e`; it predates the hidden consumer layout.
- The compatible local module sets Hugo content, assets, static files, layouts, themes, output, and cache paths relative to `.siteman/`.
- The locked consumer environment provides Hugo `0.165.0+extended`; siteman's default theme requires extended Hugo `0.158.0` or newer.
- `siteman-root` resolves to the repository root. `siteman-publish-dir` resolves to `.siteman/public`.
- `siteman-hugo config --format json` reports `.siteman` as its working directory and `.siteman/.cache/` as its cache.

## Project behavior

- CLI commands and options come from `src/agentman/cli.py`; installed help was checked for the top-level command, `send`, `pipe`, and `serve`.
- Configuration keys and precedence come from `packages/agentman-client/src/agentman/config.py` and `docs/reference.md`.
- Request shapes and compatibility come from `packages/agentman-client/src/agentman/protocol.py` and `docs/reference.md`.
- Daemon and runtime ownership come from `src/agentman/daemon.py`, `src/agentman/runtime.py`, and `src/agentman/recovery.py`.
- Existing docs and tests distinguish implemented behavior from operational gaps and proposals.

## Verification

- `devenv shell -- hugo version` reports extended Hugo `0.165.0`.
- Effective configuration reports `.siteman/` working, `.siteman/public/` output, and `.siteman/.cache/` cache.
- `devenv shell -- siteman-check` passes Markdown lint, Vale, Hugo build, and internal link checking at the default origin base URL.
- `devenv shell -- siteman-build --baseURL https://bullish-intelligence.github.io/agentman/` builds the project-subpath site.
- A local HTML path and fragment check validates all 20 generated HTML pages beneath `/agentman/`.
- Browser screenshot tools are not installed in this environment.
- A full first turn was not run because it requires configured PostgreSQL credentials, daemon config, and a working model provider.

## Open dependency and hosting items

- `devenv.yaml` imports `../siteman` because no compatible remote tag exists.
- The local path input works in this workspace but is absent from an isolated Testee checkout. `testee verify` stops at devenv evaluation because `siteman/module/devenv.nix` is unavailable there.
- No GitHub Pages workflow or host configuration existed. Do not add a deployment workflow until the compatible siteman module is available to a fresh build.
- The site uses a root origin for local `siteman-check`; deployment must pass the base URL supplied by the hosting platform.
