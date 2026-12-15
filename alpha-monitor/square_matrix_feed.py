#!/usr/bin/env python3
"""币安广场四号矩阵只读数据 + 无@水印配图 + 跨号零冲突 $cashtag 供给器。

分工边界（不触碰交易线、不迁移副号密钥、不直接调用发帖接口）：
- 主号（bidafa8888 / AJV5UTQK）：保留 Alpha 妖币线 + #币圈黑话 + 价差雷达（预留 BTC/ETH + Alpha观察池前3）。
- bixiaowu（RDMEPPGH，重点扩容 2-3帖/日）：币安现货高成交额板块轮动（quoteVolume >= 15M USDT，3个$cashtag）。
- 老爸号（ZSLG3VFY）：全市场高流动性合约极端资金费率 + 持仓名义 Top 3（quoteVolume >= 30M USDT，3个$cashtag）。
- 老妈号（YY82W74L，扩至 2帖/日）：高流动性现货涨跌榜（quoteVolume >= 10M USDT，涨幅前3挂$cashtag）。

用法:
  square_matrix_feed.py --all --chart
  square_matrix_feed.py --account bixiaowu --slot morning --chart
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

if '/opt/alpha-radar' not in sys.path:
    sys.path.insert(0, '/opt/alpha-radar')

import post_style as ps
import square_compliance as sc

LEDGER_FILE = Path('/var/lib/content-queue/video-requests/chat/square-log.md')
ALPHA_MATCHES = Path('/var/lib/demon-radar/matches.json')
CHARTS_DIR = Path('/var/lib/x-publisher/charts')
SNAPSHOT_FILE = Path('/var/lib/demon-radar/matrix_feed_latest.json')
BIXIAOWU_PICKS_FILE = Path('/var/lib/demon-radar/bixiaowu_today_picks.json')

SPOT_TICKER_URL = 'https://data-api.binance.vision/api/v3/ticker/24hr'
FUT_PREMIUM_URL = 'https://fapi.binance.com/fapi/v1/premiumIndex'
FUT_TICKER_URL = 'https://fapi.binance.com/fapi/v1/ticker/24hr'
FUT_OI_URL = 'https://fapi.binance.com/fapi/v1/openInterest?symbol='

_CST = datetime.timezone(datetime.timedelta(hours=8))
_SYM_RE = re.compile(r'^[A-Z][A-Z0-9]{0,14}$')

FIAT_STABLE = {
    'USDT', 'USDC', 'FDUSD', 'BUSD', 'TUSD', 'USDP', 'DAI',
    'EUR', 'TRY', 'BRL', 'AEUR', 'EURI', 'XUSD', 'USD1',
    'USDE', 'PYUSD', 'BFUSD', 'USDS', 'RLUSD', 'PAXG',
}

_BG = '#0d1117'
_FG = '#e6edf3'
_MUTED = '#8b949e'
_GRID = '#21262d'
_GOLD = '#f0b90b'
_GREEN = '#3fb950'
_RED = '#f85149'
_BLUE = '#58a6ff'


def _fetch_json(url: str, timeout: int = 15):
    req = urllib.request.Request(url, headers={'User-Agent': 'alpha-radar-matrix/1.0'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def _today_cst() -> str:
    return datetime.datetime.now(_CST).strftime('%Y-%m-%d')


def _fmt_vol(usd: float) -> str:
    if usd >= 1e9:
        return f'{usd / 1e9:.2f}B'
    if usd >= 1e6:
        return f'{usd / 1e6:.0f}M' if usd >= 10e6 else f'{usd / 1e6:.1f}M'
    return f'{usd / 1e3:.0f}K'


def _fmt_px(px: float) -> str:
    if px >= 1000:
        return f'{px:,.1f}'
    if px >= 1:
        return f'{px:.3f}'.rstrip('0').rstrip('.')
    return f'{px:.4g}'


def _valid_base(sym: str, used: set[str], tradable: set[str]) -> bool:
    if not sym or not _SYM_RE.fullmatch(sym):
        return False
    if sym in FIAT_STABLE or sym in sc.STABLE_ONLY_TAGS:
        return False
    if sym in used or sym not in tradable:
        return False
    return True


def used_cashtags_today(ledger_path: Path = LEDGER_FILE, matches_path: Path = ALPHA_MATCHES) -> set[str]:
    """收集今日(CST)已被占用或预留给主号的 $cashtag 符号，防四号撞车。"""
    used = {'BTC', 'ETH'}  # 为主号午盘/黑话线预留核心大盘币
    today = _today_cst()
    if ledger_path.exists():
        try:
            for ln in ledger_path.read_text(encoding='utf-8').splitlines():
                if today not in ln:
                    continue
                for tag in sc.extract_cashtags(ln):
                    used.add(tag)
        except Exception:
            pass
    if matches_path.exists():
        try:
            m = json.loads(matches_path.read_text(encoding='utf-8'))
            sa = [x for x in (m or []) if x.get('tier') in ('S', 'A')]
            sa.sort(key=lambda x: (-float(x.get('rec_score', x.get('demon_score', 0)) or 0),
                                    -float(x.get('oi_notional', 0) or 0)))
            bases = sc.binance_tradable_bases()
            picked = [
                str(x.get('symbol') or '').strip().upper()
                for x in sa[:8]
                if str(x.get('symbol') or '').strip().upper() in bases
            ]
            for s in picked[:2]:
                used.add(s)
            if len(picked) > 2:
                # 预留与 compose_scan 2+1 一致的最高 OI 币种
                top_oi = max(
                    sa[:8],
                    key=lambda x: float(x.get('oi_notional') or 0)
                    if str(x.get('symbol') or '').strip().upper() in set(picked[2:])
                    else -1.0,
                )
                s3 = str(top_oi.get('symbol') or '').strip().upper()
                if s3:
                    used.add(s3)
        except Exception:
            pass
    return used


def _plot_hbar(filename: str, title: str, names: list[str], vals: list[float],
               labels: list[str], colors: list[str], xlabel: str,
               footer: str, watermark: str) -> str | None:
    try:
        import matplotlib
        matplotlib.use('Agg')
        import matplotlib.pyplot as plt
        plt.rcParams['font.sans-serif'] = ['WenQuanYi Zen Hei', 'DejaVu Sans']
        plt.rcParams['axes.unicode_minus'] = False

        CHARTS_DIR.mkdir(parents=True, exist_ok=True)
        fig, ax = plt.subplots(figsize=(9.2, 4.4), facecolor=_BG)
        ax.set_facecolor(_BG)
        y = list(range(len(names)))[::-1]
        bars = ax.barh(y, vals, color=colors, height=0.56)
        ax.set_yticks(y)
        ax.set_yticklabels(names, color=_FG, fontsize=11, fontweight='bold')
        ax.set_title(title, color=_GOLD, fontsize=14, pad=12, fontweight='bold')
        ax.set_xlabel(xlabel, color=_FG, fontsize=10.5)
        ax.tick_params(colors=_FG, labelsize=10)
        for sp in ('top', 'right'):
            ax.spines[sp].set_visible(False)
        for sp in ('bottom', 'left'):
            ax.spines[sp].set_color(_GRID)
        ax.grid(axis='x', color=_GRID, linewidth=0.6)

        vmin = min(vals) if vals else 0.0
        vmax = max(vals) if vals else 1.0
        span = max(abs(vmax - vmin), abs(vmax), abs(vmin), 1.0)
        if vmin < 0 and vmax > 0:
            ax.axvline(0, color=_MUTED, linewidth=0.9)
            ax.set_xlim(vmin - span * 0.28, vmax + span * 0.28)
        elif vmin < 0:
            ax.set_xlim(vmin - span * 0.28, 0)
        else:
            ax.set_xlim(0, vmax + span * 0.28)

        for b, v, lbl in zip(bars, vals, labels):
            ha = 'left' if v >= 0 else 'right'
            dx = span * 0.02 if v >= 0 else -span * 0.02
            ax.text(v + dx, b.get_y() + b.get_height() / 2, lbl,
                    va='center', ha=ha, color=_FG, fontsize=10.5, fontweight='bold')

        fig.text(0.01, 0.01, footer, color=_MUTED, fontsize=9)
        fig.text(0.995, 0.005, watermark, ha='right', va='bottom',
                 color=_MUTED, fontsize=9, alpha=0.85)
        out = CHARTS_DIR / filename
        fig.savefig(out, dpi=150, facecolor=_BG, bbox_inches='tight')
        plt.close(fig)
        return str(out)
    except Exception:
        return None


def _finalize(account: str, slot: str, topic: str, draft: str,
              picks: list[dict], chart_path: str | None) -> dict:
    imgs = [chart_path] if chart_path and Path(chart_path).exists() else []
    ok, reasons = sc.validate_post(draft, images=imgs, kind=f'matrix_{account}')
    style_w = ps.audit(draft, platform='square')
    tags = sc.extract_cashtags(draft)
    return {
        'account': account,
        'slot': slot,
        'topic': topic,
        'cashtags': tags,
        'picks': picks,
        'chart_path': chart_path,
        'compliance_ok': ok,
        'compliance_reasons': reasons,
        'style_warnings': style_w,
        'draft': draft,
    }


def _record_bixiaowu_picks(chosen: list[dict], slot: str, state_path: Path = BIXIAOWU_PICKS_FILE) -> None:
    """按 CST 当日存档早/午盘点名价，供晚盘连续剧验证复盘。"""
    today = _today_cst()
    cur = {'day': today, 'picks': []}
    if state_path.exists():
        try:
            old = json.loads(state_path.read_text(encoding='utf-8'))
            if old.get('day') == today:
                cur['picks'] = list(old.get('picks') or [])
        except Exception:
            pass
    existing = {(p.get('symbol'), p.get('slot')) for p in cur['picks']}
    for c in chosen:
        if (c['symbol'], slot) not in existing:
            cur['picks'].append({'symbol': c['symbol'], 'price': c['price'], 'slot': slot})
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix('.tmp')
        tmp.write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(state_path)
    except Exception:
        pass


def _evening_bixiaowu_tracking(spot_rows: list, state_path: Path = BIXIAOWU_PICKS_FILE) -> list[str]:
    """晚盘读取早/午盘已记录标的实时涨跌，不新增 $（避免超 3 个上限）。"""
    today = _today_cst()
    if not state_path.exists():
        return []
    try:
        data = json.loads(state_path.read_text(encoding='utf-8'))
    except Exception:
        return []
    if data.get('day') != today:
        return []
    px_map = {str(r.get('symbol')): float(r.get('lastPrice') or 0) for r in (spot_rows or []) if r.get('symbol')}
    seen_sym = set()
    rows_out = []
    for p in data.get('picks') or []:
        sym = str(p.get('symbol') or '').upper()
        base_px = float(p.get('price') or 0)
        cur_px = px_map.get(sym + 'USDT', 0.0)
        if not sym or sym in seen_sym or base_px <= 0 or cur_px <= 0:
            continue
        seen_sym.add(sym)
        pct = (cur_px / base_px - 1) * 100
        rows_out.append(f"{sym} {_fmt_px(base_px)} → {_fmt_px(cur_px)} ({pct:+.1f}%)")
        if len(rows_out) >= 3:
            break
    if not rows_out:
        return []
    return ['', '📌 今日早午盘点名追踪'] + rows_out


def build_bixiaowu(used: set[str], slot: str = 'afternoon',
                   make_chart: bool = False, spot_rows: list | None = None) -> dict:
    """bixiaowu 专线（2-3帖/日）：币安现货高成交额板块轮动（quoteVolume >= 15M）。"""
    tradable = sc.binance_tradable_bases()
    rows = spot_rows if spot_rows is not None else _fetch_json(SPOT_TICKER_URL)
    cands = []
    for r in rows or []:
        sym = str(r.get('symbol') or '')
        if not sym.endswith('USDT'):
            continue
        base = sym[:-4].upper()
        if not _valid_base(base, used, tradable):
            continue
        qv = float(r.get('quoteVolume') or 0)
        px = float(r.get('lastPrice') or 0)
        chg = float(r.get('priceChangePercent') or 0)
        if qv < 15_000_000 or px <= 0:
            continue
        heat = (qv / 1e7) * (1.0 + min(abs(chg), 60.0) / 15.0)
        cands.append({
            'symbol': base, 'pair': sym, 'price': px,
            'chg': chg, 'vol': qv, 'heat': heat,
        })

    cands.sort(key=lambda x: (-x['heat'], -x['vol']))
    chosen: list[dict] = []
    if slot == 'morning':
        bnb = next((c for c in cands if c['symbol'] == 'BNB'), None)
        if bnb:
            chosen.append(bnb)
    for c in cands:
        if len(chosen) >= 3:
            break
        if all(x['symbol'] != c['symbol'] for x in chosen):
            chosen.append(c)

    if not chosen:
        return _finalize('bixiaowu', slot, '#币安现货观察', '', [], None)

    for c in chosen:
        used.add(c['symbol'])

    if slot in ('morning', 'afternoon'):
        _record_bixiaowu_picks(chosen, slot)

    slot_label = {'morning': '早盘', 'afternoon': '午盘', 'evening': '晚盘'}.get(slot, '盘中')
    lead = chosen[0]
    if lead['chg'] >= 3.0:
        h1 = f'#币安现货观察 {slot_label}成交榜异动'
        h2 = f"我筛全市场：{lead['symbol']} 放量 {_fmt_vol(lead['vol'])} 涨 {lead['chg']:+.1f}%"
    elif lead['chg'] < 0:
        h1 = f'#币安现货观察 {slot_label}资金出现分歧'
        h2 = f"我筛全市场：{lead['symbol']} 成交 {_fmt_vol(lead['vol'])} 却跌 {lead['chg']:+.1f}%"
    else:
        h1 = f'#币安现货观察 {slot_label}现货资金流'
        h2 = f"我筛出 {_fmt_vol(lead['vol'])} 领跑的前 {len(chosen)} 个高成交币"

    lines = [h1, h2]
    for i, c in enumerate(chosen, 1):
        lines.append('')
        lines.append(f"{i}. ${c['symbol']} 现价 {_fmt_px(c['price'])} U")
        lines.append(f"24h {c['chg']:+.2f}% · 成交 {_fmt_vol(c['vol'])} USDT")

    if slot == 'evening':
        lines.extend(_evening_bixiaowu_tracking(rows))

    lines.extend([
        '',
        '我按真金白银成交额排序',
        '过滤掉无量拉盘的虚盘',
        '',
        '这波现货轮动你先看谁？👇',
        '',
        '留你想查成交量的币，下档帮你筛。',
        '点关注追早/午/晚现货资金轮动。',
        '数据筛选，不构成投资建议。',
    ])
    draft = '\n'.join(lines)

    chart = None
    if make_chart:
        chart = _plot_hbar(
            'matrix_bixiaowu.png',
            f'币安现货高成交轮动 ({slot_label})',
            [c['symbol'] for c in chosen],
            [c['vol'] / 1e6 for c in chosen],
            [f"{c['vol'] / 1e6:.1f}M ({c['chg']:+.1f}%)" for c in chosen],
            [_GREEN if c['chg'] >= 0 else _RED for c in chosen],
            '24h 成交额（百万 USDT）',
            '筛选口径：币安现货 USDT 交易对 · 24h 成交额 ≥ 15M',
            'Binance Spot Radar',
        )
    return _finalize('bixiaowu', slot, '#币安现货观察', draft, chosen, chart)


def build_dad(used: set[str], slot: str = 'afternoon',
              make_chart: bool = False, fut_rows: list | None = None) -> dict:
    """老爸号专线：全市场高流动性 U 本位合约极端费率 + 持仓名义 Top 3。"""
    tradable = sc.binance_tradable_bases()
    prem = _fetch_json(FUT_PREMIUM_URL)
    tickers = fut_rows if fut_rows is not None else _fetch_json(FUT_TICKER_URL)
    tmap = {str(r.get('symbol')): r for r in (tickers or []) if r.get('symbol')}

    cands = []
    for r in prem or []:
        sym = str(r.get('symbol') or '')
        if not sym.endswith('USDT'):
            continue
        base = sym[:-4].upper()
        if not _valid_base(base, used, tradable):
            continue
        tr = tmap.get(sym)
        if not tr:
            continue
        qv = float(tr.get('quoteVolume') or 0)
        mark = float(r.get('markPrice') or 0)
        fr = float(r.get('lastFundingRate') or 0)
        chg = float(tr.get('priceChangePercent') or 0)
        if qv < 30_000_000 or mark <= 0:
            continue
        cands.append({
            'symbol': base, 'pair': sym, 'mark': mark,
            'fr': fr, 'vol': qv, 'chg': chg, 'oi_usd': 0.0,
        })

    cands.sort(key=lambda x: (-abs(x['fr']), -x['vol']))
    chosen = cands[:3]

    def _fill_oi(item: dict) -> None:
        try:
            q = urllib.parse.quote(item['pair'], safe='')
            res = _fetch_json(FUT_OI_URL + q, timeout=10)
            oi_qty = float(res.get('openInterest') or 0)
            item['oi_usd'] = oi_qty * item['mark']
        except Exception:
            item['oi_usd'] = 0.0

    if chosen:
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
            list(ex.map(_fill_oi, chosen))

    if not chosen:
        return _finalize('dad', slot, '#合约费率观察', '', [], None)

    for c in chosen:
        used.add(c['symbol'])

    lead_d = chosen[0]
    if lead_d['fr'] <= -0.0005:
        d1 = '#合约费率观察 空头快付不起息了'
        d2 = f"我扫全市场：{lead_d['symbol']} 费率飙至 {lead_d['fr'] * 100:+.4f}%"
    elif lead_d['fr'] >= 0.0005:
        d1 = '#合约费率观察 多头仓位太拥挤'
        d2 = f"我扫全市场：{lead_d['symbol']} 费率冲到 {lead_d['fr'] * 100:+.4f}%"
    else:
        d1 = '#合约费率观察 我扫了全市场合约'
        d2 = f"3000 万 U 以上最极端 {len(chosen)} 标的出现"

    lines = [d1, d2]
    for i, c in enumerate(chosen, 1):
        side = '多付息' if c['fr'] > 0 else '空付息'
        oi_s = f" · 仓 {_fmt_vol(c['oi_usd'])}" if c['oi_usd'] >= 10000 else ''
        lines.append('')
        lines.append(f"{i}. ${c['symbol']} 费率 {c['fr'] * 100:+.4f}%")
        lines.append(f"24h {c['chg']:+.1f}%{oi_s} · {side}")

    lines.extend([
        '',
        '我盯极端费率里的仓位失衡',
        '高成交遇负费率易出挤压',
        '',
        '这几个费率合约你站哪边？👇',
        '',
        '点 $ 看费率盘口，留币名下轮帮你查。',
        '点关注每天跟全市场极端费率榜。',
        '数据筛选，不构成投资建议。',
    ])
    draft = '\n'.join(lines)

    chart = None
    if make_chart:
        chart = _plot_hbar(
            'matrix_dad.png',
            '全市场高流动性合约 · 极端资金费率 TOP3',
            [c['symbol'] for c in chosen],
            [c['fr'] * 100 for c in chosen],
            [f"{c['fr'] * 100:+.4f}% (OI {_fmt_vol(c['oi_usd'])})" if c['oi_usd'] >= 10000 else f"{c['fr'] * 100:+.4f}%" for c in chosen],
            [_GOLD if c['fr'] < 0 else _BLUE for c in chosen],
            '当期资金费率（%）',
            '筛选口径：USDT 永续合约 · 24h 成交额 ≥ 30M',
            'Binance Futures Radar',
        )
    return _finalize('dad', slot, '#合约费率观察', draft, chosen, chart)


def build_mom(used: set[str], slot: str = 'afternoon',
              make_chart: bool = False, spot_rows: list | None = None) -> dict:
    """老妈号专线（2帖/日）：币安现货高流动性涨跌榜（quoteVolume >= 10M）。"""
    tradable = sc.binance_tradable_bases()
    rows = spot_rows if spot_rows is not None else _fetch_json(SPOT_TICKER_URL)
    cands = []
    for r in rows or []:
        sym = str(r.get('symbol') or '')
        if not sym.endswith('USDT'):
            continue
        base = sym[:-4].upper()
        if not _valid_base(base, used, tradable):
            continue
        qv = float(r.get('quoteVolume') or 0)
        px = float(r.get('lastPrice') or 0)
        chg = float(r.get('priceChangePercent') or 0)
        if qv < 10_000_000 or px <= 0:
            continue
        cands.append({
            'symbol': base, 'pair': sym, 'price': px,
            'chg': chg, 'vol': qv,
        })

    if len(cands) < 4:
        return _finalize('mom', slot, '#币安涨跌榜', '', [], None)

    gainers = sorted([c for c in cands if c['chg'] > 0], key=lambda x: -x['chg'])[:3]
    gainer_syms = {c['symbol'] for c in gainers}
    losers = sorted(
        [c for c in cands if c['chg'] < 0 and c['symbol'] not in gainer_syms],
        key=lambda x: x['chg'],
    )[:3]

    if not gainers:
        gainers = sorted(cands, key=lambda x: -x['chg'])[:3]

    for c in gainers:
        used.add(c['symbol'])

    slot_label = {'morning': '早盘', 'afternoon': '午盘', 'evening': '晚盘'}.get(slot, '午盘')
    top1 = gainers[0]
    tail_ref = losers[-1]['chg'] if losers else gainers[-1]['chg']
    gap = top1['chg'] - tail_ref
    lines = [
        f'#币安涨跌榜 {slot_label}冰火两重天',
        f"我筛千万成交：{top1['symbol']} {top1['chg']:+.1f}%，首尾差 {gap:.1f}%",
    ]
    lines.append('')
    lines.append('🔺 涨幅前三（量≥10M）')
    for c in gainers:
        lines.append(f"${c['symbol']} {c['chg']:+.2f}% · {_fmt_px(c['price'])}U")

    if losers:
        lines.append('')
        lines.append('🔻 跌幅前三（避险参考）')
        for c in losers:
            lines.append(f"{c['symbol']} {c['chg']:+.2f}% · {_fmt_px(c['price'])}U")

    lines.extend([
        '',
        '我只选千万以上成交活跃币',
        '剔除无量插针干扰',
        '',
        '涨幅前三明天谁能续强？👇',
        '',
        '点 $ 看盘口，评论留币名下档帮你筛。',
        '点关注追早午两档强弱榜单。',
        '数据筛选，不构成投资建议。',
    ])
    draft = '\n'.join(lines)

    chart = None
    if make_chart:
        plot_items = gainers + losers
        chart = _plot_hbar(
            'matrix_mom.png',
            f'币安现货高成交涨跌榜 ({slot_label})',
            [c['symbol'] for c in plot_items],
            [c['chg'] for c in plot_items],
            [f"{c['chg']:+.1f}% ({_fmt_vol(c['vol'])})" for c in plot_items],
            [_GREEN if c['chg'] >= 0 else _RED for c in plot_items],
            '24h 涨跌幅（%）',
            '筛选口径：币安现货 USDT · 24h 成交额 ≥ 10M',
            'Binance Market Movers',
        )
    return _finalize('mom', slot, '#币安涨跌榜', draft, gainers + losers, chart)


def run_all(slot: str = 'afternoon', make_chart: bool = False) -> dict:
    used = used_cashtags_today()
    spot_rows = _fetch_json(SPOT_TICKER_URL)
    fut_rows = _fetch_json(FUT_TICKER_URL)
    res = {
        'generated_cst': datetime.datetime.now(_CST).strftime('%Y-%m-%d %H:%M:%S'),
        'reserved_or_used_initial': sorted(used),
        'accounts': {},
    }
    res['accounts']['bixiaowu'] = build_bixiaowu(used, slot=slot, make_chart=make_chart, spot_rows=spot_rows)
    res['accounts']['dad'] = build_dad(used, slot=slot, make_chart=make_chart, fut_rows=fut_rows)
    res['accounts']['mom'] = build_mom(used, slot=slot, make_chart=make_chart, spot_rows=spot_rows)
    try:
        SNAPSHOT_FILE.parent.mkdir(parents=True, exist_ok=True)
        SNAPSHOT_FILE.write_text(json.dumps(res, ensure_ascii=False, indent=2), encoding='utf-8')
    except Exception:
        pass
    return res


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--account', choices=['bixiaowu', 'dad', 'mom'])
    ap.add_argument('--all', action='store_true')
    ap.add_argument('--slot', choices=['morning', 'afternoon', 'evening'], default='afternoon')
    ap.add_argument('--chart', action='store_true')
    args = ap.parse_args()

    if args.all or not args.account:
        out = run_all(slot=args.slot, make_chart=args.chart)
    else:
        used = used_cashtags_today()
        if args.account == 'bixiaowu':
            out = build_bixiaowu(used, slot=args.slot, make_chart=args.chart)
        elif args.account == 'dad':
            out = build_dad(used, slot=args.slot, make_chart=args.chart)
        else:
            out = build_mom(used, slot=args.slot, make_chart=args.chart)
    print(json.dumps(out, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
