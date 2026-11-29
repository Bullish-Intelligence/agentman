# Documentation site plan

## Readers and tasks

- Operators install the tools, configure the daemon, migrate the database, and start service.
- Users define typed agents, run turns, inspect threads, and cancel runs.
- Integrators select model providers, use the client API, and read the socket protocol.
- Contributors trace runtime boundaries, recovery rules, and repository checks.

## Page map

- Home: explain the durable typed-agent CLI and route readers by task.
- Quickstart: enter devenv, start Postgres, configure the daemon, migrate, serve, and run a first turn.
- Guides: configure agents, use threads, pipe input, fan out work, and cancel runs.
- Reference: CLI, configuration, model strings, agent specs, exit codes, and socket API.
- Concepts: architecture, record boundaries, persistence, recovery, and known limits.
- Development: repository layout, checks, integration setup, and contribution workflow.
- Troubleshooting: map common failures to checks and fixes.

## Source evidence

- `README.md` defines the product summary, supported workflow, package split, and verification commands.
- `docs/getting-started.md`, `docs/reference.md`, `docs/architecture.md`, and `docs/persistence-and-recovery.md` hold the current operational and design details.
- `docs/overview.md` and `docs/roadmap.md` distinguish implemented behavior from pending acceptance and proposals.
- `src/agentman/cli.py` defines the public CLI and option behavior.
- `packages/agentman-client/src/agentman/config.py` defines config paths, keys, precedence, and validation.
- `packages/agentman-client/src/agentman/protocol.py` defines public request and response models.
- `src/agentman/daemon.py`, `src/agentman/runtime.py`, and `src/agentman/recovery.py` define daemon ownership, turns, and recovery.
- Tests under `tests/` and `packages/agentman-client/tests/` cover CLI, protocol, runtime, recovery, and package boundaries.
- `devenv.nix`, `devenv.yaml`, `pyproject.toml`, and both package metadata files define development, service, and package requirements.

## Scope and uncertainty

- Keep the existing `docs/` set as the detailed repository reference. The site provides task-first guides and links to those canonical documents.
- Do not present proposed detached jobs or machine deployment work as shipped behavior.
- Hosting is not configured in this repository. The siteman module currently comes from the adjacent siteman checkout because its published tag lacks hidden-layout support.
- Verify the installed Hugo version, effective paths, output links, and check task before finalizing.
