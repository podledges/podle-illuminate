"""Output registry."""

from __future__ import annotations

from podle.outputs.base import Output
from podle.outputs.preview import PreviewOutput

OUTPUTS: dict[str, type[Output]] = {
    PreviewOutput.name: PreviewOutput,
}

# Planned, not built yet: they need the Phase 0 protocol work.
PLANNED = ("lconnect", "wireless")
