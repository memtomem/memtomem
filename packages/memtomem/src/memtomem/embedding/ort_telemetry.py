"""Turn ONNX Runtime's process-global telemetry off before session creation (#2664)."""

from __future__ import annotations

import os

_FALSY_VALUES = frozenset({"", "0", "false", "no", "off"})


def _telemetry_opt_out_enabled() -> bool:
    """Return True unless ``ORT_DISABLE_TELEMETRY`` was explicitly set falsy."""
    raw = os.environ.get("ORT_DISABLE_TELEMETRY")
    if raw is None:
        return True
    return raw.strip().casefold() not in _FALSY_VALUES


def disable_ort_telemetry() -> None:
    """Disable ONNX Runtime telemetry events before creating an ``InferenceSession``.

    ``memtomem/__init__.py`` sets ``ORT_DISABLE_TELEMETRY=1`` on import, which
    covers Linux and macOS builds of ONNX Runtime 1.29+. Calling
    ``onnxruntime.disable_telemetry_events()`` also covers Windows builds (which
    ignore the environment variable and emit ETW / TraceLogging events) and host
    processes that initialized ``onnxruntime`` before importing ``memtomem``.

    An explicit falsy ``ORT_DISABLE_TELEMETRY`` (such as ``0`` or ``false``) in
    the environment is respected so an explicit opt-in is not overridden.
    No-ops cleanly when ``onnxruntime`` is not installed.
    """
    if not _telemetry_opt_out_enabled():
        return
    try:
        import onnxruntime
    except ImportError:
        return
    disable = getattr(onnxruntime, "disable_telemetry_events", None)
    if callable(disable):
        disable()
