"""Pure-stdlib Bitwig Studio 6 `.bwpreset` inspector and embedded `.vstpreset` extractor."""

from __future__ import annotations

import argparse
import io
import json
import struct
import zipfile
from pathlib import Path
from typing import Any

from .nitro import BW_HEADER_LENGTH, NitroReader, parse_bw_header
from .vst3_preset import JUCE_PRIVATE_DATA_TRAILER


def _field_map(obj: dict[str, Any]) -> dict[int, Any]:
    out: dict[int, Any] = {}
    for fid, _t, val in obj.get("fields") or []:
        out[fid] = val
    return out


def _walk_objects(node: Any, out: list[dict[str, Any]]) -> None:
    if isinstance(node, dict) and "cid" in node:
        out.append(node)
        for _fid, _t, val in node.get("fields") or []:
            _walk_objects(val, out)
    elif isinstance(node, list):
        for item in node:
            _walk_objects(item, out)


def parse_vstpreset_bytes(data: bytes) -> dict[str, Any]:
    """Parse a Steinberg VST3 `.vstpreset` binary chunk and return its header & chunk metadata."""
    if len(data) < 48 or data[:4] != b"VST3":
        raise ValueError("Not a valid Steinberg VST3 .vstpreset (missing 'VST3' magic)")
    (version,) = struct.unpack_from("<I", data, 4)
    class_uid = data[8:40].decode("ascii", errors="replace")
    (list_offset,) = struct.unpack_from("<q", data, 40)

    chunks: dict[str, dict[str, int]] = {}
    if 48 <= list_offset <= len(data) - 8 and data[list_offset : list_offset + 4] == b"List":
        (count,) = struct.unpack_from("<I", data, list_offset + 4)
        pos = list_offset + 8
        for _ in range(count):
            if pos + 20 > len(data):
                break
            cid = data[pos : pos + 4].decode("ascii", errors="replace")
            c_off, c_size = struct.unpack_from("<qq", data, pos + 4)
            chunks[cid] = {"offset": c_off, "size": c_size}
            pos += 20

    comp_info = chunks.get("Comp")
    comp_bytes = b""
    if comp_info:
        comp_bytes = data[comp_info["offset"] : comp_info["offset"] + comp_info["size"]]
    has_juce = comp_bytes.endswith(JUCE_PRIVATE_DATA_TRAILER)
    payload = comp_bytes[: -len(JUCE_PRIVATE_DATA_TRAILER)] if has_juce else comp_bytes

    payload_format = "binary"
    json_preview: dict[str, Any] | None = None
    try:
        parsed = json.loads(payload.decode("utf-8"))
        payload_format = "json"
        if isinstance(parsed, dict):
            json_preview = {
                "top_level_keys": len(parsed),
                "preset_name": parsed.get("preset_name"),
                "preset_style": parsed.get("preset_style"),
            }
    except Exception:
        pass

    return {
        "version": version,
        "class_uid": class_uid,
        "list_offset": list_offset,
        "chunks": chunks,
        "juce_trailer": has_juce,
        "payload_size_bytes": len(payload),
        "payload_format": payload_format,
        "json_preview": json_preview,
    }


def _extract_drum_pads(device_obj: dict[str, Any]) -> list[dict[str, Any]]:
    all_objs: list[dict[str, Any]] = []
    _walk_objects(device_obj, all_objs)

    pads: list[dict[str, Any]] = []
    for obj in all_objs:
        if obj.get("cid") != 0x0252:
            continue
        fmap = _field_map(obj)
        note = fmap.get(0x08E5)
        label = fmap.get(0x08DF, "")
        pad_objs: list[dict[str, Any]] = []
        _walk_objects(obj, pad_objs)

        sample_path = None
        sample_rate = None
        channels = None
        duration_sec = None
        transpose_st = None
        mixer_volume = None

        for sub in pad_objs:
            scid = sub.get("cid")
            smap = _field_map(sub)
            if scid == 0x002A and 0x003B in smap and sample_path is None:
                sample_path = smap[0x003B]
            elif scid == 0x04A9 and sample_rate is None:
                sample_rate = smap.get(0x0094)
                duration_sec = smap.get(0x0095)
                channels = smap.get(0x0096)
            elif scid == 0x0085:
                pname = smap.get(0x02B9)
                if pname == "TRANSPOSE":
                    transpose_st = smap.get(0x0136)
                elif pname == "VOLUME":
                    mixer_volume = smap.get(0x0136)

        pads.append(
            {
                "note": note,
                "label": label,
                "sample_path": sample_path,
                "sample_rate": sample_rate,
                "channels": channels,
                "duration_sec": round(float(duration_sec), 4) if duration_sec is not None else None,
                "transpose_st": transpose_st,
                "mixer_volume": round(float(mixer_volume), 4) if mixer_volume is not None else None,
            }
        )
    return sorted(pads, key=lambda p: int(p["note"]) if p["note"] is not None else -1)


def inspect_bwpreset_bytes(raw: bytes) -> dict[str, Any]:
    """Inspect a Bitwig 6 `.bwpreset` binary payload (header, metadata, Nitro AST, and embedded ZIP)."""
    hdr = parse_bw_header(raw)
    meta_reader = NitroReader(raw, pos=BW_HEADER_LENGTH)
    meta = meta_reader.read_meta_map()

    off1 = int(hdr["body_offset"])
    off2 = int(hdr["zip_offset"])
    end = off2 if off2 > 0 else len(raw)

    ast_reader = NitroReader(raw, pos=off1)
    root = ast_reader.read_obj()
    ast_boundary_ok = ast_reader.pos == end

    root_fields = _field_map(root)
    device_obj = root_fields.get(0x1421) if isinstance(root_fields.get(0x1421), dict) else None
    device_summary: dict[str, Any] = {}

    if device_obj is not None:
        df = _field_map(device_obj)
        device_summary = {
            "cid": f"0x{device_obj['cid']:04x}",
            "device_name": df.get(0x009A, ""),
            "display_title": df.get(0x12DE, ""),
            "preset_name": df.get(0x1559, ""),
            "vendor": df.get(0x009B, ""),
            "category": df.get(0x009C, ""),
            "author": df.get(0x009E, ""),
            "comment": df.get(0x009F, ""),
            "tags": df.get(0x00A2, ""),
        }
        if device_obj["cid"] == 0x0728:
            device_summary["vst3_class_uid"] = df.get(0x0CE4, "")
            device_summary["vst3_version"] = df.get(0x0C5E, "")
            device_summary["vstpreset_ref"] = df.get(0x0BE5, "")
            rc_obj = df.get(0x1A85)
            rc_pages: list[str] = []
            if isinstance(rc_obj, dict):
                rc_all: list[dict[str, Any]] = []
                _walk_objects(rc_obj, rc_all)
                for n in rc_all:
                    if n.get("cid") == 0x077B:
                        rc_pages.append(str(_field_map(n).get(0x1B69, "")))
            device_summary["remote_control_pages"] = rc_pages
        elif df.get(0x009A) == "Drum Machine":
            device_summary["drum_pads"] = _extract_drum_pads(device_obj)
            all_dev_objs: list[dict[str, Any]] = []
            _walk_objects(device_obj, all_dev_objs)
            nested_names = [
                str(_field_map(o).get(0x009A, ""))
                for o in all_dev_objs
                if o.get("cid") == 0x0040 and _field_map(o).get(0x009A) not in ("Drum Machine", "Sampler")
            ]
            device_summary["post_fx_devices"] = nested_names

    zip_entries: list[dict[str, Any]] = []
    if off2 > 0:
        if raw[off2 : off2 + 4] != b"PK\x03\x04":
            raise ValueError(f"Expected ZIP signature at offset {off2}")
        with zipfile.ZipFile(io.BytesIO(raw[off2:])) as zf:
            for info in zf.infolist():
                entry_data: dict[str, Any] = {
                    "name": info.filename,
                    "file_size": info.file_size,
                    "compress_size": info.compress_size,
                    "compress_type": info.compress_type,
                }
                if info.filename.endswith(".vstpreset"):
                    entry_data["vstpreset"] = parse_vstpreset_bytes(zf.read(info.filename))
                zip_entries.append(entry_data)

    return {
        "ok": True,
        "size_bytes": len(raw),
        "header": hdr,
        "meta": meta,
        "ast": {
            "root_cid": f"0x{root['cid']:04x}",
            "objects_count": ast_reader.obj_count,
            "byte_boundary_ok": ast_boundary_ok,
        },
        "device": device_summary,
        "zip_entries": zip_entries,
    }


def inspect_bwpreset(path: str | Path) -> dict[str, Any]:
    """Read and inspect a `.bwpreset` file on disk."""
    p = Path(path).expanduser().resolve()
    res = inspect_bwpreset_bytes(p.read_bytes())
    res["path"] = str(p)
    return res


def extract_vstpreset_state(path: str | Path, *, strip_juce_trailer: bool = True) -> bytes:
    """Extract the `Comp` plugin state bytes from an embedded `plugin-states/*.vstpreset` ZIP entry."""
    raw = Path(path).expanduser().resolve().read_bytes()
    hdr = parse_bw_header(raw)
    off2 = int(hdr["zip_offset"])
    if off2 <= 0:
        raise ValueError("This .bwpreset does not contain an embedded ZIP archive.")
    with zipfile.ZipFile(io.BytesIO(raw[off2:])) as zf:
        vp_names = [n for n in zf.namelist() if n.endswith(".vstpreset")]
        if not vp_names:
            raise ValueError("No .vstpreset entry found in embedded ZIP archive.")
        zb = zf.read(vp_names[0])
    parsed = parse_vstpreset_bytes(zb)
    comp = parsed["chunks"].get("Comp")
    if not comp:
        raise ValueError("Embedded .vstpreset is missing a 'Comp' chunk.")
    comp_bytes = zb[comp["offset"] : comp["offset"] + comp["size"]]
    if strip_juce_trailer and comp_bytes.endswith(JUCE_PRIVATE_DATA_TRAILER):
        return comp_bytes[: -len(JUCE_PRIVATE_DATA_TRAILER)]
    return comp_bytes


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="bw-inspect-preset",
        description="Inspect Bitwig Studio 6 .bwpreset headers, metadata, Nitro AST, and embedded ZIP entries.",
    )
    ap.add_argument("preset", help="Path to .bwpreset file")
    ap.add_argument("--json", action="store_true", help="Output full inspection report as formatted JSON")
    ap.add_argument("--extract-state", default=None, help="Extract embedded VST3 Comp state bytes to a file")
    ap.add_argument(
        "--keep-juce-trailer",
        action="store_true",
        help="Keep trailing 32-byte JUCEPrivateData bytes when extracting state",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)
    preset_path = Path(args.preset).expanduser().resolve()
    if not preset_path.is_file():
        print(json.dumps({"ok": False, "error": f"Preset not found: {preset_path}"}))
        return 1

    try:
        report = inspect_bwpreset(preset_path)
        if args.extract_state:
            extracted = extract_vstpreset_state(preset_path, strip_juce_trailer=not args.keep_juce_trailer)
            out_p = Path(args.extract_state).expanduser().resolve()
            out_p.parent.mkdir(parents=True, exist_ok=True)
            out_p.write_bytes(extracted)
            report["extracted_state_path"] = str(out_p)
            report["extracted_state_bytes"] = len(extracted)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
        return 0

    hdr = report["header"]
    meta = report["meta"]
    dev = report["device"]
    print(f"Preset:      {preset_path.name} ({report['size_bytes']} bytes)")
    print(f"Header:      {hdr['magic']}{hdr['format_version']}{hdr['sub_version']}{hdr['flags']} (body={hdr['body_offset']}, zip={hdr['zip_offset']})")
    print(f"Device:      {meta.get('device_name', '')} ({meta.get('device_type', '')}) [{meta.get('device_id', '')}]")
    print(f"Category:    {meta.get('preset_category', '')} | Author: {meta.get('creator', '')} | Tags: {meta.get('tags', '')}")
    print(f"AST:         root={report['ast']['root_cid']} objects={report['ast']['objects_count']} valid={report['ast']['byte_boundary_ok']}")
    if dev.get("vst3_class_uid"):
        print(f"VST3 UID:    {dev['vst3_class_uid']} (version {dev.get('vst3_version', '')})")
    if dev.get("drum_pads"):
        print(f"Drum Pads:   {len(dev['drum_pads'])}")
        for pad in dev["drum_pads"]:
            print(f"  - MIDI {pad['note']:3d} ({pad['label']}): {pad['sample_path']} ({pad['sample_rate']} Hz, {pad['duration_sec']}s)")
    if report["zip_entries"]:
        print(f"ZIP Entries: {len(report['zip_entries'])}")
        for ze in report["zip_entries"]:
            extra = ""
            if "vstpreset" in ze:
                vp = ze["vstpreset"]
                extra = f" | VST3 UID={vp['class_uid']} format={vp['payload_format']} juce_trailer={vp['juce_trailer']}"
            print(f"  - {ze['name']} ({ze['file_size']} bytes){extra}")
    if report.get("extracted_state_path"):
        print(f"Extracted:   {report['extracted_state_path']} ({report['extracted_state_bytes']} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
