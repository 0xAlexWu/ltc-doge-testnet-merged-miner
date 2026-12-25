#!/usr/bin/env python3
"""Litecoin TESTNET empty MWEB extension + HogEx construction."""
from __future__ import annotations
import struct
from typing import Dict, Any, Tuple
from blake3 import blake3
import common as c

def parse_ltc_mweb_block(raw: bytes) -> Dict[str, Any]:
    """Parse a Litecoin block that includes HogEx + mweb_block."""
    hdr = raw[:80]
    bh = c.dsha(hdr)[::-1].hex()
    ntx, i = c.read_compact(raw, 80)
    txs = []
    for t in range(ntx):
        tx, i = _parse_tx(raw, i, is_coinbase=(t == 0))
        txs.append(tx)
    if not txs or not txs[-1]["hogex"]:
        raise ValueError("block has no HogEx (need MSG_MWEB_BLOCK)")
    is_set = raw[i]; i += 1
    if is_set != 1:
        raise ValueError("mweb_block missing")
    hdr_start = i
    height, i = c.read_bitvarint(raw, i)
    roots = raw[i:i + 160]; i += 160
    num_txos, i = c.read_bitvarint(raw, i)
    num_kernels, i = c.read_bitvarint(raw, i)
    hdr_raw = raw[hdr_start:i]
    mweb_hash = blake3(hdr_raw).digest()
    n_in, i = c.read_compact(raw, i)
    n_out, i = c.read_compact(raw, i)
    n_ker, i = c.read_compact(raw, i)
    body_nonempty = bool(n_in or n_out or n_ker)
    # We only need the header fields to continue an empty block; do not parse MW body.
    # Remaining bytes (if any) are the MW inputs/outputs/kernels; leave them unread.
    if body_nonempty and (n_in != 0 or n_out != 0 or n_ker != 0):
        # Tip used for mining must have empty body to continue with empty MWEB.
        # Still return header fields; caller checks body_empty.
        pass
    hog = txs[-1]
    hogaddr = hog["vouts"][0]["script"]
    if not hogaddr.startswith(bytes([0x58, 0x20])):
        raise ValueError("HogAddr not witness v8")
    committed = hogaddr[2:34]
    if committed != mweb_hash:
        raise ValueError(f"MWEB hash mismatch {committed.hex()} != {mweb_hash.hex()}")
    return {
        "hash": bh,
        "header": hdr,
        "height": None,  # filled by caller via peer
        "txs": txs,
        "mweb": {
            "height": height,
            "output_root": roots[0:32],
            "kernel_root": roots[32:64],
            "leafset_root": roots[64:96],
            "kernel_offset": roots[96:128],
            "stealth_offset": roots[128:160],
            "num_txos": num_txos,
            "num_kernels": num_kernels,
            "hdr_raw": hdr_raw,
            "hash": mweb_hash,
            "body_empty": not body_nonempty,
        },
        "hogex_txid": hog["txid"],
        "mweb_amount": hog["vouts"][0]["value"],
        "raw": raw,
    }

def _parse_tx(b: bytes, i: int, is_coinbase: bool = False) -> Tuple[Dict[str, Any], int]:
    start = i
    version = struct.unpack_from("<i", b, i)[0]; i += 4
    flags = 0
    if b[i] == 0:
        i += 1
        flags = b[i]; i += 1
    vin_off = i
    nin, i = c.read_compact(b, i)
    vins = []
    for _ in range(nin):
        prev = b[i:i + 32]; i += 32
        n = struct.unpack_from("<I", b, i)[0]; i += 4
        script, i = c.read_varbytes(b, i)
        seq = struct.unpack_from("<I", b, i)[0]; i += 4
        vins.append({"prev": prev, "n": n, "script": script, "seq": seq})
    nout, i = c.read_compact(b, i)
    vouts = []
    for _ in range(nout):
        val = struct.unpack_from("<q", b, i)[0]; i += 8
        script, i = c.read_varbytes(b, i)
        vouts.append({"value": val, "script": script})
    after_vout = i
    if flags & 1:
        for _ in range(nin):
            nitems, i = c.read_compact(b, i)
            for _ in range(nitems):
                _, i = c.read_varbytes(b, i)
    after_wit = i
    hogex = False
    if flags & 8:
        is_set = b[i]; i += 1
        if is_set != 0:
            raise RuntimeError("non-null mweb_tx unsupported here")
        hogex = True
    lock_off = i
    locktime = struct.unpack_from("<I", b, i)[0]; i += 4
    base = b[start:start + 4] + b[vin_off:after_vout] + b[lock_off:lock_off + 4]
    txid = c.dsha(base)
    if is_coinbase:
        wtxid = b"\0" * 32
    elif flags & 1:
        wit_ser = b[start:start + 4] + b"\x00\x01" + b[vin_off:after_wit] + b[lock_off:lock_off + 4]
        wtxid = c.dsha(wit_ser)
    else:
        wtxid = txid  # including HogEx without witness
    return {
        "version": version, "flags": flags, "hogex": hogex,
        "vins": vins, "vouts": vouts, "locktime": locktime,
        "txid": txid, "wtxid": wtxid,
        "base": base, "raw": b[start:i],
    }, i


def build_empty_mweb_header(prev_mweb: Dict[str, Any], new_height: int) -> Tuple[bytes, bytes]:
    """Return (hdr_raw, mweb_hash) for an empty extension continuing prev_mweb."""
    parts = [
        c.write_bitvarint(new_height),
        prev_mweb["output_root"],
        prev_mweb["kernel_root"],
        prev_mweb["leafset_root"],
        prev_mweb["kernel_offset"],
        prev_mweb["stealth_offset"],
        c.write_bitvarint(prev_mweb["num_txos"]),
        c.write_bitvarint(prev_mweb["num_kernels"]),
    ]
    hdr_raw = b"".join(parts)
    return hdr_raw, blake3(hdr_raw).digest()


def build_hogex_tx(prev_hogex_txid: bytes, mweb_amount: int, mweb_hash: bytes) -> Tuple[bytes, bytes]:
    """Build HogEx transaction (wire + txid). prev_hogex_txid is internal byte order (LE as stored in outpoint)."""
    # outpoint uses internal (LE) hash byte order — txid as stored in txid field before display reverse
    vin = prev_hogex_txid + struct.pack("<I", 0)  # prevout hash (internal) + n=0
    vin += c.compact(0) + struct.pack("<I", 0xffffffff)  # empty scriptSig, final seq
    # HogAddr: OP_8 (0x58) + OP_PUSHBYTES_32 (0x20) + hash
    hogaddr = bytes([0x58, 0x20]) + mweb_hash
    vout = struct.pack("<q", mweb_amount) + c.compact(len(hogaddr)) + hogaddr
    version = struct.pack("<i", 2)  # CURRENT_VERSION=2
    # base (for txid): version + vin + vout + locktime
    base = version + c.compact(1) + vin + c.compact(1) + vout + struct.pack("<I", 0)
    txid = c.dsha(base)
    # wire with HogEx flag: version + dummy + flags=8 + vin + vout + mweb_tx=null + locktime
    wire = version + b"\x00\x08" + c.compact(1) + vin + c.compact(1) + vout + b"\x00" + struct.pack("<I", 0)
    return wire, txid


def serialize_mweb_block(hdr_raw: bytes) -> bytes:
    """Empty MWEB block: optional=1 + header + empty body."""
    return b"\x01" + hdr_raw + b"\x00\x00\x00"
