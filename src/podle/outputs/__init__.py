"""Output registry."""

from __future__ import annotations

from podle.outputs.base import Output
from podle.outputs.leddmx import LedDmxOutput
from podle.outputs.preview import PreviewOutput
from podle.outputs.wireless import WirelessOutput

OUTPUTS: dict[str, type] = {
    PreviewOutput.name: PreviewOutput,
    WirelessOutput.name: WirelessOutput,
}

# Planned, not built yet.
PLANNED = ("lconnect",)

__all__ = ["OUTPUTS", "PLANNED", "LedDmxOutput", "Output", "PreviewOutput", "WirelessOutput"]
