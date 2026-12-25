#!/usr/bin/env python3
"""Generate Litecoin testnet + Dogecoin testnet P2PKH keypairs. TESTNET ONLY."""
import os, hashlib
from ecdsa import SigningKey, SECP256k1
import base58

B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

def b58check(payload: bytes) -> str:
    return base58.b58encode_check(payload).decode()

def wif(priv: bytes, version: int, compressed=True) -> str:
    payload = bytes([version]) + priv + (b"\x01" if compressed else b"")
    return b58check(payload)

def p2pkh(pubkey: bytes, version: int) -> str:
    h160 = hashlib.new("ripemd160", hashlib.sha256(pubkey).digest()).digest()
    return b58check(bytes([version]) + h160)

def gen(name, addr_ver, wif_ver):
    sk = SigningKey.generate(curve=SECP256k1)
    priv = sk.to_string()
    vk = sk.get_verifying_key()
    # compressed pubkey
    x = vk.pubkey.point.x()
    y = vk.pubkey.point.y()
    prefix = b"\x02" if y % 2 == 0 else b"\x03"
    pub = prefix + x.to_bytes(32, "big")
    addr = p2pkh(pub, addr_ver)
    w = wif(priv, wif_ver, True)
    return {"name": name, "address": addr, "wif": w, "pubkey": pub.hex()}

os.makedirs("keys", exist_ok=True)
ltc = gen("litecoin-testnet", 0x6f, 0xef)  # PUBKEY 111, SECRET 239
doge = gen("dogecoin-testnet", 0x71, 0xf1)  # PUBKEY 113, SECRET 241

path = "keys/testnet_keys.json"
# write with restricted perms
fd = os.open(path, os.O_WRONLY|os.O_CREAT|os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as f:
    import json
    json.dump({"litecoin_testnet": ltc, "dogecoin_testnet": doge,
               "warning": "TESTNET private keys only. Never use on mainnet."}, f, indent=2)
os.chmod(path, 0o600)

# public addresses only file
with open("keys/addresses.json", "w") as f:
    import json
    json.dump({"litecoin_testnet": ltc["address"], "dogecoin_testnet": doge["address"]}, f, indent=2)

print("LTC testnet address:", ltc["address"])
print("DOGE testnet address:", doge["address"])
print("keys saved to", path, "(wif redacted from stdout)")
