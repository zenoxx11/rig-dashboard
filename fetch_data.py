#!/usr/bin/env python3
"""ดึงสถานะเครื่องขุดจากพูลทั้งหมด -> data.json + history.json (ใช้กับ GitHub Actions)

ใช้: BTC_ADDRESS=<ที่อยู่> python fetch_data.py <โฟลเดอร์ผลลัพธ์> [--prev-history ไฟล์เก่า]
- ที่อยู่กระเป๋ามาจากตัวแปรสภาพแวดล้อม (GitHub Secret) เท่านั้น ห้ามเขียนลงไฟล์ผลลัพธ์ (สคริปต์เช็คให้ก่อนเขียน)
- เพิ่มพูลใหม่: เขียนฟังก์ชัน adapter แล้วใส่ใน POOLS ด้านล่าง
- เครื่องใหม่ไม่ต้องแก้โค้ด: พูลเห็น worker ไหนก็จะโผล่เอง
"""
import argparse
import datetime as dt
import json
import os
import re
import sys
import time
import urllib.request

ADDR = re.sub(r"[^A-Za-z0-9]", "", os.environ.get("BTC_ADDRESS", ""))  # กัน BOM/ขึ้นบรรทัดใหม่ที่ติดมากับ secret
UA = {"User-Agent": "rig-dashboard/1.0 (hobby solo-mining status)"}
HISTORY_DAYS = 7


def get_json(url, timeout=25, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"{type(last).__name__}: {last}")


def parse_hs(v):
    """'208K' -> 208000.0 ; ตัวเลขล้วนผ่านตรงๆ"""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    m = re.fullmatch(r"\s*([0-9.]+)\s*([KMGTPE]?)\s*", str(v))
    if not m:
        return None
    mult = {"": 1, "K": 1e3, "M": 1e6, "G": 1e9, "T": 1e12, "P": 1e15, "E": 1e18}[m.group(2)]
    return float(m.group(1)) * mult


def worker_name(raw):
    """ตัดที่อยู่กระเป๋าออก เหลือชื่อเครื่อง"""
    s = str(raw or "")
    if ADDR:
        s = s.replace(ADDR, "")
    s = s.strip(". ")
    return s or "default"


def iso_to_epoch(s):
    if not s:
        return None
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


# ---------- adapters ----------
def pool_public_pool():
    d = get_json(f"https://public-pool.io:40557/api/client/{ADDR}")
    acc = d.get("accounting") or {}
    workers = []
    for w in d.get("workers") or []:
        workers.append({
            "id": worker_name(w.get("name")),
            "hs": {"now": w.get("hashRate")},
            "shares": None,
            "best": float(w["bestDifficulty"]) if w.get("bestDifficulty") not in (None, "") else None,
            "last_seen": iso_to_epoch(w.get("lastSeen")),
            "started": iso_to_epoch(w.get("startTime")),
            "payout": w.get("payoutMode"),
        })
    account = {
        "shares_total": acc.get("totalAcceptedShares"),
        "shares_1h": acc.get("acceptedSharesLastHour"),
        "hs_10m": acc.get("hashRateLast10Minutes"),
        "hs_1h": acc.get("hashRateLastHour"),
        "best": acc.get("bestSubmissionDifficulty"),
        "last_share": iso_to_epoch(acc.get("latestShareAt")),
    }
    return workers, account


def pool_nerdminers():
    d = get_json(f"https://pool.nerdminers.org/users/{ADDR}")
    workers = []
    for w in d.get("worker") or []:
        workers.append({
            "id": worker_name(w.get("workername")),
            "hs": {
                "1m": parse_hs(w.get("hashrate1m")),
                "5m": parse_hs(w.get("hashrate5m")),
                "1h": parse_hs(w.get("hashrate1hr")),
                "1d": parse_hs(w.get("hashrate1d")),
                "7d": parse_hs(w.get("hashrate7d")),
            },
            "shares": w.get("shares"),
            "best": w.get("bestshare"),
            "best_ever": w.get("bestever"),
            "last_seen": w.get("lastshare"),
            "started": None,
            "payout": "solo",
        })
    account = {
        "shares_total": d.get("shares"),
        "hs_1m": parse_hs(d.get("hashrate1m")),
        "hs_5m": parse_hs(d.get("hashrate5m")),
        "hs_1h": parse_hs(d.get("hashrate1hr")),
        "best": d.get("bestshare"),
        "last_share": d.get("lastshare"),
        "authorised": d.get("authorised"),
    }
    return workers, account


# online_s = เห็นล่าสุดไม่เกินกี่วินาทีถือว่า "ทำงานอยู่" · idle_s = เกินนี้ถือว่า "หยุด"
# nerdminers ได้ share ทุก ~12 วินาที จึงใช้เกณฑ์สั้น · public-pool ของคอมส่ง share ห่างกว่า
POOLS = [
    {"id": "public-pool", "name": "public-pool.io", "dash": "https://web.public-pool.io",
     "fn": pool_public_pool, "online_s": 600, "idle_s": 1800},
    {"id": "nerdminers", "name": "pool.nerdminers.org", "dash": "https://pool.nerdminers.org",
     "fn": pool_nerdminers, "online_s": 300, "idle_s": 1200},
]


def network_info():
    out = {"height": None, "difficulty": None, "hashrate": None, "subsidy_btc": None,
           "btc_usd": None, "btc_thb": None}
    try:
        out["height"] = int(urllib.request.urlopen(
            urllib.request.Request("https://mempool.space/api/blocks/tip/height", headers=UA), timeout=20).read())
        out["subsidy_btc"] = 50 / (2 ** (out["height"] // 210000))
    except Exception:  # noqa: BLE001
        pass
    try:
        h = get_json("https://mempool.space/api/v1/mining/hashrate/3d", tries=2)
        out["difficulty"] = h.get("currentDifficulty")
        out["hashrate"] = h.get("currentHashrate")
    except Exception:  # noqa: BLE001
        pass
    try:
        p = get_json("https://mempool.space/api/v1/prices", tries=2)
        out["btc_usd"] = p.get("USD")
        out["btc_thb"] = p.get("THB")
    except Exception:  # noqa: BLE001
        pass
    return out


def best_now(w):
    """ความเร็วล่าสุดที่ดีที่สุดที่มี (ใช้วาดกราฟประวัติ)"""
    hs = w["hs"]
    for k in ("now", "1m", "5m", "1h"):
        if hs.get(k) is not None:
            return hs[k]
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("outdir")
    ap.add_argument("--prev-history", default=None)
    a = ap.parse_args()
    if not ADDR:
        sys.exit("ไม่มี BTC_ADDRESS ในตัวแปรสภาพแวดล้อม")

    now = time.time()
    pools_out, workers = [], []
    for p in POOLS:
        info = {"id": p["id"], "name": p["name"], "dash": p["dash"], "ok": False, "error": None, "account": None}
        try:
            ws, account = p["fn"]()
            info["ok"], info["account"] = True, account
            for w in ws:
                w["pool"] = p["id"]
                ls = w.get("last_seen")
                age = (now - ls) if ls else None
                w["age_s"] = round(age) if age is not None else None
                if age is None:
                    w["status"] = "idle"
                elif age <= p["online_s"]:
                    w["status"] = "online"
                elif age <= p["idle_s"]:
                    w["status"] = "idle"
                else:
                    w["status"] = "offline"
                workers.append(w)
        except Exception as e:  # noqa: BLE001
            info["error"] = str(e).replace(ADDR, "<ADDR>")[:200]
        pools_out.append(info)

    data = {
        "generated_at": now,
        "generated_iso": dt.datetime.fromtimestamp(now, dt.timezone.utc).isoformat(),
        "pools": pools_out,
        "workers": workers,
        "network": network_info(),
    }

    # ประวัติความเร็ว (สำหรับกราฟ) — ต่อจากของเดิมที่ดึงมาจากเว็บเก่า
    samples = []
    if a.prev_history and os.path.exists(a.prev_history):
        try:
            samples = json.load(open(a.prev_history, encoding="utf-8")).get("samples", [])
        except Exception:  # noqa: BLE001
            samples = []
    ok_pools = {p["id"] for p in pools_out if p["ok"]}
    h = {}
    for w in workers:
        v = best_now(w)
        if v is not None:
            h[w["id"]] = round(v)
    on = sorted(w["id"] for w in workers if w["status"] == "online")
    samples.append({"t": int(now), "h": h, "on": on, "ok": sorted(ok_pools)})
    cutoff = now - HISTORY_DAYS * 86400
    samples = [s for s in samples if s["t"] >= cutoff]

    blob = json.dumps(data, ensure_ascii=False)
    hblob = json.dumps({"samples": samples}, ensure_ascii=False, separators=(",", ":"))
    if ADDR in blob or ADDR in hblob:
        sys.exit("ผลลัพธ์มีที่อยู่กระเป๋า — ไม่เขียนไฟล์")

    os.makedirs(a.outdir, exist_ok=True)
    with open(os.path.join(a.outdir, "data.json"), "w", encoding="utf-8") as f:
        f.write(blob)
    with open(os.path.join(a.outdir, "history.json"), "w", encoding="utf-8") as f:
        f.write(hblob)
    print(f"workers={len(workers)} pools_ok={sorted(ok_pools)} samples={len(samples)}")


if __name__ == "__main__":
    main()

