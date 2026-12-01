"""tools/rank_miners.py: chấm điểm miner theo 5 tiêu chí + pre-check (chỉ đọc)."""
import importlib.util
from pathlib import Path

import pytest


def _load():
    spec = importlib.util.spec_from_file_location("rank_miners", Path(__file__).parent / "tools" / "rank_miners.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


rm = _load()
E18 = 10 ** 18


def _ch(pay, opened, settle_s=120, escrow=1, gn=9000):
    st = {"PAID": "settled", "REFUNDED": "timedout", None: "open"}[pay]
    return {"paymentStatus": pay or "LOCKED", "status": st, "openedAt": opened * 1000,
            "updatedAt": opened * 1000 + settle_s * 1000, "escrow": str(escrow * E18), "aggregateGn": str(gn)}


def _cand(**kw):
    c = {"ep": "https://m.example", "addr": "5X", "probe_ready": 1.0, "rtt": 1.0, "gpu": "1xA6000", "vram": 49140,
         "active": True, "blacklisted": False, "strikes": 0, "cal_ok": True, "last_job_h": 0.2, "explorer_ok": True,
         "n_closed": 50, "n_paid": 45, "paid_rate": 0.9, "recent": "20/20", "recent_rate": 0.9, "settle_s": 140,
         "gn_per_flop": 9000}
    c.update(kw)
    return c


def test_ss58_encode_known_account():
    # Tài khoản edge-19 tensormesh (info-proof account_id -> địa chỉ trên explorer).
    pk = bytes.fromhex("fa6ad8f981dd17ceefece2b6835b53c54f24550e476963313278f670b8cd6031")
    assert rm.ss58_encode(pk) == "5Hj3ZwL4yE2STuTChiE74ekWGb3QAcKv3ghMFsB6CJZVSbTF"


def test_channel_metrics_ignores_open_channels_and_shrinks_small_samples():
    rows = [_ch("PAID", 100 + i) for i in range(8)] + [_ch("REFUNDED", 50), _ch(None, 200)]
    m = rm.channel_metrics(rows)
    assert (m["n_closed"], m["n_paid"]) == (9, 8)
    assert m["recent"] == "8/9"
    # 8/9 = 89% thô, nhưng co về PRIOR_MEAN vì ít mẫu.
    assert m["paid_rate"] == pytest.approx((8 + rm.PRIOR_MEAN * rm.PRIOR_W) / (9 + rm.PRIOR_W))
    assert m["paid_rate"] < 8 / 9
    assert m["settle_s"] == 120 and m["gn_per_flop"] == 9000


def test_recent_window_uses_newest_closed_channels():
    rows = [_ch("REFUNDED", i) for i in range(30)] + [_ch("PAID", 1000 + i) for i in range(20)]
    m = rm.channel_metrics(rows)
    assert m["recent"] == "20/20"
    assert m["n_paid"] == 20 and m["n_closed"] == 50


@pytest.mark.parametrize("kw, reason", [
    ({"probe_ready": 2 / 3}, "ready"), ({"active": False}, "active"), ({"blacklisted": True}, "blacklist"),
    ({"cal_ok": False}, "hiệu chuẩn"), ({"vram": 12288}, "VRAM"), ({"n_closed": 3}, "ít dữ liệu"),
    ({"explorer_ok": False}, "explorer"),
])
def test_precheck_rejects(kw, reason):
    assert any(reason in w for w in rm.precheck(_cand(**kw)))


def test_precheck_passes_healthy_miner():
    assert rm.precheck(_cand()) == []


def test_score_orders_by_weighted_criteria_and_outlier_cost_does_not_dominate():
    good = _cand(ep="https://good", paid_rate=0.95, recent_rate=0.95, settle_s=140, gn_per_flop=120)
    # Rẻ nhất + nhanh nhất (cost = latency = 1) nhưng trả kém: không được vượt miner trả đều.
    cheap = _cand(ep="https://cheap", paid_rate=0.60, recent_rate=0.60, settle_s=100, gn_per_flop=24000)
    mid = _cand(ep="https://mid", paid_rate=0.85, recent_rate=0.85, settle_s=160, gn_per_flop=900)
    ranked = rm.score([cheap, mid, good])
    assert [c["ep"] for c in ranked] == ["https://good", "https://mid", "https://cheap"]
    assert all(0 <= c["score"] <= 100 for c in ranked)


def test_miners_value_format_parses_in_flop_direct(monkeypatch):
    import flop_direct as fd
    ranked = [_cand(addr="5Hj3ZwL4yE2STuTChiE74ekWGb3QAcKv3ghMFsB6CJZVSbTF", ep="https://edge-19.f.tensormesh.app")]
    monkeypatch.setenv("FLOP_DIRECT_MINERS", rm.miners_value(ranked, 5))
    monkeypatch.setenv("FLOP_DIRECT_MODEL", "qwen/qwen3-8b")
    cfg, *rest = fd.config()
    assert rest[-1] == [] and len(cfg["miners"]) == 1


def test_probe_handles_errors():
    def boom(*a, **k):
        raise OSError("down")
    assert rm.probe("https://x", post=boom)["ready"] is False
