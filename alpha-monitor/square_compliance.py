#!/usr/bin/env python3
"""币安广场发帖硬合规与内容挖矿闸门（阻断型，非仅告警）。

设计目标：
1. 只发真正具备内容挖矿（Write to Earn）归因资格的帖子（1 <= $cashtag <= 3，且标的是币安现货/合约真实 TRADING）。
2. 硬拦截任何触发币安广场违规（「涉及推广第三方渠道或向其他用户推广付费服务」）的要素：
   - 外部链接/域名、@社媒handle、IM/社交引流词、付费/带单/返佣词、竞品交易所/外部平台、链上合约地址。
3. 硬拦截零价值水帖（「今日无新上榜」「平稳没异动」「连接测试」等）及过短/无数字帖。
4. 防刷屏配额与冷却控制：总日上限 6 帖、信号日上限 4 帖、信号最小间隔 20 分钟、同币 24h 冷却、回撤类 72h 且全池日限 1 帖。

紧急回滚开关：SQUARE_COMPLIANCE_STRICT=0
"""
from __future__ import annotations

import datetime
import json
import os
import re
import time
import urllib.request
from pathlib import Path

DATA_DIR = Path('/var/lib/demon-radar')
TRADABLE_CACHE = DATA_DIR / 'bn_tradable_cache.json'
STATE_FILE = DATA_DIR / 'square_compliance_state.json'
SKIPPED_LOG = DATA_DIR / 'square_skipped.jsonl'

SPOT_INFO_URL = 'https://data-api.binance.vision/api/v3/exchangeInfo'
FUT_INFO_URL = 'https://fapi.binance.com/fapi/v1/exchangeInfo'
SPOT_QUOTES = {'USDT', 'USDC', 'FDUSD', 'BTC', 'BNB'}
ALLOWED_IMG_EXTS = {'.png', '.jpg', '.jpeg', '.webp'}
WHITELIST_HANDLES = {'binance', 'binancesquare'}
STABLE_ONLY_TAGS = {'USDT', 'USDC', 'FDUSD', 'BUSD', 'TUSD', 'USDP', 'DAI'}

SQUARE_MAX_TAGS = 3
DAILY_TOTAL_CAP = 6
DAILY_SIGNAL_CAP = 4
DAILY_DRAWDOWN_CAP = 1
SIGNAL_MIN_GAP_SEC = 20 * 60
SYMBOL_COOLDOWN_SEC = 24 * 3600
DRAWDOWN_SYMBOL_COOLDOWN_SEC = 72 * 3600

_CST = datetime.timezone(datetime.timedelta(hours=8))
_MEM_BASES: tuple[float, set[str]] | None = None

_AB = r'(?<![A-Za-z0-9_])'
_AE = r'(?![A-Za-z0-9_])'

_CASHTAG_RE = re.compile(_AB + r'\$([A-Za-z][A-Za-z0-9]{0,14})' + _AE)
_URL_RE = re.compile(
    r'https?://|t\.me/|x\.com/|twitter\.com/|discord\.gg/|youtu\.be/|youtube\.com/'
    r'|' + _AB + r'[a-z0-9][a-z0-9-]{1,30}\.(?:com|io|xyz|org|net|app|gg|me|cn|blue|fun|space)' + _AE,
    re.I,
)
_HANDLE_RE = re.compile(_AB + r'@([A-Za-z0-9_]{2,})')
_EVM_CA_RE = re.compile(r'0x[0-9a-fA-F]{40}')
_SOL_CA_RE = re.compile(r'(?:合约|地址|' + _AB + r'ca' + _AE + r')\s*[:：]?\s*[1-9A-HJ-NP-Za-km-z]{32,44}', re.I)

_EMPTY_FILLER_RE = re.compile(
    r'今日无新上榜|无新上榜|暂无新候选|今天持仓整体平稳|没异动|连接测试|测试帖'
)

_CHANNEL_PAID_PATTERNS = [
    re.compile(_AB + r'(?:telegram|tg|vx|wx|discord|whatsapp|twitter|youtube)' + _AE, re.I),
    re.compile(r'电报|微信|公众号|朋友圈|qq群|加群|进群|拉群|私信|私聊|联系我|看简介|主页简介|推特|小红书|油管|知识星球|小报童'),
    re.compile(r'付费|收费|会员群|内部群|vip群|带单|跟单群|私密群|卖课|代投|托管|返佣|邀请码|邀请链接|注册链接|撸毛|体验券', re.I),
]

_COMPETITOR_RE = re.compile(
    _AB + r'(?:gate\.io|gate|bybit|bitget|okx|mexc|kucoin|htx|huobi|whitebit|banxa|gmgn|dexscreener|polymarket|predict\.fun|42\.space)' + _AE,
    re.I,
)

_HYPE_RE = re.compile(r'稳赚|必涨|保本|百倍保证|闭眼买|满仓干|梭哈|立即买入')


def is_strict() -> bool:
    return os.environ.get('SQUARE_COMPLIANCE_STRICT', '1').strip() != '0'


def _fetch_json(url: str, timeout: int = 15) -> dict:
    req = urllib.request.Request(url, headers={'User-Agent': 'alpha-radar-compliance/1.0'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode('utf-8'))


def binance_tradable_bases(force: bool = False, cache_path: Path = TRADABLE_CACHE) -> set[str]:
    """返回币安现货或 U 本位合约处于 TRADING 状态的 baseAsset 大写集合。"""
    global _MEM_BASES
    now = time.time()
    if not force and _MEM_BASES and now - _MEM_BASES[0] < 3600 and _MEM_BASES[1]:
        return _MEM_BASES[1]

    if not force and cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding='utf-8'))
            if now - float(raw.get('ts', 0)) < 3600 and raw.get('bases'):
                bases = {str(x).upper() for x in raw['bases']}
                _MEM_BASES = (float(raw['ts']), bases)
                return bases
        except Exception:
            pass

    bases: set[str] = set()
    try:
        spot = _fetch_json(SPOT_INFO_URL)
        for s in spot.get('symbols') or []:
            if s.get('status') == 'TRADING' and s.get('quoteAsset') in SPOT_QUOTES:
                base = str(s.get('baseAsset') or '').strip().upper()
                if base:
                    bases.add(base)
    except Exception:
        pass

    try:
        fut = _fetch_json(FUT_INFO_URL)
        for s in fut.get('symbols') or []:
            if s.get('status') == 'TRADING' and s.get('quoteAsset') == 'USDT':
                base = str(s.get('baseAsset') or '').strip().upper()
                if base:
                    bases.add(base)
    except Exception:
        pass

    if bases:
        _MEM_BASES = (now, bases)
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(
                json.dumps({'ts': now, 'count': len(bases), 'bases': sorted(bases)}),
                encoding='utf-8',
            )
        except Exception:
            pass
        return bases

    if cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding='utf-8'))
            bases = {str(x).upper() for x in raw.get('bases') or []}
            if bases:
                _MEM_BASES = (now - 3000, bases)
                return bases
        except Exception:
            pass
    return set()


def extract_cashtags(text: str) -> list[str]:
    """提取去重保序的 $CASHTAG 列表（大写符号名，不含 $）。"""
    out: list[str] = []
    seen: set[str] = set()
    for m in _CASHTAG_RE.finditer(text or ''):
        sym = m.group(1).upper()
        if sym not in seen:
            seen.add(sym)
            out.append(sym)
    return out


def validate_post(
    text: str,
    images=None,
    kind: str = 'post',
    tradable_bases: set[str] | None = None,
) -> tuple[bool, list[str]]:
    """硬合规 + 内容挖矿资格校验。返回 (ok, reasons)。"""
    reasons: list[str] = []
    body = str(text or '').strip()
    if not body:
        return False, ['空帖']

    compact = re.sub(r'\s+', '', body)
    if len(compact) < 40:
        reasons.append(f'正文过短({len(compact)}<40字符)')
    if not any(c.isdigit() for c in body):
        reasons.append('正文无具体数字，疑似低质水帖')

    m_fill = _EMPTY_FILLER_RE.search(body)
    if m_fill:
        reasons.append(f'空壳/无变动水帖({m_fill.group(0)})')

    tags = extract_cashtags(body)
    if not tags:
        reasons.append('非内容挖矿帖：0个有效$cashtag')
    else:
        if len(tags) > SQUARE_MAX_TAGS:
            reasons.append(f'超过币安广场单帖{SQUARE_MAX_TAGS}个$cashtag上限(220095): {len(tags)}')
        if set(tags) <= STABLE_ONLY_TAGS:
            reasons.append('仅包含稳定币计价标签，不得作为唯一挖矿cashtag')
        bases = binance_tradable_bases() if tradable_bases is None else tradable_bases
        if not bases:
            reasons.append('无法获取币安现货/合约在交易名录(fail-closed)')
        else:
            invalid = [t for t in tags if t not in bases]
            if invalid:
                reasons.append(f'非币安现货/合约TRADING标的，无法内容挖矿归因: {",".join(invalid)}')

    m_url = _URL_RE.search(body)
    if m_url:
        reasons.append(f'包含外部链接或域名({m_url.group(0)})')

    bad_handles = [
        m.group(0)
        for m in _HANDLE_RE.finditer(body)
        if m.group(1).lower() not in WHITELIST_HANDLES
    ]
    if bad_handles:
        reasons.append(f'包含第三方@账号({",".join(bad_handles)})')

    for pat in _CHANNEL_PAID_PATTERNS:
        m_ch = pat.search(body)
        if m_ch:
            reasons.append(f'包含第三方渠道/引流/付费服务词({m_ch.group(0)})')
            break

    m_comp = _COMPETITOR_RE.search(body)
    if m_comp:
        reasons.append(f'包含竞品/外部平台词({m_comp.group(0)})')

    if _EVM_CA_RE.search(body) or _SOL_CA_RE.search(body):
        reasons.append('包含链上合约地址(防DEX推广风控)')

    m_hype = _HYPE_RE.search(body)
    if m_hype:
        reasons.append(f'包含违规喊单/承诺收益词({m_hype.group(0)})')

    if images:
        for img in images:
            p = Path(str(img))
            if not p.exists() or not p.is_file() or p.stat().st_size <= 0:
                reasons.append(f'图片不存在或为空({p.name})')
            elif p.suffix.lower() not in ALLOWED_IMG_EXTS:
                reasons.append(f'图片格式不合规({p.name})')

    return len(reasons) == 0, reasons


def _cst_day(ts: float | None = None) -> str:
    dt = datetime.datetime.fromtimestamp(ts if ts is not None else time.time(), _CST)
    return dt.strftime('%Y-%m-%d')


def _load_state(state_file: Path = STATE_FILE, now: float | None = None) -> dict:
    today = _cst_day(now)
    empty = {
        'day': today,
        'total_count': 0,
        'signal_count': 0,
        'drawdown_count': 0,
        'last_signal_ts': 0.0,
        'symbol_last_ts': {},
        'drawdown_last_ts': {},
    }
    if not state_file.exists():
        return empty
    try:
        st = json.loads(state_file.read_text(encoding='utf-8'))
    except Exception:
        return empty
    if st.get('day') != today:
        cutoff = (now if now is not None else time.time()) - DRAWDOWN_SYMBOL_COOLDOWN_SEC - 3600
        return {
            'day': today,
            'total_count': 0,
            'signal_count': 0,
            'drawdown_count': 0,
            'last_signal_ts': float(st.get('last_signal_ts') or 0.0),
            'symbol_last_ts': {
                k: float(v)
                for k, v in (st.get('symbol_last_ts') or {}).items()
                if float(v) >= cutoff
            },
            'drawdown_last_ts': {
                k: float(v)
                for k, v in (st.get('drawdown_last_ts') or {}).items()
                if float(v) >= cutoff
            },
        }
    return {
        'day': today,
        'total_count': int(st.get('total_count') or 0),
        'signal_count': int(st.get('signal_count') or 0),
        'drawdown_count': int(st.get('drawdown_count') or 0),
        'last_signal_ts': float(st.get('last_signal_ts') or 0.0),
        'symbol_last_ts': dict(st.get('symbol_last_ts') or {}),
        'drawdown_last_ts': dict(st.get('drawdown_last_ts') or {}),
    }


def _save_state(st: dict, state_file: Path = STATE_FILE) -> None:
    try:
        state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_file.with_suffix('.tmp')
        tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding='utf-8')
        tmp.replace(state_file)
    except Exception:
        pass


def check_quota(
    kind: str = 'post',
    symbol: str = '',
    signal_kind: str = '',
    now: float | None = None,
    state_file: Path = STATE_FILE,
) -> tuple[bool, str]:
    """防刷屏配额与冷却检查。返回 (ok, reason)。"""
    ts = float(now if now is not None else time.time())
    st = _load_state(state_file=state_file, now=ts)

    if st['total_count'] >= DAILY_TOTAL_CAP:
        return False, f"达到ARM每日总发帖上限({st['total_count']}/{DAILY_TOTAL_CAP})"

    if kind == 'signal':
        if st['signal_count'] >= DAILY_SIGNAL_CAP:
            return False, f"达到每日信号帖上限({st['signal_count']}/{DAILY_SIGNAL_CAP})"
        if st['last_signal_ts'] and (ts - st['last_signal_ts']) < SIGNAL_MIN_GAP_SEC:
            wait_min = (SIGNAL_MIN_GAP_SEC - (ts - st['last_signal_ts'])) / 60
            return False, f"距上条信号不足20分钟(还需{wait_min:.1f}分钟)"
        sym = str(symbol or '').strip().upper()
        if signal_kind == '回撤':
            if st['drawdown_count'] >= DAILY_DRAWDOWN_CAP:
                return False, f"达到每日回撤类上限({st['drawdown_count']}/{DAILY_DRAWDOWN_CAP})"
            last_dd = float(st['drawdown_last_ts'].get(sym) or 0.0)
            if sym and last_dd and (ts - last_dd) < DRAWDOWN_SYMBOL_COOLDOWN_SEC:
                return False, f"{sym}回撤信号72小时冷却中"
        if sym:
            last_sym = float(st['symbol_last_ts'].get(sym) or 0.0)
            if last_sym and (ts - last_sym) < SYMBOL_COOLDOWN_SEC:
                return False, f"{sym}同币信号24小时冷却中"

    return True, 'ok'


def record_posted(
    kind: str = 'post',
    symbol: str = '',
    signal_kind: str = '',
    post_id: str = '',
    now: float | None = None,
    state_file: Path = STATE_FILE,
) -> None:
    ts = float(now if now is not None else time.time())
    st = _load_state(state_file=state_file, now=ts)
    st['total_count'] += 1
    if kind == 'signal':
        st['signal_count'] += 1
        st['last_signal_ts'] = ts
        sym = str(symbol or '').strip().upper()
        if sym:
            st['symbol_last_ts'][sym] = ts
        if signal_kind == '回撤':
            st['drawdown_count'] += 1
            if sym:
                st['drawdown_last_ts'][sym] = ts
    st['last_post'] = {
        'ts': ts,
        'kind': kind,
        'symbol': symbol,
        'signal_kind': signal_kind,
        'post_id': post_id,
    }
    _save_state(st, state_file=state_file)


def log_skipped(
    kind: str,
    reasons: list[str],
    preview: str = '',
    skipped_log: Path = SKIPPED_LOG,
    now: float | None = None,
) -> None:
    ts = float(now if now is not None else time.time())
    rec = {
        'ts': ts,
        'cst': datetime.datetime.fromtimestamp(ts, _CST).strftime('%Y-%m-%d %H:%M:%S'),
        'kind': kind,
        'reasons': list(reasons),
        'preview': str(preview or '').replace('\n', ' ')[:160],
    }
    try:
        skipped_log.parent.mkdir(parents=True, exist_ok=True)
        with skipped_log.open('a', encoding='utf-8') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass
