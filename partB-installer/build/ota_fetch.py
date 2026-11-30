#!/usr/bin/env python3
"""
Pull ONE partition image (e.g. init_boot) out of a remote full A/B OTA zip, with HTTP
range requests -- a few MB transferred instead of the 1.2 GB zip.

Why this exists: a Magisk-patched init_boot only boots the exact stock build it was
patched from, and Xiaomi ships a new build every few months. Shipping one pre-patched
image per build cannot keep up (and the CI-built bundles ship none at all, since the
images are gitignored). Every full OTA Google hosts for these units contains the
stock init_boot, so the installer can fetch the right one for the unit in hand and
patch it ON the unit with the bundled Magisk.

Integrity: payload.bin's manifest carries the SHA-256 of every partition's final
image; we refuse anything that does not match it. The zip's metadata also states the
post-build fingerprint, and the image itself carries ro.bootimage.build.fingerprint --
stage_magisk hard-gates on the latter against the live unit.

Pure stdlib. Handles full OTAs only (REPLACE/REPLACE_BZ/REPLACE_XZ/ZERO ops); a delta
OTA is refused, since its init_boot cannot be rebuilt without the source image.

CLI:
  python ota_fetch.py <ota-url> --metadata
  python ota_fetch.py <ota-url> --list
  python ota_fetch.py <ota-url> --part init_boot -o init_boot.img
"""
import bz2, hashlib, lzma, struct, sys, urllib.request, zlib

UA = {"User-Agent": "ota-fetch/1"}


class OtaError(Exception):
    pass


class RemoteOta:
    def __init__(self, url, timeout=60):
        self.url, self.timeout = url, timeout
        req = urllib.request.Request(url, method="HEAD", headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as r:
            self.size = int(r.headers["Content-Length"])
            if r.headers.get("Accept-Ranges", "").lower() != "bytes":
                raise OtaError("server does not support range requests")
        self._members = self._central_directory()
        self._payload = None

    def _get(self, off, n):
        if n <= 0:
            return b""
        req = urllib.request.Request(
            self.url, headers=dict(UA, Range=f"bytes={off}-{off + n - 1}"))
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            data = r.read()
        if len(data) != n:
            raise OtaError(f"short read at {off}: {len(data)} != {n}")
        return data

    # ---- zip ----------------------------------------------------------------
    def _central_directory(self):
        tail_n = min(self.size, 65536 + 22)
        tail = self._get(self.size - tail_n, tail_n)
        i = tail.rfind(b"PK\x05\x06")
        if i < 0:
            raise OtaError("not a zip (no end-of-central-directory record)")
        cd_size, cd_off = struct.unpack_from("<II", tail, i + 12)
        if cd_off == 0xFFFFFFFF or cd_size == 0xFFFFFFFF:
            j = tail.rfind(b"PK\x06\x06")
            if j < 0:
                raise OtaError("zip64 EOCD missing")
            cd_size, cd_off = struct.unpack_from("<QQ", tail, j + 40)
        cd = self._get(cd_off, cd_size)
        members, p = {}, 0
        while p + 46 <= len(cd) and cd[p:p + 4] == b"PK\x01\x02":
            meth, = struct.unpack_from("<H", cd, p + 10)
            csz, usz = struct.unpack_from("<II", cd, p + 20)
            nl, el, cl = struct.unpack_from("<HHH", cd, p + 28)
            lho, = struct.unpack_from("<I", cd, p + 42)
            name = cd[p + 46:p + 46 + nl].decode("utf-8", "replace")
            extra = cd[p + 46 + nl:p + 46 + nl + el]
            q = 0
            while q + 4 <= len(extra):                     # zip64 extended info
                hid, hl = struct.unpack_from("<HH", extra, q)
                if hid == 1:
                    r = q + 4
                    if usz == 0xFFFFFFFF:
                        usz, = struct.unpack_from("<Q", extra, r); r += 8
                    if csz == 0xFFFFFFFF:
                        csz, = struct.unpack_from("<Q", extra, r); r += 8
                    if lho == 0xFFFFFFFF:
                        lho, = struct.unpack_from("<Q", extra, r); r += 8
                q += 4 + hl
            members[name] = (meth, csz, lho)
            p += 46 + nl + el + cl
        return members

    def _member(self, name):
        if name not in self._members:
            raise OtaError(f"{name} not in OTA zip")
        meth, csz, lho = self._members[name]
        lh = self._get(lho, 30)
        if lh[:4] != b"PK\x03\x04":
            raise OtaError(f"bad local header for {name}")
        nl, el = struct.unpack_from("<HH", lh, 26)
        return meth, csz, lho + 30 + nl + el

    def metadata(self):
        """META-INF/com/android/metadata as {key: value}."""
        meth, csz, off = self._member("META-INF/com/android/metadata")
        raw = self._get(off, csz)
        if meth == 8:
            raw = zlib.decompress(raw, -15)
        elif meth != 0:
            raise OtaError(f"metadata uses unsupported zip method {meth}")
        out = {}
        for ln in raw.decode("utf-8", "replace").splitlines():
            if "=" in ln:
                k, v = ln.split("=", 1)
                out[k.strip()] = v.strip()
        return out

    # ---- payload.bin --------------------------------------------------------
    def _load_payload(self):
        if self._payload:
            return self._payload
        meth, _, base = self._member("payload.bin")
        if meth != 0:
            raise OtaError("payload.bin is compressed inside the zip (expected STORED)")
        hdr = self._get(base, 24)
        if hdr[:4] != b"CrAU":
            raise OtaError("payload.bin magic is not CrAU")
        ver, msize = struct.unpack_from(">QQ", hdr, 4)
        if ver != 2:
            raise OtaError(f"unsupported payload version {ver}")
        sigsize, = struct.unpack_from(">I", hdr, 20)
        manifest = self._get(base + 24, msize)
        block, parts = 4096, {}
        for f, v in _fields(manifest):
            if f == 3:
                block = v
            elif f == 13:
                name, ops, info = None, [], {}
                for g, w in _fields(v):
                    if g == 1:
                        name = w.decode()
                    elif g == 6:
                        raise OtaError(f"{name or 'partition'} has old_partition_info: "
                                       "this is a delta OTA, need a FULL OTA")
                    elif g == 7:
                        info = dict(_fields(w))
                    elif g == 8:
                        op = {"type": 0, "off": 0, "len": 0, "dst": []}
                        for h, x in _fields(w):
                            if h == 1: op["type"] = x
                            elif h == 2: op["off"] = x
                            elif h == 3: op["len"] = x
                            elif h == 6:
                                e = dict(_fields(x))
                                op["dst"].append((e.get(1, 0), e.get(2, 0)))
                        ops.append(op)
                parts[name] = (ops, info)
        self._payload = (base + 24 + msize + sigsize, block, parts)
        return self._payload

    def partitions(self):
        _, _, parts = self._load_payload()
        return {n: info.get(1) for n, (ops, info) in parts.items()}

    def partition(self, name):
        """The partition's full image bytes, SHA-256-verified against the manifest."""
        data_base, block, parts = self._load_payload()
        if name not in parts:
            raise OtaError(f"partition {name!r} not in this OTA")
        ops, info = parts[name]
        total, want = info.get(1), info.get(2)
        if not total or not want:
            raise OtaError(f"{name}: manifest has no size/hash")
        buf = bytearray(total)
        for op in ops:
            raw = self._get(data_base + op["off"], op["len"])
            t = op["type"]
            if t == 0:   d = raw                                  # REPLACE
            elif t == 1: d = bz2.decompress(raw)                  # REPLACE_BZ
            elif t == 8: d = lzma.decompress(raw)                 # REPLACE_XZ
            elif t == 6: d = bytes(sum(n for _, n in op["dst"]) * block)   # ZERO
            else:
                raise OtaError(f"{name}: unsupported install op type {t}")
            pos = 0
            for s, n in op["dst"]:
                buf[s * block:(s + n) * block] = d[pos:pos + n * block]
                pos += n * block
        if hashlib.sha256(buf).digest() != want:
            raise OtaError(f"{name}: SHA-256 does not match the OTA manifest")
        return bytes(buf)


def _varint(b, i):
    r = s = 0
    while True:
        c = b[i]; i += 1
        r |= (c & 0x7F) << s; s += 7
        if c < 0x80:
            return r, i


def _fields(b):
    """Minimal protobuf wire-format reader: yields (field_number, value)."""
    i = 0
    while i < len(b):
        k, i = _varint(b, i)
        f, t = k >> 3, k & 7
        if t == 0:
            v, i = _varint(b, i)
        elif t == 2:
            n, i = _varint(b, i); v = b[i:i + n]; i += n
        elif t == 1:
            v = b[i:i + 8]; i += 8
        elif t == 5:
            v = b[i:i + 4]; i += 4
        else:
            raise OtaError(f"unsupported protobuf wire type {t}")
        yield f, v


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--metadata", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--part")
    ap.add_argument("-o", "--out")
    a = ap.parse_args()
    ota = RemoteOta(a.url)
    if a.metadata:
        for k, v in ota.metadata().items():
            print(f"{k}={v}")
    if a.list:
        for n, sz in ota.partitions().items():
            print(f"{n:<16} {sz:>12,}")
    if a.part:
        data = ota.partition(a.part)
        out = a.out or f"{a.part}.img"
        open(out, "wb").write(data)
        print(f"{a.part}: {len(data):,} B, sha256 {hashlib.sha256(data).hexdigest()} -> {out}")
