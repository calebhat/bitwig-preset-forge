"""End-to-end tests for bitwig-preset-forge (VST3 presets, Drum Machine kits, and inspector)."""

from __future__ import annotations

import base64
import io
import json
import math
import struct
import wave
import zipfile
from pathlib import Path

import pytest

from bitwig_preset_forge import (
    DRUM_MACHINE_UUID,
    EQ5_UUID,
    SAMPLER_UUID,
    build_drum_machine_bwpreset,
    build_remote_controls_bytes,
    build_vst3_bwpreset,
    extract_vstpreset_state,
    inspect_audio_file,
    inspect_bwpreset,
    juce_vst3_uid,
    verify_bwpreset_bytes,
    verify_vst3_bwpreset,
)
from bitwig_preset_forge.drum_kit import main as kit_main
from bitwig_preset_forge.inspect import main as inspect_main
from bitwig_preset_forge.vst3_preset import JUCE_PRIVATE_DATA_TRAILER
from bitwig_preset_forge.vst3_preset import main as vst3_main


def _write_test_wav(
    path: Path,
    *,
    sample_rate: int = 48000,
    channels: int = 1,
    duration_sec: float = 0.25,
    freq_hz: float = 110.0,
    leading_silence_sec: float = 0.0,
) -> Path:
    """Generate a deterministic 16-bit PCM WAV one-shot for testing."""
    total_frames = int(round(sample_rate * duration_sec))
    silence_frames = int(round(sample_rate * leading_silence_sec))
    samples = bytearray()
    for i in range(total_frames):
        if i < silence_frames:
            val = 0
        else:
            t = (i - silence_frames) / float(sample_rate)
            env = math.exp(-t * 14.0)
            val = int(max(-32767, min(32767, round(24000.0 * env * math.sin(2.0 * math.pi * freq_hz * t)))))
        for _ in range(channels):
            samples.extend(struct.pack("<h", val))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(bytes(samples))
    return path


def test_juce_vst3_uid() -> None:
    uid = juce_vst3_uid("Tyte", "Vita")
    assert uid == "ABCDEF019182FAEB5479746556697461"
    assert len(uid) == 32
    with pytest.raises(ValueError):
        juce_vst3_uid("TooLong", "Vita")


def test_vst3_json_preset_roundtrip_with_juce_trailer(tmp_path: Path) -> None:
    uid = juce_vst3_uid("Demo", "Syn1")
    out_file = tmp_path / "Warm Sub Bass.bwpreset"
    state = {
        "preset_name": "Warm Sub Bass",
        "preset_style": "Bass",
        "author": "TestProducer",
        "settings": {
            "osc_1_level": 0.85,
            "filter_1_cutoff": 42.5,
            "reverb_mix": 0.0,
        },
    }

    res = build_vst3_bwpreset(
        state=state,
        out_path=out_file,
        plugin_uid=uid,
        plugin_name="DemoSynth",
        plugin_vendor="Demo Audio",
        plugin_version="1.2.0",
        preset_name="Warm Sub Bass",
        author="TestProducer",
        category="Bass",
        style="Sub",
        tags="bass sub mono",
        comment="Clean analog sub patch",
        state_format="json",
        juce_trailer=True,
        remote_controls=[("CUTOFF", "CONTENTS/PID0"), ("RESO", "CONTENTS/PID1")],
        remote_page_name="Synth Macros",
    )

    assert res["ok"] is True
    assert out_file.is_file()

    raw = out_file.read_bytes()
    assert raw.startswith(b"BtWg0003000200c6")

    off2 = int(raw[32:40].decode("ascii"), 16)
    assert raw[off2 : off2 + 4] == b"PK\x03\x04"

    with zipfile.ZipFile(io.BytesIO(raw[off2:])) as zf:
        entries = zf.namelist()
        assert len(entries) == 1
        assert entries[0].startswith("plugin-states/")
        assert entries[0].endswith(".vstpreset")
        vstpreset = zf.read(entries[0])

    assert vstpreset[:8] == b"VST3\x01\x00\x00\x00"
    assert vstpreset[8:40].decode("ascii") == uid
    (list_off,) = struct.unpack_from("<q", vstpreset, 40)
    assert vstpreset[list_off : list_off + 4] == b"List"
    (chunk_count,) = struct.unpack_from("<I", vstpreset, list_off + 4)
    assert chunk_count == 2
    assert vstpreset[list_off + 8 : list_off + 12] == b"Comp"
    assert vstpreset[list_off + 28 : list_off + 32] == b"Cont"

    # Verify helper + inspector + roundtrip extraction
    v = verify_vst3_bwpreset(out_file)
    assert v["ok"] is True
    assert v["class_uid"] == uid
    assert v["juce_trailer"] is True
    assert v["json_valid"] is True

    extracted_raw = extract_vstpreset_state(out_file, strip_juce_trailer=True)
    assert json.loads(extracted_raw.decode("utf-8")) == state

    extracted_with_trailer = extract_vstpreset_state(out_file, strip_juce_trailer=False)
    assert extracted_with_trailer.endswith(JUCE_PRIVATE_DATA_TRAILER)

    report = inspect_bwpreset(out_file)
    assert report["ok"] is True
    assert report["ast"]["byte_boundary_ok"] is True
    assert report["meta"]["device_name"] == "DemoSynth"
    assert report["meta"]["device_type"] == "note_to_audio"
    assert report["meta"]["creator"] == "TestProducer"
    assert report["device"]["vst3_class_uid"] == uid
    assert report["device"]["remote_control_pages"] == ["Synth Macros"]


def test_vst3_raw_and_juce_base64_and_fx_mode(tmp_path: Path) -> None:
    uid = "0123456789ABCDEF0123456789ABCDEF"
    raw_blob = b"\x00\x01RAW_PLUGIN_STATE_PAYLOAD\xFE\xFF"
    cont_blob = b"CTRL_CHUNK_BYTES"

    raw_out = tmp_path / "RawFX.bwpreset"
    res_raw = build_vst3_bwpreset(
        state=raw_blob,
        out_path=raw_out,
        plugin_uid=uid,
        plugin_name="PlateVerb",
        plugin_vendor="DSP Lab",
        is_fx=True,
        category="Reverb",
        state_format="raw",
        juce_trailer=False,
        controller_state=cont_blob,
    )
    assert res_raw["device_type"] == "audio_to_audio"
    assert extract_vstpreset_state(raw_out) == raw_blob

    rep = inspect_bwpreset(raw_out)
    assert rep["meta"]["device_type"] == "audio_to_audio"
    assert rep["meta"]["device_category"] == "Audio FX"
    assert rep["zip_entries"][0]["vstpreset"]["chunks"]["Cont"]["size"] == len(cont_blob)

    # JUCE base64 format
    b64_payload = base64.b64encode(b"<PluginState gain='0.75'/>").decode("ascii")
    b64_out = tmp_path / "JuceB64.bwpreset"
    build_vst3_bwpreset(
        state=b64_payload,
        out_path=b64_out,
        plugin_uid=uid,
        plugin_name="JuceComp",
        is_fx=True,
        state_format="juce-base64",
    )
    v_b64 = verify_vst3_bwpreset(b64_out)
    assert v_b64["juce_trailer"] is True
    assert extract_vstpreset_state(b64_out, strip_juce_trailer=True) == b"<PluginState gain='0.75'/>"


def test_vst3_cli_and_unicode_name(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    patch_file = tmp_path / "lead.json"
    patch_file.write_text(json.dumps({"preset_name": "Café Lead", "settings": {"cutoff": 0.9}}), encoding="utf-8")
    out_file = tmp_path / "cafe-lead.bwpreset"

    rc = vst3_main(
        [
            "--state",
            str(patch_file),
            "--out",
            str(out_file),
            "--plugin-preset",
            "vital",
            "--name",
            "Café Lead",
            "--author",
            "SynthMaker",
            "--category",
            "Lead",
            "--style",
            "Pluck",
            "--verify",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["verification"]["ok"] is True
    assert payload["class_uid"] == juce_vst3_uid("Tyte", "Vita")

    rep = inspect_bwpreset(out_file)
    assert rep["device"]["preset_name"] == "Café Lead"
    assert rep["ast"]["byte_boundary_ok"] is True


def test_remote_controls_standalone_file() -> None:
    uid = juce_vst3_uid("Demo", "Syn1")
    rc_bytes = build_remote_controls_bytes(
        plugin_uid=uid,
        plugin_version="1.0.0",
        slots=[("CUTOFF", "CONTENTS/PID0"), ("DECAY", "CONTENTS/PID1")],
        page_name="Perform",
    )
    assert rc_bytes.startswith(b"BtWg0003000200c6")
    verified = verify_bwpreset_bytes(rc_bytes)
    assert verified["objects_verified"] > 0


def test_drum_kit_build_staging_trim_and_post_eq(tmp_path: Path) -> None:
    kick = _write_test_wav(tmp_path / "kick.wav", sample_rate=48000, channels=1, duration_sec=0.30, freq_hz=60.0, leading_silence_sec=0.05)
    snare = _write_test_wav(tmp_path / "snare.wav", sample_rate=44100, channels=2, duration_sec=0.22, freq_hz=220.0)
    chhat = _write_test_wav(tmp_path / "chhat.wav", sample_rate=48000, channels=2, duration_sec=0.10, freq_hz=4500.0)
    extra = _write_test_wav(tmp_path / "tom.wav", sample_rate=48000, channels=1, duration_sec=0.35, freq_hz=140.0)

    stage_dir = tmp_path / "staged_samples"
    out_file = tmp_path / "Punchy Studio Kit.bwpreset"

    res = build_drum_machine_bwpreset(
        kit_name="Punchy Studio Kit",
        out_path=out_file,
        pad_entries=[
            {"note": 36, "role": "kick", "label": "Kick", "path": kick, "gain_db": 1.5, "pitch_st": -1.0},
            {"note": 38, "role": "snare", "label": "Snare", "path": snare, "gain_db": 0.5, "decay_ms": 180.0},
            {"note": 42, "role": "chhat", "label": "Closed Hat", "path": chhat, "pan": -0.25},
            {"note": 45, "role": "pad45", "label": "Low Tom", "path": extra, "pitch_st": -3.0},
        ],
        sample_dir=stage_dir,
        trim_silence=True,
        author="KitBuilder",
        tags="acoustic punchy gm-drums",
        comment="Deterministic test kit",
        post_eq_cfg={"hpf_hz": 28.0, "low_db": 1.5, "air_db": 2.0},
        bake_eq5=True,
    )

    assert res["ok"] is True
    assert out_file.is_file()
    assert res["baked_post_eq5"] is True
    assert res["pads"][0]["trimmed_leading_ms"] >= 45.0
    assert (stage_dir / "36_kick.wav").is_file()

    raw = out_file.read_bytes()
    assert raw.startswith(b"BtWg0003000200c6")

    report = inspect_bwpreset(out_file)
    assert report["ok"] is True
    assert report["ast"]["byte_boundary_ok"] is True
    assert report["meta"]["device_name"] == "Drum Machine"
    assert report["meta"]["device_id"] == DRUM_MACHINE_UUID
    assert set(report["meta"]["referenced_device_ids"]) == {DRUM_MACHINE_UUID, SAMPLER_UUID, EQ5_UUID}
    assert report["device"]["post_fx_devices"] == ["EQ-5"]

    pads = report["device"]["drum_pads"]
    assert [p["note"] for p in pads] == [36, 38, 42, 45]
    assert [p["label"] for p in pads] == ["Kick", "Snare", "Closed Hat", "Low Tom"]
    assert pads[0]["sample_path"] == str((stage_dir / "36_kick.wav").resolve())
    assert pads[0]["transpose_st"] == -1.0
    assert pads[1]["sample_rate"] == 44100
    assert pads[1]["channels"] == 2
    assert pads[3]["transpose_st"] == -3.0


def test_drum_kit_cli_and_inspector_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    kick = _write_test_wav(tmp_path / "k.wav", freq_hz=55.0)
    snare = _write_test_wav(tmp_path / "s.wav", freq_hz=200.0)
    perc = _write_test_wav(tmp_path / "p.wav", freq_hz=800.0)
    out_file = tmp_path / "cli-kit.bwpreset"

    rc = kit_main(
        [
            "--name",
            "CLI Test Kit",
            "--out",
            str(out_file),
            "--kick",
            str(kick),
            "--kick-gain",
            "2.0",
            "--snare",
            str(snare),
            "--pad",
            f"40={perc}:-1.5:2.0:120:Rimshot",
        ]
    )
    assert rc == 0
    kit_res = json.loads(capsys.readouterr().out)
    assert kit_res["ok"] is True
    assert kit_res["baked_post_eq5"] is False
    assert [p["note"] for p in kit_res["pads"]] == [36, 38, 40]

    # Verify EQ-5 is NOT referenced when not requested
    rc_ins = inspect_main([str(out_file), "--json"])
    assert rc_ins == 0
    ins_res = json.loads(capsys.readouterr().out)
    assert ins_res["meta"]["referenced_device_ids"] == [DRUM_MACHINE_UUID, SAMPLER_UUID]
    assert ins_res["device"]["post_fx_devices"] == []


def test_pure_stdlib_audio_header_parsers(tmp_path: Path) -> None:
    # Synthetic minimal valid FLAC STREAMINFO header (44.1 kHz, 2 ch, 44100 samples = 1.0s)
    sr = 44100
    ch_minus_1 = 1
    bps_minus_1 = 15
    total_samples = 44100
    packed = (sr << 44) | (ch_minus_1 << 41) | (bps_minus_1 << 36) | total_samples
    streaminfo = (b"\x00" * 10) + packed.to_bytes(8, "big") + (b"\x00" * 16)
    flac_bytes = b"fLaC" + bytes([0x80, 0x00, 0x00, 34]) + streaminfo + (b"\x00" * 16)
    flac_file = tmp_path / "hit.flac"
    flac_file.write_bytes(flac_bytes)
    assert inspect_audio_file(flac_file) == (44100, 2, 1.0)

    # Synthetic minimal valid AIFF header (48 kHz, 1 ch, 24000 frames = 0.5s)
    # 48000.0 in IEEE 80-bit extended: exp=0x400E (16398 = 16383+15), mantissa=0xBB80000000000000
    ieee_48k = struct.pack(">HII", 0x400E, 0xBB800000, 0x00000000)
    comm = struct.pack(">HIH", 1, 24000, 16) + ieee_48k
    aiff_bytes = b"FORM" + struct.pack(">I", 4 + 8 + len(comm) + 16) + b"AIFF" + b"COMM" + struct.pack(">I", len(comm)) + comm + (b"\x00" * 16)
    aiff_file = tmp_path / "hit.aiff"
    aiff_file.write_bytes(aiff_bytes)
    assert inspect_audio_file(aiff_file) == (48000, 1, 0.5)
