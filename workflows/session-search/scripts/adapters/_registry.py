#!/usr/bin/env python3
"""
_registry.py — Adapter registry for Book Dragon session search.

Maps source labels to adapter instances. When adding a new AI source:
  1. Create an adapter module in this directory (use _base.py as the interface).
  2. Import it here and add an entry to REGISTRY.
  3. Run: python workflows/session-search/scripts/index.py --rebuild
"""

from .claude_code import ClaudeCodeAdapter
from .codex import CodexAdapter
from .cowork import CoworkAdapter
from .gemini_cli import GeminiCliAdapter

# Registry: source label → adapter instance. Book Dragon supports Claude and
# Codex; gemini-cli stays for the Antigravity CLI stub, which shares it. The
# copilot, cursor, cline and opencode adapters were retired to
# workflows/session-search/archived/; their sessions already archived stay
# searchable, since index.py rebuilds from data/archive, not from adapters.
REGISTRY: dict = {
    'claude-code':  ClaudeCodeAdapter(),
    'cowork':       CoworkAdapter(),
    'codex':        CodexAdapter(),
    'gemini-cli':   GeminiCliAdapter(),
}


def get_adapter(source_label: str):
    """Return the adapter for a given source label, or None if not registered."""
    return REGISTRY.get(source_label)


def all_adapters() -> list:
    """Return all registered adapter instances."""
    return list(REGISTRY.values())
