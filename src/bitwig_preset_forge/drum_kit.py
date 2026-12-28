"""Pure-stdlib Bitwig Studio 6 GM-mapped Drum Machine `.bwpreset` generator.

Builds clean, zero-loop, one-shot Bitwig `Drum Machine` presets from explicit
WAV, AIFF/AIFC, or FLAC audio files (`Kick=36`, `Rim=37`, `Snare=38`, `Clap=39`,
`ClosedHat=42`, `OpenHat=46`, `Crash=49`, plus arbitrary MIDI pads `0..127`),
with per-pad gain (dB), pitch (semitones), decay (ms), pan, optional sample
staging directory, and optional baked Post-FX `EQ-5`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import uuid
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .nitro import (
    BW_HEADER_LENGTH,
    BW_META_PADDING,
    DEFAULT_APP_VERSION,
    DEFAULT_BRANCH,
    DEFAULT_REVISION_ID,
    DEFAULT_REVISION_NO,
    NitroNode,
    NitroRef,
    NitroWriter,
    build_bw_header,
    encode_meta_map,
    verify_bwpreset_bytes,
)

DRUM_MACHINE_UUID = "8ea97e45-0255-40fd-bc7e-94419741e9d1"
SAMPLER_UUID = "468bc14b-b2e7-45a1-9666-e83117fe404e"
EQ5_UUID = "227e2e3c-75d5-46f3-960d-8fb5529fe29f"

GM_SLOTS: tuple[tuple[str, int, str], ...] = (
    ("kick", 36, "Kick"),
    ("rim", 37, "Rim"),
    ("snare", 38, "Snare"),
    ("clap", 39, "Clap"),
    ("chhat", 42, "Closed Hat"),
    ("ohat", 46, "Open Hat"),
    ("crash", 49, "Crash"),
)


@dataclass
class PadSpec:
    note: int
    role: str
    label: str
    source_path: Path
    final_path: Path
    gain_db: float = 0.0
    pitch_st: float = 0.0
    decay_ms: float | None = None
    pan: float = 0.0
    sample_rate: int = 48000
    channels: int = 2
    duration_sec: float = 0.5
    trimmed_leading_ms: float = 0.0
    file_size: int = 0
    md5_bytes: bytes = b"\x00" * 16


def slugify(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.strip().lower()).strip("-")
    return s or "custom-kit"


def sanitize_kit_name(name: str) -> str:
    raw = (name or "").strip()
    if raw.lower().endswith(".bwpreset"):
        raw = raw[:-9].strip()
    clean = re.sub(r'[<>:"/\\|?*]+', "-", raw).strip(" .")
    if not clean:
        raise ValueError("Kit name must not be empty.")
    return clean


def _parse_ieee80_extended(raw10: bytes) -> float:
    """Decode an 80-bit big-endian IEEE 754 extended float (used for AIFF sample rates)."""
    expon, hi_mant, lo_mant = struct.unpack(">HII", raw10)
    sign = -1.0 if (expon & 0x8000) else 1.0
    expon &= 0x7FFF
    if expon == 0 and hi_mant == 0 and lo_mant == 0:
        return 0.0
    if expon == 0x7FFF:
        return float("inf") * sign
    mantissa = (hi_mant << 32) | lo_mant
    return sign * math.ldexp(float(mantissa), expon - 16383 - 63)


def _inspect_wav_riff(path: Path) -> tuple[int, int, float] | None:
    """Pure-stdlib RIFF/WAVE header parser (supports 8/16/24/32-bit PCM & IEEE float WAV)."""
    with open(path, "rb") as fh:
        head = fh.read(12)
        if len(head) < 12 or head[0:4] != b"RIFF" or head[8:12] != b"WAVE":
            return None
        channels = 0
        sample_rate = 0
        block_align = 0
        data_bytes = 0
        while True:
            chunk_hdr = fh.read(8)
            if len(chunk_hdr) < 8:
                break
            cid = chunk_hdr[0:4]
            csize = struct.unpack("<I", chunk_hdr[4:8])[0]
            if cid == b"fmt ":
                fmt_data = fh.read(csize)
                if len(fmt_data) >= 16:
                    _audio_fmt, channels, sample_rate, _byte_rate, block_align, _bits = struct.unpack("<HHIIHH", fmt_data[:16])
            elif cid == b"data":
                data_bytes = csize
                break
            else:
                fh.seek(csize, 1)
            if csize % 2 == 1:
                fh.seek(1, 1)
        if sample_rate > 0 and channels > 0 and block_align > 0 and data_bytes > 0:
            frames = data_bytes // block_align
            return max(8000, int(sample_rate)), max(1, min(2, int(channels))), max(0.005, float(frames) / float(sample_rate))
    return None


def _inspect_aiff(path: Path) -> tuple[int, int, float] | None:
    """Pure-stdlib AIFF/AIFC COMM chunk parser."""
    with open(path, "rb") as fh:
        head = fh.read(12)
        if len(head) < 12 or head[0:4] != b"FORM" or head[8:12] not in (b"AIFF", b"AIFC"):
            return None
        while True:
            chunk_hdr = fh.read(8)
            if len(chunk_hdr) < 8:
                break
            cid = chunk_hdr[0:4]
            csize = struct.unpack(">I", chunk_hdr[4:8])[0]
            if cid == b"COMM":
                comm = fh.read(min(csize, 18))
                if len(comm) >= 18:
                    channels = struct.unpack(">H", comm[0:2])[0]
                    num_frames = struct.unpack(">I", comm[2:6])[0]
                    sr = int(round(_parse_ieee80_extended(comm[8:18])))
                    if sr > 0 and channels > 0:
                        return max(8000, sr), max(1, min(2, int(channels))), max(0.005, float(num_frames) / float(sr))
                return None
            fh.seek(csize + (csize % 2), 1)
    return None


def _inspect_flac(path: Path) -> tuple[int, int, float] | None:
    """Pure-stdlib FLAC STREAMINFO metadata block parser."""
    with open(path, "rb") as fh:
        if fh.read(4) != b"fLaC":
            return None
        hdr = fh.read(4)
        if len(hdr) < 4:
            return None
        block_type = hdr[0] & 0x7F
        block_len = (hdr[1] << 16) | (hdr[2] << 8) | hdr[3]
        if block_type != 0 or block_len < 18:
            return None
        info = fh.read(18)
        if len(info) < 18:
            return None
        # Bytes 10..18 pack: sample_rate (20 bits), channels-1 (3 bits), bps-1 (5 bits), total_samples (36 bits)
        packed = int.from_bytes(info[10:18], "big")
        sr = (packed >> 44) & 0xFFFFF
        channels = ((packed >> 41) & 0x7) + 1
        total_samples = packed & 0xFFFFFFFFF
        if sr > 0 and channels > 0:
            dur = max(0.005, float(total_samples) / float(sr)) if total_samples > 0 else 0.5
            return max(8000, int(sr)), max(1, min(2, int(channels))), dur
    return None


def inspect_audio_file(path: Path) -> tuple[int, int, float]:
    """Return `(sample_rate, channels, duration_sec)` for WAV, AIFF/AIFC, or FLAC using pure stdlib."""
    if not path.exists() or not path.is_file():
        raise FileNotFoundError(f"Sample file not found: {path}")
    if path.stat().st_size < 44:
        raise ValueError(f"Sample file is empty or truncated (<44 bytes): {path}")

    ext = path.suffix.lower()
    if ext == ".wav":
        try:
            with wave.open(str(path), "rb") as wf:
                sr = max(8000, int(wf.getframerate()))
                ch = max(1, min(2, int(wf.getnchannels())))
                dur = max(0.005, float(wf.getnframes()) / float(sr))
                return sr, ch, dur
        except Exception:
            pass
        res = _inspect_wav_riff(path)
        if res is not None:
            return res
    elif ext in (".aif", ".aiff", ".aifc"):
        res = _inspect_aiff(path)
        if res is not None:
            return res
    elif ext == ".flac":
        res = _inspect_flac(path)
        if res is not None:
            return res
    else:
        for fn in (_inspect_wav_riff, _inspect_aiff, _inspect_flac):
            res = fn(path)
            if res is not None:
                return res

    # Optional ffprobe fallback if available on the host
    if shutil.which("ffprobe"):
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-select_streams",
                "a:0",
                "-show_entries",
                "stream=sample_rate,channels,duration",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            data = json.loads(proc.stdout)
            streams = data.get("streams") or []
            if streams:
                st = streams[0]
                sr = max(8000, int(st.get("sample_rate") or 48000))
                ch = max(1, min(2, int(st.get("channels") or 2)))
                dur = max(0.005, float(st.get("duration") or 0.5))
                return sr, ch, dur

    raise RuntimeError(f"Could not read audio header for {path}")


def _trim_pcm_wav_silence(
    src_path: Path,
    dst_path: Path,
    *,
    threshold_db: float = -42.0,
    min_trim_ms: float = 2.0,
    pre_roll_ms: float = 0.5,
) -> tuple[int, int, float, float] | None:
    """Pure-stdlib leading-silence trim for 16-bit PCM WAV files."""
    try:
        with wave.open(str(src_path), "rb") as wf:
            sampwidth = wf.getsampwidth()
            if sampwidth != 2:
                return None
            nch = wf.getnchannels()
            sr = wf.getframerate()
            nframes = wf.getnframes()
            raw = wf.readframes(nframes)
    except Exception:
        return None

    if nframes <= 0 or nch <= 0 or sr <= 0:
        return None

    thresh_int = int(round((10.0 ** (threshold_db / 20.0)) * 32767.0))
    frame_stride = nch * 2
    onset_frame = None
    for f_idx in range(nframes):
        base = f_idx * frame_stride
        for ch in range(nch):
            (sample,) = struct.unpack_from("<h", raw, base + ch * 2)
            if abs(sample) >= thresh_int:
                onset_frame = f_idx
                break
        if onset_frame is not None:
            break

    min_trim_frames = int(round((min_trim_ms / 1000.0) * sr))
    pre_roll_frames = int(round((pre_roll_ms / 1000.0) * sr))
    cut_frame = 0
    if onset_frame is not None and onset_frame > min_trim_frames:
        candidate = max(0, onset_frame - pre_roll_frames)
        if (nframes - candidate) >= max(32, int(0.005 * sr)):
            cut_frame = candidate

    trimmed_raw = raw[cut_frame * frame_stride :]
    out_frames = nframes - cut_frame
    trimmed_ms = round(1000.0 * float(cut_frame) / float(sr), 2)

    dst_path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(dst_path), "wb") as out_wf:
        out_wf.setnchannels(nch)
        out_wf.setsampwidth(2)
        out_wf.setframerate(sr)
        out_wf.writeframes(trimmed_raw)
    return sr, max(1, min(2, nch)), max(0.005, float(out_frames) / float(sr)), trimmed_ms


def stage_oneshot(
    src_path: Path,
    sample_dir: Path | None,
    note: int,
    role: str,
    *,
    dry_run: bool = False,
    trim_silence: bool = False,
) -> tuple[Path, int, int, float, float]:
    """Inspect a one-shot audio file and optionally stage (copy/trim) it into `sample_dir`."""
    sr, ch, dur = inspect_audio_file(src_path)
    if dry_run or sample_dir is None:
        return src_path, sr, ch, dur, 0.0

    stage_root = sample_dir.expanduser().resolve()
    stage_root.mkdir(parents=True, exist_ok=True)
    dst_path = (stage_root / f"{note:02d}_{role}{src_path.suffix.lower()}").resolve()

    if trim_silence and src_path.suffix.lower() == ".wav":
        trimmed = _trim_pcm_wav_silence(src_path, dst_path)
        if trimmed is not None:
            t_sr, t_ch, t_dur, t_ms = trimmed
            return dst_path, t_sr, t_ch, t_dur, t_ms

    if dst_path != src_path:
        if dst_path.exists():
            dst_path.chmod(0o644)
            dst_path.unlink()
        shutil.copy2(src_path, dst_path)
        dst_path.chmod(0o644)
    return dst_path, sr, ch, dur, 0.0


def hz_to_eq5_pitch(hz: float) -> float:
    """Bitwig EQ-5 internal frequency unit: MIDI pitch (`69 + 12 * log2(hz / 440)`)."""
    f = max(16.0, min(22000.0, float(hz)))
    return 69.0 + 12.0 * math.log2(f / 440.0)


def db_to_cubed_amp(db: float) -> float:
    """Bitwig raw volume/output curve: `10**(db / 60)` (`0 dB = 1.0`, `+6 dB = 1.258925`)."""
    if db <= -120.0:
        return 0.0
    return float(10.0 ** (float(db) / 60.0))


def _param_double(name: str, val: float) -> NitroNode:
    return NitroNode(0x85, [(0x02B9, 0x08, name), (0x0136, 0x07, float(val))])


def _param_bool(name: str, val: bool) -> NitroNode:
    return NitroNode(0x7F, [(0x02B9, 0x08, name), (0x012F, 0x05, bool(val))])


def _param_enum_u8(name: str, val: int, flag: bool = False) -> NitroNode:
    return NitroNode(0xF7, [(0x02B9, 0x08, name), (0x0273, 0x01, int(val)), (0x07D3, 0x05, bool(flag))])


def _param_enum_i16(name: str, val: int, flag: bool = False) -> NitroNode:
    return NitroNode(0xF7, [(0x02B9, 0x08, name), (0x0273, 0x02, int(val)), (0x07D3, 0x05, bool(flag))])


def _empty_chain_slot(slot_name: str, tail_code: int = 69) -> NitroNode:
    return NitroNode(
        0x24E,
        [
            (0x02B9, 0x08, slot_name),
            (
                0x08E1,
                0x09,
                NitroNode(
                    0x18F,
                    [
                        (0x02B9, 0x08, "Chain"),
                        (0x2AB8, 0x15, str(uuid.uuid4())),
                        (0x08DF, 0x08, ""),
                        (0x0349, 0x09, NitroNode(0x33, [(0x02B9, 0x08, ""), (0x0087, 0x12, [])])),
                        (0x0825, 0x0A, None),
                        (0x1381, 0x05, True),
                        (0x1505, 0x16, (0.0, 0.0, 0.0, 0.0)),
                        (0x353F, 0x08, ""),
                        (0x26DA, 0x01, 255),
                        (0x26DB, 0x01, 255),
                        (0x3A33, 0x01, tail_code),
                    ],
                ),
            ),
        ],
    )


def _build_eq5_device_node(
    *,
    hpf_hz: float | None = None,
    low_db: float = 0.0,
    low_hz: float = 95.0,
    mid_db: float = 0.0,
    mid_hz: float = 360.0,
    snap_db: float = 0.0,
    snap_hz: float = 2400.0,
    air_db: float = 0.0,
    air_hz: float = 9500.0,
) -> NitroNode:
    """Build a Bitwig native `EQ-5` (`0x40`) device node for Drum Machine Post-FX."""
    use_hpf = hpf_hz is not None and float(hpf_hz) > 18.0
    b1_type = 5 if use_hpf else 11
    b1_freq = hz_to_eq5_pitch(float(hpf_hz) if use_hpf else low_hz)
    b1_gain = 0.0 if use_hpf else float(low_db)

    contents_items = [
        _param_double("GAIN1", b1_gain),
        _param_double("FREQ1", b1_freq),
        _param_double("Q1", -0.1465805862031006),
        _param_enum_u8("TYPE1", b1_type, False),
        _param_bool("ENABLE1", True),
        _param_enum_u8("TYPE2", 11 if use_hpf and abs(low_db) > 0.01 else 3, False),
        _param_double("FREQ2", hz_to_eq5_pitch(low_hz if use_hpf else mid_hz)),
        _param_double("GAIN2", float(low_db if use_hpf else mid_db)),
        _param_double("Q2", -0.150581),
        _param_enum_u8("TYPE3", 3, False),
        _param_double("FREQ3", hz_to_eq5_pitch(mid_hz if use_hpf else 1200.0)),
        _param_double("GAIN3", float(mid_db if use_hpf else 0.0)),
        _param_double("Q3", -0.150581),
        _param_enum_u8("TYPE4", 3, False),
        _param_enum_u8("TYPE5", 12, False),
        _param_double("FREQ4", hz_to_eq5_pitch(snap_hz)),
        _param_double("GAIN4", float(snap_db)),
        _param_double("Q4", -0.150581),
        _param_double("FREQ5", hz_to_eq5_pitch(air_hz)),
        _param_double("GAIN5", float(air_db)),
        _param_double("Q5", -0.150581),
        _param_bool("ENABLE2", True),
        _param_bool("ENABLE3", True),
        _param_bool("ENABLE4", True),
        _param_bool("ENABLE5", True),
        _param_double("OUTPUT_GAIN", 0.0),
        _param_double("GLOBAL_AMOUNT", 1.0),
        _param_double("GLOBAL_SHIFT", 0.0),
        _param_enum_u8("SPECTRUM_SELECTOR", 3, False),
    ]

    return NitroNode(
        0x40,
        [
            (0x02B9, 0x08, ""),
            (0x12DE, 0x08, ""),
            (0x009A, 0x08, "EQ-5"),
            (0x1559, 0x08, ""),
            (0x009B, 0x08, "Bitwig"),
            (0x009C, 0x08, "EQ"),
            (0x009E, 0x08, ""),
            (0x009F, 0x08, ""),
            (0x00A1, 0x08, ""),
            (0x00A2, 0x08, ""),
            (0x00A3, 0x05, True),
            (0x3550, 0x01, 1),
            (0x009D, 0x01, 0),
            (0x137E, 0x05, True),
            (0x18F5, 0x09, NitroNode(0x75F, [(0x02B9, 0x08, "MODULATORS"), (0x1A46, 0x12, [])])),
            (0x1A85, 0x09, NitroNode(0x77D, [(0x1A7E, 0x12, [])])),
            (
                0x1B75,
                0x09,
                NitroNode(
                    0x7B1,
                    [(0x1B72, 0x08, "Gain"), (0x1B73, 0x01, 0), (0x1B74, 0x05, False), (0x37BA, 0x01, 255)],
                ),
            ),
            (0x3A3C, 0x12, []),
            (0x17CD, 0x0A, None),
            (0x1945, 0x12, []),
            (0x1A8C, 0x05, True),
            (0x1A8D, 0x05, False),
            (0x1AA9, 0x05, False),
            (0x0CFE, 0x08, ""),
            (0x0099, 0x15, EQ5_UUID),
            (
                0x00A4,
                0x09,
                NitroNode(
                    0xD3,
                    [
                        (0x02B9, 0x08, "CONTENTS"),
                        (0x020C, 0x12, contents_items),
                        (0x2BAE, 0x01, 0),
                        (0x2BAF, 0x01, 11),
                        (0x2BB0, 0x01, 2),
                    ],
                ),
            ),
        ],
    )


def _build_pad_sampler_node(
    pad: PadSpec,
    *,
    vel_sens_db: float,
    hostname: str,
    machine_uuid: str,
    author: str,
    sample_file_nodes_out: list[NitroNode],
) -> NitroNode:
    """Build a Bitwig 6 one-shot Drum Sampler (`0x40`) node for a single DrumPad."""
    file_name = pad.final_path.name
    zone_gain_db = pad.gain_db - 6.0 if pad.gain_db > 6.0 else 0.0

    has_custom_decay = pad.decay_ms is not None and pad.decay_ms > 0.0
    if has_custom_decay:
        decay_sec = max(0.010, float(pad.decay_ms) / 1000.0)
        play_stop_sec = min(pad.duration_sec, decay_sec)
        log_hold = -3.0
        log_decay = max(-3.0, min(1.0, math.log10(decay_sec)))
        log_release = log_decay
        sustain_lvl = 0.0
        fade_out = 0.45
    else:
        play_stop_sec = pad.duration_sec
        log_hold = max(-3.0, min(1.0, math.log10(max(0.020, pad.duration_sec))))
        log_decay = max(-2.0, min(1.0, math.log10(max(0.250, pad.duration_sec))))
        log_release = max(-0.7, min(1.0, math.log10(max(0.450, pad.duration_sec))))
        sustain_lvl = 1.0
        fade_out = 0.27144176165949063

    sample_4a9 = NitroNode(0x4A9, [])
    sample_4a6 = NitroNode(
        0x4A6,
        [
            (0x0512, 0x08, file_name),
            (0x0D3A, 0x08, ""),
            (0x0CD4, 0x08, ""),
            (
                0x0D3B,
                0x09,
                NitroNode(
                    0x2A,
                    [
                        (0x0038, 0x08, hostname),
                        (0x04CD, 0x08, machine_uuid),
                        (0x003A, 0x08, author),
                        (0x003B, 0x08, str(pad.final_path)),
                    ],
                ),
            ),
            (0x0015, 0x09, NitroNode(0x2B4, [(0x0C5B, 0x12, [])])),
            (0x0513, 0x09, NitroNode(0x1E2, [(0x0016, 0x0D, pad.md5_bytes)])),
            (0x0017, 0x03, int(pad.file_size)),
            (0x129C, 0x12, [NitroRef(1, sample_4a9)]),
        ],
    )
    sample_4a9.fields = [
        (0x129F, 0x08, file_name),
        (0x129E, 0x09, sample_4a6),
        (0x0FB8, 0x08, ""),
        (0x0094, 0x03, int(pad.sample_rate)),
        (0x0095, 0x07, float(pad.duration_sec)),
        (0x0096, 0x01, int(pad.channels)),
        (0x08BD, 0x05, False),
        (0x08BE, 0x07, 0.0),
        (0x08BF, 0x07, 0.0),
        (0x08C0, 0x01, 255),
        (0x08C1, 0x07, 0.0),
        (0x299F, 0x05, False),
    ]
    sample_file_nodes_out.append(sample_4a6)

    sample_212 = NitroNode(
        0x212,
        [
            (0x02B9, 0x08, "SAMPLE"),
            (
                0x074C,
                0x09,
                NitroNode(
                    0x210,
                    [
                        (0x02B9, 0x08, "SAMPLE"),
                        (
                            0x4112,
                            0x09,
                            NitroNode(
                                0x15EB,
                                [
                                    (0x0748, 0x09, sample_4a9),
                                    (0x4113, 0x07, 0.0),
                                    (0x4114, 0x0A, None),
                                    (0x4115, 0x0A, None),
                                ],
                            ),
                        ),
                        (0x075B, 0x07, 0.0),
                        (0x075C, 0x01, 60),
                        (0x075D, 0x07, 0.0),
                        (0x3EC5, 0x07, 60.0),
                        (0x40CB, 0x05, False),
                        (0x40CC, 0x05, False),
                        (0x09E6, 0x07, float(zone_gain_db)),
                        (0x075E, 0x07, 0.0),
                        (0x075F, 0x07, float(play_stop_sec)),
                        (0x0760, 0x07, 0.0),
                        (0x0761, 0x07, float(pad.duration_sec)),
                        (0x0762, 0x07, 0.0),
                        (0x0763, 0x01, 0),
                        (0x4358, 0x01, 0),
                        (0x0764, 0x05, False),
                        (0x276D, 0x07, 0.0),
                        (0x42F6, 0x07, -1.0),
                    ],
                ),
            ),
            (0x17CE, 0x0A, None),
            (0x26A6, 0x05, True),
            (0x41A5, 0x05, False),
            (0x41A6, 0x05, False),
            (0x42F8, 0x05, False),
            (0x42BF, 0x05, False),
        ],
    )

    # One-shot drum SAMPLE_PLAYER (0x42e0=1 Free envelope; 0x4196=False pitch keytrack off)
    sample_player = NitroNode(
        0x1622,
        [
            (0x02B9, 0x08, "SAMPLE_PLAYER"),
            (0x4194, 0x01, 0),
            (0x42E0, 0x01, 1),
            (0x42E1, 0x05, False),
            (0x42E2, 0x05, False),
            (0x4195, 0x01, 0),
            (0x4196, 0x05, False),
            (0x4197, 0x05, False),
            (0x4198, 0x01, 0),
            (0x4207, 0x05, False),
            (0x4199, 0x02, 64),
            (0x419B, 0x01, 1),
            (0x419C, 0x05, False),
            (0x419D, 0x05, False),
            (0x419E, 0x05, False),
            (0x419F, 0x01, 0),
            (0x4209, 0x05, True),
            (0x41A0, 0x01, 1),
            (0x41A1, 0x01, 0),
            (0x41A2, 0x05, False),
            (0x43C4, 0x05, False),
            (0x41A3, 0x05, False),
            (0x42C8, 0x07, 0.0),
            (0x43C5, 0x05, False),
            (0x42FD, 0x05, False),
        ],
    )

    poly_node = NitroNode(
        0xD94,
        [
            (0x02B9, 0x08, "POLY"),
            (0x28FF, 0x01, 4),
            (0x2900, 0x01, 1),
            (0x2901, 0x05, True),
            (0x2902, 0x09, _param_double("GLIDE_TIME", 0.0)),
            (0x2903, 0x05, False),
            (0x2904, 0x05, True),
            (0x2905, 0x01, 10),
            (0x2906, 0x01, 2),
            (0x2907, 0x09, NitroNode(0x2FC, [(0x02B9, 0x08, "STACK_SPREAD"), (0x0E20, 0x12, [])])),
            (0x40D6, 0x01, 0),
        ],
    )

    sampler_contents = [
        sample_player,
        _param_double("TRANSPOSE", max(-36.0, min(36.0, float(pad.pitch_st)))),
        _empty_chain_slot("FX", tail_code=69),
        _param_double("OUTPUT", 1.0),
        _param_double("AMP_ATTACK_TIME", -3.0),
        _param_double("AMP_HOLD_TIME", log_hold),
        _param_double("AMP_DECAY_TIME", log_decay),
        _param_double("AMP_SUSTAIN_LEVEL", sustain_lvl),
        _param_double("AMP_RELEASE_TIME", log_release),
        _param_double("AMP_ATTACK_SHAPE", 0.0),
        _param_double("AMP_DECAY_SHAPE", 0.0),
        _param_double("AMP_RELEASE_SHAPE", 0.0),
        poly_node,
        sample_212,
        _param_double("VELOCITY_SENSITIVETY", max(0.0, min(60.0, float(vel_sens_db)))),
        NitroNode(0x2FC, [(0x02B9, 0x08, "AEG"), (0x0E20, 0x12, [])]),
        _param_enum_u8("FILTER_TYPE", 13, False),
        _param_double("FILT_FREQ", 135.0762319922975),
        _param_double("FILT_RESO", 0.0),
        _param_double("SAMPLE_START", 0.0),
        _param_double("LOOP_START", 0.0),
        _param_double("LOOP_LENGTH", 1.0),
        _empty_chain_slot("NOTE_FX", tail_code=69),
        _param_double("GAIN", 1.0),
        _param_double("PAN", max(-1.0, min(1.0, float(pad.pan)))),
        _param_double("FILTER_KEYTRACK", 0.0),
        _param_double("GRAIN_SIZE", -0.86965),
        _param_double("SELECT", 0.0),
        _param_double("SPEED", 1.0),
        NitroNode(0x2FC, [(0x02B9, 0x08, "ZONEPARAM_1"), (0x0E20, 0x12, [])]),
        NitroNode(0x2FC, [(0x02B9, 0x08, "ZONEPARAM_2"), (0x0E20, 0x12, [])]),
        NitroNode(0x2FC, [(0x02B9, 0x08, "ZONEPARAM_3"), (0x0E20, 0x12, [])]),
        _param_double("FORMANT", 0.0),
        _param_double("FADE_IN", 0.0),
        _param_double("FADE_OUT", fade_out),
        _param_double("PLAYHEAD_MOTION", 0.0),
        _empty_chain_slot("RELEASE_CHAIN", tail_code=85),
        _param_double("RELEASE_NOTE_LENGTH", 1.0),
        _param_enum_u8("RELEASE_VELOCITY_MODE", 0, False),
        _param_double("PHASEVOCODER_PARAMETER_1", 1.0),
        _param_double("CHARACTER_X", 0.0),
        _param_double("CHARACTER_Y", 0.0),
        _param_double("GRAIN_RATE", 0.6812412373755872),
        _param_double("GRAIN_ENVELOPE", 0.5),
        _param_enum_u8("GRAIN_SIZE_TIMEBASE", 6, False),
        _param_enum_u8("GRAIN_DENSITY_TIMEBASE", 18, False),
        _param_bool("GRAINS_SYNCED", False),
        NitroNode(0x189, [(0x02B9, 0x08, "GRAIN_REPEATS"), (0x0330, 0x01, 1)]),
        _param_double("PHASE_VOCODER_BEND", 0.0),
        _param_double("PHASE_VOCODER_PHASE_RANDOMIZATION", 1.0),
        _param_double("GRAIN_DENSITY", 1.0),
        _param_bool("GRAIN_APPLY_DENSITY", True),
        _param_double("FILTER_GAIN", 6.0),
        _param_double("SPECTRAL_ONSET_PROCESSING_THRESHOLD", 2.0),
        _param_double("QUANTIZATION_AMOUNT", 1.0),
        _param_double("CYCLES_PW", 0.0),
        _param_double("CYCLES_HARMONICS", 0.0),
        _param_double("CYCLES_FUNDAMENTAL", 0.0),
        _param_double("CYCLES_PM", 0.0),
        _param_double("CYCLES_PM_HARMONICS", 0.0),
        _param_bool("USE_GLOBAL_KEY", True),
        _param_enum_u8("KEY", 0, False),
        _param_enum_i16("SCALE", 2741, False),
    ]

    return NitroNode(
        0x40,
        [
            (0x02B9, 0x08, ""),
            (0x12DE, 0x08, pad.label),
            (0x009A, 0x08, "Sampler"),
            (0x1559, 0x08, ""),
            (0x009B, 0x08, "Bitwig"),
            (0x009C, 0x08, "Synth"),
            (0x009E, 0x08, ""),
            (0x009F, 0x08, ""),
            (0x00A1, 0x08, ""),
            (0x00A2, 0x08, ""),
            (0x00A3, 0x05, True),
            (0x3550, 0x01, 1),
            (0x009D, 0x01, 2),
            (0x137E, 0x05, True),
            (0x18F5, 0x09, NitroNode(0x75F, [(0x02B9, 0x08, "MODULATORS"), (0x1A46, 0x12, [])])),
            (0x1A85, 0x09, NitroNode(0x77D, [(0x1A7E, 0x12, [])])),
            (
                0x1B75,
                0x09,
                NitroNode(
                    0x7B1,
                    [(0x1B72, 0x08, "Overview"), (0x1B73, 0x01, 0), (0x1B74, 0x05, False), (0x37BA, 0x01, 255)],
                ),
            ),
            (0x3A3C, 0x12, []),
            (0x17CD, 0x0A, None),
            (0x1945, 0x12, []),
            (0x1A8C, 0x05, True),
            (0x1A8D, 0x05, False),
            (0x1AA9, 0x05, False),
            (0x0CFE, 0x08, ""),
            (0x0099, 0x15, SAMPLER_UUID),
            (
                0x00A4,
                0x09,
                NitroNode(
                    0xD3,
                    [
                        (0x02B9, 0x08, "CONTENTS"),
                        (0x020C, 0x12, sampler_contents),
                        (0x2BAE, 0x01, 0),
                        (0x2BAF, 0x01, 11),
                        (0x2BB0, 0x01, 1),
                    ],
                ),
            ),
        ],
    )


def build_drum_machine_bwpreset_bytes(
    *,
    kit_name: str,
    pads: list[PadSpec],
    master_gain_db: float = 0.0,
    vel_sens_db: float = 12.0,
    author: str = "",
    tags: str = "custom-kit gm-drums one-shot",
    comment: str = "GM-mapped one-shot Drum Machine kit",
    post_eq_cfg: dict[str, Any] | None = None,
    bake_eq5: bool = False,
    hostname: str | None = None,
    machine_uuid: str | None = None,
    app_version: str = DEFAULT_APP_VERSION,
) -> bytes:
    """Serialize a complete Bitwig Studio 6 Drum Machine `.bwpreset` into verified bytes."""
    clean_name = sanitize_kit_name(kit_name)
    eff_host = hostname or socket.gethostname() or "localhost"
    eff_machine = machine_uuid or str(uuid.uuid5(uuid.NAMESPACE_DNS, f"bitwig-preset-forge:{eff_host}"))

    sample_file_nodes: list[NitroNode] = []
    pad_nodes: list[NitroNode] = []

    for pad in sorted(pads, key=lambda p: p.note):
        sampler_node = _build_pad_sampler_node(
            pad,
            vel_sens_db=vel_sens_db,
            hostname=eff_host,
            machine_uuid=eff_machine,
            author=author,
            sample_file_nodes_out=sample_file_nodes,
        )
        mixer_vol = db_to_cubed_amp(min(6.0, max(-60.0, pad.gain_db)))
        mixer_node = NitroNode(
            0x23A,
            [
                (0x02B9, 0x08, "MIXER"),
                (0x0821, 0x09, _param_double("VOLUME", mixer_vol)),
                (0x0822, 0x09, _param_double("PANORAMA", max(-1.0, min(1.0, pad.pan)))),
                (0x0823, 0x09, _param_bool("MUTE", False)),
                (0x0BD2, 0x12, []),
                (0x355E, 0x05, False),
            ],
        )
        pad_node = NitroNode(
            0x252,
            [
                (0x02B9, 0x08, f"PAD{pad.note}"),
                (0x2AB8, 0x15, str(uuid.uuid4())),
                (0x08DF, 0x08, pad.label),
                (0x0349, 0x09, NitroNode(0x33, [(0x02B9, 0x08, ""), (0x0087, 0x12, [sampler_node])])),
                (0x0825, 0x09, mixer_node),
                (0x1381, 0x05, True),
                (0x1505, 0x16, (0.0, 0.0, 0.0, 0.0)),
                (0x353F, 0x08, ""),
                (0x26DA, 0x01, 255),
                (0x26DB, 0x01, 255),
                (0x3A33, 0x01, 69),
                (0x08E5, 0x01, int(pad.note)),
            ],
        )
        pad_nodes.append(pad_node)

    include_eq5 = bool(bake_eq5 or post_eq_cfg is not None)
    post_fx_devices: list[NitroNode] = [_build_eq5_device_node(**(post_eq_cfg or {}))] if include_eq5 else []
    referenced_ids = [DRUM_MACHINE_UUID, SAMPLER_UUID] + ([EQ5_UUID] if include_eq5 else [])

    global_fx_chain = NitroNode(
        0x24E,
        [
            (0x02B9, 0x08, "GLOBAL_EFFECT_CHAIN"),
            (
                0x08E1,
                0x09,
                NitroNode(
                    0x18F,
                    [
                        (0x02B9, 0x08, "Chain"),
                        (0x2AB8, 0x15, str(uuid.uuid4())),
                        (0x08DF, 0x08, ""),
                        (0x0349, 0x09, NitroNode(0x33, [(0x02B9, 0x08, ""), (0x0087, 0x12, post_fx_devices)])),
                        (0x0825, 0x0A, None),
                        (0x1381, 0x05, True),
                        (0x1505, 0x16, (0.0, 0.0, 0.0, 0.0)),
                        (0x353F, 0x08, ""),
                        (0x26DA, 0x01, 255),
                        (0x26DB, 0x01, 255),
                        (0x3A33, 0x01, 69),
                    ],
                ),
            ),
        ],
    )

    selected_note = pads[0].note if pads else 36
    drum_pads_node = NitroNode(
        0x250,
        [
            (0x02B9, 0x08, "DRUM_PADS"),
            (0x08E0, 0x12, pad_nodes),
            (0x08EE, 0x01, int(selected_note)),
            (0x17D3, 0x0A, None),
            (0x1812, 0x12, []),
        ],
    )

    dm_master_vol = db_to_cubed_amp(min(6.0, max(-60.0, float(master_gain_db))))
    dm_contents = NitroNode(
        0xD3,
        [
            (0x02B9, 0x08, "CONTENTS"),
            (
                0x020C,
                0x12,
                [
                    _param_double("MASTER_VOLUME", dm_master_vol),
                    global_fx_chain,
                    drum_pads_node,
                    NitroNode(0x6DB, [(0x02B9, 0x08, "SHOW_EFFECT_CHAINS"), (0x18F9, 0x05, False)]),
                    NitroNode(0x24D, [(0x02B9, 0x08, "EFFECT_CHANNELS"), (0x08E0, 0x12, [])]),
                ],
            ),
            (0x2BAE, 0x01, 0),
            (0x2BAF, 0x01, 11),
            (0x2BB0, 0x01, 1),
        ],
    )

    drum_machine_node = NitroNode(
        0x40,
        [
            (0x02B9, 0x08, ""),
            (0x12DE, 0x08, clean_name),
            (0x009A, 0x08, "Drum Machine"),
            (0x1559, 0x08, clean_name),
            (0x009B, 0x08, "Bitwig"),
            (0x009C, 0x08, "Drum Kit"),
            (0x009E, 0x08, author),
            (0x009F, 0x08, comment),
            (0x00A1, 0x08, "Drum Kit"),
            (0x00A2, 0x08, tags),
            (0x00A3, 0x05, True),
            (0x3550, 0x01, 1),
            (0x009D, 0x01, 2),
            (0x137E, 0x05, True),
            (0x18F5, 0x09, NitroNode(0x75F, [(0x02B9, 0x08, "MODULATORS"), (0x1A46, 0x12, [])])),
            (0x1A85, 0x09, NitroNode(0x77D, [(0x1A7E, 0x12, [])])),
            (
                0x1B75,
                0x09,
                NitroNode(
                    0x7B1,
                    [(0x1B72, 0x08, ""), (0x1B73, 0x01, 0), (0x1B74, 0x05, False), (0x37BA, 0x01, 255)],
                ),
            ),
            (0x3A3C, 0x12, []),
            (0x17CD, 0x0A, None),
            (0x1945, 0x12, []),
            (0x1A8C, 0x05, True),
            (0x1A8D, 0x05, False),
            (0x1AA9, 0x05, False),
            (0x0CFE, 0x08, ""),
            (0x0099, 0x15, DRUM_MACHINE_UUID),
            (0x00A4, 0x09, dm_contents),
        ],
    )

    root_preset = NitroNode(
        0x0561,
        [
            (0x1423, 0x05, False),
            (0x150A, 0x05, False),
            (0x1421, 0x09, drum_machine_node),
            (0x1422, 0x12, [NitroRef(1, n) for n in sample_file_nodes]),
        ],
    )

    writer = NitroWriter()
    writer.assign_ids(root_preset)
    writer.write_obj(root_preset)
    body_bytes = bytes(writer.buf)

    meta_bytes = encode_meta_map(
        [
            ("application_version_name", 0x08, app_version),
            ("branch", 0x08, DEFAULT_BRANCH),
            ("comment", 0x08, comment),
            ("creator", 0x08, author),
            ("device_category", 0x08, "Drum Kit"),
            ("device_creator", 0x08, "Bitwig"),
            ("device_id", 0x08, DRUM_MACHINE_UUID),
            ("device_name", 0x08, "Drum Machine"),
            ("device_type", 0x08, "note_to_audio"),
            ("preset_category", 0x08, "Drum Kit"),
            ("referenced_device_ids", 0x19, referenced_ids),
            ("referenced_modulator_ids", 0x19, []),
            ("referenced_module_ids", 0x19, []),
            ("referenced_packaged_file_ids", 0x19, []),
            ("revision_id", 0x08, DEFAULT_REVISION_ID),
            ("revision_no", 0x03, DEFAULT_REVISION_NO),
            ("tags", 0x08, tags),
            ("type", 0x08, "application/bitwig-preset"),
        ]
    )
    off1 = BW_HEADER_LENGTH + len(meta_bytes) + len(BW_META_PADDING)
    header = build_bw_header(off1, 0)
    full = header + meta_bytes + BW_META_PADDING + body_bytes
    verify_bwpreset_bytes(full)
    return full


def build_drum_machine_bwpreset(
    *,
    kit_name: str,
    out_path: str | Path,
    pad_entries: list[dict[str, Any]],
    sample_dir: str | Path | None = None,
    trim_silence: bool = False,
    master_gain_db: float = 0.0,
    vel_sens_db: float = 12.0,
    author: str = "",
    tags: str = "custom-kit gm-drums one-shot",
    comment: str = "GM-mapped one-shot Drum Machine kit",
    post_eq_cfg: dict[str, Any] | None = None,
    bake_eq5: bool = False,
    dry_run: bool = False,
    inotify_safe: bool = False,
    inotify_pause_sec: float = 0.35,
) -> dict[str, Any]:
    """High-level helper: inspect/stage audio samples, build Drum Machine `.bwpreset`, and write to disk."""
    if not pad_entries:
        raise ValueError("At least one drum pad must be provided.")

    clean_name = sanitize_kit_name(kit_name)
    out_p = Path(out_path).expanduser().resolve()
    stage_dir = Path(sample_dir).expanduser().resolve() if sample_dir else None

    pads: list[PadSpec] = []
    for entry in sorted(pad_entries, key=lambda e: int(e["note"])):
        note = int(entry["note"])
        if not (0 <= note <= 127):
            raise ValueError(f"MIDI note out of range (0..127): {note}")
        role = str(entry.get("role") or f"pad{note}")
        label = str(entry.get("label") or f"Pad {note}")
        src = Path(entry["path"]).expanduser().resolve()

        final_path, sr, ch, dur, trimmed_ms = stage_oneshot(
            src,
            stage_dir,
            note=note,
            role=role,
            dry_run=dry_run,
            trim_silence=trim_silence,
        )
        raw_audio = final_path.read_bytes()
        pads.append(
            PadSpec(
                note=note,
                role=role,
                label=label,
                source_path=src,
                final_path=final_path,
                gain_db=float(entry.get("gain_db", 0.0)),
                pitch_st=float(entry.get("pitch_st", 0.0)),
                decay_ms=float(entry["decay_ms"]) if entry.get("decay_ms") is not None else None,
                pan=float(entry.get("pan", 0.0)),
                sample_rate=sr,
                channels=ch,
                duration_sec=dur,
                trimmed_leading_ms=trimmed_ms,
                file_size=len(raw_audio),
                md5_bytes=hashlib.md5(raw_audio).digest(),
            )
        )

    preset_bytes = build_drum_machine_bwpreset_bytes(
        kit_name=clean_name,
        pads=pads,
        master_gain_db=master_gain_db,
        vel_sens_db=vel_sens_db,
        author=author,
        tags=tags,
        comment=comment,
        post_eq_cfg=post_eq_cfg,
        bake_eq5=bake_eq5,
    )
    ast_check = verify_bwpreset_bytes(preset_bytes)

    if not dry_run:
        out_p.parent.mkdir(parents=True, exist_ok=True)
        if out_p.exists() and inotify_safe:
            out_p.unlink(missing_ok=True)
            if inotify_pause_sec > 0:
                time.sleep(inotify_pause_sec)
        tmp_path = Path(tempfile.gettempdir()) / f"bw_kit_{uuid.uuid4().hex[:10]}.bwpreset"
        tmp_path.write_bytes(preset_bytes)
        shutil.move(str(tmp_path), str(out_p))

    return {
        "ok": True,
        "dry_run": dry_run,
        "preset_name": clean_name,
        "path": str(out_p),
        "size_bytes": len(preset_bytes),
        "ast_verified": ast_check,
        "baked_post_eq5": bool(bake_eq5 or post_eq_cfg is not None),
        "pads": [
            {
                "note": p.note,
                "role": p.role,
                "label": p.label,
                "path": str(p.final_path),
                "gain_db": p.gain_db,
                "pitch_st": p.pitch_st,
                "decay_ms": p.decay_ms,
                "pan": p.pan,
                "trimmed_leading_ms": p.trimmed_leading_ms,
                "duration_sec": round(p.duration_sec, 4),
                "sample_rate": p.sample_rate,
                "channels": p.channels,
            }
            for p in pads
        ],
    }


def parse_pad_arg(spec: str) -> dict[str, Any]:
    """Parse `--pad MIDI=PATH[:gain_db[:pitch_st[:decay_ms[:label]]]]` (or `MIDI:PATH...`)."""
    raw = spec.strip()
    if "=" in raw:
        note_str, rest = raw.split("=", 1)
    elif ":" in raw:
        note_str, rest = raw.split(":", 1)
    else:
        raise ValueError(f"Invalid --pad '{spec}'; expected 'MIDI=PATH[:gain_db[:pitch_st[:decay_ms[:label]]]]'")

    note = int(note_str.strip())
    if not (0 <= note <= 127):
        raise ValueError(f"MIDI note out of range (0..127): {note}")

    parts = rest.split(":")
    path_str = parts[0].strip()
    if not path_str:
        raise ValueError(f"Missing audio path in --pad '{spec}'")

    gain_db = float(parts[1]) if len(parts) >= 2 and parts[1].strip() else 0.0
    pitch_st = float(parts[2]) if len(parts) >= 3 and parts[2].strip() else 0.0
    decay_ms = float(parts[3]) if len(parts) >= 4 and parts[3].strip() else None
    label = parts[4].strip() if len(parts) >= 5 and parts[4].strip() else f"Pad {note}"
    return {
        "note": note,
        "role": f"pad{note}",
        "label": label,
        "path": Path(path_str).expanduser(),
        "gain_db": gain_db,
        "pitch_st": pitch_st,
        "decay_ms": decay_ms,
        "pan": 0.0,
    }


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="bw-build-kit",
        description="Build a deterministic GM-mapped Bitwig Studio 6 Drum Machine .bwpreset kit from one-shot audio files.",
    )
    ap.add_argument("--name", required=True, help="Kit preset name")
    ap.add_argument("-o", "--out", "--output", dest="out", default=None, help="Output .bwpreset path (default: ./<slug>.bwpreset)")
    ap.add_argument("--spec", default=None, help="Optional JSON spec file containing pads/settings")

    for role, note, label in GM_SLOTS:
        flags = [f"--{role}"]
        if role == "chhat":
            flags.append("--closed-hat")
        elif role == "ohat":
            flags.append("--open-hat")
        ap.add_argument(*flags, dest=f"path_{role}", help=f"{label} (MIDI {note}) one-shot WAV/AIF/FLAC path")
        ap.add_argument(f"--{role}-gain", type=float, default=None, help=f"{label} gain in dB (default 0.0)")
        ap.add_argument(f"--{role}-pitch", type=float, default=None, help=f"{label} transpose in semitones (-36..+36)")
        ap.add_argument(f"--{role}-decay-ms", type=float, default=None, help=f"{label} decay trim in ms (optional)")
        ap.add_argument(f"--{role}-pan", type=float, default=None, help=f"{label} pan (-1.0 L .. +1.0 R)")

    ap.add_argument(
        "--pad",
        action="append",
        default=[],
        help="Extra MIDI pad 'MIDI=PATH[:gain_db[:pitch_st[:decay_ms[:label]]]]' (repeatable)",
    )
    ap.add_argument("--sample-dir", default=None, help="Optional directory to stage/copy one-shot samples into")
    ap.add_argument("--trim-silence", action="store_true", help="Trim leading silence on staged 16-bit PCM WAV files")
    ap.add_argument("--master-gain-db", type=float, default=0.0, help="Drum Machine Master Volume in dB (default 0.0)")
    ap.add_argument("--vel-sens-db", type=float, default=12.0, help="Per-pad Sampler velocity sensitivity in dB (default 12.0)")
    ap.add_argument("--author", default="", help="Preset author / creator name")
    ap.add_argument("--tags", default="custom-kit gm-drums one-shot", help="Space-separated Bitwig preset tags")
    ap.add_argument("--comment", default="GM-mapped one-shot Drum Machine kit", help="Preset description")

    ap.add_argument("--bake-eq5", action="store_true", help="Bake an internal Bitwig EQ-5 into Drum Machine's Post-FX chain")
    ap.add_argument("--post-eq-hpf-hz", type=float, default=None, help="Baked Post-FX EQ-5 4-pole HPF frequency in Hz")
    ap.add_argument("--post-eq-low-db", type=float, default=0.0, help="Baked Post-FX EQ-5 low punch gain in dB (@ 95 Hz)")
    ap.add_argument("--post-eq-mid-db", type=float, default=0.0, help="Baked Post-FX EQ-5 low-mid gain in dB (@ 360 Hz)")
    ap.add_argument("--post-eq-snap-db", type=float, default=0.0, help="Baked Post-FX EQ-5 snap gain in dB (@ 2.4 kHz)")
    ap.add_argument("--post-eq-air-db", type=float, default=0.0, help="Baked Post-FX EQ-5 high-shelf air gain in dB (@ 9.5 kHz)")

    ap.add_argument("--inotify-safe", action="store_true", help="Unlink + pause before recreating existing .bwpreset")
    ap.add_argument("--inotify-pause-ms", type=int, default=350, help="Pause in ms for --inotify-safe (default: 350)")
    ap.add_argument("--dry-run", action="store_true", help="Validate headers & AST in memory without writing files")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)

    clean_name = sanitize_kit_name(args.name)
    out_path = Path(args.out).expanduser() if args.out else Path(f"{slugify(clean_name)}.bwpreset")

    raw_slots: dict[int, dict[str, Any]] = {}

    if args.spec:
        spec_data = json.loads(Path(args.spec).expanduser().read_text(encoding="utf-8"))
        for entry in spec_data.get("pads") or []:
            note = int(entry["note"])
            raw_slots[note] = {
                "note": note,
                "role": str(entry.get("role") or f"pad{note}"),
                "label": str(entry.get("label") or f"Pad {note}"),
                "path": Path(str(entry["path"])).expanduser(),
                "gain_db": float(entry.get("gain_db", 0.0)),
                "pitch_st": float(entry.get("pitch_st", 0.0)),
                "decay_ms": float(entry["decay_ms"]) if entry.get("decay_ms") is not None else None,
                "pan": float(entry.get("pan", 0.0)),
            }

    for role, note, label in GM_SLOTS:
        p_arg = getattr(args, f"path_{role}", None)
        g_arg = getattr(args, f"{role}_gain", None)
        pt_arg = getattr(args, f"{role}_pitch", None)
        d_arg = getattr(args, f"{role}_decay_ms", None)
        pan_arg = getattr(args, f"{role}_pan", None)
        if p_arg:
            entry = raw_slots.get(
                note,
                {
                    "note": note,
                    "role": role,
                    "label": label,
                    "gain_db": 0.0,
                    "pitch_st": 0.0,
                    "decay_ms": None,
                    "pan": 0.0,
                },
            )
            entry["path"] = Path(p_arg).expanduser()
            entry["role"] = role
            entry["label"] = label
            raw_slots[note] = entry
        if note in raw_slots:
            if g_arg is not None:
                raw_slots[note]["gain_db"] = float(g_arg)
            if pt_arg is not None:
                raw_slots[note]["pitch_st"] = float(pt_arg)
            if d_arg is not None:
                raw_slots[note]["decay_ms"] = float(d_arg)
            if pan_arg is not None:
                raw_slots[note]["pan"] = float(pan_arg)

    for p_spec in args.pad:
        parsed = parse_pad_arg(p_spec)
        raw_slots[parsed["note"]] = parsed

    if not raw_slots:
        print(json.dumps({"ok": False, "error": "No drum pads provided. Pass --kick/--snare/..., --pad MIDI=PATH, or --spec."}))
        return 1

    has_post_eq = bool(
        args.bake_eq5
        or (args.post_eq_hpf_hz is not None and args.post_eq_hpf_hz > 18.0)
        or any(abs(v) > 0.05 for v in (args.post_eq_low_db, args.post_eq_mid_db, args.post_eq_snap_db, args.post_eq_air_db))
    )
    post_eq_cfg = (
        {
            "hpf_hz": args.post_eq_hpf_hz,
            "low_db": args.post_eq_low_db,
            "mid_db": args.post_eq_mid_db,
            "snap_db": args.post_eq_snap_db,
            "air_db": args.post_eq_air_db,
        }
        if has_post_eq
        else None
    )

    try:
        res = build_drum_machine_bwpreset(
            kit_name=clean_name,
            out_path=out_path,
            pad_entries=list(raw_slots.values()),
            sample_dir=args.sample_dir,
            trim_silence=bool(args.trim_silence),
            master_gain_db=args.master_gain_db,
            vel_sens_db=args.vel_sens_db,
            author=args.author,
            tags=args.tags,
            comment=args.comment,
            post_eq_cfg=post_eq_cfg,
            bake_eq5=bool(args.bake_eq5),
            dry_run=bool(args.dry_run),
            inotify_safe=bool(args.inotify_safe),
            inotify_pause_sec=max(0.0, float(args.inotify_pause_ms) / 1000.0),
        )
    except (ValueError, FileNotFoundError, RuntimeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1

    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
