"""The harness executor: run one turn on Claude Code, Codex, or Pi.

See ADR 0003. The daemon starts the host program with an argv list and no shell,
waits for it, and records the final message like any other turn.
"""

from agentman.harness.hosts import HOSTS, HarnessHosts, HostStatus, agent_instructions
from agentman.harness.plan import HarnessPlan, HarnessRefused, plan_harness
from agentman.harness.runner import HarnessFailure, HarnessOutcome, execute_harness, host_prompt, recorded_argv

__all__ = [
    "HOSTS",
    "HarnessFailure",
    "HarnessHosts",
    "HarnessOutcome",
    "HarnessPlan",
    "HarnessRefused",
    "HostStatus",
    "agent_instructions",
    "execute_harness",
    "host_prompt",
    "plan_harness",
    "recorded_argv",
]
