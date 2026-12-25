#!/usr/bin/env python3
"""
Litecoin TESTNET lightweight CPU miner with Dogecoin TESTNET AuxPoW merged mining.

- No local Litecoin/Dogecoin Core node required.
- Pulls LTC tip via P2P (MSG_MWEB_BLOCK), builds empty-MWEB continuation + HogEx.
- Embeds Dogecoin aux block commitment (fabe6d6d) in the Litecoin coinbase.
- Scrypt-mines the Litecoin header; on success submits LTC block and/or DOGE AuxPoW block.
- Default is dry-run (save blocks, do not relay). Pass --submit to relay.

TESTNET ONLY.
"""
from __future__ import annotations
import argparse, json, os, struct, sys, time, datetime, multiprocessing as mp, hashlib
from typing import List, Dict, Any, Optional, Tuple

import common as c
import p2p
import mweb
import auxpow as ap

# ----- colored log output (display only; does not affect mining) -----
# Badges: LTC = silver background, DOGE = Dogecoin gold background, dark text.
# Event kinds get different foreground colors; network/connection lines stay plain.
_COLOR_MODE = "auto"   # auto | always | never
_COLOR_ON = False

_RESET = "\x1b[0m"
def _truecolor() -> bool:
    return os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")

def _badge_style(chain: str) -> str:
    if _truecolor():
        # near-black text; Litecoin silver #BFBFBF, Dogecoin gold #C2A633
        bg = "48;2;191;191;191" if chain == "ltc" else "48;2;194;166;51"
        return f"\x1b[38;2;28;28;28;{bg}m"
    # 256-color fallback (macOS Terminal.app): black text, silver 250 / gold 178
    bg = "250" if chain == "ltc" else "178"
    return f"\x1b[38;5;16;48;5;{bg}m"

# foreground per event kind: (truecolor RGB, 256-color fallback index)
_KIND_FG = {
    "banner":   ((90, 90, 90),    240),  # startup / done
    "template": ((0, 95, 215),    26),   # blue: tip info / candidate templates
    "hashing":  ((0, 135, 135),   30),   # teal: hashing progress
    "tipmove":  ((175, 0, 175),   127),  # magenta: tip changed / rebuilding
    "found":    ((0, 135, 0),     28),   # green bold: block found
    "accepted": ((0, 135, 0),     28),   # green: peer lists our block
    "submit":   ((0, 95, 175),    25),   # steel blue: submitted, not (yet) listed
    "failed":   ((215, 0, 0),     160),  # red: submit failed / rejected
    "warn":     ((215, 135, 0),   172),  # orange: warnings
}
_KIND_BOLD = {"found", "accepted"}

def _fg(kind: str) -> str:
    (r, g, b), c256 = _KIND_FG[kind]
    if _truecolor():
        return f"\x1b[38;2;{r};{g};{b}m"
    return f"\x1b[38;5;{c256}m"

def _badge(chain: str) -> str:
    label = " LTC " if chain == "ltc" else " DOGE "
    return f"{_badge_style(chain)}\x1b[1m{label}{_RESET}"

def _detect_color(mode: str) -> bool:
    if mode == "never":
        return False
    if os.environ.get("NO_COLOR"):
        return False
    if mode == "always":
        return True
    force = os.environ.get("FORCE_COLOR", os.environ.get("CLICOLOR_FORCE"))
    if force is not None and force not in ("", "0"):
        return True
    if os.environ.get("TERM", "") == "dumb":
        return False
    try:
        return sys.stdout.isatty()
    except Exception:
        return False

def _piped_to_tee() -> bool:
    """True if our stdout is a pipe whose reader is tee (e.g. '... | tee -a miner.log')."""
    try:
        if sys.stdout.isatty():
            return False
        import stat as _stat
        if not _stat.S_ISFIFO(os.fstat(sys.stdout.fileno()).st_mode):
            return False
        target = os.readlink(f"/proc/{os.getpid()}/fd/1")   # e.g. 'pipe:[12345]'
        tee_pids = set()
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/comm") as f:
                    if f.read().strip() != "tee":
                        continue
                if os.readlink(f"/proc/{pid}/fd/0") == target:
                    tee_pids.add(pid)
            except Exception:
                continue
        if tee_pids:
            return True
    except Exception:
        pass
    # macOS / fallback: look at the shell's pipeline in the parent command line
    try:
        import subprocess
        ppid = os.getppid()
        for _ in range(3):
            cmd = subprocess.run(["ps", "-o", "command=", "-p", str(ppid)],
                                 capture_output=True, text=True, timeout=3).stdout
            if "| tee" in cmd or "|tee" in cmd:
                return True
            ppid = int(subprocess.run(["ps", "-o", "ppid=", "-p", str(ppid)],
                                      capture_output=True, text=True, timeout=3).stdout.strip() or 0)
            if ppid <= 1:
                break
    except Exception:
        pass
    return False

def _init_color(mode: str) -> None:
    global _COLOR_MODE, _COLOR_ON
    _COLOR_MODE = mode
    on = _detect_color(mode)
    if mode == "auto" and not on and not os.environ.get("NO_COLOR") \
            and os.environ.get("TERM", "") != "dumb" and _piped_to_tee():
        on = True
    _COLOR_ON = on

def classify_line(msg: str):
    """Return (chains, kind). chains is a list of 'ltc'/'doge'; kind None = plain."""
    s = msg.strip()
    low = s.lower().split(" saved ")[0]   # ignore the output path (may contain 'doge'/'ltc')
    has_ltc = "ltc" in low or "litecoin" in low
    has_doge = "doge" in low
    chains = [x for x, f in (("ltc", has_ltc), ("doge", has_doge)) if f]

    # network / connection messages: plain, no badge
    if (low.startswith("dns ") or low.startswith("peer ")
            or "refresh:" in low or "reconnect" in low or "poll failed" in low
            or ("tip fetch via" in low and "failed" in low)
            or low.startswith("no ltc testnet peers") or low.startswith("no doge testnet peers")
            or (low.startswith(("ltc peer", "doge peer")) and " fail" in low)):
        return [], None

    if s.startswith("LTC+DOGE") or low.startswith("done, blocks found") or low.startswith("dry-run"):
        return (chains or ["ltc", "doge"]), "banner"
    if low.startswith("hashing"):
        return ["ltc", "doge"], "hashing"
    if "submit" in low:
        if " fail" in low or "reject:" in low or "possible reject" in low:
            return (chains or ["ltc"]), "failed"
        if '"peer_lists_block": true' in low:
            return (chains or ["ltc"]), "accepted"
        return (chains or ["ltc"]), "submit"
    if "*** ltc block ***" in low or "*** doge auxpow ***" in low:
        return (chains or ["ltc"]), "found"
    if ("tip changed" in low or "tip moved" in low or low.startswith("doge tip now")):
        return (chains or ["ltc"]), "tipmove"
    if low.startswith("warning") or "clamped" in low or "unexpected" in low or low.startswith("need --"):
        return (chains or ["ltc", "doge"]), "warn"
    if (low.startswith("fetching") or "tip height=" in low or low.startswith("doge aux height=")
            or low.startswith("ltc height ")):
        return (chains or ["ltc"]), "template"
    # anything else: plain
    return [], None

def colorize_line(ts: str, msg: str) -> str:
    plain = f"{ts} {msg}" if ts else msg
    if not _COLOR_ON:
        return plain
    chains, kind = classify_line(msg)
    if kind is None:
        return plain
    badges = "".join(_badge(ch) + " " for ch in chains)
    bold = "\x1b[1m" if kind in _KIND_BOLD else ""
    fg = _fg(kind)
    if ts:
        return f"{badges}{fg}{ts}{_RESET} {fg}{bold}{msg}{_RESET}"
    return f"{badges}{fg}{bold}{msg}{_RESET}"

def log(*a):
    msg = " ".join(str(x) for x in a)
    print(colorize_line(time.strftime("[%H:%M:%S]"), msg), flush=True)

# ----- subsidies -----
def ltc_subsidy(height: int) -> int:
    # 50 LTC >> (height / 840000)
    halvings = height // 840000
    if halvings >= 64:
        return 0
    return (50 * c.COIN) >> halvings

def doge_subsidy(height: int) -> int:
    # after height 600000: constant 10000 DOGE
    return 10000 * c.COIN if height >= 600000 else (500000 * c.COIN) >> (height // 100000)

# ----- difficulty rules -----
def ltc_next_bits(tip_bits: int, tip_time: int, tip_height: int, cand_time: int,
                  chain_headers: List[Dict]) -> Tuple[int, str]:
    """Litecoin testnet GetNextWorkRequired (simplified).
    Min-diff when cand_time > tip_time + 2*150s.
    Retarget every 2016 blocks — we only implement min-diff + last-non-min path for non-retarget.
    """
    interval = 2016
    spacing = 150
    if (tip_height + 1) % interval != 0:
        if cand_time > tip_time + spacing * 2:
            return c.POW_LIMIT_BITS, "LTC min-diff (cand > tip+300s)"
        # walk back to last non-min-diff
        bits = tip_bits
        # chain_headers oldest->newest ending at tip; search backwards
        for h in reversed(chain_headers):
            if h.get("height", tip_height) % interval == 0:
                bits = h["bits"]; break
            if h["bits"] != c.POW_LIMIT_BITS:
                bits = h["bits"]; break
        return bits, f"LTC last non-min bits={bits:#x}"
    # Retarget would need 2016-block window; fall back to min-diff stamp so we rarely hit this.
    return c.POW_LIMIT_BITS, "LTC retarget boundary — using min-diff bits (stamp tip+301)"

def doge_next_bits(tip_bits: int, tip_time: int, prev_time: int, cand_time: int) -> Tuple[int, str]:
    if cand_time > tip_time + 120:
        return c.POW_LIMIT_BITS, "DOGE min-diff (cand > tip+120s)"
    # DigiShield (span=60)
    span = 60
    actual = tip_time - prev_time
    d = actual - span
    modulated = span + (d // 8 if d >= 0 else -((-d) // 8))
    modulated = max(span - span // 4, min(span + span // 2, modulated))
    t = c.target_from_bits(tip_bits) * modulated // span
    t = min(t, c.POW_LIMIT)
    return c.bits_from_target(t), "DOGE DigiShield"

# ----- coinbase builders -----
def build_ltc_coinbase(height: int, value: int, script_pubkey: bytes,
                       extranonce: int, mm_suffix: bytes,
                       witness_commitment: bytes) -> Tuple[bytes, bytes, bytes]:
    """Return (wire_tx_with_witness, txid, base_without_witness).
    scriptSig: BIP34 height + extranonce + tag + MM commitment (fabe6d6d...).
    Outputs: payout + OP_RETURN witness commitment.
    """
    # Match common LTC pool style: BIP34 height, then raw MM bytes (no push), then tag.
    ss = c.bip34_height(height)
    if mm_suffix:
        ss += mm_suffix  # fabe6d6d || auxhash || size || nonce (raw, like kstd-pool)
    ss += c.push_data(struct.pack("<I", extranonce & 0xffffffff))
    ss += b"/ltc-doge/"

    vin = b"\0" * 32 + b"\xff" * 4 + c.compact(len(ss)) + ss + b"\xff" * 4
    # vouts
    vout = struct.pack("<q", value) + c.compact(len(script_pubkey)) + script_pubkey
    # witness commitment output
    wc_script = bytes([0x6a, 0x24]) + bytes([0xaa, 0x21, 0xa9, 0xed]) + witness_commitment
    vout += struct.pack("<q", 0) + c.compact(len(wc_script)) + wc_script

    version = struct.pack("<i", 1)  # match common testnet coinbases
    lock = struct.pack("<I", 0)
    base = version + c.compact(1) + vin + c.compact(2) + vout + lock
    txid = c.dsha(base)
    # witness: single 32-byte zero reserved value
    wrv = b"\0" * 32
    wire = version + b"\x00\x01" + c.compact(1) + vin + c.compact(2) + vout
    wire += c.compact(1) + c.compact(32) + wrv  # one witness stack, one 32-byte item
    wire += lock
    return wire, txid, base

def build_doge_coinbase(height: int, value: int, script_pubkey: bytes, extranonce: int) -> Tuple[bytes, bytes]:
    ss = c.bip34_height(height)
    ss += c.push_data(struct.pack("<I", extranonce & 0xffffffff))
    ss += b"/ltc-doge/"
    tx = struct.pack("<i", 1)
    tx += b"\x01" + b"\0" * 32 + b"\xff" * 4 + c.compact(len(ss)) + ss + b"\xff" * 4
    tx += b"\x01" + struct.pack("<q", value) + c.compact(len(script_pubkey)) + script_pubkey
    tx += struct.pack("<I", 0)
    return tx, c.dsha(tx)

# ----- mining worker -----
def worker(header_wo_nonce: bytes, target: int, nonce_start: int, nonce_step: int,
           result_q, counter, stop):
    hdr = bytearray(header_wo_nonce)
    nonce = nonce_start
    local = 0
    while not stop.is_set():
        hdr[76:80] = struct.pack("<I", nonce)
        h = hashlib.scrypt(bytes(hdr), salt=bytes(hdr), n=1024, r=1, p=1, dklen=32)
        local += 1
        if int.from_bytes(h, "little") <= target:
            result_q.put((nonce, bytes(hdr), h[::-1].hex()))
            stop.set()
            break
        nonce = (nonce + nonce_step) & 0xffffffff
        if local % 64 == 0:
            with counter.get_lock():
                counter.value += 64
            local = 0
        if nonce == nonce_start:
            break
    with counter.get_lock():
        counter.value += local % 64

# ----- tip fetch -----
def fetch_ltc_tip(peers: List[p2p.Peer], locator_hashes: List[str]) -> Tuple[Dict, List[Dict], p2p.Peer]:
    """Return (parsed_tip_block, header_window, peer)."""
    last_err = None
    for p in peers:
        try:
            hs = p.getheaders(locator_hashes)
            tip_hash = hs[-1]["hash"] if hs else locator_hashes[0]
            if hs:
                tip_hash = hs[-1]["hash"]
            raw = p.getblock_mweb(tip_hash)
            parsed = mweb.parse_ltc_mweb_block(raw)
            height = parsed["mweb"]["height"]
            parsed["height"] = height
            if not parsed["mweb"]["body_empty"]:
                log("WARNING: tip MWEB body is not empty; empty continuation still reuses roots")
            # Build MTP window from getheaders walking back via parent locators
            chain = [{
                "hash": parsed["hash"],
                "time": struct.unpack_from("<I", parsed["header"], 68)[0],
                "bits": struct.unpack_from("<I", parsed["header"], 72)[0],
                "height": height,
                "header": parsed["header"],
            }]
            # headers returned after a locator that is N deep — use successive parents from tip
            # Ask for headers after an old locator, then take the last 11 before tip
            if hs:
                # hs are after previous locator; append those ending at tip
                # Recompute heights backwards from tip
                seq = hs[:]  # may include tip as last
                # ensure tip is last
                if not seq or seq[-1]["hash"] != tip_hash:
                    seq.append({
                        "hash": tip_hash,
                        "time": chain[0]["time"],
                        "bits": chain[0]["bits"],
                        "version": 0x20000000,
                        "prev": parsed["header"][4:36][::-1].hex(),
                        "merkle": "",
                        "nonce": 0,
                        "raw": parsed["header"],
                    })
                # take last 11
                window = seq[-11:]
                chain = []
                for i, h in enumerate(window):
                    raw80 = h.get("raw") or bytes.fromhex(h.get("raw_hex", "")) if False else None
                    # from getheaders, raw is bytes
                    hdr = h["raw"] if isinstance(h.get("raw"), (bytes, bytearray)) else parsed["header"]
                    if h["hash"] != tip_hash and isinstance(h.get("raw"), (bytes, bytearray)):
                        hdr = h["raw"]
                    elif h["hash"] == tip_hash:
                        hdr = parsed["header"]
                    else:
                        hdr = h["raw"]
                    chain.append({
                        "hash": h["hash"],
                        "time": h["time"],
                        "bits": h["bits"],
                        "height": height - (len(window) - 1 - i),
                        "header": hdr if isinstance(hdr, (bytes, bytearray)) else parsed["header"],
                    })
            return parsed, chain, p
        except Exception as e:
            last_err = e
            log("LTC tip fetch via", p.ip, "failed:", repr(e))
    raise RuntimeError(f"could not fetch LTC tip: {last_err!r}")


def fetch_doge_tip(peers: List[p2p.Peer], anchor: Dict) -> Tuple[List[Dict], int]:
    """Return (headers_chain ending at tip, tip_height)."""
    locator = anchor["hash"]
    chain = []
    height = anchor["height"]
    for p in peers:
        try:
            loc = locator
            while True:
                hs = p.getheaders([loc])
                if not hs:
                    break
                chain.extend(hs)
                loc = hs[-1]["hash"]
                if len(hs) < 2000:
                    break
            tip_height = anchor["height"] + len(chain)
            for i, h in enumerate(chain):
                h["height"] = anchor["height"] + i + 1
            return chain, tip_height
        except Exception as e:
            log("DOGE tip fetch via", p.ip, "failed:", repr(e))
    raise RuntimeError("could not fetch DOGE tip")



# ======================= network-tip safety (added 2026-12-24) =======================
class Pool:
    """A small set of peer connections for one chain, with recovery.

    - known IPs (peers that worked before, plus data/peers_<chain>.json) are retried
      when connections die, then DNS seeds / getaddr.
    - a closed socket is never reused: it is replaced by a fresh connection.
    """
    def __init__(self, chain: str, pinned: Optional[List[str]] = None):
        self.chain = chain
        self.pinned = list(pinned or [])
        self.peers: List[p2p.Peer] = []
        self.known: List[str] = list(self.pinned)
        self.cache_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", f"peers_{chain}.json")
        if not self.pinned:
            try:
                self.known += [ip for ip in json.load(open(self.cache_path)) if ip not in self.known]
            except Exception:
                pass
        self.last_discover = 0.0
        self.rot = 0

    # -- connections --
    def _connect(self, ip: str, timeout: float = 6) -> p2p.Peer:
        if self.chain == "ltc":
            p = p2p.Peer(ip, magic=p2p.LTC_MAGIC, port=p2p.LTC_PORT, proto=p2p.LTC_PROTO,
                         services=p2p.LTC_SERVICES, ua=b"/ltc-doge-merged:0.2/", timeout=timeout)
        else:
            p = p2p.Peer(ip, magic=p2p.DOGE_MAGIC, port=p2p.DOGE_PORT, proto=p2p.DOGE_PROTO,
                         services=p2p.DOGE_SERVICES, ua=b"/ltc-doge-merged:0.2/", timeout=timeout)
        if ip not in self.known:
            self.known.append(ip)
        return p

    def _save_cache(self):
        if self.pinned:
            return
        try:
            os.makedirs(os.path.dirname(self.cache_path), exist_ok=True)
            json.dump(self.known[:40], open(self.cache_path, "w"))
        except Exception:
            pass

    def _dns_candidates(self) -> List[str]:
        import socket
        seeds = p2p.LTC_DNS if self.chain == "ltc" else p2p.DOGE_DNS
        ips: List[str] = []
        for s in seeds:
            try:
                ips += socket.gethostbyname_ex(s)[2]
            except Exception as e:
                log(f"DNS {s} failed: {e!r}")
        return list(dict.fromkeys(ips))

    def drop_dead(self):
        keep = []
        for p in self.peers:
            if p.alive():
                keep.append(p)
            else:
                try: p.close()
                except Exception: pass
        self.peers = keep

    def ensure(self, want: int = 2, allow_discover: bool = True) -> List[p2p.Peer]:
        """Make sure we have live peers; returns the live list (may be empty).
        Bounded: at most a few connection attempts per call, so one call cannot stall for minutes."""
        self.drop_dead()
        if len(self.peers) >= want:
            return self.peers
        # with at least one live peer, do not spend time looking for more
        if self.peers:
            return self.peers
        budget = 4
        have = {p.ip for p in self.peers}
        order = list(self.known)
        # rotate so repeatedly failing IPs at the front do not eat the budget every time
        if len(order) > 1 and self.rot:
            k = self.rot % len(order); order = order[k:] + order[:k]
        for ip in order:
            if len(self.peers) >= want or budget <= 0:
                break
            if ip in have:
                continue
            budget -= 1
            try:
                self.peers.append(self._connect(ip)); have.add(ip)
                log(f"  {self.chain.upper()} peer {ip} connected")
            except Exception as e:
                self.rot += 1
                log(f"  {self.chain.upper()} peer {ip} FAIL {e!r}")
        if not self.peers and allow_discover and not self.pinned and time.time() - self.last_discover > 20:
            self.last_discover = time.time()
            for ip in self._dns_candidates():
                if ip in have or len(self.peers) >= want:
                    continue
                try:
                    self.peers.append(self._connect(ip)); have.add(ip)
                    if ip not in self.known:
                        self.known.append(ip)
                    log(f"  {self.chain.upper()} peer {ip} connected (DNS)")
                except Exception as e:
                    log(f"  {self.chain.upper()} peer {ip} FAIL {e!r}")
            if not self.pinned and not self.peers:
                for p in list(self.peers):
                    for ip in p.getaddr():
                        if ip not in self.known and len(self.known) < 60:
                            self.known.append(ip)
            for ip in list(self.known):
                if len(self.peers) >= want or budget <= 0:
                    break
                if ip in have:
                    continue
                budget -= 1
                try:
                    self.peers.append(self._connect(ip)); have.add(ip)
                    log(f"  {self.chain.upper()} peer {ip} connected (addr)")
                except Exception:
                    pass
        if self.peers:
            self._save_cache()
        return self.peers

    def primary(self) -> Optional[p2p.Peer]:
        self.drop_dead()
        return self.peers[0] if self.peers else None

    def close(self):
        for p in self.peers:
            p.close()


def _linked(hs: List[Dict], prev_hash: str) -> bool:
    """True if hs is a contiguous chain whose first header builds on prev_hash."""
    prev = prev_hash
    for h in hs:
        if h["prev"] != prev:
            return False
        prev = h["hash"]
    return True


def _time_plausible(t: int, now: Optional[int] = None) -> bool:
    now = int(time.time()) if now is None else now
    # a live testnet tip is never days old; unknown-locator replies start near genesis (2014/2017)
    return (now - 3 * 86400) <= t <= (now + 3 * 3600)


def sync_doge_from_network(pool: Pool, anchor: Dict) -> Tuple[List[Dict], int]:
    """Full DOGE header chain from the anchor, validated (linked + plausible tip time).
    Asks every live peer and keeps the longest valid chain."""
    best = None
    errs = []
    for p in list(pool.ensure(2)):
        try:
            chain: List[Dict] = []
            loc = anchor["hash"]
            while True:
                hs = p.getheaders([loc])
                if not hs:
                    break
                if not _linked(hs, loc):
                    raise RuntimeError("DOGE headers not linked to anchor/previous batch")
                chain.extend(hs)
                loc = hs[-1]["hash"]
                if len(hs) < 2000:
                    break
            if not chain:
                raise RuntimeError("empty DOGE header chain from anchor")
            if not _time_plausible(chain[-1]["time"]):
                raise RuntimeError(f"implausible DOGE tip time {chain[-1]['time']}")
            if best is None or len(chain) > len(best):
                best = chain
        except Exception as e:
            errs.append(repr(e))
            log("DOGE tip fetch via", p.ip, "failed:", repr(e))
            try: p.close()
            except Exception: pass
    pool.drop_dead()
    if best is None:
        raise RuntimeError(f"could not fetch DOGE tip: {errs}")
    for i, h in enumerate(best):
        h["height"] = anchor["height"] + i + 1
    return best, anchor["height"] + len(best)


def refresh_doge_incremental(pool: Pool, doge_chain: List[Dict], anchor: Dict) -> Tuple[List[Dict], int, bool]:
    """Extend doge_chain with headers that build on its tip.
    Returns (chain, tip_height, changed). Headers that do not link to our tip (e.g. the
    2000 early-chain headers a peer returns for an unknown locator) are rejected and the
    chain is re-synced from the anchor instead."""
    tip = doge_chain[-1]
    for attempt in (1, 2):
        peers = pool.ensure(1)
        if not peers:
            break
        p = peers[0]
        try:
            hs = p.getheaders([tip["hash"]])
        except Exception as e:
            log("DOGE refresh:", repr(e))
            try: p.close()
            except Exception: pass
            pool.drop_dead()
            continue
        if not hs:
            return doge_chain, tip["height"], False
        if _linked(hs, tip["hash"]):
            base_h = tip["height"]
            new = []
            for i, h in enumerate(hs):
                h["height"] = base_h + i + 1
                new.append(h)
            cand = doge_chain + new
            # walk further if the batch was full
            while len(hs) >= 2000:
                hs = p.getheaders([cand[-1]["hash"]])
                if not hs or not _linked(hs, cand[-1]["hash"]):
                    break
                b = cand[-1]["height"]
                for i, h in enumerate(hs):
                    h["height"] = b + i + 1
                cand.extend(hs)
            if not _time_plausible(cand[-1]["time"]):
                log(f"WARNING: DOGE tip time {cand[-1]['time']} implausible, ignored")
                return doge_chain, tip["height"], False
            return cand, cand[-1]["height"], True
        # not linked: our DOGE tip is unknown to the peer (orphan / stale) or peer answered oddly
        log(f"WARNING: DOGE headers from {p.ip} do not build on our DOGE tip {tip['hash'][:16]} "
            f"(first prev {hs[0]['prev'][:16]}, time {hs[0]['time']}); re-syncing DOGE from anchor")
        chain, h = sync_doge_from_network(pool, anchor)
        return chain, h, chain[-1]["hash"] != tip["hash"]
    raise RuntimeError("no working DOGE peer")


def doge_tip_moved(pool: Pool, doge_chain: List[Dict]) -> bool:
    tip = doge_chain[-1]
    for attempt in (1, 2):
        peers = pool.ensure(1)
        if not peers:
            return False
        p = peers[0]
        try:
            hs = p.getheaders([tip["hash"]])
        except Exception as e:
            log("  DOGE tip poll failed:", repr(e))
            try: p.close()
            except Exception: pass
            pool.drop_dead()
            continue
        if not hs:
            return False
        if _linked(hs, tip["hash"]):
            return True
        # unknown locator -> early chain dump; our tip is not on this peer's chain
        log(f"  WARNING: DOGE poll reply not linked to our DOGE tip (first prev {hs[0]['prev'][:16]}); treating as tip change")
        return True
    return False


LTC_LOC_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data", "ltc_locators.json")

def load_ltc_locators() -> List[str]:
    try:
        return [h for h in json.load(open(LTC_LOC_FILE)) if isinstance(h, str) and len(h) == 64]
    except Exception:
        return []

def save_ltc_locators(chain: List[Dict], tip_hash: str) -> None:
    """Remember recent network headers so a later sync never has to walk from the old checkpoint."""
    try:
        old = load_ltc_locators()
        new = [tip_hash] + [h["hash"] for h in reversed(chain[-11:])]
        merged = list(dict.fromkeys(new + old))[:24]
        json.dump(merged, open(LTC_LOC_FILE, "w"))
    except Exception:
        pass


def sync_ltc_from_network(pool: Pool, locators: List[str]) -> Tuple[Dict, List[Dict], p2p.Peer]:
    """Find the LTC network tip using locators (each tried alone).
    Only accepts header replies that build on the locator, and a tip whose time is plausible.
    Header walks resume from the last header received if a peer drops mid-walk."""
    errs: List[str] = []
    given = [l for l in locators if l]
    ckpt = given[-1:] if len(given) > 1 else []
    locs = list(dict.fromkeys(given[:-1] + load_ltc_locators() + ckpt)) if ckpt else list(dict.fromkeys(given + load_ltc_locators()))
    progress: Dict[str, List[Dict]] = {}   # locator -> headers gathered so far (across reconnects)
    unknown: set = set()
    failures = 0
    while failures < 12:
        peers = pool.ensure(2)
        if not peers:
            failures += 1
            time.sleep(3)
            continue
        progressed = False
        for p in list(peers):
            for loc in locs:
                if loc in unknown:
                    continue
                try:
                    all_hs = list(progress.get(loc, []))
                    if not all_hs:
                        hs = p.getheaders([loc])
                        if hs and not _linked(hs, loc):
                            unknown.add(loc)   # locator unknown to this peer
                            continue
                        all_hs = list(hs)
                    else:
                        hs = [None] * 2000
                    while len(hs) >= 2000:
                        try:
                            hs = p.getheaders([all_hs[-1]["hash"]])
                        except Exception:
                            progress[loc] = all_hs
                            raise
                        if not hs:
                            break
                        if not _linked(hs, all_hs[-1]["hash"]):
                            raise RuntimeError("LTC header chain broke")
                        all_hs.extend(hs)
                        progressed = True
                    tip_hash = all_hs[-1]["hash"] if all_hs else loc
                    raw = p.getblock_mweb(tip_hash)
                    parsed = mweb.parse_ltc_mweb_block(raw)
                    if parsed["hash"] != tip_hash:
                        raise RuntimeError("LTC block hash mismatch")
                    height = parsed["mweb"]["height"]
                    parsed["height"] = height
                    ttip = struct.unpack_from("<I", parsed["header"], 68)[0]
                    if not _time_plausible(ttip):
                        errs.append(f"implausible LTC tip time {ttip} (locator {loc[:12]})")
                        unknown.add(loc)
                        continue
                    if not parsed["mweb"]["body_empty"]:
                        log("WARNING: tip MWEB body is not empty; empty continuation still reuses roots")
                    seq = list(all_hs)
                    if len(seq) < 11:
                        # locator was at/near the tip: use an older known locator to get the 11-header window
                        for old_loc in locs + load_ltc_locators():
                            if old_loc in unknown or old_loc == tip_hash:
                                continue
                            try:
                                oh = p.getheaders([old_loc])
                            except Exception:
                                break
                            if not oh or not _linked(oh, old_loc) or len(oh) >= 2000:
                                continue
                            if oh[-1]["hash"] == tip_hash and len(oh) > len(seq):
                                seq = oh
                                if len(seq) >= 11:
                                    break
                    if not seq or seq[-1]["hash"] != tip_hash:
                        seq.append({"hash": tip_hash, "time": ttip,
                                    "bits": struct.unpack_from("<I", parsed["header"], 72)[0],
                                    "raw": parsed["header"]})
                    window = seq[-11:]
                    chain = []
                    for i, h in enumerate(window):
                        hdr = parsed["header"] if h["hash"] == tip_hash else h.get("raw")
                        chain.append({
                            "hash": h["hash"], "time": h["time"], "bits": h["bits"],
                            "height": height - (len(window) - 1 - i),
                            "header": hdr if isinstance(hdr, (bytes, bytearray)) else parsed["header"],
                        })
                    save_ltc_locators(chain, tip_hash)
                    return parsed, chain, p
                except Exception as e:
                    errs.append(repr(e))
                    log("LTC tip fetch via", p.ip, "failed:", repr(e))
                    try: p.close()
                    except Exception: pass
                    break
            else:
                continue
        pool.drop_dead()
        failures = 0 if progressed else failures + 1
        if len(unknown) >= len(locs):
            break
    pool.drop_dead()
    raise RuntimeError(f"could not fetch LTC tip: {errs[-3:]}")


def ltc_tip_moved(pool: Pool, tip_hash: str) -> bool:
    for attempt in (1, 2):
        peers = pool.ensure(1)
        if not peers:
            return False
        p = peers[0]
        try:
            hs = p.getheaders([tip_hash])
        except Exception as e:
            log("  LTC tip check failed:", repr(e))
            try: p.close()
            except Exception: pass
            pool.drop_dead()
            continue
        if not hs:
            return False
        if _linked(hs, tip_hash):
            return True
        log(f"  WARNING: LTC poll reply not linked to our LTC tip (first prev {hs[0]['prev'][:16]}); treating as tip change")
        return True
    return False


def submit_to_pool(pool: Pool, raw: bytes, label: str) -> Dict[str, Any]:
    """Send the block to every live peer (reconnecting dead ones first).
    Returns {'listed': bool, 'rejected': [reasons], 'sent': n}."""
    res = {"listed": False, "rejected": [], "sent": 0, "closed": 0}
    pool.ensure(2)
    if not pool.peers:
        log(f"  {label} submit: no working {label} peer, block not relayed")
        return res
    for p in list(pool.peers):
        for attempt in (1, 2):
            if not p.alive():
                try:
                    idx = pool.peers.index(p)
                    p = pool._connect(p.ip); pool.peers[idx] = p
                    log(f"  {label} peer {p.ip} reconnected before submit")
                except Exception as e2:
                    log(f"  {label} peer reconnect failed:", repr(e2)); break
            try:
                r = p.submit_block(raw)
                res["sent"] += 1
                log(f"  {label} submit", p.ip, json.dumps({k: r[k] for k in ('block_hash', 'peer_lists_block', 'notes')}))
                if r.get("peer_lists_block"):
                    res["listed"] = True
                if r.get("peer_closed"):
                    res["closed"] += 1
                for rj in r.get("rejects", []):
                    res["rejected"].append(rj)
                break
            except Exception as e:
                log(f"  {label} submit", p.ip, "fail", repr(e))
                try: p.close()
                except Exception: pass
                if attempt == 2:
                    break
    pool.drop_dead()
    return res


def verify_on_network(pool: Pool, parent_hash: str, block_hash: str, tries: int = 3, delay: float = 3.0) -> Optional[str]:
    """After submitting: ask peers for headers after the parent.
    'ours'  = some peer lists our block as the successor of the parent
    'other' = peers list a different successor (we lost / rejected)
    'none'  = peers answered but list no successor of the parent (tip still the parent)
    None    = could not check (no working peer)
    """
    saw_none = False
    for k in range(tries):
        for p in list(pool.ensure(1)):
            try:
                hs = p.getheaders([parent_hash])
            except Exception as e:
                log("  verify via", p.ip, "failed:", repr(e))
                try: p.close()
                except Exception: pass
                continue
            if not hs:
                saw_none = True
                continue
            if not _linked(hs, parent_hash):
                continue
            return "ours" if hs[0]["hash"] == block_hash else "other"
        pool.drop_dead()
        if k < tries - 1:
            time.sleep(delay)
    return "none" if saw_none else None


def relay_and_check(pool: Pool, raw: bytes, parent_hash: str, block_hash: str, label: str,
                    rounds: int = 3) -> Tuple[Dict[str, Any], Optional[str]]:
    """Submit, then check the network. If the block is not listed and the parent is still the tip
    (typical when the peer closed the connection instead of answering), reconnect and submit again."""
    info: Dict[str, Any] = {}
    status: Optional[str] = None
    for rnd in range(rounds):
        r = submit_to_pool(pool, raw, label)
        for k in ("listed", "sent", "closed"):
            info[k] = info.get(k, 0) + r.get(k, 0)
        info.setdefault("rejected", []).extend(r.get("rejected", []))
        status = verify_on_network(pool, parent_hash, block_hash, tries=2, delay=2.0)
        info["status"] = status
        if status == "ours":
            if not r.get("listed"):
                log(f"  {label} block {block_hash[:16]} found on the network after submit")
            return info, status
        if status == "other":
            return info, status
        if info.get("rejected"):
            return info, status
        if rnd < rounds - 1:
            log(f"  {label} block {block_hash[:16]} not seen on the network yet"
                f" (status={status}); reconnecting and submitting again ({rnd + 2}/{rounds})")
            for p in pool.peers:
                try: p.close()
                except Exception: pass
            pool.drop_dead()
            time.sleep(1)
    return info, status


# ======================= end network-tip safety =======================


def reconnect_peer(p, chain: str):
    """Replace a dropped peer connection with a fresh one to the same IP."""
    try:
        p.close()
    except Exception:
        pass
    if chain == "ltc":
        return p2p.Peer(p.ip, magic=p2p.LTC_MAGIC, port=p2p.LTC_PORT, proto=p2p.LTC_PROTO,
                        services=p2p.LTC_SERVICES, ua=b"/ltc-doge-merged:0.1/")
    return p2p.Peer(p.ip, magic=p2p.DOGE_MAGIC, port=p2p.DOGE_PORT, proto=p2p.DOGE_PROTO,
                    services=p2p.DOGE_SERVICES, ua=b"/ltc-doge-merged:0.1/")


def main():
    ap_ = argparse.ArgumentParser(description="LTC testnet miner + DOGE testnet AuxPoW merged mining")
    ap_.add_argument("--ltc-address", default=None, help="Litecoin TESTNET payout (default: keys/addresses.json)")
    ap_.add_argument("--doge-address", default=None, help="Dogecoin TESTNET payout (default: keys/addresses.json)")
    ap_.add_argument("--threads", type=int, default=min(4, os.cpu_count() or 4))
    ap_.add_argument("--max-seconds", type=int, default=180)
    ap_.add_argument("--max-blocks", type=int, default=1)
    ap_.add_argument("--submit", action="store_true", help="relay found blocks (default: dry-run)")
    ap_.add_argument("--out", default="found_blocks")
    ap_.add_argument("--ltc-peer", action="append", default=[])
    ap_.add_argument("--doge-peer", action="append", default=[])
    ap_.add_argument("--no-merge", action="store_true", help="mine LTC only (no DOGE AuxPoW)")
    ap_.add_argument("--color", choices=["auto", "always", "never"], default="auto",
                    help="colored log badges (auto: terminal, or when piped to tee; NO_COLOR disables)")
    ap_.add_argument("--peer-wait", type=int, default=300, help="seconds to keep retrying peer discovery at startup")
    ap_.add_argument("--no-color", action="store_true", help="plain log output (same as --color never)")
    a = ap_.parse_args()
    _init_color("never" if a.no_color else a.color)

    base = os.path.dirname(os.path.abspath(__file__))
    addr_path = os.path.join(base, "keys", "addresses.json")
    if os.path.exists(addr_path):
        addrs = json.load(open(addr_path))
    else:
        addrs = {}
    ltc_addr = a.ltc_address or addrs.get("litecoin_testnet")
    doge_addr = a.doge_address or addrs.get("dogecoin_testnet")
    if not ltc_addr:
        log("need --ltc-address or keys/addresses.json"); sys.exit(1)
    if not a.no_merge and not doge_addr:
        log("need --doge-address or keys/addresses.json"); sys.exit(1)

    ltc_spk = c.address_to_script(ltc_addr, "ltc")
    doge_spk = c.address_to_script(doge_addr, "doge") if doge_addr else None
    os.makedirs(a.out, exist_ok=True)

    log("LTC+DOGE TESTNET merged miner | LTC payout", ltc_addr,
        "| DOGE payout", doge_addr if not a.no_merge else "(disabled)",
        "| threads", a.threads, "|", "SUBMIT" if a.submit else "DRY-RUN")

    # Connect peers (Pool keeps known-good IPs and reconnects dead sockets)
    ltc_pool = Pool("ltc", a.ltc_peer)
    doge_pool = Pool("doge", a.doge_peer)

    def wait_for_peers(pool: Pool, label: str) -> bool:
        """Retry peer discovery for up to --peer-wait seconds (DNS/proxy hiccups)."""
        deadline = time.time() + a.peer_wait
        while True:
            if pool.ensure(2):
                return True
            if time.time() >= deadline:
                return False
            log(f"no {label} testnet peers yet, retrying in 10s...")
            time.sleep(10)

    if not wait_for_peers(ltc_pool, "LTC"):
        log("no LTC testnet peers"); sys.exit(1)
    if not a.no_merge and not wait_for_peers(doge_pool, "DOGE"):
        log("no DOGE testnet peers"); sys.exit(1)

    # Bootstrap locators from any saved tip or checkpoint
    ltc_checkpoint = "7540437e7bf7831fa872ba8cfae85951a1e5dbb04c201b6f5def934d9299f3c2"
    tip_file = os.path.join(base, "data", "ltc_tip_hash.txt")
    locators = []
    if os.path.exists(tip_file):
        locators.append(open(tip_file).read().strip())
    # from recent headers if present
    rh = os.path.join(base, "data", "ltc_recent_headers.json")
    if os.path.exists(rh):
        meta = json.load(open(rh))
        for h in reversed(meta.get("headers", [])[-10:]):
            locators.append(h["hash"])
    locators.append(ltc_checkpoint)
    locators = list(dict.fromkeys(locators))

    def ltc_locators_now() -> List[str]:
        cur = [tip["hash"]] + [h["hash"] for h in reversed(chain[-6:])] if tip else []
        return list(dict.fromkeys(cur + locators))

    def fetch_ltc_retry(locs: List[str]):
        while True:
            try:
                return sync_ltc_from_network(ltc_pool, locs)
            except Exception as e:
                log("LTC tip sync failed:", repr(e), "- retrying in 10s")
                if time.time() - t0_all > a.max_seconds + a.peer_wait + 600:
                    raise
                time.sleep(10)

    t0_all = time.time()
    log("fetching LTC tip...")
    tip, chain, ltc_peer = fetch_ltc_retry(locators)
    open(tip_file, "w").write(tip["hash"])
    log(f"LTC tip height={tip['height']} hash={tip['hash'][:24]}... mweb_amount={tip['mweb_amount']} "
        f"hogex={tip['hogex_txid'][::-1].hex()[:24]}... body_empty={tip['mweb']['body_empty']}")

    doge_chain = []
    doge_tip_height = 0
    doge_anchor = {"height": 68206213, "hash": "bb6c4bf7ecfac44f7052648c0227b3b194cbab78e418ef9e997140945d216689"}
    anchor_path = os.path.join(base, "data", "doge_anchor.json")
    if os.path.exists(anchor_path):
        doge_anchor = json.load(open(anchor_path))
    else:
        # try copy from sibling project
        sib = "/workspace/doge-testnet-miner/data/anchor.json"
        if os.path.exists(sib):
            doge_anchor = json.load(open(sib))
            json.dump(doge_anchor, open(anchor_path, "w"))
    if not a.no_merge:
        log("fetching DOGE tip...")
        while True:
            try:
                doge_chain, doge_tip_height = sync_doge_from_network(doge_pool, doge_anchor)
                break
            except Exception as e:
                log("DOGE tip sync failed:", repr(e), "- retrying in 10s")
                time.sleep(10)
        log(f"DOGE tip height={doge_tip_height} hash={doge_chain[-1]['hash'][:24]}... "
            f"bits={doge_chain[-1]['bits']:#x}")

    t0 = time.time()
    found_total = 0
    extranonce = int(time.time()) & 0xffffffff

    while time.time() - t0 < a.max_seconds and found_total < a.max_blocks:
        # ---- Refresh tips from the network. Never mine while we cannot see the network. ----
        net_ok = True
        # LTC
        refreshed = False
        for attempt in (1, 2, 3):
            peers = ltc_pool.ensure(1)
            if not peers:
                break
            ltc_peer = peers[0]
            try:
                new_hs = ltc_peer.getheaders([tip["hash"]])
                if new_hs and not _linked(new_hs, tip["hash"]):
                    if a.submit:
                        log("WARNING: LTC headers do not build on our LTC tip", tip["hash"][:16],
                            "- our tip is not on the network; re-syncing LTC tip")
                        tip, chain, ltc_peer = sync_ltc_from_network(ltc_pool, ltc_locators_now())
                        open(tip_file, "w").write(tip["hash"])
                    # dry-run: our local tip is our own unsubmitted block; keep it
                elif new_hs:
                    log("LTC tip moved, refetching...")
                    tip, chain, ltc_peer = sync_ltc_from_network(
                        ltc_pool, [new_hs[-1]["hash"], tip["hash"]] + ltc_locators_now())
                    open(tip_file, "w").write(tip["hash"])
                refreshed = True
                break
            except Exception as e:
                log("LTC refresh:", repr(e))
                try: ltc_peer.close()
                except Exception: pass
                ltc_pool.drop_dead()
        if not refreshed:
            # maybe our tip is fine but the check failed; try a full sync, else wait
            try:
                if a.submit:
                    tip, chain, ltc_peer = sync_ltc_from_network(ltc_pool, ltc_locators_now())
                    refreshed = True
            except Exception as e:
                log("LTC full sync failed:", repr(e))
        if not refreshed:
            net_ok = False

        if not a.no_merge:
            try:
                doge_chain, doge_tip_height, dchanged = refresh_doge_incremental(doge_pool, doge_chain, doge_anchor)
                if dchanged:
                    log(f"DOGE tip now {doge_tip_height}")
            except Exception as e:
                log("DOGE refresh failed:", repr(e))
                try:
                    doge_chain, doge_tip_height = sync_doge_from_network(doge_pool, doge_anchor)
                except Exception as e2:
                    log("DOGE full sync failed:", repr(e2))
                    net_ok = False

        if not net_ok:
            log("WARNING: no working connection to the testnet; waiting 15s before mining (not mining on an unverified tip)")
            time.sleep(15)
            continue

        tip_height = tip["height"]
        new_height = tip_height + 1
        tip_time = struct.unpack_from("<I", tip["header"], 68)[0]
        tip_bits = struct.unpack_from("<I", tip["header"], 72)[0]

        # MTP from chain window
        times = sorted(h["time"] for h in chain[-11:]) or [tip_time]
        mtp = times[len(times) // 2]
        now = int(time.time())

        # LTC candidate time: tip+301 for min-diff, clamp to now+2h-60 and > mtp
        ltc_cand_time = max(tip_time + 301, mtp + 1)
        if ltc_cand_time > now + 2 * 3600 - 60:
            ltc_cand_time = max(now, mtp + 1)
            log("LTC cand time clamped to now (would exceed 2h future)")

        ltc_bits, ltc_why = ltc_next_bits(tip_bits, tip_time, tip_height, ltc_cand_time, chain)
        ltc_target = c.target_from_bits(ltc_bits)

        # DOGE aux header time / bits
        doge_hdr80 = None
        doge_cb = None
        doge_cb_txid = None
        mm_suffix = b""
        doge_bits = c.POW_LIMIT_BITS
        doge_target = c.target_from_bits(doge_bits)
        doge_new_height = doge_tip_height + 1 if doge_chain else 0

        if not a.no_merge and doge_chain:
            dtip = doge_chain[-1]
            dprev_time = doge_chain[-2]["time"] if len(doge_chain) >= 2 else dtip["time"] - 60
            doge_cand_time = max(dtip["time"] + 121, dtip["time"] + 1)
            # keep within 2h of now for relay; also sync-ish with parent time
            if doge_cand_time > now + 2 * 3600 - 60:
                doge_cand_time = max(now, dtip["time"] + 1)
            doge_bits, doge_why = doge_next_bits(dtip["bits"], dtip["time"], dprev_time, doge_cand_time)
            doge_target = c.target_from_bits(doge_bits)
            extranonce = (extranonce + 1) & 0xffffffff
            doge_cb, doge_cb_txid = build_doge_coinbase(
                doge_new_height, doge_subsidy(doge_new_height), doge_spk, extranonce)
            doge_merkle = c.dsha(doge_cb)
            doge_hdr80 = (struct.pack("<i", ap.DOGE_AUX_VERSION)
                          + bytes.fromhex(dtip["hash"])[::-1]
                          + doge_merkle
                          + struct.pack("<I", doge_cand_time)
                          + struct.pack("<I", doge_bits)
                          + b"\0\0\0\0")
            # commitment uses display-order (reversed) hash of aux header
            aux_hash_be = c.dsha(doge_hdr80)[::-1]
            mm_suffix = ap.mm_commitment(aux_hash_be, merkle_size=1, nonce=0)
            log(f"DOGE aux height={doge_new_height} bits={doge_bits:#x} ({doge_why}) "
                f"hash={aux_hash_be.hex()[:24]}... time={doge_cand_time}")

        # Build empty MWEB + HogEx
        mweb_hdr, mweb_hash = mweb.build_empty_mweb_header(tip["mweb"], new_height)
        # hogex_txid in tip is internal order
        hogex_wire, hogex_txid = mweb.build_hogex_tx(tip["hogex_txid"], tip["mweb_amount"], mweb_hash)
        mweb_blob = mweb.serialize_mweb_block(mweb_hdr)

        # Placeholder witness commitment; rebuild after we know wtxids
        # First build coinbase with dummy commitment, then fix.
        extranonce = (extranonce + 1) & 0xffffffff
        dummy_commit = b"\0" * 32
        cb_wire, cb_txid, cb_base = build_ltc_coinbase(
            new_height, ltc_subsidy(new_height), ltc_spk, extranonce, mm_suffix, dummy_commit)

        # Compute witness commitment properly
        # wtxids: coinbase=0, hogex=txid (no witness)
        wtxids = [b"\0" * 32, hogex_txid]
        wmr = c.merkle_root(wtxids)
        wrv = b"\0" * 32
        commit = c.dsha(wmr + wrv)
        cb_wire, cb_txid, cb_base = build_ltc_coinbase(
            new_height, ltc_subsidy(new_height), ltc_spk, extranonce, mm_suffix, commit)

        txids = [cb_txid, hogex_txid]
        merkle = c.merkle_root(txids)
        parent_branch = c.merkle_branch(txids, 0)  # siblings for coinbase

        ltc_header = (struct.pack("<I", 0x20000000)
                      + bytes.fromhex(tip["hash"])[::-1]
                      + merkle
                      + struct.pack("<I", ltc_cand_time)
                      + struct.pack("<I", ltc_bits)
                      + b"\0\0\0\0")
        assert len(ltc_header) == 80

        exp = 2 ** 256 / (ltc_target + 1)
        log(f"LTC height {new_height} tip {tip['hash'][:20]}... bits {ltc_bits:#x} ({ltc_why}) "
            f"| expected hashes ~{exp:,.0f} | cand time "
            f"{datetime.datetime.fromtimestamp(ltc_cand_time).strftime('%H:%M:%S')} "
            f"(now {datetime.datetime.fromtimestamp(now).strftime('%H:%M:%S')})")

        # Mine
        stop = mp.Event(); rq = mp.Queue(); counter = mp.Value("Q", 0)
        procs = [mp.Process(target=worker, args=(ltc_header, ltc_target, i, a.threads, rq, counter, stop))
                 for i in range(a.threads)]
        for pr in procs: pr.start()
        ts = time.time(); result = None
        last_doge_poll = ts
        while True:
            time.sleep(1)
            if not rq.empty():
                result = rq.get(); break
            if all(not pr.is_alive() for pr in procs):
                break
            el = time.time() - ts
            if int(el) % 10 == 0 and int(el) > 0:
                log(f"  hashing {counter.value:,} | {counter.value / el:,.0f} H/s | {el:.0f}s")
                time.sleep(1)
            if time.time() - t0 > a.max_seconds:
                stop.set(); break
            # Dogecoin tip check about every 3s: if DOGE moved, stop and rebuild the
            # templates (the outer loop refreshes the DOGE chain and rebuilds the aux template)
            if not a.no_merge and doge_chain and time.time() - last_doge_poll >= 3:
                last_doge_poll = time.time()
                moved = doge_tip_moved(doge_pool, doge_chain)
                if moved:
                    log("  DOGE tip changed while mining, rebuilding templates")
                    stop.set(); break
            # tip change check every 20s
            if el > 20 and int(el) % 20 < 2:
                ltc_moved = ltc_tip_moved(ltc_pool, tip["hash"])
                if ltc_moved:
                    log("  LTC tip changed while mining"); stop.set(); break
        stop.set()
        for pr in procs: pr.join(timeout=5)
        if result is None:
            continue

        nonce, hdr, powhex = result
        found_total += 1
        ltc_block = hdr + c.compact(2) + cb_wire + hogex_wire + mweb_blob
        ltc_id = c.dsha(hdr)[::-1].hex()
        path = os.path.join(a.out, f"ltc_{new_height}_{ltc_id[:16]}.bin")
        open(path, "wb").write(ltc_block)
        open(path + ".hex", "w").write(ltc_block.hex())
        ok = int.from_bytes(c.scrypt_pow(hdr), "little") <= ltc_target
        log(f"*** LTC BLOCK *** height={new_height} id={ltc_id} pow={powhex} nonce={nonce} ok={ok} saved {path}")

        # Build DOGE auxpow block if merge enabled and pow meets doge target
        doge_raw = None
        doge_id = None
        if not a.no_merge and doge_hdr80 is not None:
            pow_int = int.from_bytes(c.scrypt_pow(hdr), "little")
            if pow_int <= doge_target:
                # finalize doge header nonce/time already set; parent is hdr
                # Update doge header — PoW is on parent, doge header nonce unused for PoW
                # but keep as-is
                # AuxPoW embeds the parent coinbase without witness (txid is identical).
                # Dogecoin does not need Litecoin witness data in the AuxPoW blob.
                aux = ap.build_auxpow(cb_base, cb_txid, parent_branch, hdr)
                doge_raw = ap.serialize_doge_aux_block(doge_hdr80, aux, doge_cb)
                doge_id = c.dsha(doge_hdr80)[::-1].hex()
                dpath = os.path.join(a.out, f"doge_{doge_new_height}_{doge_id[:16]}.bin")
                open(dpath, "wb").write(doge_raw)
                open(dpath + ".hex", "w").write(doge_raw.hex())
                log(f"*** DOGE AUXPOW *** height={doge_new_height} id={doge_id} saved {dpath}")
            else:
                log("PoW meets LTC target but not DOGE target (unexpected if both min-diff)")

        submit_info: Dict[str, Any] = {}
        if a.submit:
            # Submit the Dogecoin AuxPoW block first: DOGE testnet blocks arrive fast,
            # so the aux block goes stale sooner than the LTC block.
            if doge_raw:
                submit_info["doge"], _ = relay_and_check(
                    doge_pool, doge_raw, doge_chain[-1]["hash"], doge_id, "DOGE")
            submit_info["ltc"], _ = relay_and_check(ltc_pool, ltc_block, tip["hash"], ltc_id, "LTC")
        else:
            log("  dry-run: not submitted")

        # meta
        meta = {
            "ltc_height": new_height, "ltc_hash": ltc_id, "ltc_pow": powhex,
            "doge_height": doge_new_height if doge_id else None,
            "doge_hash": doge_id, "submitted": a.submit,
            "ltc_address": ltc_addr, "doge_address": doge_addr,
        }
        json.dump(meta, open(os.path.join(a.out, f"meta_{new_height}.json"), "w"), indent=2)

        if a.submit:
            # Never adopt our own block as the tip just because we found it.
            # Check whether the network lists it, then ALWAYS re-read the real tips
            # from working peers before building the next template.
            def _report(label: str, bid: str, key: str):
                st = submit_info.get(key, {}).get("status")
                if st == "ours":
                    log(f"  {label} block {bid[:16]} is listed by the network (accepted)")
                elif st == "other":
                    log(f"  {label} block {bid[:16]} NOT on the network: a different block follows its parent")
                elif st == "none":
                    why = "; ".join(submit_info.get(key, {}).get("rejected", []))
                    log(f"  {label} block {bid[:16]} NOT on the network: parent still has no successor"
                        + (f" ({why})" if why else ""))
                else:
                    log(f"  {label} block {bid[:16]}: could not verify (no working {label} peer)")
                return st
            v_ltc = _report("LTC", ltc_id, "ltc")
            v_doge = _report("DOGE", doge_id, "doge") if doge_id else None
            meta_path = os.path.join(a.out, f"meta_{new_height}.json")
            try:
                m = json.load(open(meta_path))
                m["ltc_on_network"] = v_ltc
                if doge_id:
                    m["doge_on_network"] = v_doge
                m["submit"] = submit_info
                json.dump(m, open(meta_path, "w"), indent=2)
            except Exception:
                pass

            while True:
                try:
                    tip, chain, ltc_peer = sync_ltc_from_network(
                        ltc_pool, [ltc_id] + ltc_locators_now())
                    open(tip_file, "w").write(tip["hash"])
                    break
                except Exception as e:
                    log("LTC re-sync after submit failed:", repr(e), "- retrying in 10s")
                    time.sleep(10)
            log(f"LTC network tip after submit: height={tip['height']} {tip['hash'][:20]}..."
                + (" (our block)" if tip["hash"] == ltc_id else ""))
            if not a.no_merge:
                while True:
                    try:
                        doge_chain, doge_tip_height = sync_doge_from_network(doge_pool, doge_anchor)
                        break
                    except Exception as e:
                        log("DOGE re-sync after submit failed:", repr(e), "- retrying in 10s")
                        time.sleep(10)
                log(f"DOGE network tip after submit: height={doge_tip_height} {doge_chain[-1]['hash'][:20]}..."
                    + (" (our block)" if doge_id and doge_chain[-1]["hash"] == doge_id else ""))
        else:
            # dry-run: extend our own local chain
            tip = {
                "hash": ltc_id,
                "height": new_height,
                "header": hdr,
                "hogex_txid": hogex_txid,
                "mweb_amount": tip["mweb_amount"],
                "mweb": {
                    **{k: tip["mweb"][k] for k in ("output_root", "kernel_root", "leafset_root",
                                                   "kernel_offset", "stealth_offset", "num_txos", "num_kernels")},
                    "height": new_height,
                    "hash": mweb_hash,
                    "hdr_raw": mweb_hdr,
                    "body_empty": True,
                },
            }
            chain.append({"hash": ltc_id, "time": ltc_cand_time, "bits": ltc_bits, "height": new_height, "header": hdr})
            if doge_id and doge_chain:
                doge_chain.append({
                    "hash": doge_id, "time": struct.unpack_from("<I", doge_hdr80, 68)[0],
                    "bits": doge_bits, "height": doge_new_height, "auxpow": True,
                })

    ltc_pool.close()
    doge_pool.close()
    log("done, blocks found:", found_total)


def _coinbase_no_witness(cb_base, cb_wire):
    return cb_wire  # kept for clarity

if __name__ == "__main__":
    main()
