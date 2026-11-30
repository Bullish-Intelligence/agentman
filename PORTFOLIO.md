You need to see what an agent did, which tools ran, and what a crash left behind. agentman is a command-line tool for typed agents. It records every model call and tool call in a durable PostgreSQL journal, so you can inspect a run after the process exits. When a run fails, agentman refuses to replay a side effect it cannot verify.

## Highlights

- Each turn gets one run identity, and the journal stores model events, snapshots, messages, and supported file edits, even after the client exits.
- Agents are YAML specifications with typed output, and the client validates the output in your own Python environment.
- A resume command is gated by policy, so agentman never silently replays an unresolved side effect after a crash.
- You can cancel by run id, thread, or workspace, and a client disconnect cancels the run too.
- The pipe command with the each option runs one independent turn per line of standard input.

## Who it is for

Developers and operators who run agents on real work and need an audit trail they can inspect and recover from.
