# bitwig-preset-forge

Zero-GUI, pure-stdlib Python binary compiler and inspector for **Bitwig Studio 6 `.bwpreset`** files.

Build valid Bitwig Studio 6 presets programmatically in under 5 ms with **zero external dependencies** (Python 3.10+ standard library only):

- **`bw-build-vst3`** — Compile any VST3 plugin state (`json`, `raw`, or `juce-base64`) into a Bitwig Studio 6.1.x `.bwpreset` with embedded `plugin-states/<uuid>.vstpreset` and optional Bitwig Remote Controls.
- **`bw-build-kit`** — Generate GM-mapped Bitwig Studio 6 `Drum Machine` `.bwpreset` kits from WAV, AIFF, or FLAC one-shots with per-pad gain, pitch, decay, pan, optional sample staging/trimming, and optional baked Post-FX `EQ-5`.
- **`bw-inspect-preset`** — Inspect `.bwpreset` container headers, metadata maps, Nitro binary AST structure, Drum Machine pads, and embedded ZIP `.vstpreset` chunks (including one-shot state extraction).

---

## Bitwig Studio 6 `.bwpreset` Binary Format Overview

A Bitwig Studio 6 `.bwpreset` file is a 4-section binary container:

```text
+----------------------------------------------------------------------+
| 1. ASCII Header (42 bytes)                                           |
|    BtWg0003000200c6<body_offset:08x>00000000<zip_offset:08x>00       |
+----------------------------------------------------------------------+
| 2. Metadata Map ("meta") + 5001-byte space/newline padding           |
|    Key-value pairs: device_id, device_name, device_type, creator,    |
|    preset_category, tags, comment, referenced_device_ids, ...        |
+----------------------------------------------------------------------+
| 3. Nitro Binary AST (starts at body_offset)                          |
|    Root Preset object (cid=0x0561) wrapping either:                  |
|      - VST3 Device (cid=0x0728) + Remote Controls (cid=0x077D)       |
|      - Native Device (cid=0x0040), e.g. Drum Machine + Samplers      |
|    Strings: big-endian u32 length (ASCII) or 0x80000000|len UTF-16BE |
+----------------------------------------------------------------------+
| 4. Optional Appended ZIP Archive (starts at zip_offset, if > 0)      |
|    plugin-states/<uuid>.vstpreset containing Steinberg VST3 header:  |
|      - Magic: "VST3" + uint32(1) + 32-char ASCII class UID           |
|      - int64 list_offset                                             |
|      - Comp chunk (plugin component state + optional JUCEPrivateData)|
|      - Cont chunk (optional controller state)                        |
|      - Footer: "List" + uint32(2) + "Comp"(off,sz) + "Cont"(off,sz)  |
+----------------------------------------------------------------------+
```

---

## Installation

```bash
pip install -e .
```

For development and running the test suite:

```bash
pip install -e ".[dev]"
pytest -v
```

---

## CLI Usage

### 1. Compile a VST3 `.bwpreset` (`bw-build-vst3`)

**Vital-format JSON synth preset:**

```bash
bw-build-vst3 \
  --state my_lead.vital \
  --out "Bright Lead.bwpreset" \
  --plugin-preset vital \
  --name "Bright Lead" \
  --author "YourName" \
  --category "Lead" \
  --tags "lead bright synth" \
  --verify
```

**Any JUCE VST3 synth or effect (derive UID from 4-char vendor & plugin codes):**

```bash
bw-build-vst3 \
  --state patch.json \
  --out "Warm Sub.bwpreset" \
  --juce-ids Demo:Syn1 \
  --plugin-name "DemoSynth" \
  --plugin-vendor "Demo Audio" \
  --state-format json \
  --juce-trailer \
  --remote-control CUTOFF=CONTENTS/PID0 \
  --remote-control RESO=CONTENTS/PID1 \
  --verify
```

**Any VST3 Audio FX with raw binary state or base64-encoded JUCE state:**

```bash
bw-build-vst3 \
  --state reverb_state.bin \
  --out "Hall Reverb.bwpreset" \
  --plugin-uid 0123456789ABCDEF0123456789ABCDEF \
  --plugin-name "HallVerb" \
  --plugin-vendor "DSP Lab" \
  --fx \
  --state-format raw \
  --category "Reverb"
```

### 2. Build a GM Drum Machine `.bwpreset` (`bw-build-kit`)

```bash
bw-build-kit \
  --name "Punchy House Kit" \
  --out "Punchy House Kit.bwpreset" \
  --kick ./samples/kick.wav --kick-gain 1.5 \
  --rim ./samples/rim.wav \
  --snare ./samples/snare.wav --snare-pitch -1.0 \
  --clap ./samples/clap.wav \
  --chhat ./samples/chhat.wav --chhat-pan -0.2 \
  --ohat ./samples/ohat.wav --ohat-decay-ms 320 \
  --crash ./samples/crash.wav \
  --pad 45=./samples/low_tom.wav:0.0:-2.0:250:LowTom \
  --sample-dir ./staged_kit_samples \
  --trim-silence \
  --bake-eq5 --post-eq-hpf-hz 28 --post-eq-low-db 1.5 --post-eq-air-db 2.0
```

Supported one-shot audio formats (all parsed with pure Python stdlib): `.wav`, `.aif`/`.aiff`/`.aifc`, `.flac`.

### 3. Inspect a `.bwpreset` & Extract VST3 State (`bw-inspect-preset`)

```bash
# Human-readable summary
bw-inspect-preset "Bright Lead.bwpreset"

# Full JSON report
bw-inspect-preset "Punchy House Kit.bwpreset" --json

# Extract the embedded VST3 component state payload
bw-inspect-preset "Bright Lead.bwpreset" --extract-state recovered_state.json
```

---

## Python API Examples

### Compile a VST3 preset from a Python dict

```python
from bitwig_preset_forge import (
    build_vst3_bwpreset,
    extract_vstpreset_state,
    juce_vst3_uid,
    verify_vst3_bwpreset,
)

uid = juce_vst3_uid("Demo", "Syn1")
result = build_vst3_bwpreset(
    state={"preset_name": "Deep Bass", "settings": {"cutoff": 0.35, "drive": 0.4}},
    out_path="Deep Bass.bwpreset",
    plugin_uid=uid,
    plugin_name="DemoSynth",
    plugin_vendor="Demo Audio",
    author="YourName",
    category="Bass",
    state_format="json",
    juce_trailer=True,
    remote_controls=[("CUTOFF", "CONTENTS/PID0"), ("DRIVE", "CONTENTS/PID1")],
)

print(verify_vst3_bwpreset(result["path"]))
raw_state = extract_vstpreset_state(result["path"])
```

### Build a Drum Machine kit programmatically

```python
from bitwig_preset_forge import build_drum_machine_bwpreset, inspect_bwpreset

kit = build_drum_machine_bwpreset(
    kit_name="Minimal Electro Kit",
    out_path="Minimal Electro Kit.bwpreset",
    pad_entries=[
        {"note": 36, "role": "kick", "label": "Kick", "path": "kick.wav", "gain_db": 1.0},
        {"note": 38, "role": "snare", "label": "Snare", "path": "snare.wav", "decay_ms": 220},
        {"note": 42, "role": "chhat", "label": "Closed Hat", "path": "hat.wav", "pan": -0.15},
    ],
    sample_dir="./kit_samples",
    trim_silence=True,
    post_eq_cfg={"hpf_hz": 30.0, "low_db": 1.0, "air_db": 1.5},
    bake_eq5=True,
)

report = inspect_bwpreset(kit["path"])
print(report["device"]["drum_pads"])
```

---

## Disclaimer

This is an independent clean-room interoperability project and is not affiliated with, sponsored by, or endorsed by Bitwig GmbH or Steinberg Media Technologies GmbH. VST3 is a registered trademark of Steinberg Media Technologies GmbH; all other product names and trademarks are the property of their respective owners.

## License

MIT License — see [LICENSE](LICENSE).

---

## Part of the NOVA Open-Source Suite

This repository is part of the modular [**NOVA Open-Source Suite**](https://github.com/calebhat/nova-suite) — [browse all `nova-suite` repositories on GitHub](https://github.com/calebhat?tab=repositories&q=topic:nova-suite).
