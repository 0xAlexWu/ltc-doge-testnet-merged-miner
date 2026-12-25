#!/usr/bin/env python3
"""Litecoin TESTNET and Dogecoin TESTNET P2P clients (testnet only)."""
from __future__ import annotations
import socket, struct, time, random, hashlib
from typing import List, Optional, Tuple, Dict, Any
import common as c

# Litecoin testnet
LTC_MAGIC = bytes([0xfd, 0xd2, 0xc8, 0xf1])
LTC_PORT = 19335
LTC_DNS = [
    "testnet-seed.litecointools.com",
    "seed-b.litecoin.loshan.co.uk",
    "dnsseed-testnet.thrasher.io",
]
LTC_PROTO = 70015
NODE_NETWORK = 1
NODE_WITNESS = 1 << 3
NODE_MWEB = 1 << 24
NODE_MWEB_LIGHT = 1 << 23
LTC_SERVICES = NODE_NETWORK | NODE_WITNESS | NODE_MWEB | NODE_MWEB_LIGHT
MSG_MWEB_BLOCK = 2 | (1 << 30) | (1 << 29)

# Dogecoin testnet
DOGE_MAGIC = bytes([0xfc, 0xc1, 0xb7, 0xdc])
DOGE_PORT = 44556
DOGE_DNS = ["testseed.jrn.me.uk"]
DOGE_PROTO = 70015
DOGE_SERVICES = 1  # NODE_NETWORK enough for DOGE

def _msg(magic: bytes, cmd: str, payload: bytes = b"") -> bytes:
    return (magic + cmd.encode().ljust(12, b"\0")
            + struct.pack("<I", len(payload)) + c.dsha(payload)[:4] + payload)

def _netaddr(ip: str, port: int, services: int = 1) -> bytes:
    try:
        packed = b"\0" * 10 + b"\xff\xff" + socket.inet_aton(ip)
    except OSError:
        packed = b"\0" * 16
    return struct.pack("<Q", services) + packed + struct.pack(">H", port)

def _version_payload(proto: int, services: int, ua: bytes) -> bytes:
    p = struct.pack("<iQq", proto, services, int(time.time()))
    p += _netaddr("0.0.0.0", 0, services) + _netaddr("0.0.0.0", 0, services)
    p += struct.pack("<Q", random.getrandbits(64)) + bytes([len(ua)]) + ua
    p += struct.pack("<i", 0) + b"\x01"  # start_height=0, relay=true
    return p

class Peer:
    def __init__(self, ip: str, *, magic: bytes, port: int, proto: int,
                 services: int, ua: bytes, timeout: float = 30):
        self.ip = ip
        self.magic = magic
        self.port = port
        self.proto = proto
        self.s = socket.create_connection((ip, port), timeout=timeout)
        self.s.settimeout(timeout)
        self.buf = b""
        self.ua = None
        self.start_height = None
        self.peer_services = None
        self.send("version", _version_payload(proto, services, ua))
        end = time.time() + timeout
        got_ver = got_verack = False
        while time.time() < end and not (got_ver and got_verack):
            cmd, payload = self.recv()
            if cmd == "version":
                self.peer_services = struct.unpack_from("<Q", payload, 4)[0]
                i = 4 + 8 + 8 + 26 + 26 + 8
                ln = payload[i]
                self.ua = payload[i + 1:i + 1 + ln].decode(errors="replace")
                self.start_height = struct.unpack_from("<i", payload, i + 1 + ln)[0]
                got_ver = True
                self.send("verack")
            elif cmd == "verack":
                got_verack = True
            elif cmd == "ping":
                self.send("pong", payload)
        if not (got_ver and got_verack):
            raise ConnectionError("handshake failed")

    def send(self, cmd: str, payload: bytes = b"") -> None:
        self.s.sendall(_msg(self.magic, cmd, payload))

    def recv(self) -> Tuple[str, bytes]:
        while True:
            if len(self.buf) >= 24:
                ln = struct.unpack_from("<I", self.buf, 16)[0]
                if len(self.buf) >= 24 + ln:
                    if self.buf[:4] != self.magic:
                        raise ConnectionError("wrong magic " + self.buf[:4].hex())
                    cmd = self.buf[4:16].rstrip(b"\0").decode(errors="replace")
                    payload = self.buf[24:24 + ln]
                    self.buf = self.buf[24 + ln:]
                    return cmd, payload
            chunk = self.s.recv(65536)
            if not chunk:
                raise EOFError("peer closed")
            self.buf += chunk

    def getheaders(self, locators: List[str], timeout: float = 30) -> List[Dict[str, Any]]:
        body = struct.pack("<I", self.proto) + c.compact(len(locators))
        for h in locators:
            body += bytes.fromhex(h)[::-1]
        body += b"\0" * 32
        self.send("getheaders", body)
        end = time.time() + timeout
        while time.time() < end:
            cmd, payload = self.recv()
            if cmd == "ping":
                self.send("pong", payload)
            elif cmd == "headers":
                return self._parse_headers(payload)
        raise TimeoutError("no headers")

    def _parse_headers(self, payload: bytes) -> List[Dict[str, Any]]:
        n, i = c.read_compact(payload, 0)
        out = []
        for _ in range(n):
            h = payload[i:i + 80]; i += 80
            # Litecoin headers messages: no auxpow. Dogecoin may have auxpow.
            ver = struct.unpack_from("<I", h, 0)[0]
            if self.magic == DOGE_MAGIC and (ver & 0x100):
                i = _skip_auxpow(payload, i)
            _, i = c.read_compact(payload, i)  # txn_count
            out.append({
                "hash": c.dsha(h)[::-1].hex(),
                "prev": h[4:36][::-1].hex(),
                "merkle": h[36:68][::-1].hex(),
                "time": struct.unpack_from("<I", h, 68)[0],
                "bits": struct.unpack_from("<I", h, 72)[0],
                "nonce": struct.unpack_from("<I", h, 76)[0],
                "version": ver,
                "raw": h,
                "auxpow": bool(ver & 0x100),
            })
        return out

    def getblock_mweb(self, hash_hex: str, timeout: float = 90) -> bytes:
        """Litecoin only: request MSG_MWEB_BLOCK."""
        inv = struct.pack("<I", MSG_MWEB_BLOCK) + bytes.fromhex(hash_hex)[::-1]
        self.send("getdata", c.compact(1) + inv)
        end = time.time() + timeout
        while time.time() < end:
            cmd, payload = self.recv()
            if cmd == "ping":
                self.send("pong", payload)
            elif cmd == "block":
                return payload
            elif cmd == "notfound":
                raise RuntimeError("notfound")
        raise TimeoutError("no block")

    def submit_block(self, raw_block: bytes, wait: float = 12) -> Dict[str, Any]:
        bh = c.dsha(raw_block[:80])[::-1].hex()
        self.send("block", raw_block)
        time.sleep(1)
        # ask for headers after parent
        parent = raw_block[4:36]
        self.send("getheaders", struct.pack("<I", self.proto) + b"\x01" + parent + b"\0" * 32)
        notes = []
        seen = False
        rejects: List[str] = []
        end = time.time() + wait
        closed = False
        try:
            self.s.settimeout(2)
            while time.time() < end:
                try:
                    cmd, payload = self.recv()
                except socket.timeout:
                    continue
                except (EOFError, OSError, ConnectionError):
                    notes.append("peer closed (possible reject)")
                    closed = True
                    break
                if cmd == "ping":
                    self.send("pong", payload)
                elif cmd == "reject":
                    txt = _decode_reject(payload)
                    rejects.append(txt)
                    notes.append("reject: " + txt)
                elif cmd == "headers":
                    hs = self._parse_headers(payload)
                    if any(h["hash"] == bh for h in hs):
                        seen = True
                        break
                    notes.append("headers: " + ",".join(h["hash"][:16] for h in hs[:5]))
        finally:
            try:
                if self.s is not None:
                    self.s.settimeout(30)
            except Exception:
                pass
        if closed:
            self.close()
        return {"block_hash": bh, "peer_lists_block": seen, "notes": notes,
                "rejects": rejects, "peer_closed": closed}

    def getaddr(self, timeout: float = 4) -> List[str]:
        """Ask the peer for its address list (IPv4 only)."""
        out: List[str] = []
        try:
            self.send("getaddr")
            end = time.time() + timeout
            self.s.settimeout(timeout)
            while time.time() < end:
                try:
                    cmd, payload = self.recv()
                except socket.timeout:
                    break
                if cmd == "ping":
                    self.send("pong", payload)
                elif cmd == "addr":
                    n, i = c.read_compact(payload, 0)
                    for _ in range(min(n, 1000)):
                        ent = payload[i:i + 30]; i += 30
                        if len(ent) < 30:
                            break
                        ipb = ent[12:28]
                        if ipb[:12] == b"\0" * 10 + b"\xff\xff":
                            out.append(socket.inet_ntoa(ipb[12:]))
                    break
        except Exception:
            pass
        finally:
            try:
                self.s.settimeout(30)
            except Exception:
                pass
        return out

    def alive(self) -> bool:
        try:
            return self.s is not None and self.s.fileno() >= 0
        except Exception:
            return False

    def close(self) -> None:
        try:
            self.s.close()
        except Exception:
            pass
        self.s = None


def _decode_reject(p: bytes) -> str:
    try:
        n, i = c.read_compact(p, 0)
        msg = p[i:i + n].decode(errors="replace"); i += n
        code = p[i]; i += 1
        n, i = c.read_compact(p, i)
        reason = p[i:i + n].decode(errors="replace")
        return f"{msg} code={code:#x} reason={reason}"
    except Exception:
        return p.hex()


def _skip_tx(b: bytes, i: int) -> int:
    i += 4
    flags = 0
    if b[i] == 0:
        flags = b[i + 1]; i += 2
    nin, i = c.read_compact(b, i)
    for _ in range(nin):
        i += 36
        l, i = c.read_compact(b, i); i += l + 4
    nout, i = c.read_compact(b, i)
    for _ in range(nout):
        i += 8
        l, i = c.read_compact(b, i); i += l
    if flags & 1:
        for _ in range(nin):
            nitems, i = c.read_compact(b, i)
            for _ in range(nitems):
                l, i = c.read_compact(b, i); i += l
    if flags & 8:
        is_set = b[i]; i += 1
        if is_set:
            raise RuntimeError("unexpected mweb_tx in skip")
    i += 4
    return i

def _skip_auxpow(b: bytes, i: int) -> int:
    i = _skip_tx(b, i)
    i += 32
    n, i = c.read_compact(b, i); i += 32 * n
    i += 4
    n, i = c.read_compact(b, i); i += 32 * n
    i += 4
    i += 80
    return i


def discover(dns_seeds: List[str], port: int, magic: bytes, proto: int,
             services: int, ua: bytes, max_peers: int = 4) -> List[Peer]:
    ips: List[str] = []
    for s in dns_seeds:
        try:
            ips += socket.gethostbyname_ex(s)[2]
        except Exception as e:
            print(f"  DNS {s} failed: {e!r}")
    ips = list(dict.fromkeys(ips))
    peers = []
    for ip in ips:
        if len(peers) >= max_peers:
            break
        try:
            p = Peer(ip, magic=magic, port=port, proto=proto, services=services, ua=ua)
            peers.append(p)
            print(f"  peer {ip}:{port} OK ua={p.ua!r} height={p.start_height}")
        except Exception as e:
            print(f"  peer {ip}:{port} FAIL {e!r}")
    return peers


def discover_ltc(max_peers: int = 4) -> List[Peer]:
    return discover(LTC_DNS, LTC_PORT, LTC_MAGIC, LTC_PROTO, LTC_SERVICES,
                    b"/ltc-doge-merged:0.1/", max_peers)

def discover_doge(max_peers: int = 4) -> List[Peer]:
    return discover(DOGE_DNS, DOGE_PORT, DOGE_MAGIC, DOGE_PROTO, DOGE_SERVICES,
                    b"/ltc-doge-merged:0.1/", max_peers)
