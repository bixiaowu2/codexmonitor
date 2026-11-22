#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""D 臂 1 分钟读数 / 出场（只处理 mark=ab_h2_v1_time10 的未平仓位）。

为什么单独做：
  主周期 paper_trade.py 每 10 分钟跑一次，D 臂「满 10 分钟出场」实际落在
  10-20 分钟之间（lead 2026-11-21T1151Z-0d33-ack 批准修读数口径）。
  本脚本每分钟只做三件事：取现价、写 price_marks、满 600 秒按现价全出。

边界：
  · 不开新仓（开仓仍由主周期负责）。
  · 不跑止损/止盈/移动止盈（仍由 10 分钟主周期负责，行为不变）。
  · 取不到价的仓位不处理：主周期仍按原规则在 30 分钟宽限后判归零。
  · 与主周期共用 same price_of / Jupiter，同口径。
"""
import json
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, '/opt/meme-radar')
import paper_trade_ab as ab  # noqa: E402

MATCHES = Path('/var/lib/meme-radar/meme_matches.json')


def load_matches():
    try:
        rows = json.loads(MATCHES.read_text())
    except Exception as e:
        print('matches 读取失败: %s: %s' % (type(e).__name__, e))
        return {}
    return {(x.get('chain'), str(x.get('address', '')).lower()): x for x in rows}


def main():
    now = time.time()
    db = sqlite3.connect(str(ab.AB_DB), timeout=20)
    db.row_factory = sqlite3.Row
    ab.init(db)
    pos = db.execute("SELECT * FROM positions WHERE closed=0 AND mark=?",
                     (ab.MARK_D,)).fetchall()
    if not pos:
        db.close()
        print('dwatch: D 臂无持仓')
        return 0
    matches = load_matches()
    sol = [p['address'] for p in pos
           if str(p['chain']) == 'solana' and p['address']]
    jup = ab.jupiter_prices(sol) if sol else {}
    marked = closed = nopx = 0
    for p in pos:
        price = ab.price_of({'chain': p['chain'], 'address': p['address']},
                            matches, jup)
        if not price or price <= 0:
            nopx += 1
            continue
        entry = p['entry'] or 0
        if entry <= 0:
            continue
        mult = price / entry
        db.execute('INSERT INTO price_marks VALUES(?,?,?,?,?)',
                   (p['key'], ab.ARM, now, price, mult))
        db.execute('UPDATE positions SET peak=?, last_price=?, last_at=? WHERE key=?',
                   (max(p['peak'] or entry, price), price, now, p['key']))
        marked += 1
        if now - (p['opened'] or now) >= ab.TIME_EXIT_SEC_D:
            left = 1.0 - (int(p['tp1_done']) + int(p['tp2_done'])) / 3.0
            if left > 0:
                pnl = left * (mult - 1)
                db.execute('INSERT INTO fills VALUES(?,?,?,?,?,?,?)',
                           (p['key'], ab.ARM, now, 'time10', price, mult, pnl))
                db.execute('UPDATE positions SET realized=realized+? WHERE key=?',
                           (pnl, p['key']))
            db.execute("UPDATE positions SET closed=1, closed_at=?, note=? WHERE key=?",
                       (now, '时间出场10分(1分钟读数)', p['key']))
            closed += 1
    db.commit()
    db.close()
    print('dwatch: positions=%d marked=%d closed=%d nopx=%d jup=%d'
          % (len(pos), marked, closed, nopx, len(jup)))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
