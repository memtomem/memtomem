"""Synthetic code citation verifier fixture for Axis 4 symbol citation lookup."""

from __future__ import annotations


class CodeVerifier:
    """Verify cited file paths and live symbols against a synthetic worktree."""

    def verify_symbol_reference(self, rel_path: str, symbol_name: str) -> bool:
        return bool(rel_path and symbol_name)
