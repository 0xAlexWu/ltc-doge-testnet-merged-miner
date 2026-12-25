#!/usr/bin/env python3
"""Shared helpers for Litecoin+Dogecoin TESTNET merged miner. TESTNET ONLY."""
from __future__ import annotations
import hashlib, struct, time, os
from typing import List, Tuple

try:
    from blake3 import blake3
except ImportError:
    raise SystemExit("blake3 package required: pip install blake3")

COIN = 100_000_000

# ----- hashes -----
def dsha(b: bytes) -> bytes:
    return hashlib.sha256(hashlib.sha256(b).digest()).digest()

def scrypt_pow(hdr80: bytes) -> bytes:
    return hashlib.scrypt(hdr80, salt=hdr80, n=1024, r=1, p=1, dklen=32)

# ----- Bitcoin VarInt (not CompactSize) -----
def write_bitvarint(n: int) -> bytes:
    tmp = bytearray(16)
    length = 0
    while True:
        tmp[length] = (n & 0x7F) | (0x80 if length else 0x00)
        if n <= 0x7F:
            break
        n = (n >> 7) - 1
        length += 1
    out = bytearray()
    while True:
        out.append(tmp[length])
        if length == 0:
            break
        length -= 1
    return bytes(out)

def read_bitvarint(b: bytes, i: int) -> Tuple[int, int]:
    n = 0
    while True:
        ch = b[i]; i += 1
        n = (n << 7) | (ch & 0x7F)
        if ch & 0x80:
            n += 1
        else:
            return n, i

# ----- CompactSize -----
def compact(n: int) -> bytes:
    if n < 0xfd: return bytes([n])
    if n <= 0xffff: return b"\xfd" + struct.pack("<H", n)
    if n <= 0xffffffff: return b"\xfe" + struct.pack("<I", n)
    return b"\xff" + struct.pack("<Q", n)

def read_compact(b: bytes, i: int) -> Tuple[int, int]:
    n = b[i]
    if n < 0xfd: return n, i + 1
    if n == 0xfd: return struct.unpack_from("<H", b, i + 1)[0], i + 3
    if n == 0xfe: return struct.unpack_from("<I", b, i + 1)[0], i + 5
    return struct.unpack_from("<Q", b, i + 1)[0], i + 9

def read_varbytes(b: bytes, i: int) -> Tuple[bytes, int]:
    n, i = read_compact(b, i)
    return b[i:i + n], i + n

# ----- difficulty -----
POW_LIMIT = 0x00000fffffffffffffffffffffffffffffffffffffffffffffffffffffffffff
POW_LIMIT_BITS = 0x1e0fffff

def target_from_bits(bits: int) -> int:
    e = bits >> 24
    m = bits & 0x007fffff
    return m >> (8 * (3 - e)) if e <= 3 else m << (8 * (e - 3))

def bits_from_target(t: int) -> int:
    if t == 0: return 0
    size = (t.bit_length() + 7) // 8
    compact_v = t >> (8 * (size - 3)) if size > 3 else t << (8 * (3 - size))
    if compact_v & 0x00800000:
        compact_v >>= 8; size += 1
    return compact_v | (size << 24)

# ----- merkle -----
def merkle_root(hashes: List[bytes]) -> bytes:
    if not hashes:
        return b"\0" * 32
    lvl = list(hashes)
    while len(lvl) > 1:
        if len(lvl) % 2:
            lvl.append(lvl[-1])
        lvl = [dsha(lvl[j] + lvl[j + 1]) for j in range(0, len(lvl), 2)]
    return lvl[0]

def merkle_branch(leaves: List[bytes], index: int) -> List[bytes]:
    """Return merkle branch (siblings) for leaves[index]."""
    branch = []
    lvl = list(leaves)
    idx = index
    while len(lvl) > 1:
        if len(lvl) % 2:
            lvl.append(lvl[-1])
        sibling = lvl[idx ^ 1]
        branch.append(sibling)
        nxt = [dsha(lvl[j] + lvl[j + 1]) for j in range(0, len(lvl), 2)]
        lvl = nxt
        idx >>= 1
    return branch

# ----- base58 addresses -----
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

def b58decode_check(s: str) -> bytes:
    n = 0
    for ch in s:
        n = n * 58 + _B58.index(ch)
    raw = n.to_bytes((n.bit_length() + 7) // 8 or 1, "big")
    raw = b"\0" * (len(s) - len(s.lstrip("1"))) + raw
    if dsha(raw[:-4])[:4] != raw[-4:]:
        raise ValueError("bad base58 checksum")
    return raw[:-4]

def address_to_script(addr: str, chain: str) -> bytes:
    raw = b58decode_check(addr)
    ver, h160 = raw[0], raw[1:]
    if chain == "ltc":
        # Litecoin testnet P2PKH=111, P2SH=196, P2SH2=58
        if ver == 0x6f:
            return b"\x76\xa9\x14" + h160 + b"\x88\xac"
        if ver in (0xc4, 0x3a):
            return b"\xa9\x14" + h160 + b"\x87"
        raise ValueError(f"not a Litecoin TESTNET address (ver={ver:#x})")
    if chain == "doge":
        if ver == 0x71:
            return b"\x76\xa9\x14" + h160 + b"\x88\xac"
        if ver == 0xc4:
            return b"\xa9\x14" + h160 + b"\x87"
        raise ValueError(f"not a Dogecoin TESTNET address (ver={ver:#x})")
    raise ValueError(chain)

# ----- script helpers -----
def script_num(n: int) -> bytes:
    if n == 0: return b""
    out = bytearray()
    neg = n < 0
    n = abs(n)
    while n:
        out.append(n & 0xff); n >>= 8
    if out[-1] & 0x80:
        out.append(0x80 if neg else 0)
    elif neg:
        out[-1] |= 0x80
    return bytes(out)

def push_data(data: bytes) -> bytes:
    if len(data) < 0x4c:
        return bytes([len(data)]) + data
    if len(data) <= 0xff:
        return b"\x4c" + bytes([len(data)]) + data
    raise ValueError("push too long")

def bip34_height(height: int) -> bytes:
    sn = script_num(height)
    return bytes([len(sn)]) + sn
