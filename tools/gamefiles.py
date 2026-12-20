#!/usr/bin/env python3
"""gamefiles.py — read-only access to a Star Citizen install, for the sync tools.

Two readers, both minimal and both offline:

  P4k       the game's Data.p4k archive: a zip64 whose extra fields are not
            standard (Python's zipfile refuses it), so its central directory is
            parsed here by hand. Stored, deflate and zstd (method 100) entries;
            zstd needs `pip install zstandard` (tools only, not the server).
  DataCore  Game2.dcb, the game's record database: just the record table
            (name, file, struct, GUID). Enough to turn a GUID a planet file
            names into "EntityClassDefinition.Kopion_Forest"; property values
            are not decoded. Version 8 only (5.0): its records are 36 bytes.

Nothing here writes to the install or reaches the network.
"""
from __future__ import annotations

import struct
import zlib

DCB_RECORD_SIZE = {8: 36}


class P4k:
    """Index of Data.p4k by lowercased forward-slash path."""

    def __init__(self, path: str):
        self.path = path
        self.entries: dict[str, tuple] = {}
        with open(path, "rb") as f:
            f.seek(0, 2)
            end = f.tell()
            f.seek(max(0, end - 65536 - 22))
            tail = f.read()
            eocd = tail.rfind(b"PK\x05\x06")
            loc = tail.rfind(b"PK\x06\x07", 0, eocd)
            if eocd < 0 or loc < 0:
                raise ValueError(f"{path}: not a zip64 archive")
            f.seek(struct.unpack_from("<Q", tail, loc + 8)[0])
            z64 = f.read(56)
            if z64[:4] != b"PK\x06\x06":
                raise ValueError(f"{path}: bad zip64 end record")
            total, cd_size, cd_off = struct.unpack_from("<QQQ", z64, 32)
            f.seek(cd_off)
            cd = f.read(cd_size)
        p = 0
        for _ in range(total):
            if cd[p:p + 4] != b"PK\x01\x02":
                raise ValueError(f"{path}: central directory out of step at {p}")
            flags, method = struct.unpack_from("<HH", cd, p + 8)
            csize, usize = struct.unpack_from("<II", cd, p + 20)
            nlen, xlen, clen = struct.unpack_from("<HHH", cd, p + 28)
            off = struct.unpack_from("<I", cd, p + 42)[0]
            name = cd[p + 46:p + 46 + nlen].decode("utf-8", "replace")
            extra = cd[p + 46 + nlen:p + 46 + nlen + xlen]
            q = 0
            while q + 4 <= len(extra):
                tp, ln = struct.unpack_from("<HH", extra, q)
                if tp == 1:      # zip64 sizes/offset, present only where the 32-bit field is full
                    r = q + 4
                    if usize == 0xFFFFFFFF:
                        usize = struct.unpack_from("<Q", extra, r)[0]; r += 8
                    if csize == 0xFFFFFFFF:
                        csize = struct.unpack_from("<Q", extra, r)[0]; r += 8
                    if off == 0xFFFFFFFF:
                        off = struct.unpack_from("<Q", extra, r)[0]
                q += 4 + ln
            key = name.replace("\\", "/").lower()
            self.entries[key] = (name, method, csize, usize, off, bool(flags & 1))
            p += 46 + nlen + xlen + clen

    def names(self, prefix: str = "") -> list[str]:
        prefix = prefix.lower()
        return [k for k in self.entries if k.startswith(prefix)]

    def read(self, path: str) -> bytes:
        name, method, csize, usize, off, enc = self.entries[path.replace("\\", "/").lower()]
        if enc:
            raise ValueError(f"{name}: encrypted entry")
        with open(self.path, "rb") as f:
            f.seek(off)
            head = f.read(30)
            nlen, xlen = struct.unpack_from("<HH", head, 26)
            f.seek(off + 30 + nlen + xlen)
            raw = f.read(csize)
        if method == 0:
            return raw
        if method == 8:
            return zlib.decompress(raw, -15)
        if method == 100:
            try:
                import zstandard
            except ImportError as exc:  # pragma: no cover - environment
                raise SystemExit("reading Data.p4k needs `pip install zstandard`") from exc
            return zstandard.ZstdDecompressor().decompress(raw, max_output_size=usize)
        raise ValueError(f"{name}: compression method {method}")


def cig_guid(b: bytes) -> str:
    """A DataCore GUID as the game writes it in text: two little-endian
    halves, the high half first."""
    h = lambda *ix: "".join(f"{b[i]:02x}" for i in ix)  # noqa: E731
    return f"{h(7, 6, 5, 4)}-{h(3, 2)}-{h(1, 0)}-{h(15, 14)}-{h(13, 12, 11, 10, 9, 8)}"


def datacore_records(dcb: bytes) -> dict[str, str]:
    """{record GUID: record name} from a Game2.dcb image, e.g.
    'cade2c71-2468-4e20-8bca-56d63f3da2db' -> 'EntityClassDefinition.MineableRock_FPS_Dolivine_v5'."""
    version = struct.unpack_from("<i", dcb, 4)[0]
    rec_size = DCB_RECORD_SIZE.get(version)
    if rec_size is None:
        raise ValueError(f"DataCore version {version} not supported (known: {sorted(DCB_RECORD_SIZE)})")
    counts = struct.unpack_from("<26I", dcb, 16)
    n_struct, n_prop, n_enum, n_map, n_rec = counts[:5]
    # counts[5:24] count the value arrays (bool, int8..int64, uint8..uint64,
    # single, double, guid, string, locale, enum, strong, weak, reference,
    # enum option); this is each one's element size, in the same order.
    elem = (1, 1, 2, 4, 8, 1, 2, 4, 8, 4, 8, 16, 4, 4, 4, 8, 8, 20, 4)
    text_len, blob_len = counts[24], counts[25]
    rec_off = 16 + 26 * 4 + 16 * n_struct + 12 * n_prop + 8 * n_enum + 8 * n_map
    values_len = sum(c * s for c, s in zip(counts[5:24], elem))
    blob_off = rec_off + rec_size * n_rec + values_len + text_len
    if blob_off + blob_len > len(dcb):
        raise ValueError("DataCore layout does not fit the file")
    out = {}
    for i in range(n_rec):
        o = rec_off + i * rec_size
        name_off = struct.unpack_from("<I", dcb, o)[0]
        guid = cig_guid(dcb[o + 16:o + 32])
        s = blob_off + name_off
        out[guid] = dcb[s:dcb.index(b"\0", s)].decode("utf-8", "replace")
    return out


def localization(ini: bytes) -> dict[str, str]:
    """global.ini as {lowercased key: text}. Keys may carry a ',P' flag."""
    out = {}
    for line in ini.decode("utf-8-sig", "replace").splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            out[k.split(",")[0].strip().lower()] = v.strip()
    return out
