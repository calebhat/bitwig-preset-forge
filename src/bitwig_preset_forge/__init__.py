"""bitwig-preset-forge: Pure-stdlib Bitwig Studio 6 .bwpreset binary compiler & inspector."""

from __future__ import annotations

from .drum_kit import (
    DRUM_MACHINE_UUID,
    EQ5_UUID,
    GM_SLOTS,
    SAMPLER_UUID,
    PadSpec,
    build_drum_machine_bwpreset,
    build_drum_machine_bwpreset_bytes,
    inspect_audio_file,
)
from .inspect import extract_vstpreset_state, inspect_bwpreset, inspect_bwpreset_bytes
from .nitro import NitroNode, NitroRef, NitroWriter, verify_bwpreset_bytes
from .vst3_preset import (
    build_remote_controls_bytes,
    build_steinberg_vstpreset_bytes,
    build_vst3_bwpreset,
    build_vst3_bwpreset_bytes,
    juce_vst3_uid,
    verify_vst3_bwpreset,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "DRUM_MACHINE_UUID",
    "EQ5_UUID",
    "GM_SLOTS",
    "SAMPLER_UUID",
    "NitroNode",
    "NitroRef",
    "NitroWriter",
    "PadSpec",
    "build_drum_machine_bwpreset",
    "build_drum_machine_bwpreset_bytes",
    "build_remote_controls_bytes",
    "build_steinberg_vstpreset_bytes",
    "build_vst3_bwpreset",
    "build_vst3_bwpreset_bytes",
    "extract_vstpreset_state",
    "inspect_audio_file",
    "inspect_bwpreset",
    "inspect_bwpreset_bytes",
    "juce_vst3_uid",
    "verify_bwpreset_bytes",
    "verify_vst3_bwpreset",
]
