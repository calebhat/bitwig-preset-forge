"""Low-level Bitwig Studio 6 (`BtWg0003`) Nitro binary codec, header builder, and AST verifier."""

from __future__ import annotations

import struct
import uuid
from typing import Any

BW_HEADER_PREFIX = b"BtWg0003000200c6"
BW_HEADER_LENGTH = 42
BW_META_PADDING = (b" " * 5000) + b"\n"

# Bitwig 6.1.x release metadata defaults
DEFAULT_APP_VERSION = "6.1.10"
DEFAULT_BRANCH = "releases"
DEFAULT_REVISION_ID = "cbeae014e98837276fda94e175f5c63e66770d79"
DEFAULT_REVISION_NO = 165070


def encode_bw_str(s: str) -> bytes:
    """Encode a Bitwig Nitro string (ASCII u32-prefixed, or high-bit UTF-16BE for non-ASCII)."""
    try:
        raw = s.encode("ascii")
        return struct.pack(">I", len(raw)) + raw
    except UnicodeEncodeError:
        u16 = s.encode("utf-16-be")
        return struct.pack(">I", 0x80000000 | (len(u16) // 2)) + u16


def build_bw_header(body_offset: int, zip_offset: int = 0) -> bytes:
    """Build the 42-byte ASCII `BtWg0003000200c6` container header."""
    if body_offset < BW_HEADER_LENGTH or body_offset > 0xFFFFFFFF:
        raise ValueError(f"Invalid body_offset: {body_offset}")
    if zip_offset < 0 or zip_offset > 0xFFFFFFFF:
        raise ValueError(f"Invalid zip_offset: {zip_offset}")
    hdr = f"BtWg0003000200c6{body_offset:08x}00000000{zip_offset:08x}00".encode("ascii")
    assert len(hdr) == BW_HEADER_LENGTH
    return hdr


def parse_bw_header(raw: bytes) -> dict[str, Any]:
    """Parse the 42-byte `BtWg0003` header and return magic, version, body_offset, and zip_offset."""
    if len(raw) < BW_HEADER_LENGTH or not raw.startswith(b"BtWg0003"):
        raise ValueError("Not a valid Bitwig BtWg0003 container (missing BtWg0003 magic)")
    magic = raw[0:4].decode("ascii", errors="replace")
    format_ver = raw[4:8].decode("ascii", errors="replace")
    sub_ver = raw[8:12].decode("ascii", errors="replace")
    flags_hex = raw[12:16].decode("ascii", errors="replace")
    body_offset = int(raw[16:24].decode("ascii"), 16)
    reserved_hex = raw[24:32].decode("ascii", errors="replace")
    zip_offset = int(raw[32:40].decode("ascii"), 16)
    trailer_hex = raw[40:42].decode("ascii", errors="replace")
    return {
        "magic": magic,
        "format_version": format_ver,
        "sub_version": sub_ver,
        "flags": flags_hex,
        "body_offset": body_offset,
        "reserved": reserved_hex,
        "zip_offset": zip_offset,
        "trailer": trailer_hex,
    }


class NitroNode:
    """Represents a Bitwig Nitro binary object (`cid`, ordered `(fid, type_tag, value)` fields)."""

    def __init__(self, cid: int, fields: list[tuple[int, int, Any]] | None = None) -> None:
        self.cid = cid
        self.fields: list[tuple[int, int, Any]] = list(fields or [])
        self.assigned_id: int = 0


class NitroRef:
    """Represents a 1-based Nitro object reference (`cid=1` or `cid=2`) resolved during serialization."""

    def __init__(self, kind: int, target: NitroNode | int) -> None:
        self.kind = kind
        self.target = target


class NitroWriter:
    """Lossless Bitwig Nitro binary AST serializer."""

    def __init__(self) -> None:
        self.buf = bytearray()
        self.counter = 0

    def assign_ids(self, node: Any) -> None:
        if isinstance(node, NitroRef):
            return
        if isinstance(node, NitroNode):
            self.counter += 1
            node.assigned_id = self.counter
            for _fid, t, val in node.fields:
                if t == 0x09:
                    self.assign_ids(val)
                elif t == 0x12:
                    for item in val:
                        self.assign_ids(item)

    def write_u8(self, v: int) -> None:
        self.buf.append(v & 0xFF)

    def write_i16(self, v: int) -> None:
        self.buf.extend(struct.pack(">h", int(v)))

    def write_i32(self, v: int) -> None:
        self.buf.extend(struct.pack(">i", int(v)))

    def write_u32(self, v: int) -> None:
        self.buf.extend(struct.pack(">I", int(v)))

    def write_i64(self, v: int) -> None:
        self.buf.extend(struct.pack(">q", int(v)))

    def write_f32(self, v: float) -> None:
        self.buf.extend(struct.pack(">f", float(v)))

    def write_f64(self, v: float) -> None:
        self.buf.extend(struct.pack(">d", float(v)))

    def write_str(self, s: str) -> None:
        self.buf.extend(encode_bw_str(s))

    def write_obj(self, obj: NitroNode | NitroRef) -> None:
        if isinstance(obj, NitroRef):
            self.write_u32(obj.kind)
            tid = obj.target.assigned_id if isinstance(obj.target, NitroNode) else int(obj.target)
            if tid <= 0:
                raise RuntimeError("Unassigned NitroRef target ID")
            self.write_u32(tid)
            return
        self.write_u32(obj.cid)
        for fid, t, val in obj.fields:
            self.write_u32(fid)
            self.write_u8(t)
            self.write_val(t, val)
        self.write_u32(0)

    def write_val(self, t: int, val: Any) -> None:
        if t == 0x01:
            self.write_u8(int(val))
        elif t == 0x02:
            self.write_i16(int(val))
        elif t == 0x03:
            self.write_i32(int(val))
        elif t == 0x04:
            self.write_i64(int(val))
        elif t == 0x05:
            self.write_u8(1 if bool(val) else 0)
        elif t == 0x06:
            self.write_f32(float(val))
        elif t == 0x07:
            self.write_f64(float(val))
        elif t == 0x08:
            self.write_str(str(val))
        elif t == 0x09:
            self.write_obj(val)
        elif t == 0x0A:
            pass
        elif t == 0x0B:
            tid = val.assigned_id if isinstance(val, NitroNode) else int(val)
            self.write_u32(tid)
        elif t == 0x0D:
            b = bytes(val)
            self.write_u32(len(b))
            self.buf.extend(b)
        elif t == 0x12:
            for item in val:
                self.write_obj(item)
            self.write_u32(3)
        elif t == 0x15:
            self.buf.extend(uuid.UUID(str(val)).bytes)
        elif t == 0x16:
            r, g, b_c, a = val
            self.buf.extend(struct.pack(">4f", float(r), float(g), float(b_c), float(a)))
        elif t == 0x19:
            items = list(val)
            self.write_u32(len(items))
            for s in items:
                self.write_str(str(s))
        else:
            raise ValueError(f"Unsupported Nitro type tag 0x{t:02x}")


def encode_meta_map(entries: list[tuple[str, int, Any]]) -> bytes:
    """Encode the Bitwig `meta` key-value block that follows the 42-byte ASCII header."""
    w = NitroWriter()
    w.write_u32(4)
    w.write_str("meta")
    for key, t, val in entries:
        w.write_u32(1)
        w.write_str(key)
        w.write_u8(t)
        w.write_val(t, val)
    w.write_u32(0)
    return bytes(w.buf)


class NitroReader:
    """Lossless Bitwig Nitro binary reader for metadata maps and binary AST chunks."""

    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.data = data
        self.pos = pos
        self.obj_count = 0

    def u8(self) -> int:
        v = self.data[self.pos]
        self.pos += 1
        return v

    def i16(self) -> int:
        (v,) = struct.unpack_from(">h", self.data, self.pos)
        self.pos += 2
        return v

    def i32(self) -> int:
        (v,) = struct.unpack_from(">i", self.data, self.pos)
        self.pos += 4
        return v

    def u32(self) -> int:
        (v,) = struct.unpack_from(">I", self.data, self.pos)
        self.pos += 4
        return v

    def i64(self) -> int:
        (v,) = struct.unpack_from(">q", self.data, self.pos)
        self.pos += 8
        return v

    def f32(self) -> float:
        (v,) = struct.unpack_from(">f", self.data, self.pos)
        self.pos += 4
        return v

    def f64(self) -> float:
        (v,) = struct.unpack_from(">d", self.data, self.pos)
        self.pos += 8
        return v

    def read_str(self) -> str:
        n = self.u32()
        if n & 0x80000000:
            blen = (n & 0x7FFFFFFF) * 2
            s = self.data[self.pos : self.pos + blen].decode("utf-16-be")
            self.pos += blen
            return s
        s = self.data[self.pos : self.pos + n].decode("ascii", errors="replace")
        self.pos += n
        return s

    def read_val(self, t: int) -> Any:
        if t == 0x01:
            return self.u8()
        if t == 0x02:
            return self.i16()
        if t == 0x03:
            return self.i32()
        if t == 0x04:
            return self.i64()
        if t == 0x05:
            return bool(self.u8())
        if t == 0x06:
            return self.f32()
        if t == 0x07:
            return self.f64()
        if t == 0x08:
            return self.read_str()
        if t == 0x09:
            return self.read_obj()
        if t == 0x0A:
            return None
        if t == 0x0B:
            return ("obj_id", self.u32())
        if t == 0x0D:
            n = self.u32()
            b = self.data[self.pos : self.pos + n]
            self.pos += n
            return b
        if t == 0x0E:
            n = self.u32()
            b = self.data[self.pos : self.pos + 2 * n]
            self.pos += 2 * n
            return b
        if t in (0x0F, 0x11):
            n = self.u32()
            b = self.data[self.pos : self.pos + 4 * n]
            self.pos += 4 * n
            return b
        if t in (0x10, 0x17):
            n = self.u32()
            b = self.data[self.pos : self.pos + 8 * n]
            self.pos += 8 * n
            return b
        if t == 0x12:
            items: list[Any] = []
            while True:
                (cid,) = struct.unpack_from(">I", self.data, self.pos)
                if cid == 3:
                    self.pos += 4
                    break
                items.append(self.read_obj())
            return items
        if t == 0x15:
            u = str(uuid.UUID(bytes=self.data[self.pos : self.pos + 16]))
            self.pos += 16
            return u
        if t == 0x16:
            vals = struct.unpack_from(">4f", self.data, self.pos)
            self.pos += 16
            return vals
        if t == 0x19:
            count = self.u32()
            return [self.read_str() for _ in range(count)]
        raise ValueError(f"Unsupported Nitro type tag 0x{t:02x} at byte {self.pos - 1}")

    def read_obj(self) -> dict[str, Any]:
        cid = self.u32()
        if cid in (1, 2):
            return {"ref_kind": cid, "target_id": self.u32()}
        self.obj_count += 1
        fields: list[tuple[int, int, Any]] = []
        while True:
            fid = self.u32()
            if fid == 0:
                break
            t = self.u8()
            val = self.read_val(t)
            fields.append((fid, t, val))
        return {"cid": cid, "fields": fields}

    def read_meta_map(self) -> dict[str, Any]:
        tag = self.u32()
        if tag != 4:
            raise ValueError(f"Expected meta block tag 4, got {tag}")
        label = self.read_str()
        if label != "meta":
            raise ValueError(f"Expected 'meta' header, got {label!r}")
        meta: dict[str, Any] = {}
        while True:
            marker = self.u32()
            if marker == 0:
                break
            if marker != 1:
                raise ValueError(f"Unexpected meta entry marker {marker}")
            key = self.read_str()
            t = self.u8()
            meta[key] = self.read_val(t)
        return meta


def verify_bwpreset_bytes(raw: bytes) -> dict[str, Any]:
    """Losslessly parse `raw` from `body_offset` to `zip_offset/EOF` to prove zero binary corruption."""
    hdr = parse_bw_header(raw)
    off1 = int(hdr["body_offset"])
    off2 = int(hdr["zip_offset"])
    end = off2 if off2 > 0 else len(raw)
    if off1 >= end or end > len(raw):
        raise ValueError(f"Invalid Bitwig body range: body_offset={off1}, end={end}, len={len(raw)}")
    reader = NitroReader(raw, pos=off1)
    reader.read_obj()
    if reader.pos != end:
        raise ValueError(f"AST byte-boundary mismatch: ended at {reader.pos}, expected {end}")
    return {"off1": off1, "off2": off2, "end": end, "objects_verified": reader.obj_count}
