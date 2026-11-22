#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""可执行峰值采样：补「现价 ≥2×入场 时，500U 卖得出去吗」。

lead 2026-11-21T1235Z-8d3c-ack 批准 P0-3(a)：先出历史基线，再上线「可卖 500U 深度」采样。
口径：
  · 500U 可卖 ≈ DexScreener 该 pair 池深 ≥ MIN_LIQ_USD（默认 $5,000，即 500U 占池 10%）；
    原始 liq_usd 一并记录，复盘可按 $20k/$50k 重算，不必重采。
  · 只在「现价 ≥ 2×入场」的时点记 exec_500（每标的只记第一次命中）。
  · 不改 schema：结果写进 forward_tracks.marks JSON 的 exec_500 / exec_probe。
  · 每轮最多 PROBE_N 个（默认 80），按上次探测时间轮转；peak≥2x 的 open 仓约 1.5 小时扫完一轮。
  · 只读价格与流动性，不下单、不签名、不碰 paper_trade。

用法：
  exec_depth_sampler.py            正常跑一轮
  exec_depth_sampler.py --dry-run  只打印本轮会探哪些，不发请求
  exec_depth_sampler.py --stats    只打印当前 exec_500 统计
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request

DB_PATH = os.environ.get("EXEC_DB", "/var/lib/meme-radar/meme-radar.sqlite")
DEX = "https://api.dexscreener.com"
CHAIN_ID = {"bsc": "bsc", "solana": "solana", "base": "base",
            "ethereum": "ethereum", "xlayer": "x-layer", "robinhood": "robinhood"}
UA = {"User-Agent": "exec-depth-sampler/1.0", "Accept": "application/json"}
MIN_LIQ_USD = float(os.environ.get("EXEC_MIN_LIQ_USD", "5000"))
PROBE_N = int(os.environ.get("EXEC_PROBE_N", "80"))
SLEEP_S = float(os.environ.get("EXEC_SLEEP_S", "0.15"))


def log(msg: str) -> None:
    print("[%s] %s" % (time.strftime("%F %T"), msg), flush=True)


def http_json(url: str, timeout: int = 12):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def probe(chain: str, address: str):
    """返回 (price_usd, liq_usd) —— 取 baseToken 匹配、流动性最大的 pair。"""
    try:
        d = http_json("%s/latest/dex/tokens/%s" % (DEX, urllib.parse.quote(address)))
    except Exception as e:
        log("  %s:%s 取数失败 %s" % (chain, address[:10], type(e).__name__))
        return None, None
    want = CHAIN_ID.get(chain, chain)
    best = None
    for pair in d.get("pairs") or []:
        if pair.get("chainId") != want:
            continue
        base = ((pair.get("baseToken") or {}).get("address") or "").lower()
        if base != address.lower():
            continue
        try:
            price = float(pair.get("priceUsd") or 0)
            liq = float((pair.get("liquidity") or {}).get("usd") or 0)
        except (TypeError, ValueError):
            continue
        if price <= 0:
            continue
        if best is None or liq > best[1]:
            best = (price, liq)
    return best if best else (None, None)


def candidates(db, now):
    rows = db.execute(
        "SELECT key,instrument_key,entry,peak,marks FROM forward_tracks "
        "WHERE status='open' AND entry>0 AND peak/entry>=2").fetchall()
    out = []
    for row in rows:
        try:
            marks = json.loads(row["marks"] or "{}")
        except Exception:
            marks = {}
        at = 0.0
        probe_meta = marks.get("exec_probe") or {}
        try:
            at = float(probe_meta.get("at") or 0)
        except (TypeError, ValueError):
            at = 0.0
        out.append((at, row["key"], row["instrument_key"], row["entry"], row["peak"]))
    out.sort()
    return out[:PROBE_N]


def run(dry=False):
    import sqlite3
    now = time.time()
    db = sqlite3.connect(DB_PATH, timeout=20)
    db.row_factory = sqlite3.Row
    try:
        todo = candidates(db, now)
        if not todo:
            log("没有需要采样的 peak>=2x open 仓")
            return 0
        log("本轮采样 %d 个（peak>=2x open 仓）" % len(todo))
        if dry:
            for _at, key, ikey, entry, peak in todo[:10]:
                log("  (dry) %s peak/entry=%.2f" % (ikey, peak / entry))
            return 0

        hits = []
        misses = []
        probed = 0
        for _at, key, ikey, entry, peak in todo:
            if ":" not in ikey:
                continue
            chain, address = ikey.split(":", 1)
            price, liq = probe(chain, address)
            if price is None:
                # 取不到价也要推进轮转，否则这 80 个永远排在最前、把后面的饿死。
                misses.append(key)
                continue
            probed += 1
            mult = price / entry
            hits.append((key, price, liq or 0.0, mult))
            time.sleep(SLEEP_S)
    finally:
        db.close()

    if not hits and not misses:
        log("探测完成：0 个处理")
        return 0

    # 短事务写回；重新读 marks 合并，避免覆盖同侪刚写的字段
    db = sqlite3.connect(DB_PATH, timeout=20)
    db.row_factory = sqlite3.Row
    written = exec_hits = 0
    try:
        db.execute("BEGIN IMMEDIATE")
        for key, price, liq, mult in hits:
            row = db.execute("SELECT marks FROM forward_tracks WHERE key=?", (key,)).fetchone()
            if not row:
                continue
            try:
                marks = json.loads(row["marks"] or "{}")
            except Exception:
                marks = {}
            marks["exec_probe"] = {"at": round(now), "price": price,
                                   "liq_usd": round(liq), "mult": round(mult, 4),
                                   "src": "dexscreener"}
            if mult >= 2 and liq >= MIN_LIQ_USD and "exec_500" not in marks:
                marks["exec_500"] = {"at": round(now), "price": price, "liq_usd": round(liq),
                                     "mult": round(mult, 4), "threshold_usd": MIN_LIQ_USD,
                                     "src": "dexscreener"}
                exec_hits += 1
            db.execute("UPDATE forward_tracks SET marks=? WHERE key=?",
                       (json.dumps(marks, ensure_ascii=False), key))
            written += 1
        for key in misses:
            row = db.execute("SELECT marks FROM forward_tracks WHERE key=?", (key,)).fetchone()
            if not row:
                continue
            try:
                marks = json.loads(row["marks"] or "{}")
            except Exception:
                marks = {}
            marks["exec_probe"] = {"at": round(now), "ok": False,
                                   "reason": "no_pair", "src": "dexscreener"}
            db.execute("UPDATE forward_tracks SET marks=? WHERE key=?",
                       (json.dumps(marks, ensure_ascii=False), key))
        db.commit()
    except Exception as e:
        db.rollback()
        log("写库失败（已回滚，下轮重试）: %s: %s" % (type(e).__name__, e))
        return 1
    finally:
        db.close()
    log("探测 %d 个取到价，写回 %d，新增 exec_500 %d，跳过 %d（无 pair）"
        % (probed, written, exec_hits, len(misses)))
    return 0


def stats():
    import sqlite3
    db = sqlite3.connect(DB_PATH, timeout=20)
    db.row_factory = sqlite3.Row
    rows = db.execute("SELECT market,marks FROM forward_tracks "
                      "WHERE status!='suspect' AND entry>0 AND peak/entry>=2").fetchall()
    from collections import Counter
    tot = Counter(); ex = Counter()
    for r in rows:
        tot[r["market"]] += 1
        try:
            marks = json.loads(r["marks"] or "{}")
        except Exception:
            marks = {}
        if "exec_500" in marks:
            ex[r["market"]] += 1
    print("peak>=2x tracks: %d; with exec_500: %d" % (sum(tot.values()), sum(ex.values())))
    for m in sorted(tot, key=lambda x: -tot[x]):
        print("  %-10s %5d  exec_500=%d" % (m, tot[m], ex[m]))
    db.close()
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--stats", action="store_true")
    a = ap.parse_args()
    if a.stats:
        return stats()
    return run(a.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
