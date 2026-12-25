#!/usr/bin/env python3
"""AuxPoW (merged mining) helpers for Dogecoin TESTNET parented by Litecoin TESTNET."""
from __future__ import annotations
import struct
from typing import List, Tuple
import common as c

MM_MAGIC = bytes([0xfa, 0xbe, 0x6d, 0x6d])  # fabe6d6d
DOGE_CHAIN_ID = 0x62
VERSION_AUXPOW = 0x100
DOGE_AUX_VERSION = (DOGE_CHAIN_ID << 16) | VERSION_AUXPOW | 4  # 0x00620104

def mm_commitment(aux_block_hash_be: bytes, merkle_size: int = 1, nonce: int = 0) -> bytes:
    """Bytes to embed in parent coinbase scriptSig after fabe6d6d.
    aux_block_hash_be: display-order (big-endian / reversed internal) hash of aux header.
    """
    assert len(aux_block_hash_be) == 32
    return MM_MAGIC + aux_block_hash_be + struct.pack("<I", merkle_size) + struct.pack("<I", nonce)

def build_auxpow(
    parent_coinbase_tx: bytes,
    parent_coinbase_txid: bytes,
    parent_merkle_branch: List[bytes],
    parent_header_80: bytes,
    chain_merkle_branch: List[bytes] | None = None,
    chain_index: int = 0,
) -> bytes:
    """Serialize CAuxPow.
    parent_coinbase_txid / branch hashes are in internal byte order (as in txid bytes before display reverse).
    parent_header_80 is the raw 80-byte Litecoin header.
    """
    out = bytearray()
    out += parent_coinbase_tx
    out += b"\0" * 32  # hashBlock unused
    branch = parent_merkle_branch or []
    out += c.compact(len(branch))
    for h in branch:
        out += h
    out += struct.pack("<i", 0)  # nIndex of coinbase always 0
    cbranch = chain_merkle_branch or []
    out += c.compact(len(cbranch))
    for h in cbranch:
        out += h
    out += struct.pack("<i", chain_index)
    out += parent_header_80
    return bytes(out)

def serialize_doge_aux_block(doge_header_80: bytes, auxpow_bytes: bytes, coinbase_tx: bytes) -> bytes:
    """Dogecoin auxpow block: header + auxpow + txns (coinbase only)."""
    return doge_header_80 + auxpow_bytes + c.compact(1) + coinbase_tx
