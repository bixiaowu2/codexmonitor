#!/usr/bin/env python3
"""股票筛选器(统一妖币逻辑)。对 stock-radar 候选分 S/A/B 级。

S级筛选: stock-radar score 高 + akshare 十大流通股东里"大股东集中度高"
(剔除 HKSCC/基金/国资后的前几大流通股东占比高, 类似妖币的"主力控盘")。
信号(用价格): 启动(单日大涨≥5%) / 回撤(≥10%) / 分批止盈(+50%/100%)。
所有推送 TG + 钉钉。akshare 需 /opt/akshare-venv。
"""
from __future__ import annotations
import sys, json, time, types, os
from pathlib import Path
sys.path.insert(0, '/opt/stock-radar')
from notify import send_channel
from markets import market_of, MARKET_ORDER

sys.path.insert(0, '/opt/akshare-venv/lib/python3.12/site-packages')
import akshare as ak
import yfinance as yf

DATA = Path('/var/lib/stock-radar')
MATCHES = DATA / 'stock_matches.json'
STATE = DATA / 'scan_state.json'
SCAN_V2 = os.environ.get('STOCK_SCAN_V2', '1') != '0'
SCAN_V3 = os.environ.get('STOCK_SCAN_V3', '1') != '0'
MAX_S_A = int(os.environ.get('STOCK_MAX_S_A', '8'))
MAX_S_US = int(os.environ.get('STOCK_MAX_S_US', '5'))


# ---------- 钉钉降频 ----------
# 钉钉自定义机器人有企业级月配额(实测 errcode 90030 会耗尽), 而这几套雷达每轮都直发。
# 故把钉钉改为"入缓冲 + 每 DT_INTERVAL 汇总一条"; Telegram 不受影响, 仍即时。
DT_INTERVAL = 21600
DT_BUFFER_MAX = 30

def _dt_digest(buf, limit=19000):
    """按字节从最新往回装；超出钉钉 text 上限(20000B)的旧条目丢弃，避免整条被拒。"""
    out, total = [], 0
    for item in reversed(buf):
        b = len(item.encode('utf-8')) + 2
        if total + b > limit:
            break
        out.append(item); total += b
    return '\n\n'.join(reversed(out)), len(out)
_DT_STATE = DATA / 'dt_digest.json'


def _dt_load():
    try:
        return json.loads(_DT_STATE.read_text())
    except Exception:
        return {}


def _dt_save(d):
    try:
        _DT_STATE.write_text(json.dumps(d))
    except Exception:
        pass
AK_DIR = DATA / 'akshare_cache'


def secret(env, name):
    p = env.get(name + '_FILE')
    return Path(p).read_text().strip() if p else env.get(name, '').strip()


def make_cfg(env):
    return types.SimpleNamespace(
        telegram_enabled=env.get('STOCK_TELEGRAM_ENABLED', 'false').strip().lower() == 'true',
        telegram_token=secret(env, 'STOCK_TELEGRAM_BOT_TOKEN'),
        telegram_chat=secret(env, 'STOCK_TELEGRAM_CHAT_ID'),
        dingtalk_enabled=env.get('STOCK_DINGTALK_ENABLED', 'false').strip().lower() == 'true',
        dingtalk_webhook=secret(env, 'STOCK_DINGTALK_WEBHOOK'),
        dingtalk_secret=secret(env, 'STOCK_DINGTALK_SECRET'),
        dingtalk_keyword=env.get('STOCK_DINGTALK_KEYWORD', 'stock').strip(),
        timeout=10,
    )


def notify(env, body):
    """Telegram 即时; 钉钉走缓冲降频(见文件头说明)。"""
    cfg = make_cfg(env)
    sent = False
    if cfg.telegram_enabled:
        try:
            send_channel(cfg, body, 'telegram'); print('telegram: sent'); sent = True
        except Exception as e:
            print('tg fail:', str(e)[:100])
    if cfg.dingtalk_enabled:
        d = _dt_load()
        buf = (d.get('buf') or []) + [body]
        if time.time() - d.get('last', 0) < DT_INTERVAL:
            d['buf'] = buf[-DT_BUFFER_MAX:]
            _dt_save(d)
            print(f'dingtalk: 缓冲 {len(buf)} 条, 未到发送窗口')
            return sent
        d['last'] = time.time()   # 无论成败都重置, 否则配额耗尽时每轮重试
        try:
            txt, n = _dt_digest(buf)
            send_channel(cfg, txt, 'dingtalk')
            print(f'dingtalk: sent (汇总 {n}/{len(buf)} 条)'); sent = True
            d['buf'] = []
        except Exception as e:
            print('dt fail:', str(e)[:100])
            d['buf'] = buf[-DT_BUFFER_MAX:]
        _dt_save(d)
    return sent
def get_candidates():
    try:
        import sqlite3
        c = sqlite3.connect(str(DATA / 'stock-radar.sqlite'))
        r = c.execute("SELECT value FROM runtime WHERE key='latest'").fetchone()
        if not r:
            return []
        return json.loads(r[0]).get('rows', [])
    except Exception:
        return []


def big_holder_concentration(symbol):
    """akshare 十大流通股东, 剔除 HKSCC/基金/理财/国资后, 算前5大真实大股东占比。"""
    # A股代码: 688981.SS -> SH688981, 002371.SZ -> SZ002371
    code = symbol.split('.')[0]
    prefix = 'SH' if symbol.endswith('.SS') else ('SZ' if symbol.endswith('.SZ') else None)
    if not prefix:
        return None  # 非A股(美股/港股), akshare股东接口不适用
    sym = prefix + code
    cache = AK_DIR / (sym + '.json')
    now = time.time()
    if cache.exists() and now - cache.stat().st_mtime < 86400 * 7:  # 股东数据7天缓存
        try:
            return json.loads(cache.read_text()).get('conc')
        except Exception:
            pass
    try:
        df = ak.stock_gdfx_free_top_10_em(symbol=sym)
        exclude_kw = ['HKSCC', 'NOMINEE', '基金', '理财', '证券', '资产管理', '社保基金', 'QFII', '保险']
        real = []
        for _, row in df.iterrows():
            name = str(row.get('股东名称', ''))
            if any(k in name for k in exclude_kw):
                continue
            pct = row.get('占总流通股本持股比例')
            try:
                pct = float(pct)
            except (TypeError, ValueError):
                continue
            real.append(pct)
        conc = sum(sorted(real, reverse=True)[:5])  # 前5大真实大股东占比(百分数)
        AK_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({'conc': conc, 'ts': now}))
        return conc
    except Exception:
        return None


def yf_concentration(symbol):
    """美股/港股的「真实控制方持股」。

    2026-10-25 改: 原用 insiders + institutions。但 A 股口径(big_holder_concentration)
    **刻意剔除**基金/资管/保险等机构, 只数真实控股股东; 而 insiders+institutions 把机构算进去,
    于是美股天然 85+、A 股封顶 70 —— 两套口径混排, 跨市场排序无意义,
    且 S 级门槛(conc>=30)对美股几乎自动成立(机构持股>=30% 是常态)。
    实测: BKSY 旧 87.3%(机构占 79.3)、仅内部人 8.0%; SATL 86.5→7.5; AEVA 85.0→17.5。
    现改为**仅内部人**, 与 A 股语义对齐。旧口径另存 conc_all, 不丢信息, 便于对照。
    """
    cache = AK_DIR / (symbol.replace('.','_') + '.ins.json')   # 换文件名, 避免与旧口径缓存(7天TTL)混用
    now = time.time()
    if cache.exists() and now - cache.stat().st_mtime < 86400*7:
        try:
            return json.loads(cache.read_text()).get('conc')
        except Exception:
            pass
    try:
        t = yf.Ticker(symbol)
        mh = t.major_holders
        if mh is None or len(mh)==0:
            return None
        # yfinance 新版 major_holders 是单列表(index=标签, Value=值)
        d = {str(k): v for k, v in mh['Value'].items()}
        ins = float(d.get('insidersPercentHeld',0) or 0) * 100
        all_ = ins + float(d.get('institutionsPercentHeld',0) or 0) * 100
        AK_DIR.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps({'conc': ins, 'conc_all': all_, 'ts': now}))
        return ins
    except Exception:
        return None

def main():
    env = dict(os.environ)
    cands = get_candidates()
    if not cands:
        print('无股票候选, 跳过')
        return
    for c in cands:
        s = c.get('score_meta', {}).get('score', 0) if isinstance(c.get('score_meta'), dict) else 0
        c['_score'] = s
        sym = c.get('symbol', '')
        c['_conc'] = big_holder_concentration(sym)
        if c['_conc'] is None:
            c['_conc'] = yf_concentration(sym)
    # 分级: 大股东集中度高(≥30%) 且 score 高 = S; 或 score 极高
    # 注意: 这里的"集中度高 = 利好"只适用于**上市公司股权**(大股东控盘=筹码锁定)。
    # meme 那边(safety.py)把高集中度判为**风险** —— 因为 DEX 代币的高控盘 = 随时砸盘。
    # 两者不矛盾, 是标的性质不同; 不要为了"统一"而改掉任一侧。
    def mkt_of(c):
        sym = c.get('symbol', '')
        if sym.endswith('.SS') or sym.endswith('.SZ'):
            return 'A股'
        if sym.endswith('.HK'):
            return '港股'
        if '.KS' in sym:
            return '韩股'
        return '美股'
    for c in cands:
        c['_mkt'] = mkt_of(c)
    for c in cands:
        s = c['_score']
        conc = c['_conc']
        cap = c.get('cap_usd') or 0
        ai_hits = c.get('ai_board_hits') or 0
        c['_rank'] = round((s or 0) + (conc or 0) * 0.4 + ai_hits * 4.0, 2)
        if SCAN_V3:
            if c['_mkt'] == 'A股' and 5e8 <= cap <= 5e9 and (s >= 48 or (s >= 42 and ai_hits >= 2)):
                c['_tier'] = 'S'
            elif c['_mkt'] == '美股' and cap >= 5e8 and s >= 55:
                c['_tier'] = 'S'
            elif (conc is not None and conc >= 20) or s >= 45:
                c['_tier'] = 'A'
            else:
                c['_tier'] = 'B'
        elif SCAN_V2:
            if c['_mkt'] == 'A股' and 5e8 <= cap <= 5e9 and (s >= 45 or (s >= 38 and ai_hits >= 2)):
                c['_tier'] = 'S'
            elif (conc is not None and conc >= 20) or s >= 45:
                c['_tier'] = 'A'
            else:
                c['_tier'] = 'B'
        else:
            if conc is not None and conc >= 30 and s >= 50:
                c['_tier'] = 'S'
            elif (conc is not None and conc >= 20) or s >= 45:
                c['_tier'] = 'A'
            else:
                c['_tier'] = 'B'
    if SCAN_V3:
        for _mkt_cap, _lim in (('A股', MAX_S_A), ('美股', MAX_S_US)):
            _ms = sorted([c for c in cands if c['_mkt'] == _mkt_cap and c['_tier'] == 'S'], key=lambda x: -x['_rank'])
            for _ex in _ms[_lim:]:
                _ex['_tier'] = 'A'
    sa = [c for c in cands if c['_tier'] in ('S', 'A')]
    sa.sort(key=lambda c: (-c.get('_rank', 0), -(c['_conc'] if c['_conc'] is not None else -1), -(c['_score'] or 0)))
    s_tier = [{'symbol': c.get('symbol'), 'name': c.get('name'), 'conc': c['_conc'], 'tier': 'S',
               'market': c['_mkt'], 'score': c['_score'], 'rank': c['_rank']} for c in sa if c['_tier'] == 'S']
    prev = {}
    pf = MATCHES.with_suffix('.prev.json')
    if pf.exists():
        try:
            prev = {x['symbol']: x for x in json.loads(pf.read_text())}
        except Exception:
            pass
    if SCAN_V2 or SCAN_V3:
        a_cands = [c for c in cands if c['_mkt'] == 'A股']
        a_all_stale = bool(a_cands) and all(not c.get('fresh', False) for c in a_cands)
        if a_all_stale and not any(str(x.get('symbol', '')).endswith(('.SS', '.SZ')) for x in s_tier):
            _kept = 0
            for sym, item in prev.items():
                if str(sym).endswith(('.SS', '.SZ')):
                    s_tier.append(item)
                    _kept += 1
                    if SCAN_V3 and _kept >= MAX_S_A:
                        break
    MATCHES.write_text(json.dumps(s_tier, ensure_ascii=False, indent=2))
    # 2026-10-25 补度量: 每天归档一份 S 级名单。stock_matches.json 每天被覆盖、只留一份 .prev.json,
    # 于是「S 级是否比非 S 级好」只能用**今天的名单**去回溯评估 → 前视污染。
    # 追加归档(只增不改), 攒够若干天后可做时间正确的对比。失败不影响扫描。
    try:
        with (DATA / 'stock_matches_history.jsonl').open('a', encoding='utf-8') as _af:
            _af.write(json.dumps({'at': time.time(),
                                  'symbols': [x['symbol'] for x in s_tier]},
                                 ensure_ascii=False) + '\n')
    except Exception:
        pass

    ts = time.strftime('%m-%d %H:%M UTC', time.gmtime())
    cur = {x['symbol']: x for x in s_tier}
    new = [s for s in cur if s not in prev]
    gone = [s for s in prev if s not in cur]
    pf.write_text(json.dumps(s_tier, ensure_ascii=False))

    header = f'📈 股票 S级候选 @ {ts}'
    cond = (f"条件(v3精选): A股Top{MAX_S_A}(score≥48或AI≥2且≥42) + 美股Top{MAX_S_US}(score≥55); 港股仅静默观察"
            if SCAN_V3 else
            ("条件(v2): A股5-50亿美元中盘正Alpha主线(score≥45 或 score≥38且AI≥2板块, 休市保留上日A股); 港/美股仅作A/B观察池"
             if SCAN_V2 else
             "条件: 真实大股东控盘≥30% 且 score≥50 (A级: 控盘≥20% 或 score≥45); "
             "A股=akshare十大流通股东(剔除HKSCC/基金/资管/保险); 美股/港股=yfinance内部人持股; "
             "S级触发启动/回撤/止盈/技术面"))
    body_lines = [header, cond, '']
    if SCAN_V3:
        _top_s = sorted([c for c in sa if c['_tier'] == 'S'], key=lambda x: -x.get('_rank', 0))[:5]
        if _top_s:
            body_lines.append('🔥 今日精选推荐 Top 5 (A股/美股高分龙头):')
            for _i, c in enumerate(_top_s, 1):
                _cs = f"{c['_conc']:.0f}%" if c.get('_conc') is not None else "?"
                body_lines.append(f"  {_i}. [{c['_mkt']}] {c.get('name','?')} ({c.get('symbol','?')}) score {c['_score']:.0f} 大股东{_cs}")
            body_lines.append('')
    MKTS = ['A股', '港股', '美股', '韩股']
    for mk in MKTS:
        group = [c for c in cands if c['_mkt'] == mk]
        if not group:
            continue
        group.sort(key=lambda c: (-c.get('_rank', 0), -(c['_conc'] if c['_conc'] is not None else -1), -(c['_score'] or 0)))
        s_count = sum(1 for c in group if c['_tier'] == 'S')
        body_lines.append(f"=== {mk} ({len(group)}只候选, {s_count}个S级) ===")
        for c in (group[:10] if SCAN_V3 else group):
            conc = c['_conc']
            conc_s = f"{conc:.1f}%" if conc is not None else "?"
            body_lines.append(f"  [{c['_tier']}] {c.get('name','?')} ({c.get('symbol','?')}) 大股东{conc_s} score {c['_score']:.0f}")
        if SCAN_V3 and len(group) > 10:
            body_lines.append(f"  (其余 {len(group)-10} 只略)")
        body_lines.append('')
    full = '\n'.join(body_lines)
    print(full)

    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    changed = bool(new or gone) and bool(prev)
    if changed:
        def _by_mkt(items):
            """[(名称, 市场)] → 按市场分段的文本。原实现是一行逗号拼接, 120 个名字混在一起。"""
            buckets = {}
            for name, mkt in items:
                buckets.setdefault(mkt, []).append(name)
            return '\n'.join(f"  {mk}({len(buckets[mk])}): " + ', '.join(buckets[mk])
                             for mk in MARKET_ORDER if buckets.get(mk))

        diff = []
        if new:
            diff.append('🆕 新增S级\n' + _by_mkt([(cur[x]['name'], market_of(cur[x].get('symbol', '')))
                                                 for x in sorted(new)]))
        if gone:
            diff.append('🚪 退出\n' + _by_mkt([
                (prev.get(g, {}).get('name') or g, market_of(g)) for g in sorted(gone)
            ]))
        body = header + '\n\n' + '\n\n'.join(diff)
        _s_only = [c for c in sa if c['_tier'] == 'S'] if SCAN_V3 else sa
        if _s_only:
            if SCAN_V3:
                _s_top = sorted(_s_only, key=lambda x: -x.get('_rank', 0))[:5]
                body += '\n\n🔥 精选 Top 5\n' + '\n'.join(
                    f"  {i}. [{c['_mkt']}] {c.get('name','?')}({c.get('symbol','?')}) score {c['_score']:.0f} 大股东{c['_conc']:.0f}%"
                    if c.get('_conc') is not None else
                    f"  {i}. [{c['_mkt']}] {c.get('name','?')}({c.get('symbol','?')}) score {c['_score']:.0f}"
                    for i, c in enumerate(_s_top, 1)
                )
            body += '\n\n📌 当前S级 (' + str(len(_s_only)) + '只)\n' + _by_mkt(
                [(c.get('name', ''), market_of(c.get('symbol', ''))) for c in _s_only])
        notify(env, body)
        state['last_notify'] = time.time()
    elif time.time() - state.get('last_notify', 0) >= 24 * 3600:
        notify(env, full)
        state['last_notify'] = time.time()
    else:
        print('无变化, 静默')
    STATE.write_text(json.dumps(state))


if __name__ == '__main__':
    main()
