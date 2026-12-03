"""Allowlisted ACP executables and names exposed by the bridge."""
from dataclasses import dataclass


@dataclass(frozen=True)
class Provider:
    label: str
    kind: str
    launchers: tuple[str, ...]
    args: tuple[str, ...]
    agent_name: str


PROVIDERS = {
    'antigravity': Provider('Antigravity', 'agy', ('agy', *(f'agy{i}' for i in range(2, 8))),
                            ('acp',), 'Antigravity ACP Server'),
    'droid': Provider('Factory Droid', 'droid', ('droid', 'droid-alt-acp'),
                      ('exec', '--output-format', 'acp'), '@factory/cli'),
    'claude': Provider('Claude', 'claude', ('claude-agent-acp',), (), '@agentclientprotocol/claude-agent-acp'),
}
LAUNCHERS = {name: key for key, provider in PROVIDERS.items() for name in provider.launchers}
LABELS = {key: f'Coordinador externo · {provider.label} (ACP)' for key, provider in PROVIDERS.items()}


def public_profile(name):
    return {'droid-alt-acp': 'droid-alt', 'claude-agent-acp': 'claude'}.get(name, name)


def valid_profile(backend, profile):
    return (isinstance(backend, str) and backend in PROVIDERS
            and any(profile == public_profile(name) for name in PROVIDERS[backend].launchers))
