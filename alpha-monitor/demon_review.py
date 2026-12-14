#!/usr/bin/env python3
"""每日复盘: 对比基线 + ignition_signals 30日点火前瞻战绩统计。只读。"""
import sys, json, time, concurrent.futures, sqlite3, statistics
from pathlib import Path
sys.path.insert(0, "/opt/alpha-radar")
from radar import PublicAPI, FUTURES, num
import urllib.request
import types
import dingtalk

DATA = Path("/var/lib/demon-radar")
STATE = DATA / "review_state.json"
TRACK_DB = DATA / "alpha_tracks.sqlite"
IGNITION_REVIEW_JSON = DATA / "ignition_review.json"


def load_env():
    env = {}
    for line in Path("/etc/alpha-radar.env").read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def secret(env, name):
    p = env.get(name + "_FILE")
    return Path(p).read_text().strip() if p else env.get(name, "").strip()


def tg(token, chat, text):
    body = json.dumps({"chat_id": chat, "text": text, "disable_web_page_preview": True}).encode()
    req = urllib.request.Request("https://api.telegram.org/bot" + token + "/sendMessage",
                                 data=body, headers={"Content-Type": "application/json"})
    urllib.request.urlopen(req, timeout=15).read()


def dingtalk_send(env, text):
    if env.get("DINGTALK_ENABLED", "false").strip().lower() != "true":
        return
    cfg = types.SimpleNamespace(
        ding_webhook=secret(env, "DINGTALK_WEBHOOK"),
        ding_secret=secret(env, "DINGTALK_SECRET"),
        ding_keyword=env.get("DINGTALK_KEYWORD", "Alpha雷达").strip(),
    )
    if not cfg.ding_webhook:
        return
    dingtalk.send(cfg, text)


def snap(api, m):
    sym = m["symbol"]
    futs = m.get("futures", sym + "USDT")
    out = {"symbol": sym}
    try:
        fr = api.get(FUTURES + "/fapi/v1/fundingRate", {"symbol": futs, "limit": 3})
        if isinstance(fr, list) and fr:
            out["fr"] = num(fr[-1].get("fundingRate"))
    except Exception:
        pass
    try:
        kl = api.get(FUTURES + "/fapi/v1/klines", {"symbol": futs, "interval": "1d", "limit": 3})
        if isinstance(kl, list) and kl:
            out["price"] = num(kl[-1][4])
            prev = num(kl[-2][4])
            out["chg24h"] = (num(kl[-1][4]) / prev - 1) * 100 if prev else None
    except Exception:
        pass
    try:
        oih = api.get(FUTURES + "/futures/data/openInterestHist", {"symbol": futs, "period": "1d", "limit": 2})
        if isinstance(oih, list) and oih:
            out["oi"] = num(oih[-1].get("sumOpenInterestValue"))
    except Exception:
        pass
    return out


def _sim_asymmetric_return(entry, peak, trough, last):
    """保守非对称仓位仿真: -18%硬止损 / 1.25x提保本1.02x / 1.6x出35% / 4x出35% / 10x出15%留Moonbag。"""
    if not entry or entry <= 0:
        return 0.0
    last_v = last if (last and last > 0) else entry
    pk_m = max(peak or entry, last_v) / entry
    tr_m = min(trough or entry, last_v) / entry
    cur_m = last_v / entry
    if tr_m <= 0.82 and pk_m < 1.25:
        return -0.18
    rem = 1.0
    val = 0.0
    if pk_m >= 1.60:
        val += 0.35 * 1.60
        rem -= 0.35
    if pk_m >= 4.00:
        val += 0.35 * 4.00
        rem -= 0.35
    if pk_m >= 10.00:
        val += 0.15 * 10.00
        rem -= 0.15
    rem_px = max(1.02, cur_m) if pk_m >= 1.25 else cur_m
    return (val + rem * rem_px) - 1.0


def build_ignition_review(db_path=TRACK_DB, days=30, now=None):
    """从 alpha_tracks.sqlite 读取近 days 天点火信号，按类型聚合前瞻倍数与仿真收益。"""
    p = Path(db_path)
    if not p.exists():
        return None
    now = time.time() if now is None else float(now)
    cutoff = now - days * 86400
    try:
        con = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=5)
        has_tbl = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='ignition_signals'"
        ).fetchone()
        if not has_tbl:
            con.close()
            return None
        rows = con.execute(
            """SELECT symbol, tier, kind, ts, entry, last, peak, trough,
                      depth5_ask, mult_24h, mult_72h, closed
               FROM ignition_signals WHERE ts >= ? ORDER BY ts DESC""",
            (cutoff,),
        ).fetchall()
        con.close()
    except Exception:
        return None
    if not rows:
        return None

    items = []
    by_kind = {}
    for sym, tier, kind, ts, entry, last, peak, trough, d5, m24, m72, closed in rows:
        if not entry or entry <= 0:
            continue
        last_v = last if (last and last > 0) else entry
        pk_v = max(peak or entry, last_v)
        tr_v = min(trough or entry, last_v)
        cur_m = last_v / entry
        pk_m = pk_v / entry
        sim_r = _sim_asymmetric_return(entry, pk_v, tr_v, last_v)
        rec = {
            "symbol": sym,
            "tier": tier or "?",
            "kind": kind or "未知",
            "ts": ts,
            "entry": entry,
            "last": last_v,
            "cur_mult": round(cur_m, 4),
            "peak_mult": round(pk_m, 4),
            "sim_ret": round(sim_r, 4),
            "depth5_ask": d5,
            "mult_24h": m24,
            "mult_72h": m72,
            "closed": bool(closed),
        }
        items.append(rec)
        by_kind.setdefault(rec["kind"], []).append(rec)

    if not items:
        return None

    def _agg(grp):
        n = len(grp)
        d5s = [x["depth5_ask"] for x in grp if x["depth5_ask"] is not None and x["depth5_ask"] > 0]
        m24s = [x["mult_24h"] for x in grp if x["mult_24h"] is not None]
        m72s = [x["mult_72h"] for x in grp if x["mult_72h"] is not None]
        return {
            "n": n,
            "open_n": sum(1 for x in grp if not x["closed"]),
            "hit_1_25x": sum(1 for x in grp if x["peak_mult"] >= 1.25),
            "hit_1_6x": sum(1 for x in grp if x["peak_mult"] >= 1.60),
            "hit_4x": sum(1 for x in grp if x["peak_mult"] >= 4.00),
            "hit_10x": sum(1 for x in grp if x["peak_mult"] >= 10.00),
            "avg_peak_mult": round(sum(x["peak_mult"] for x in grp) / n, 3),
            "avg_last_mult": round(sum(x["cur_mult"] for x in grp) / n, 3),
            "avg_24h_mult": round(sum(m24s) / len(m24s), 3) if m24s else None,
            "avg_72h_mult": round(sum(m72s) / len(m72s), 3) if m72s else None,
            "sim_mean_ret": round(sum(x["sim_ret"] for x in grp) / n, 4),
            "median_depth5_ask": round(statistics.median(d5s), 1) if d5s else None,
        }

    overall = _agg(items)
    kind_stats = {k: _agg(v) for k, v in by_kind.items()}
    top5 = sorted(items, key=lambda x: (-x["peak_mult"], -x["ts"]))[:5]
    summary = {
        "ts_utc": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now)),
        "window_days": days,
        "overall": overall,
        "by_kind": kind_stats,
        "top5": top5,
    }

    lines = [
        f"🎯 近{days}日点火前瞻战绩 ({overall['n']}笔 / 跟踪中{overall['open_n']}):",
        f"• 总体: 达1.25x {overall['hit_1_25x']}/{overall['n']} | 1.6x {overall['hit_1_6x']}/{overall['n']} | 4x {overall['hit_4x']}/{overall['n']} | 均峰值 {overall['avg_peak_mult']:.2f}x | 仿真均收 {overall['sim_mean_ret']*100:+.1f}%",
    ]
    if overall["median_depth5_ask"] is not None:
        lines[-1] += f" | 5档中位 ${overall['median_depth5_ask']:.0f}"
    for k in ("抢筹共振", "放量突破", "逼空点火", "链上净买"):
        if k in kind_stats:
            st = kind_stats[k]
            lines.append(
                f"• {k}({st['n']}): 1.6x {st['hit_1_6x']}/{st['n']} | 均峰 {st['avg_peak_mult']:.2f}x | 仿真 {st['sim_mean_ret']*100:+.1f}%"
            )
    for k, st in kind_stats.items():
        if k not in ("抢筹共振", "放量突破", "逼空点火", "链上净买"):
            lines.append(
                f"• {k}({st['n']}): 1.6x {st['hit_1_6x']}/{st['n']} | 均峰 {st['avg_peak_mult']:.2f}x | 仿真 {st['sim_mean_ret']*100:+.1f}%"
            )
    if top5:
        top_s = ", ".join(
            f"{x['symbol']}[{x['kind'][:2]}] {x['peak_mult']:.2f}x(现{x['cur_mult']:.2f}x)"
            for x in top5
        )
        lines.append("• 样本榜: " + top_s)
    return summary, "\n".join(lines)


def main():
    if "--ignition-only" in sys.argv:
        res = build_ignition_review()
        if not res:
            print("ignition_signals 暂无近30日数据")
            return
        summary, ig_text = res
        IGNITION_REVIEW_JSON.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
        print(ig_text)
        return

    env = load_env()
    token = secret(env, "TELEGRAM_BOT_TOKEN")
    chat = secret(env, "TELEGRAM_CHAT_ID")
    baseline = json.loads((DATA / "baseline.json").read_text())
    _raw_matches = json.loads((DATA / "matches.json").read_text())
    matches = [m for m in _raw_matches if m.get("tier") in ("S", "A")] or _raw_matches
    base = {m["symbol"]: m for m in baseline["matches"]}
    api = PublicAPI("/var/lib/demon-radar/review-cache", ttl=600)
    rows = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=5) as pool:
        for r in pool.map(lambda m: snap(api, m), matches):
            rows.append(r)
    alerts = []
    summary = []
    for r in rows:
        sym = r["symbol"]
        b = base.get(sym, {})
        chg = r.get("chg24h")
        chg_s = "{:+.1f}".format(chg) if isinstance(chg, (int, float)) else "?"
        fr = r.get("fr")
        fr_s = "{:.4f}".format(fr * 100) if isinstance(fr, (int, float)) else "?"
        px = r.get("price")
        px_s = "{:.6g}".format(px) if isinstance(px, (int, float)) else "?"
        summary.append("• {}: {}  24h {}%  费率 {}%".format(sym, px_s, chg_s, fr_s))
        bp = b.get("price")
        cp = r.get("price")
        if bp and cp:
            chg = (cp / bp - 1) * 100
            if chg >= 30:
                alerts.append("🚀 {} 较基线暴涨 {:+.0f}% (基线 {} → 现 {})".format(sym, chg, bp, cp))
            elif chg <= -30:
                alerts.append("⚠️ {} 较基线暴跌 {:+.0f}% (基线 {} → 现 {})".format(sym, chg, bp, cp))
        bfr = b.get("fr")
        cfr = r.get("fr")
        if bfr is not None and cfr is not None and cfr < -0.001 and bfr >= -0.001:
            alerts.append("🚀 {} 资金费率转负 {:.3f}% (基线 {:.3f}%)".format(sym, cfr * 100, bfr * 100))
        boi = b.get("oi")
        coi = r.get("oi")
        if boi and coi and coi > boi * 1.5:
            alerts.append("📈 {} 持仓暴增 {:+.0f}% ({:.1f}M→{:.1f}M)".format(sym, (coi / boi - 1) * 100, boi / 1e6, coi / 1e6))
    ts = time.strftime("%m-%d %H:%M UTC", time.gmtime())
    body = "📋 妖币每日复盘 @ {}\n较基线 {}".format(ts, baseline["ts"])
    if alerts:
        body += "\n\n异动:\n" + "\n".join(alerts)
    body += "\n\n当前:\n" + "\n".join(summary)

    if env.get("DEMON_IGNITION_REVIEW", "1").strip() != "0":
        try:
            ig_res = build_ignition_review()
            if ig_res:
                ig_summary, ig_text = ig_res
                IGNITION_REVIEW_JSON.write_text(json.dumps(ig_summary, ensure_ascii=False, indent=2), encoding="utf-8")
                body += "\n\n" + ig_text
        except Exception as e:
            print("ignition_review failed:", str(e)[:100])

    print(body)
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    if alerts or time.time() - state.get("last", 0) > 2 * 86400:
        if token and chat:
            try:
                tg(token, chat, body)
                print("telegram: 复盘已推")
            except Exception as e:
                print("tg 失败:", str(e)[:100])
        try:
            dingtalk_send(env, body)
            print("dingtalk: 复盘已推")
        except Exception as e:
            print("钉钉失败:", str(e)[:100])
        state["last"] = time.time()
        STATE.write_text(json.dumps(state))

    try:
        cur = json.loads((DATA / "matches.json").read_text())
        top10 = {m["symbol"]: (m.get("cleaned_top10") if m.get("cleaned_top10") is not None else m.get("top10")) for m in cur}
        snap_rows, seen = [], set()
        for r in rows:
            if r["symbol"] in seen:
                continue
            seen.add(r["symbol"])
            v = r.get("oi")
            snap_rows.append({"symbol": r["symbol"], "top10": top10.get(r["symbol"]),
                              "oi": v, "oi_notional": v, "fr": r.get("fr"),
                              "price": r.get("price"), "chg24h": r.get("chg24h")})
        try:
            prev_ts = float(json.loads((DATA / "baseline.json").read_text()).get("ts_epoch") or 0)
        except Exception:
            prev_ts = 0
        if snap_rows and time.time() - prev_ts >= 12 * 3600:
            (DATA / "baseline.json").write_text(json.dumps(
                {"ts": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
                 "ts_epoch": time.time(), "matches": snap_rows},
                ensure_ascii=False, indent=2))
            print(f"baseline: 已推进({len(snap_rows)} 只, 距上次 {int((time.time()-prev_ts)/3600)}h)")
        else:
            print(f"baseline: 未推进(距上次仅 {int((time.time()-prev_ts)/3600)}h, 不足 12h)")
    except Exception as e:
        print("baseline 更新失败:", str(e)[:100])


if __name__ == "__main__":
    main()
