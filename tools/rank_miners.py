"""Chấm điểm miner Qwen3-8B testnet để chọn FLOP_DIRECT_MINERS — CHỈ ĐỌC, không seed, không mở kênh, không tốn FLOP.

Pre-check (loại thẳng): sẵn sàng đủ mọi lần dò info-proof, đúng Qwen/Qwen3-8B, miner active, không blacklist, hiệu
chuẩn Active, VRAM khai báo >= MIN_VRAM_MIB, có >= MIN_CLOSED kênh đã đóng trên explorer.

Điểm (0-100) theo trọng số:
  Paid & Settled 40%  PAID / kênh đã đóng (100 kênh gần nhất, mọi agent)
  Inference 25%       PAID trong 20 kênh đã đóng gần nhất
  Uptime 15%          tỉ lệ sẵn sàng khi dò, job gần nhất (< 1h / < 6h), không bị strike
  Latency 10%         trung vị thời gian mở -> settle của kênh PAID (70%) + thời gian trả lời info-proof (30%)
  Chi phí FLOP 10%    trung vị GN nhận được / FLOP escrow của kênh PAID (xếp hạng theo log, không để miner ngoại lai
                      đè cả thang)
Hai tỉ lệ đầu co về PRIOR_MEAN với trọng số PRIOR_W: 8/9 không được tính ngang 85/100.

Explorer testnet không có /api/session-offers (404) nên không kiểm được offer/sức chứa phiên; số liệu là của kênh
MỌI agent (phần lớn escrow 0,5-2 FLOP), không nói trước miner xử lý escrow lớn ra sao.

Dùng:
  python tools/rank_miners.py endpoints.txt [thêm URL ...] [--top 10] [--json out.json]
  python tools/rank_miners.py --configured          # chỉ chấm các miner đang có trong FLOP_DIRECT_MINERS
`--top N` in thêm chuỗi FLOP_DIRECT_MINERS của N miner điểm cao nhất (dán vào biến GitHub sau khi tự xem lại).
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import os
import statistics
import sys
import time
from pathlib import Path

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

import requests  # noqa: E402

EXPLORER = "https://testnet.flopscan.io"
MODEL = "Qwen/Qwen3-8B"
MODEL_SLUG = "qwen/qwen3-8b"
UA = {"User-Agent": "technocore-rank-miners/1"}
PROBES, PROBE_GAP = 3, 45
MIN_VRAM_MIB = 20000          # Qwen3-8B BF16: ~16 GB trọng số + KV cache
MIN_CLOSED = 5
RECENT_N = 20
PRIOR_MEAN, PRIOR_W = 0.6, 5
WEIGHTS = {"paid": 0.40, "recent": 0.25, "uptime": 0.15, "latency": 0.10, "cost": 0.10}

_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def ss58_encode(pubkey: bytes, prefix: int = 42) -> str:
    d = bytes([prefix]) + pubkey
    d += hashlib.blake2b(b"SS58PRE" + d, digest_size=64).digest()[:2]
    n, out = int.from_bytes(d, "big"), ""
    while n:
        n, r = divmod(n, 58)
        out = _B58[r] + out
    return "1" * (len(d) - len(d.lstrip(b"\x00"))) + out


def probe(ep: str, post=requests.post, clock=time.time) -> dict:
    t = clock()
    try:
        r = post(ep + "/session/info-proof", json={"challenge": os.urandom(32).hex()}, headers=UA, timeout=20)
        dt = clock() - t
        j = r.json()
        mi = j.get("model_identity") or {}
        return {"ok": r.status_code == 200, "ready": bool(j.get("ready")), "acct": j.get("account_id"),
                "model": mi.get("registry_model"), "rtt": dt}
    except Exception:
        return {"ok": False, "ready": False, "acct": None, "model": None, "rtt": None}


def _get(url, params=None, get=requests.get, sleep=time.sleep):
    for i in range(3):
        try:
            r = get(url, params=params, headers=UA, timeout=30)
            if r.status_code == 200:
                return r.json()
        except Exception:
            pass
        sleep(3 + 3 * i)
    return None


def _shrunk(k: int, n: int) -> float:
    return (k + PRIOR_MEAN * PRIOR_W) / (n + PRIOR_W)


def channel_metrics(rows) -> dict:
    """Kênh explorer (/api/compute-channels?miner=) -> số liệu chấm điểm."""
    closed = [r for r in rows or [] if r.get("paymentStatus") in ("PAID", "REFUNDED")
              or r.get("status") in ("settled", "timedout", "expired")]
    closed.sort(key=lambda r: r.get("openedAt") or 0, reverse=True)
    paid = [r for r in closed if r.get("paymentStatus") == "PAID"]
    recent = closed[:RECENT_N]
    rp = sum(r.get("paymentStatus") == "PAID" for r in recent)
    settle = [(r["updatedAt"] - r["openedAt"]) / 1000 for r in paid if r.get("updatedAt") and r.get("openedAt")]
    wpf = []
    for r in paid:
        try:
            esc, gn = int(r["escrow"]) / 1e18, int(r.get("aggregateGn") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if esc > 0 and gn > 0:
            wpf.append(gn / esc)
    return {"n_closed": len(closed), "n_paid": len(paid), "paid_rate": _shrunk(len(paid), len(closed)),
            "recent": f"{rp}/{len(recent)}", "recent_rate": _shrunk(rp, len(recent)),
            "settle_s": statistics.median(settle) if settle else None,
            "gn_per_flop": statistics.median(wpf) if wpf else None}


def miner_info(m: dict, now_ms: float) -> dict:
    """/api/miners/<addr> -> phần cần cho pre-check và uptime."""
    gpus = ((m.get("declaredGpuInventory") or {}).get("gpus")) or []
    cal = m.get("calibration") or {}
    last = (m.get("lastJob") or {}).get("at")
    return {"gpu": ", ".join(f"{g.get('count', 1)}x{g.get('name', '?')}" for g in gpus) or "?",
            "vram": max([int(g.get("memoryMib") or 0) for g in gpus] or [0]),
            "active": bool(m.get("isActive")), "blacklisted": bool(m.get("blacklisted")),
            "strikes": int(m.get("strikes") or 0),
            "cal_ok": cal.get("phase") == "Active" and cal.get("leaseState") == "active",
            "last_job_h": (now_ms - last) / 3.6e6 if last else None}


def precheck(c: dict) -> list:
    why = []
    if c["probe_ready"] < 1:
        why.append(f"ready {c['probe_ready']:.0%}")
    if not c.get("explorer_ok", True):
        why.append("explorer lỗi")
    if not c["active"]:
        why.append("không active")
    if c["blacklisted"]:
        why.append("blacklist")
    if not c["cal_ok"]:
        why.append("chưa hiệu chuẩn")
    if c["vram"] and c["vram"] < MIN_VRAM_MIB:
        why.append(f"VRAM {c['vram'] // 1024}GB")
    if c["n_closed"] < MIN_CLOSED:
        why.append(f"ít dữ liệu ({c['n_closed']} kênh)")
    return why


def _minmax(vals, invert=False):
    xs = [v for v in vals if v is not None]
    lo, hi = (min(xs), max(xs)) if xs else (0.0, 1.0)
    out = []
    for v in vals:
        if v is None:
            out.append(0.0)
            continue
        x = (v - lo) / (hi - lo) if hi > lo else 1.0
        out.append(1 - x if invert else x)
    return out


def _rank(vals):
    logs = [math.log(v) if v and v > 0 else None for v in vals]
    xs = sorted(x for x in logs if x is not None)
    if len(xs) < 2:
        return [1.0 if x is not None else 0.0 for x in logs]
    return [sum(y < x for y in xs) / (len(xs) - 1) if x is not None else 0.0 for x in logs]


def score(cands: list) -> list:
    """Chấm các ứng viên đã qua pre-check; trả danh sách sắp xếp giảm dần theo 'score'."""
    lat = [0.7 * a + 0.3 * b for a, b in zip(_minmax([c["settle_s"] for c in cands], True),
                                                _minmax([c["rtt"] for c in cands], True))]
    cost = _rank([c["gn_per_flop"] for c in cands])
    for c, la, co in zip(cands, lat, cost):
        h = c["last_job_h"]
        rec = 1.0 if h is not None and h < 1 else 0.5 if h is not None and h < 6 else 0.0
        c["uptime"] = 0.6 * c["probe_ready"] + 0.25 * rec + 0.15 * (1.0 if c["strikes"] == 0 else 0.0)
        c["latency"], c["cost"] = la, co
        c["score"] = 100 * (WEIGHTS["paid"] * c["paid_rate"] + WEIGHTS["recent"] * c["recent_rate"]
                            + WEIGHTS["uptime"] * c["uptime"] + WEIGHTS["latency"] * la + WEIGHTS["cost"] * co)
    return sorted(cands, key=lambda c: -c["score"])


def miners_value(ranked: list, n: int) -> str:
    return ";".join(f"{c['addr']} {c['ep']} {MODEL_SLUG}" for c in ranked[:n])


def collect(eps: list, probes: int = PROBES, gap: int = PROBE_GAP) -> list:
    rounds = []
    for k in range(probes):
        with cf.ThreadPoolExecutor(32) as ex:
            rounds.append(dict(zip(eps, ex.map(probe, eps))))
        if k < probes - 1:
            time.sleep(gap)
    cands = []
    for ep in eps:
        ps = [rd[ep] for rd in rounds]
        first = next((p for p in ps if p["acct"]), None)
        if not first or first["model"] != MODEL:
            continue
        try:
            addr = ss58_encode(bytes.fromhex(first["acct"]))
        except ValueError:
            continue
        rtts = [p["rtt"] for p in ps if p["rtt"] is not None]
        cands.append({"ep": ep, "addr": addr, "probe_ready": sum(p["ready"] for p in ps) / len(ps),
                      "rtt": statistics.median(rtts) if rtts else None})
    now_ms = time.time() * 1000

    def enrich(c):
        m = _get(f"{EXPLORER}/api/miners/{c['addr']}") or {}
        d = _get(f"{EXPLORER}/api/compute-channels", {"miner": c["addr"], "limit": "100"})
        c.update(miner_info(m, now_ms))
        c.update(channel_metrics((d or {}).get("data") or []))
        c["explorer_ok"] = d is not None
        return c

    with cf.ThreadPoolExecutor(6) as ex:
        return list(ex.map(enrich, cands))


def _endpoints(args) -> list:
    eps = []
    for a in args.sources:
        if a.startswith("https://"):
            eps.append(a)
        else:
            eps += Path(a).read_text(encoding="utf-8").split()
    if args.configured:
        for part in (os.environ.get("FLOP_DIRECT_MINERS") or "").split(";"):
            bits = part.split()
            if len(bits) >= 2 and bits[1].startswith("https://"):
                eps.append(bits[1])
    return sorted({e.rstrip("/") for e in eps if e.startswith("https://")})


def main(argv=None):
    ap = argparse.ArgumentParser(description="Chấm điểm miner Qwen3-8B testnet (chỉ đọc).")
    ap.add_argument("sources", nargs="*", help="file danh sách endpoint (cách nhau bởi khoảng trắng) hoặc URL https")
    ap.add_argument("--configured", action="store_true", help="thêm các endpoint trong $FLOP_DIRECT_MINERS")
    ap.add_argument("--top", type=int, default=0, help="in chuỗi FLOP_DIRECT_MINERS cho N miner đầu")
    ap.add_argument("--json", help="ghi toàn bộ số liệu ra file JSON")
    ap.add_argument("--probes", type=int, default=PROBES)
    args = ap.parse_args(argv)
    eps = _endpoints(args)
    if not eps:
        ap.error("không có endpoint nào")
    rows = collect(eps, probes=max(1, args.probes))
    ok = score([c for c in rows if not precheck(c)])
    print(f"dò {len(eps)} endpoint x{args.probes}; {len(rows)} chạy {MODEL}; {len(ok)} qua pre-check")
    print(f"{'#':>2} {'điểm':>5} {'paid':>11} {'20 gần':>6} {'up':>4} {'lat':>4} {'cost':>4} {'settle':>6} "
          f"{'rtt':>4} {'GPU':<24} endpoint")
    for i, c in enumerate(ok, 1):
        rate = c["n_paid"] / max(1, c["n_closed"])
        print(f"{i:>2} {c['score']:5.1f} {c['n_paid']:>3}/{c['n_closed']:<3} {rate:>4.0%} {c['recent']:>6} "
              f"{c['uptime']:4.2f} {c['latency']:4.2f} {c['cost']:4.2f} {(c['settle_s'] or 0):6.0f} "
              f"{(c['rtt'] or 0):4.1f} {c['gpu'][:24]:<24} {c['ep']}")
    bad = [(c["ep"], precheck(c)) for c in rows if precheck(c)]
    if bad:
        print("\nLoại ở pre-check:")
        for ep, why in bad:
            print(f"  {ep}: {', '.join(why)}")
    if args.top:
        print("\nFLOP_DIRECT_MINERS (tự xem lại trước khi dán):")
        print(miners_value(ok, args.top))
    if args.json:
        Path(args.json).write_text(json.dumps({"ranked": ok, "all": rows}, indent=1, default=str), encoding="utf-8")


if __name__ == "__main__":
    main()
