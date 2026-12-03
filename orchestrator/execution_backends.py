"""Execution protocols supported by the existing bridge."""
from .acp_backends import PROVIDERS

ACP = frozenset(PROVIDERS)
STRUCTURED = ACP | {'codex'}
BACKENDS = STRUCTURED | {'herdr', 'control'}


def initialize_executors(adapter, journal, bindings):
    kinds = {binding.backend for binding in bindings}
    if 'codex' in kinds:
        from .native_executor import NativeExecutor
        adapter.native = NativeExecutor(journal)
    if kinds & ACP:
        from .acp_executor import AcpExecutor,managed_connection
        adapter.acp = AcpExecutor(journal,connect=managed_connection(getattr(adapter,"db",None)))


def executor_target(adapter, binding):
    if binding.backend == 'codex':
        return adapter.native, binding.native_endpoint
    if binding.backend in ACP:
        return adapter.acp, binding.agy_launcher or binding.acp_launcher
    raise ValueError('Backend estructurado no admitido')
