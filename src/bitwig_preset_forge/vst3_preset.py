"""Zero-GUI, pure-stdlib Bitwig Studio 6.1.x VST3 `.bwpreset` binary compiler.

Compiles any VST3 plugin state (JSON, raw binary, or JUCE base64) into a valid
Bitwig Studio 6.1.x `.bwpreset` container in <5 ms:

  - 42-byte `BtWg0003000200c6<off1:08x>00000000<off2:08x>00` header
  - Bitwig `meta` map + 5001-byte in-place update padding
  - Binary Nitro AST (`cid=0x0561` -> `cid=0x0728` VST3 device + optional `0x077D` Remote Controls)
  - Appended ZIP archive containing `plugin-states/<uuid>.vstpreset` with Steinberg
    `VST3\\x01\\x00\\x00\\x00` header, 32-char class UID, optional `JUCEPrivateData` trailer,
    and `List`/`Comp`/`Cont` chunk footer.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import re
import socket
import struct
import time
import uuid
import zipfile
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
    NitroWriter,
    build_bw_header,
    encode_meta_map,
    parse_bw_header,
    verify_bwpreset_bytes,
)

JUCE_VST3_UID_PREFIX = "ABCDEF019182FAEB"
JUCE_PRIVATE_DATA_TRAILER = (b"\x00" * 17) + b"JUCEPrivateData"
_HEX32_RE = re.compile(r"^[0-9A-Fa-f]{32}$")


def juce_vst3_uid(vendor_code: str, plugin_code: str) -> str:
    """Compute the standard 32-char uppercase hex VST3 class UID for a JUCE plugin.

    JUCE derives a plugin's VST3 FUID from the fixed prefix `ABCDEF019182FAEB`
    followed by the 4-character ASCII manufacturer code and 4-character plugin code.
    """
    if len(vendor_code) != 4 or len(plugin_code) != 4:
        raise ValueError("vendor_code and plugin_code must each be exactly 4 ASCII characters.")
    try:
        v_hex = vendor_code.encode("ascii").hex().upper()
        p_hex = plugin_code.encode("ascii").hex().upper()
    except UnicodeEncodeError as exc:
        raise ValueError("vendor_code and plugin_code must be pure ASCII.") from exc
    return f"{JUCE_VST3_UID_PREFIX}{v_hex}{p_hex}"


def validate_vst3_uid(class_uid: str) -> str:
    """Validate and normalize a 32-character hexadecimal VST3 class UID."""
    uid = (class_uid or "").strip()
    if not _HEX32_RE.match(uid):
        raise ValueError(f"Expected 32-character hex VST3 class UID, got {class_uid!r}")
    return uid.upper()


def sanitize_preset_name(name: str) -> str:
    """Sanitize a preset display name for cross-platform safety."""
    raw = (name or "").strip()
    if raw.lower().endswith(".bwpreset"):
        raw = raw[:-9].strip()
    clean = re.sub(r'[<>:"/\\|?*]+', "-", raw).strip(" .")
    if not clean:
        raise ValueError("Preset name must not be empty.")
    return clean


PLUGIN_PROFILES: dict[str, dict[str, Any]] = {
    "vital": {
        "plugin_name": "Vital",
        "plugin_vendor": "Vital Audio",
        "plugin_version": "1.5.5",
        "plugin_uid": juce_vst3_uid("Tyte", "Vita"),
        "is_fx": False,
        "state_format": "json",
        "juce_trailer": False,
    },
    "juce-synth": {
        "plugin_name": "JUCE Synth",
        "plugin_vendor": "Generic",
        "plugin_version": "1.0.0",
        "is_fx": False,
        "state_format": "json",
        "juce_trailer": True,
    },
    "juce-fx": {
        "plugin_name": "JUCE Audio FX",
        "plugin_vendor": "Generic",
        "plugin_version": "1.0.0",
        "is_fx": True,
        "state_format": "json",
        "juce_trailer": True,
    },
    "raw-synth": {
        "plugin_name": "VST3 Synth",
        "plugin_vendor": "Generic",
        "plugin_version": "1.0.0",
        "is_fx": False,
        "state_format": "raw",
        "juce_trailer": False,
    },
    "raw-fx": {
        "plugin_name": "VST3 Audio FX",
        "plugin_vendor": "Generic",
        "plugin_version": "1.0.0",
        "is_fx": True,
        "state_format": "raw",
        "juce_trailer": False,
    },
}


def _default_machine_uuid(hostname: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_DNS, f"bitwig-preset-forge:{hostname}"))


def _empty_chain_node(slot_name: str, tail_code: int = 85) -> NitroNode:
    return NitroNode(
        0x024E,
        [
            (0x02B9, 0x08, slot_name),
            (
                0x08E1,
                0x09,
                NitroNode(
                    0x018F,
                    [
                        (0x02B9, 0x08, "Chain"),
                        (0x2AB8, 0x15, str(uuid.uuid4())),
                        (0x08DF, 0x08, ""),
                        (0x0349, 0x09, NitroNode(0x0033, [(0x02B9, 0x08, ""), (0x0087, 0x12, [])])),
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


def build_remote_controls_node(
    slots: list[tuple[str, str]] | None = None,
    *,
    page_name: str = "Macros",
    page_tag: str = "perform",
) -> NitroNode:
    """Build a Bitwig `0x077D` RemoteControls Nitro node (empty or with 1..8 mapped macro slots)."""
    if not slots:
        return NitroNode(0x077D, [(0x1A7E, 0x12, [])])

    def _range_node() -> NitroNode:
        return NitroNode(
            0x007B,
            [
                (0x411A, 0x05, False),
                (0x0124, 0x07, 0.0),
                (0x0125, 0x07, 1.0),
                (0x037B, 0x07, 0.0),
                (0x0126, 0x01, 0),
                (0x0127, 0x01, 0),
                (0x0BC6, 0x01, 0),
                (0x07C4, 0x07, -1.0),
                (0x0128, 0x01, 1),
                (0x1151, 0x05, True),
                (0x1152, 0x05, True),
            ],
        )

    slot_nodes: list[NitroNode] = []
    for idx, (label, target_path) in enumerate(slots[:8]):
        slot_nodes.append(
            NitroNode(
                0x077C,
                [
                    (0x1A7B, 0x08, label),
                    (0x1A7C, 0x08, target_path),
                    (0x1A7D, 0x09, _range_node()),
                    (0x1A88, 0x01, idx),
                ],
            )
        )

    page_node = NitroNode(
        0x077B,
        [
            (0x1B69, 0x08, page_name),
            (0x1B79, 0x08, page_tag),
            (0x1A7A, 0x12, slot_nodes),
        ],
    )
    return NitroNode(0x077D, [(0x1A7E, 0x12, [page_node])])


def build_remote_controls_bytes(
    *,
    plugin_uid: str,
    slots: list[tuple[str, str]],
    plugin_version: str = "1.0.0",
    page_name: str = "Macros",
    page_tag: str = "perform",
    app_version: str = DEFAULT_APP_VERSION,
) -> bytes:
    """Build a standalone Bitwig 6.1.x `.bwremotecontrols` binary file for any VST3 plugin."""
    uid = validate_vst3_uid(plugin_uid)
    device_id = f"vst3:{uid}:{plugin_version}"
    meta_bytes = encode_meta_map(
        [
            ("application_version_name", 0x08, app_version),
            ("branch", 0x08, DEFAULT_BRANCH),
            ("device_id", 0x08, device_id),
            ("revision_id", 0x08, DEFAULT_REVISION_ID),
            ("revision_no", 0x03, DEFAULT_REVISION_NO),
            ("type", 0x08, "application/bitwig-remote-controls"),
        ]
    )
    off1 = BW_HEADER_LENGTH + len(meta_bytes) + len(BW_META_PADDING)
    hdr = build_bw_header(off1, 0)

    rc_node = build_remote_controls_node(slots, page_name=page_name, page_tag=page_tag)
    root = NitroNode(
        0x07AF,
        [
            (0x1B6E, 0x08, device_id),
            (0x1B6D, 0x09, NitroNode(0x07AE, [(0x1B60, 0x09, rc_node)])),
        ],
    )
    writer = NitroWriter()
    writer.assign_ids(root)
    writer.write_obj(root)
    return hdr + meta_bytes + BW_META_PADDING + bytes(writer.buf)


def encode_state_bytes(
    state: dict[str, Any] | list[Any] | str | bytes | bytearray,
    *,
    state_format: str = "json",
    juce_trailer: bool | None = None,
) -> bytes:
    """Serialize plugin component state bytes from `json`, `raw`, or `juce-base64` input."""
    fmt = state_format.strip().lower()
    if fmt == "json":
        if isinstance(state, (bytes, bytearray)):
            raw = bytes(state)
        elif isinstance(state, str):
            raw = state.encode("utf-8")
        else:
            raw = json.dumps(state, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        use_trailer = bool(juce_trailer) if juce_trailer is not None else False
    elif fmt == "raw":
        if isinstance(state, (bytes, bytearray)):
            raw = bytes(state)
        elif isinstance(state, str):
            raw = state.encode("utf-8")
        else:
            raise TypeError("state_format='raw' requires bytes or str input.")
        use_trailer = bool(juce_trailer) if juce_trailer is not None else False
    elif fmt == "juce-base64":
        if isinstance(state, dict):
            b64_val = state.get("state_base64") or state.get("state") or state.get("data")
            if not isinstance(b64_val, str):
                raise ValueError("JSON object for juce-base64 must contain a 'state_base64' string.")
            raw = base64.b64decode(b64_val.strip())
        elif isinstance(state, (bytes, bytearray)):
            raw = base64.b64decode(bytes(state).strip())
        elif isinstance(state, str):
            stripped = state.strip()
            if stripped.startswith("{"):
                parsed = json.loads(stripped)
                b64_val = parsed.get("state_base64") or parsed.get("state") or parsed.get("data")
                if not isinstance(b64_val, str):
                    raise ValueError("JSON payload for juce-base64 must contain a 'state_base64' string.")
                raw = base64.b64decode(b64_val.strip())
            else:
                raw = base64.b64decode(stripped)
        else:
            raise TypeError("state_format='juce-base64' requires base64 str, bytes, or dict.")
        use_trailer = True if juce_trailer is None else bool(juce_trailer)
    else:
        raise ValueError(f"Unsupported state_format {state_format!r}; expected 'json', 'raw', or 'juce-base64'.")

    if use_trailer and not raw.endswith(JUCE_PRIVATE_DATA_TRAILER):
        raw = raw + JUCE_PRIVATE_DATA_TRAILER
    return raw


def build_steinberg_vstpreset_bytes(
    component_state: bytes | dict[str, Any],
    class_uid: str,
    *,
    controller_state: bytes = b"",
    juce_trailer: bool = False,
) -> bytes:
    """Build a Steinberg VST3 `.vstpreset` binary with `VST3` header and `List`/`Comp`/`Cont` footer."""
    uid = validate_vst3_uid(class_uid)
    if isinstance(component_state, dict):
        comp_bytes = json.dumps(component_state, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    else:
        comp_bytes = bytes(component_state)

    if juce_trailer and not comp_bytes.endswith(JUCE_PRIVATE_DATA_TRAILER):
        comp_bytes = comp_bytes + JUCE_PRIVATE_DATA_TRAILER

    cont_bytes = bytes(controller_state)
    comp_offset = 48
    comp_size = len(comp_bytes)
    cont_offset = comp_offset + comp_size
    cont_size = len(cont_bytes)
    list_offset = cont_offset + cont_size

    header = b"VST3" + struct.pack("<I", 1) + uid.encode("ascii") + struct.pack("<q", list_offset)
    list_chunk = (
        b"List"
        + struct.pack("<I", 2)
        + b"Comp"
        + struct.pack("<qq", comp_offset, comp_size)
        + b"Cont"
        + struct.pack("<qq", cont_offset, cont_size)
    )
    return header + comp_bytes + cont_bytes + list_chunk


def _build_vst3_body_node(
    *,
    class_uid: str,
    plugin_name: str,
    plugin_vendor: str,
    plugin_version: str,
    preset_name: str,
    vstpreset_filename: str,
    is_fx: bool,
    author: str,
    category: str,
    tags: str,
    comment: str,
    plugin_path: str | None = None,
    hostname: str | None = None,
    machine_uuid: str | None = None,
    remote_controls: list[tuple[str, str]] | None = None,
    remote_page_name: str = "Macros",
) -> NitroNode:
    """Construct the Bitwig 6.1.x `0x0561` -> `0x0728` VST3 device Nitro AST cleanly from scratch."""
    eff_host = hostname or socket.gethostname() or "localhost"
    eff_machine = machine_uuid or _default_machine_uuid(eff_host)

    file_refs: list[NitroNode] = []
    if plugin_path:
        file_refs.append(
            NitroNode(
                0x002A,
                [
                    (0x0038, 0x08, eff_host),
                    (0x04CD, 0x08, eff_machine),
                    (0x003A, 0x08, author),
                    (0x003B, 0x08, str(plugin_path)),
                ],
            )
        )

    rc_node = build_remote_controls_node(remote_controls, page_name=remote_page_name)
    device_category = "Audio FX" if is_fx else "Synth"
    device_kind_code = 0 if is_fx else 2

    vst3_device = NitroNode(
        0x0728,
        [
            (0x02B9, 0x08, ""),
            (0x12DE, 0x08, plugin_name),
            (0x009A, 0x08, plugin_name),
            (0x1559, 0x08, preset_name),
            (0x009B, 0x08, plugin_vendor),
            (0x009C, 0x08, device_category),
            (0x009E, 0x08, author),
            (0x009F, 0x08, comment),
            (0x00A1, 0x08, category),
            (0x00A2, 0x08, tags),
            (0x00A3, 0x05, True),
            (0x3550, 0x01, 1),
            (0x009D, 0x01, device_kind_code),
            (0x137E, 0x05, True),
            (0x18F5, 0x09, NitroNode(0x075F, [(0x02B9, 0x08, "MODULATORS"), (0x1A46, 0x12, [])])),
            (0x1A85, 0x09, rc_node),
            (0x1B75, 0x0A, None),
            (0x3A3C, 0x12, []),
            (0x17CD, 0x0A, None),
            (0x1945, 0x12, []),
            (0x1A8C, 0x05, True),
            (0x1A8D, 0x05, bool(remote_controls)),
            (0x1AA9, 0x05, False),
            (0x0C5A, 0x09, NitroNode(0x02B4, [(0x0C5B, 0x12, file_refs)])),
            (0x0BE5, 0x08, vstpreset_filename),
            (0x1318, 0x12, []),
            (0x137A, 0x09, NitroNode(0x037C, [(0x02B9, 0x08, ""), (0x10FF, 0x0A, None)])),
            (0x137C, 0x09, NitroNode(0x04F3, [(0x02B9, 0x08, "OUTPUT_CHAINS"), (0x08E0, 0x12, [])])),
            (0x14FA, 0x09, _empty_chain_node("OUT_FX", tail_code=85)),
            (0x1533, 0x01, 2),
            (0x1809, 0x05, False),
            (0x275C, 0x01, 48),
            (0x0CE4, 0x08, class_uid),
            (0x0C5E, 0x08, plugin_version),
        ],
    )

    return NitroNode(
        0x0561,
        [
            (0x1423, 0x05, False),
            (0x150A, 0x05, True),
            (0x1421, 0x09, vst3_device),
            (0x1422, 0x12, []),
        ],
    )


def build_vst3_bwpreset_bytes(
    *,
    state: dict[str, Any] | list[Any] | str | bytes | bytearray,
    plugin_uid: str,
    plugin_name: str,
    preset_name: str,
    plugin_vendor: str = "Generic",
    plugin_version: str = "1.0.0",
    plugin_path: str | None = None,
    is_fx: bool = False,
    author: str = "",
    category: str = "",
    style: str = "",
    tags: str = "",
    comment: str = "",
    state_format: str = "json",
    juce_trailer: bool | None = None,
    controller_state: bytes = b"",
    remote_controls: list[tuple[str, str]] | None = None,
    remote_page_name: str = "Macros",
    state_uuid: str | None = None,
    app_version: str = DEFAULT_APP_VERSION,
) -> tuple[bytes, dict[str, Any]]:
    """Compile a Bitwig 6.1.x VST3 `.bwpreset` in memory and return `(bytes, metadata_dict)`."""
    uid = validate_vst3_uid(plugin_uid)
    clean_name = sanitize_preset_name(preset_name)
    eff_category = (category or style or ("Audio FX" if is_fx else "Synth")).strip()

    eff_state: Any = state
    if state_format.strip().lower() == "json" and isinstance(state, dict):
        eff_state = dict(state)
        if style and "preset_style" not in eff_state:
            eff_state["preset_style"] = style
        if "preset_name" not in eff_state:
            eff_state["preset_name"] = clean_name

    eff_tags = tags.strip()
    if not eff_tags and isinstance(eff_state, dict):
        raw_tags = eff_state.get("tags")
        if isinstance(raw_tags, list):
            eff_tags = " ".join(str(x) for x in raw_tags if x)
        elif isinstance(raw_tags, str):
            eff_tags = raw_tags.strip()
    if style and style.lower() not in eff_tags.lower():
        eff_tags = f"{eff_tags} {style}".strip()

    eff_comment = comment.strip()
    if not eff_comment and isinstance(eff_state, dict):
        eff_comment = str(eff_state.get("comments") or eff_state.get("comment") or "").strip()

    comp_bytes = encode_state_bytes(eff_state, state_format=state_format, juce_trailer=juce_trailer)
    has_juce_trailer = comp_bytes.endswith(JUCE_PRIVATE_DATA_TRAILER)
    vstpreset_bytes = build_steinberg_vstpreset_bytes(
        comp_bytes,
        uid,
        controller_state=controller_state,
        juce_trailer=False,
    )

    eff_uuid = state_uuid or str(uuid.uuid4())
    vstpreset_fname = f"{eff_uuid}.vstpreset"

    zip_io = io.BytesIO()
    comp_mode = zipfile.ZIP_DEFLATED if len(vstpreset_bytes) <= 65536 else zipfile.ZIP_STORED
    with zipfile.ZipFile(
        zip_io,
        "w",
        compression=comp_mode,
        compresslevel=1 if comp_mode == zipfile.ZIP_DEFLATED else None,
    ) as zf:
        zf.writestr(f"plugin-states/{vstpreset_fname}", vstpreset_bytes)
    zip_tail = zip_io.getvalue()

    root_node = _build_vst3_body_node(
        class_uid=uid,
        plugin_name=plugin_name,
        plugin_vendor=plugin_vendor,
        plugin_version=plugin_version,
        preset_name=clean_name,
        vstpreset_filename=vstpreset_fname,
        is_fx=is_fx,
        author=author,
        category=eff_category,
        tags=eff_tags,
        comment=eff_comment,
        plugin_path=plugin_path,
        remote_controls=remote_controls,
        remote_page_name=remote_page_name,
    )
    writer = NitroWriter()
    writer.assign_ids(root_node)
    writer.write_obj(root_node)
    body_bytes = bytes(writer.buf)

    meta_bytes = encode_meta_map(
        [
            ("application_version_name", 0x08, app_version),
            ("branch", 0x08, DEFAULT_BRANCH),
            ("comment", 0x08, eff_comment),
            ("creator", 0x08, author),
            ("device_category", 0x08, "Audio FX" if is_fx else "Synth"),
            ("device_creator", 0x08, plugin_vendor),
            ("device_id", 0x08, f"vst3:{uid}:{plugin_version}"),
            ("device_name", 0x08, plugin_name),
            ("device_type", 0x08, "audio_to_audio" if is_fx else "note_to_audio"),
            ("preset_category", 0x08, eff_category),
            ("referenced_device_ids", 0x19, []),
            ("referenced_modulator_ids", 0x19, []),
            ("referenced_module_ids", 0x19, []),
            ("referenced_packaged_file_ids", 0x19, []),
            ("revision_id", 0x08, DEFAULT_REVISION_ID),
            ("revision_no", 0x03, DEFAULT_REVISION_NO),
            ("tags", 0x08, eff_tags),
            ("type", 0x08, "application/bitwig-preset"),
        ]
    )

    off1 = BW_HEADER_LENGTH + len(meta_bytes) + len(BW_META_PADDING)
    off2 = off1 + len(body_bytes)
    hdr = build_bw_header(off1, off2)
    full_bytes = hdr + meta_bytes + BW_META_PADDING + body_bytes + zip_tail

    ast_check = verify_bwpreset_bytes(full_bytes)
    info = {
        "preset_name": clean_name,
        "plugin_name": plugin_name,
        "plugin_vendor": plugin_vendor,
        "plugin_version": plugin_version,
        "device_type": "audio_to_audio" if is_fx else "note_to_audio",
        "class_uid": uid,
        "state_format": state_format,
        "juce_trailer": has_juce_trailer,
        "vstpreset_entry": f"plugin-states/{vstpreset_fname}",
        "size_bytes": len(full_bytes),
        "meta_end_offset": off1,
        "zip_pk_offset": off2,
        "ast_verified": ast_check,
    }
    return full_bytes, info


def build_vst3_bwpreset(
    *,
    state: dict[str, Any] | list[Any] | str | bytes | bytearray,
    out_path: str | Path,
    plugin_uid: str,
    plugin_name: str,
    preset_name: str | None = None,
    plugin_vendor: str = "Generic",
    plugin_version: str = "1.0.0",
    plugin_path: str | None = None,
    is_fx: bool = False,
    author: str = "",
    category: str = "",
    style: str = "",
    tags: str = "",
    comment: str = "",
    state_format: str = "json",
    juce_trailer: bool | None = None,
    controller_state: bytes = b"",
    remote_controls: list[tuple[str, str]] | None = None,
    remote_page_name: str = "Macros",
    inotify_safe: bool = False,
    inotify_pause_sec: float = 0.35,
) -> dict[str, Any]:
    """Compile and write a Bitwig 6.1.x VST3 `.bwpreset` file to disk."""
    t0 = time.monotonic()
    out_p = Path(out_path).expanduser().resolve()
    eff_name = preset_name or out_p.stem
    full_bytes, info = build_vst3_bwpreset_bytes(
        state=state,
        plugin_uid=plugin_uid,
        plugin_name=plugin_name,
        preset_name=eff_name,
        plugin_vendor=plugin_vendor,
        plugin_version=plugin_version,
        plugin_path=plugin_path,
        is_fx=is_fx,
        author=author,
        category=category,
        style=style,
        tags=tags,
        comment=comment,
        state_format=state_format,
        juce_trailer=juce_trailer,
        controller_state=controller_state,
        remote_controls=remote_controls,
        remote_page_name=remote_page_name,
    )

    out_p.parent.mkdir(parents=True, exist_ok=True)
    if out_p.exists():
        try:
            existing = out_p.read_bytes()
        except OSError:
            existing = b""
        if existing == full_bytes and not inotify_safe:
            write_mode = "unchanged_noop"
        elif inotify_safe:
            out_p.unlink(missing_ok=True)
            if inotify_pause_sec > 0:
                time.sleep(inotify_pause_sec)
            out_p.write_bytes(full_bytes)
            write_mode = "inotify_safe_unlink_recreate"
        else:
            with open(out_p, "r+b") as fh:
                fh.seek(0)
                fh.write(full_bytes)
                fh.truncate()
            write_mode = "in_place_same_inode"
    else:
        out_p.write_bytes(full_bytes)
        write_mode = "created"

    return {
        "ok": True,
        "elapsed_ms": round((time.monotonic() - t0) * 1000.0, 2),
        "path": str(out_p),
        "write_mode": write_mode,
        **info,
    }


def verify_vst3_bwpreset(path: str | Path) -> dict[str, Any]:
    """Verify binary header, Nitro AST bounds, ZIP `.vstpreset` Steinberg header, and `Comp`/`Cont` chunks."""
    raw = Path(path).read_bytes()
    hdr = parse_bw_header(raw)
    ast_check = verify_bwpreset_bytes(raw)
    off2 = int(hdr["zip_offset"])
    if off2 <= 0 or raw[off2 : off2 + 4] != b"PK\x03\x04":
        raise ValueError(f"ZIP PK signature missing at zip_offset={off2}")

    with zipfile.ZipFile(io.BytesIO(raw[off2:])) as zf:
        names = zf.namelist()
        if len(names) != 1 or not names[0].startswith("plugin-states/") or not names[0].endswith(".vstpreset"):
            raise ValueError(f"Unexpected ZIP entries: {names}")
        zb = zf.read(names[0])

    if zb[:8] != b"VST3\x01\x00\x00\x00":
        raise ValueError("Invalid Steinberg VST3 .vstpreset header")
    uid = zb[8:40].decode("ascii")
    (list_off,) = struct.unpack_from("<q", zb, 40)
    if zb[list_off : list_off + 4] != b"List":
        raise ValueError("Missing Steinberg List chunk at list_offset")
    (chunk_count,) = struct.unpack_from("<I", zb, list_off + 4)
    chunks: dict[str, dict[str, int]] = {}
    pos = list_off + 8
    for _ in range(chunk_count):
        cid = zb[pos : pos + 4].decode("ascii", errors="replace")
        c_off, c_size = struct.unpack_from("<qq", zb, pos + 4)
        chunks[cid] = {"offset": c_off, "size": c_size}
        pos += 20

    if "Comp" not in chunks or "Cont" not in chunks:
        raise ValueError(f"Missing Comp/Cont entries in Steinberg List chunk: {list(chunks)}")

    comp = chunks["Comp"]
    comp_bytes = zb[comp["offset"] : comp["offset"] + comp["size"]]
    has_juce = comp_bytes.endswith(JUCE_PRIVATE_DATA_TRAILER)
    payload_bytes = comp_bytes[: -len(JUCE_PRIVATE_DATA_TRAILER)] if has_juce else comp_bytes

    json_valid = False
    json_keys = 0
    try:
        parsed = json.loads(payload_bytes.decode("utf-8"))
        json_valid = True
        if isinstance(parsed, dict):
            json_keys = len(parsed)
    except Exception:
        pass

    return {
        "ok": True,
        "class_uid": uid,
        "zip_entry": names[0],
        "chunks": chunks,
        "juce_trailer": has_juce,
        "payload_size_bytes": len(payload_bytes),
        "json_valid": json_valid,
        "json_top_level_keys": json_keys,
        "ast_objects_verified": ast_check["objects_verified"],
        "size_bytes": len(raw),
    }


def _parse_remote_control_arg(spec: str) -> tuple[str, str]:
    if "=" not in spec:
        raise ValueError(f"Invalid --remote-control '{spec}'; expected 'LABEL=TARGET_PATH' (e.g. 'CUTOFF=CONTENTS/PID0')")
    label, target = spec.split("=", 1)
    label = label.strip()
    target = target.strip()
    if not label or not target:
        raise ValueError(f"Invalid --remote-control '{spec}'; both label and target path are required.")
    return label, target


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="bw-build-vst3",
        description="Zero-GUI, pure-stdlib Bitwig Studio 6.1.x VST3 .bwpreset binary compiler.",
    )
    ap.add_argument("--state", "--patch", dest="state", required=True, help="Input plugin state file (JSON, raw binary, or base64)")
    ap.add_argument("-o", "--out", "--output", dest="out", required=True, help="Output .bwpreset path")
    ap.add_argument("--name", default=None, help="Preset display name (defaults to output filename stem)")
    ap.add_argument(
        "--plugin-preset",
        choices=sorted(PLUGIN_PROFILES.keys()),
        default=None,
        help="Optional plugin profile defaults (vital, juce-synth, juce-fx, raw-synth, raw-fx)",
    )
    ap.add_argument("--plugin-uid", default=None, help="32-char uppercase hex VST3 class UID")
    ap.add_argument(
        "--juce-ids",
        default=None,
        help="Derive JUCE VST3 class UID from 'VENDOR:PLUGIN' 4-char ASCII codes (e.g. 'Tyte:Vita')",
    )
    ap.add_argument("--plugin-name", default=None, help="VST3 plugin display name (e.g. 'Vital', 'Surge XT')")
    ap.add_argument("--plugin-vendor", default=None, help="VST3 plugin vendor/manufacturer name")
    ap.add_argument("--plugin-version", default=None, help="VST3 plugin version string (default: 1.0.0)")
    ap.add_argument("--plugin-path", default=None, help="Optional filesystem path to the .vst3 bundle")
    ap.add_argument("--fx", action="store_true", help="Compile as an Audio FX plugin (audio_to_audio)")
    ap.add_argument("--author", default="", help="Preset author / creator name")
    ap.add_argument("--category", default="", help="Bitwig preset category (e.g. Bass, Lead, Pad, Vocal FX)")
    ap.add_argument("--style", default="", help="Optional style tag (also synced into JSON state if absent)")
    ap.add_argument("--tags", default="", help="Space-separated Bitwig preset tags")
    ap.add_argument("--comment", default="", help="Preset comment / description")
    ap.add_argument(
        "--state-format",
        choices=("json", "raw", "juce-base64"),
        default=None,
        help="Input state encoding format (default: profile default or 'json')",
    )
    trailer_grp = ap.add_mutually_exclusive_group()
    trailer_grp.add_argument("--juce-trailer", dest="juce_trailer", action="store_true", default=None, help="Append 32-byte JUCEPrivateData trailer")
    trailer_grp.add_argument("--no-juce-trailer", dest="juce_trailer", action="store_false", default=None, help="Omit JUCEPrivateData trailer")
    ap.add_argument("--controller-state", default=None, help="Optional binary file for Steinberg 'Cont' chunk")
    ap.add_argument(
        "--remote-control",
        action="append",
        default=[],
        help="Map a Bitwig Remote Control slot 'LABEL=TARGET_PATH' (repeatable, up to 8)",
    )
    ap.add_argument("--remote-page-name", default="Macros", help="Remote Controls page name (default: Macros)")
    ap.add_argument("--inotify-safe", action="store_true", help="Unlink + pause before recreating existing file")
    ap.add_argument("--inotify-pause-ms", type=int, default=350, help="Pause in ms for --inotify-safe (default: 350)")
    ap.add_argument("--verify", action="store_true", help="Run round-trip binary + ZIP .vstpreset verification")
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = build_arg_parser()
    args = ap.parse_args(argv)

    profile = dict(PLUGIN_PROFILES[args.plugin_preset]) if args.plugin_preset else {}

    plugin_uid = args.plugin_uid or profile.get("plugin_uid")
    if args.juce_ids:
        if ":" not in args.juce_ids:
            ap.error("--juce-ids must be formatted as 'VENDOR:PLUGIN' (two 4-char ASCII codes)")
        v_code, p_code = args.juce_ids.split(":", 1)
        plugin_uid = juce_vst3_uid(v_code, p_code)
    if not plugin_uid:
        ap.error("Provide --plugin-uid <32-hex>, --juce-ids <4CC:4CC>, or --plugin-preset vital")

    plugin_name = args.plugin_name or profile.get("plugin_name")
    if not plugin_name:
        ap.error("Provide --plugin-name (or --plugin-preset)")

    plugin_vendor = args.plugin_vendor or profile.get("plugin_vendor") or "Generic"
    plugin_version = args.plugin_version or profile.get("plugin_version") or "1.0.0"
    is_fx = bool(args.fx or profile.get("is_fx", False))
    state_format = args.state_format or profile.get("state_format") or "json"
    juce_trailer = args.juce_trailer if args.juce_trailer is not None else profile.get("juce_trailer")

    state_path = Path(args.state).expanduser().resolve()
    if not state_path.is_file():
        print(json.dumps({"ok": False, "error": f"State file not found: {state_path}"}))
        return 1

    if state_format == "json":
        state_payload: Any = json.loads(state_path.read_text(encoding="utf-8"))
    elif state_format == "raw":
        state_payload = state_path.read_bytes()
    else:
        state_payload = state_path.read_text(encoding="utf-8")

    cont_bytes = b""
    if args.controller_state:
        cont_path = Path(args.controller_state).expanduser().resolve()
        if not cont_path.is_file():
            print(json.dumps({"ok": False, "error": f"Controller state file not found: {cont_path}"}))
            return 1
        cont_bytes = cont_path.read_bytes()

    rc_slots = [_parse_remote_control_arg(s) for s in args.remote_control] or None

    try:
        res = build_vst3_bwpreset(
            state=state_payload,
            out_path=args.out,
            plugin_uid=plugin_uid,
            plugin_name=plugin_name,
            preset_name=args.name,
            plugin_vendor=plugin_vendor,
            plugin_version=plugin_version,
            plugin_path=args.plugin_path,
            is_fx=is_fx,
            author=args.author,
            category=args.category,
            style=args.style,
            tags=args.tags,
            comment=args.comment,
            state_format=state_format,
            juce_trailer=juce_trailer,
            controller_state=cont_bytes,
            remote_controls=rc_slots,
            remote_page_name=args.remote_page_name,
            inotify_safe=bool(args.inotify_safe),
            inotify_pause_sec=max(0.0, float(args.inotify_pause_ms) / 1000.0),
        )
    except (ValueError, TypeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}))
        return 1

    if args.verify:
        res["verification"] = verify_vst3_bwpreset(Path(res["path"]))
    print(json.dumps(res, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
