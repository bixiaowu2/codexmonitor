#!/usr/bin/env python3
"""妖币候选跟踪器(只读) v3。

两层能力:
  1. S 级(高控盘)主监控: 启动/回撤/分批止盈/入选保本及凸性止盈/台账记录;
  2. 全池(S+A+B) 5 分钟盘中精准点火引擎 (DEMON_IGNITION_V3=1):
     - 抢筹共振(S6): 控盘≥65% + OI≥2M + OI 1日增≥25% + 量比≥3x + 量≥8M + 涨幅 5~50%
     - 放量突破(S4): 控盘≥65% + 破14日新高 + 量比≥3x + 量≥10M + 涨幅 5~50%
     - 逼空点火(S7/1h): 控盘≥65% + OI≥2M + (1h费率或FR≤-0.03%) + 破4h高 + 涨幅 3~55%
     - 链上净买(Alpha流): 控盘≥65% + OI≥1.5M + BN 4h净买≥150k + 现价≥BN买均价 + OI增≥10% + 涨幅 3~45%
     命中即记入 ignition_signals 表跟踪 1h/6h/24h/72h 前瞻倍数，推 Telegram/钉钉，并限额入币安广场队列。
"""
from __future__ import annotations
import sys, json, time, os, concurrent.futures, types, statistics, sqlite3
from pathlib import Path
sys.path.insert(0, '/opt/alpha-radar')
import dingtalk
from radar import PublicAPI, FUTURES, num

DATA = Path('/var/lib/demon-radar')
MATCHES = DATA / 'matches.json'
STATE = DATA / 'track_state.json'
DRAWDOWN_PCT = 0.25
DRAWDOWN_STEP = 0.10          # 回撤再扩大 10 个百分点才追发
DRAWDOWN_COOLDOWN = 6 * 3600  # 或至少间隔 6 小时
FR_NEG = -0.001
OI_SURGE = 1.30
TP1 = 3.0   # 第一档止盈倍数
TP2 = 10.0  # 第二档止盈倍数
CONVEX_ALERTS = os.environ.get('DEMON_CONVEX_ALERTS', '1') != '0'
IGNITION_V3 = os.environ.get('DEMON_IGNITION_V3', '1') != '0'
IGNITION_COOLDOWN = 24 * 3600
IGNITION_SYM_COOLDOWN = 6 * 3600
SQUARE_IGNITION_DAILY_CAP = 3
BE_TRIGGER = 1.25     # 较入选价峰值 >=1.25x 激活保本线
BE_STOP = 1.02        # 激活后跌回 <=1.02x 推保本止损预警
ENTRY_TP1 = 1.60      # 较入选价 1.6x 建议先出 35% 锁利
ENTRY_TP2 = 4.00      # 4.0x 再出 35%
ENTRY_TP3 = 10.00     # 10.0x 出 15%，留 15% Moonbag 博 50x-100x
PRICE_CACHE = DATA / 'price_cache.json'

# ---------------------------------------------------------------- 结果表
TRACK_DB = DATA / 'alpha_tracks.sqlite'
MAX_DAYS = 7            # 超过 7 天没更新就算收盘
RESET_AFTER = 7 * 86400  # 同一标的间隔超过 7 天再次入选, 算新一批


def _init_tracks():
    db = sqlite3.connect(str(TRACK_DB), timeout=20)
    db.execute('PRAGMA journal_mode=WAL')
    db.execute('PRAGMA busy_timeout=5000')
    db.execute('''CREATE TABLE IF NOT EXISTS alpha_tracks(
        key TEXT PRIMARY KEY,
        symbol TEXT, address TEXT, futures TEXT,
        first_seen REAL, last_seen REAL,
        entry REAL, last REAL, peak REAL, trough REAL, max_dd REAL,
        tp1 INTEGER DEFAULT 0, tp2 INTEGER DEFAULT 0,
        updates INTEGER DEFAULT 0,
        closed INTEGER DEFAULT 0, final_mult REAL)''')
    db.execute('CREATE INDEX IF NOT EXISTS by_sym ON alpha_tracks(symbol, first_seen)')
    db.execute('''CREATE TABLE IF NOT EXISTS entry_quotes(
        key TEXT PRIMARY KEY, symbol TEXT, futures TEXT, at REAL,
        bid REAL, ask REAL, bid_qty REAL, ask_qty REAL,
        depth5_bid REAL, depth5_ask REAL, last REAL, source TEXT)''')
    db.execute('''CREATE TABLE IF NOT EXISTS entry_forward(
        key TEXT NOT NULL, horizon TEXT NOT NULL, at REAL, last REAL, mult REAL,
        PRIMARY KEY(key, horizon))''')
    db.execute('''CREATE TABLE IF NOT EXISTS track_marks(
        key TEXT NOT NULL, at REAL NOT NULL, last REAL,
        PRIMARY KEY(key, at))''')
    db.execute('''CREATE TABLE IF NOT EXISTS alpha_tracks_a(
        key TEXT PRIMARY KEY,
        symbol TEXT, address TEXT, futures TEXT,
        first_seen REAL, last_seen REAL,
        entry REAL, last REAL, peak REAL, trough REAL,
        updates INTEGER DEFAULT 0)''')
    db.execute('''CREATE TABLE IF NOT EXISTS ignition_signals(
        key TEXT PRIMARY KEY,
        symbol TEXT, futures TEXT, address TEXT, chain_id TEXT, tier TEXT, kind TEXT,
        ts REAL, entry REAL, last REAL, peak REAL, trough REAL,
        oi REAL, oi_mc REAL, top10 REAL, vol_ratio REAL, chg24h REAL,
        fr REAL, fi_h INTEGER, net4h REAL, depth5_ask REAL,
        mult_1h REAL, mult_6h REAL, mult_24h REAL, mult_72h REAL,
        closed INTEGER DEFAULT 0)''')
    db.execute('CREATE INDEX IF NOT EXISTS by_ig_sym ON ignition_signals(symbol, ts)')
    db.execute('DELETE FROM track_marks WHERE at < ?', (time.time() - 90 * 86400,))
    db.commit()
    return db


def _record_track_a(db, sym, address, futs, last, now):
    if not last or last <= 0:
        return
    row = db.execute('SELECT key, entry, peak, trough, last_seen FROM alpha_tracks_a WHERE symbol=? ORDER BY first_seen DESC LIMIT 1',
                     (sym,)).fetchone()
    if row is None or (now - (row[4] or 0)) > RESET_AFTER:
        key = f'{sym}:A:{time.strftime("%Y%m%d", time.gmtime(now))}'
        db.execute('''INSERT OR REPLACE INTO alpha_tracks_a
            (key,symbol,address,futures,first_seen,last_seen,entry,last,peak,trough,updates)
            VALUES(?,?,?,?,?,?,?,?,?,?,1)''',
            (key, sym, address, futs, now, now, last, last, last, last))
    else:
        e = row[1] or last
        pk = max(row[2] or e, last)
        tr = min(row[3] or e, last)
        db.execute('''UPDATE alpha_tracks_a
            SET last_seen=?, last=?, peak=?, trough=?, updates=updates+1
            WHERE key=?''', (now, last, pk, tr, row[0]))


def _update_ignition_tracks(db, ticker_map, now):
    """用单次全量 ticker 免费更新所有未闭合点火信号的前瞻表现(1h/6h/24h/72h)。"""
    if db is None or not ticker_map:
        return
    rows = db.execute(
        'SELECT key, futures, ts, entry, peak, trough, mult_1h, mult_6h, mult_24h, mult_72h '
        'FROM ignition_signals WHERE closed=0'
    ).fetchall()
    for key, futs, ts, entry, peak, trough, m1, m6, m24, m72 in rows:
        tk = ticker_map.get(futs)
        last = tk.get('price') if tk else None
        if not last or last <= 0:
            if ts and (now - ts) > MAX_DAYS * 86400:
                db.execute('UPDATE ignition_signals SET closed=1 WHERE key=?', (key,))
            continue
        e = entry or last
        pk = max(peak or e, last)
        tr = min(trough or e, last)
        mult = (last / e) if e > 0 else None
        age = now - (ts or now)
        if mult is not None:
            if m1 is None and 3600 <= age <= 7200:
                m1 = mult
            if m6 is None and 6 * 3600 <= age <= 7 * 3600:
                m6 = mult
            if m24 is None and 86400 <= age <= 90000:
                m24 = mult
            if m72 is None and 3 * 86400 <= age <= 3 * 86400 + 3600:
                m72 = mult
        closed = 1 if age > MAX_DAYS * 86400 else 0
        db.execute(
            'UPDATE ignition_signals SET last=?, peak=?, trough=?, '
            'mult_1h=?, mult_6h=?, mult_24h=?, mult_72h=?, closed=? WHERE key=?',
            (last, pk, tr, m1, m6, m24, m72, closed, key),
        )
    db.commit()


def fetch_depth5_ask(api, futs, tdb=None, sym=None):
    try:
        dp = api.get(FUTURES + '/fapi/v1/depth', {'symbol': futs, 'limit': 5})
        asks = (dp or {}).get('asks') or []
        d5 = sum(num(px) * num(q) for px, q in asks[:5] if num(px) and num(q))
        if d5 > 0:
            return d5
    except Exception:
        pass
    if tdb is not None and sym:
        try:
            r = tdb.execute('SELECT depth5_ask FROM entry_quotes WHERE symbol=? ORDER BY at DESC LIMIT 1', (sym,)).fetchone()
            if r and r[0]:
                return float(r[0])
        except Exception:
            pass
    return None


def _record_track(db, sym, address, futs, price, tp1, tp2, now, api=None):
    """把这次观察写进结果表。price 是 demon_track 的 {'first','last','peak_3d'}。"""
    if not price:
        return
    first, last, peak3 = price.get('first'), price.get('last'), price.get('peak_3d')
    if not first or first <= 0 or not last or last <= 0:
        return
    row = db.execute('SELECT * FROM alpha_tracks WHERE symbol=? ORDER BY first_seen DESC LIMIT 1',
                     (sym,)).fetchone()
    if row is None or (now - (row[5] or 0)) > RESET_AFTER:
        key = f'{sym}:{time.strftime("%Y%m%d", time.gmtime(now))}'
        db.execute('''INSERT OR REPLACE INTO alpha_tracks
            (key,symbol,address,futures,first_seen,last_seen,entry,last,peak,trough,max_dd,
             tp1,tp2,updates,closed,final_mult)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,0,NULL)''',
            (key, sym, address, futs, now, now, last, last, last, last,
             0.0, int(bool(tp1)), int(bool(tp2)), 1))
        if api is not None:
            _entry_quote(db, key, sym, futs, last, now, api)
        _mark(db, key, now, last)
    else:
        e = row[6] or last
        pk = max(row[8] or e, peak3 or last, last)
        tr = min(row[9] or e, last)
        db.execute('''UPDATE alpha_tracks
            SET last_seen=?, last=?, peak=?, trough=?, max_dd=?,
                tp1=MAX(tp1,?), tp2=MAX(tp2,?), updates=updates+1
            WHERE key=?''',
            (now, last, pk, tr, max(0.0, 1 - last / pk), int(bool(tp1)), int(bool(tp2)), row[0]))
        _forward_marks(db, row[0], row[4], e, last, now)
        _mark(db, row[0], now, last)
        if api is not None and not (row[10] or 0) and not db.execute(
                "SELECT 1 FROM entry_quotes WHERE key=?", (row[0],)).fetchone():
            _entry_quote(db, row[0], row[1], row[3], last, now, api,
                         source="backfill-current")
    db.commit()


def _entry_quote(db, key, sym, futs, last, now, api, source="bookTicker+depth5"):
    """抓一次盘口；失败写审计, 不影响跟踪。"""
    try:
        bt = api.get(FUTURES + '/fapi/v1/ticker/bookTicker', {'symbol': futs})
        dp = api.get(FUTURES + '/fapi/v1/depth', {'symbol': futs, 'limit': 5})
        if not isinstance(bt, dict):
            return
        bid, ask = num(bt.get('bidPrice')), num(bt.get('askPrice'))
        bid_qty, ask_qty = num(bt.get('bidQty')), num(bt.get('askQty'))
        bids = (dp or {}).get('bids') or []
        asks = (dp or {}).get('asks') or []
        depth_bid = sum(num(p) * num(q) for p, q in bids[:5] if num(p) and num(q))
        depth_ask = sum(num(p) * num(q) for p, q in asks[:5] if num(p) and num(q))
        db.execute('''INSERT OR REPLACE INTO entry_quotes
            (key,symbol,futures,at,bid,ask,bid_qty,ask_qty,depth5_bid,depth5_ask,last,source)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)''',
            (key, sym, futs, now, bid, ask, bid_qty, ask_qty,
             depth_bid, depth_ask, last, source))
        db.commit()
    except Exception as e:
        try:
            db.execute("CREATE TABLE IF NOT EXISTS entry_quote_failures(key TEXT, at REAL, error TEXT)")
            db.execute("INSERT INTO entry_quote_failures(key,at,error) VALUES(?,?,?)",
                       (key, now, type(e).__name__ + ": " + str(e)[:200]))
            db.commit()
        except Exception:
            pass


def _mark(db, key, at, last):
    if not last or last <= 0:
        return
    db.execute('INSERT OR IGNORE INTO track_marks(key,at,last) VALUES(?,?,?)',
               (key, at, last))


def _forward_marks(db, key, first_seen, entry, last, now):
    if not first_seen or not entry or entry <= 0 or not last:
        return
    for label, secs in (('1h', 3600), ('6h', 6 * 3600),
                        ('24h', 86400), ('72h', 3 * 86400)):
        if secs <= now - first_seen <= secs + 3600:
            db.execute('INSERT OR IGNORE INTO entry_forward(key,horizon,at,last,mult) '
                       'VALUES(?,?,?,?,?)', (key, label, now, last, last / entry))


def _close_stale_tracks(db, now):
    db.execute('''UPDATE alpha_tracks SET closed=1, final_mult=last/entry
                  WHERE closed=0 AND entry>0 AND last IS NOT NULL
                    AND last_seen < ?''', (now - MAX_DAYS * 86400,))
    db.commit()


def load_env():
    env = {}
    p = Path('/etc/alpha-radar.env')
    if p.exists():
        for line in p.read_text(encoding='utf-8').splitlines():
            line = line.strip()
            if line and not line.startswith('#') and '=' in line:
                k, v = line.split('=', 1)
                env[k.strip()] = v.strip()
    return env


def secret(env, name):
    p = env.get(name + '_FILE')
    return Path(p).read_text().strip() if p else env.get(name, '').strip()


def telegram_send(token, chat, text):
    import urllib.request
    body = json.dumps({'chat_id': chat, 'text': text, 'disable_web_page_preview': True}).encode()
    req = urllib.request.Request('https://api.telegram.org/bot' + token + '/sendMessage',
                                 data=body, headers={'Content-Type': 'application/json'})
    urllib.request.urlopen(req, timeout=15).read()


def dingtalk_send(env, text):
    if env.get('DEMON_DINGTALK_ENABLED', env.get('DINGTALK_ENABLED', 'false')).strip().lower() != 'true':
        return False
    cfg = types.SimpleNamespace(
        ding_webhook=secret(env, 'DINGTALK_WEBHOOK'),
        ding_secret=secret(env, 'DINGTALK_SECRET'),
        ding_keyword=env.get('DINGTALK_KEYWORD', 'Alpha雷达').strip(),
    )
    if not cfg.ding_webhook:
        return False
    dingtalk.send(cfg, text)
    return True


def fetch_price(api, futs):
    try:
        kl = api.get(FUTURES + '/fapi/v1/klines', {'symbol': futs, 'interval': '1d', 'limit': 200})
        if not isinstance(kl, list) or not kl:
            return None
        closes = [num(k[4]) for k in kl if isinstance(k, list) and len(k) >= 5 and num(k[4]) and num(k[4]) > 0]
        if not closes:
            return None
        peak = max(closes[-3:])
        try:
            kh = api.get(FUTURES + '/fapi/v1/klines', {'symbol': futs, 'interval': '1h', 'limit': 72})
            if isinstance(kh, list) and kh:
                highs = [num(k[2]) for k in kh if isinstance(k, list) and len(k) >= 6 and num(k[2]) and num(k[2]) > 0]
                if highs:
                    peak = max(peak, max(highs))
        except Exception:
            pass
        return {'first': closes[0], 'last': closes[-1], 'peak_3d': peak}
    except Exception:
        return None


def fetch_oi(api, futs):
    try:
        oih = api.get(FUTURES + '/futures/data/openInterestHist', {'symbol': futs, 'period': '1d', 'limit': 2})
        if isinstance(oih, list) and oih:
            return num(oih[-1].get('sumOpenInterestValue'))
    except Exception:
        pass
    return None


def fetch_funding(api, futs):
    try:
        fr = api.get(FUTURES + '/fapi/v1/fundingRate', {'symbol': futs, 'limit': 5})
        if isinstance(fr, list) and fr:
            return [num(x.get('fundingRate')) for x in fr if isinstance(x, dict) and num(x.get('fundingRate')) is not None]
    except Exception:
        pass
    return []


def evaluate_ignition_signal(m, snap):
    """纯函数: 评估单币盘中点火条件，返回 {'kind': str, 'confirmations': [str]} 或 None。"""
    top10 = m.get('cleaned_top10') or 0.0
    if top10 < 0.65:
        return None
    price = snap.get('price') or 0.0
    chg24h = snap.get('chg24h')
    if price <= 0 or chg24h is None:
        return None

    oi_now = snap.get('oi_now') if snap.get('oi_now') is not None else (m.get('oi_notional') or 0.0)
    oi_1d_chg = snap.get('oi_1d_chg') or 0.0
    vol_ratio = snap.get('vol_ratio') or 0.0
    quote_vol = snap.get('quoteVol') or 0.0
    prev_14d_high = snap.get('prev_14d_high') or 0.0
    prev_4h_high = snap.get('prev_4h_high') or 0.0
    fr = snap.get('fr') if snap.get('fr') is not None else 0.0
    fi_h = snap.get('fi_h') or m.get('funding_interval_h') or 8
    net4h = snap.get('net4h') if snap.get('net4h') is not None else (m.get('vol4h_net_bn') or 0.0)
    bn_avg_buy = snap.get('bn_avg_buy') if snap.get('bn_avg_buy') is not None else (m.get('bn_avg_buy') or 0.0)

    hits = []
    if (oi_now >= 2_000_000 and oi_1d_chg >= 0.25 and vol_ratio >= 3.0
            and quote_vol >= 8_000_000 and 5.0 <= chg24h <= 50.0):
        hits.append('抢筹共振')
    if (prev_14d_high > 0 and price > prev_14d_high and vol_ratio >= 3.0
            and quote_vol >= 10_000_000 and 5.0 <= chg24h <= 50.0):
        hits.append('放量突破')
    if (oi_now >= 2_000_000 and (fi_h == 1 or fr <= -0.0003)
            and 3.0 <= chg24h <= 55.0 and prev_4h_high > 0 and price >= prev_4h_high * 0.99):
        hits.append('逼空点火')
    if (oi_now >= 1_500_000 and net4h >= 150_000 and bn_avg_buy > 0
            and price >= bn_avg_buy and 3.0 <= chg24h <= 45.0 and oi_1d_chg >= 0.10):
        hits.append('链上净买')

    if not hits:
        return None
    return {'kind': hits[0], 'confirmations': hits[1:]}


def _fetch_ignition_detail(api, m, tk, pr, fi_h):
    futs = m.get('futures', m['symbol'] + 'USDT')
    snap = {
        'price': tk.get('price'),
        'chg24h': tk.get('chg24h'),
        'quoteVol': tk.get('quoteVol'),
        'fr': (pr or {}).get('fr', 0.0),
        'fi_h': fi_h,
        'net4h': m.get('vol4h_net_bn') or 0.0,
        'bn_avg_buy': m.get('bn_avg_buy') or 0.0,
    }
    try:
        kd = api.get(FUTURES + '/fapi/v1/klines', {'symbol': futs, 'interval': '1d', 'limit': 16})
        if isinstance(kd, list) and len(kd) >= 4:
            completed = kd[:-1]
            highs_14 = [num(k[2]) for k in completed[-14:] if isinstance(k, list) and len(k) >= 6 and num(k[2])]
            vols_7 = [num(k[7]) for k in completed[-7:] if isinstance(k, list) and len(k) >= 8 and num(k[7]) is not None]
            if highs_14:
                snap['prev_14d_high'] = max(highs_14)
            if len(vols_7) >= 3:
                med = statistics.median(vols_7)
                snap['prev_7d_vol_med'] = med
                if med > 0 and snap['quoteVol']:
                    snap['vol_ratio'] = snap['quoteVol'] / med
    except Exception:
        pass
    try:
        kh = api.get(FUTURES + '/fapi/v1/klines', {'symbol': futs, 'interval': '1h', 'limit': 6})
        if isinstance(kh, list) and len(kh) >= 2:
            completed_1h = kh[:-1][-4:]
            highs_4 = [num(k[2]) for k in completed_1h if isinstance(k, list) and len(k) >= 6 and num(k[2])]
            if highs_4:
                snap['prev_4h_high'] = max(highs_4)
    except Exception:
        pass
    try:
        oih = api.get(FUTURES + '/futures/data/openInterestHist', {'symbol': futs, 'period': '1d', 'limit': 2})
        if isinstance(oih, list) and oih:
            oi_now = num(oih[-1].get('sumOpenInterestValue'))
            snap['oi_now'] = oi_now
            if len(oih) >= 2:
                oi_prev = num(oih[-2].get('sumOpenInterestValue'))
                snap['oi_prev'] = oi_prev
                if oi_now and oi_prev and oi_prev > 0:
                    snap['oi_1d_chg'] = (oi_now - oi_prev) / oi_prev
    except Exception:
        pass
    return snap


def notify(env, token, chat, body):
    if token and chat:
        try:
            telegram_send(token, chat, body)
            print('telegram: sent')
        except Exception as e:
            print('telegram fail:', str(e)[:100])
    try:
        if dingtalk_send(env, body):
            print('dingtalk: sent')
    except Exception as e:
        print('dingtalk fail:', str(e)[:100])


def main():
    env = load_env()
    token = secret(env, 'TELEGRAM_BOT_TOKEN')
    chat = secret(env, 'TELEGRAM_CHAT_ID')
    if not MATCHES.exists():
        print('无命中币, 跳过')
        return
    try:
        matches = json.loads(MATCHES.read_text(encoding='utf-8'))
    except Exception:
        print('命中文件损坏')
        return
    matches = [m for m in matches if isinstance(m, dict) and m.get('symbol')]
    s_tier = [m for m in matches if m.get('tier') == 'S']
    if not s_tier and not (IGNITION_V3 and matches):
        print('无 S 级命中币, 跳过')
        return

    now = time.time()
    try:
        tdb = _init_tracks()
        _close_stale_tracks(tdb, now)
    except Exception as _e:
        print(f'结果表初始化失败(不影响跟踪): {_e}')
        tdb = None

    state = {}
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text(encoding='utf-8'))
        except Exception:
            state = {}
    drawn = set(state.get('drawn_symbols', []))
    drawn_dd = dict(state.get('drawn_dd', {}))
    drawn_ts = dict(state.get('drawn_ts', {}))
    fr_alerted = set(state.get('fr_alerted', []))
    oi_snap = state.get('oi_snap', {})
    tp_hit = set(state.get('tp_hit', []))
    be_armed = set(state.get('be_armed', []))
    be_fired = set(state.get('be_fired', []))
    entry_tp_hit = set(state.get('entry_tp_hit', []))
    ignition_ts = {k: v for k, v in dict(state.get('ignition_ts', {})).items() if (now - float(v or 0)) < 7 * 86400}
    ignition_sym_ts = {k: v for k, v in dict(state.get('ignition_sym_ts', {})).items() if (now - float(v or 0)) < 7 * 86400}
    utc_day = time.strftime('%Y-%m-%d', time.gmtime(now))
    sq_ig_day = dict(state.get('sq_ig_day', {}))
    if sq_ig_day.get('day') != utc_day:
        sq_ig_day = {'day': utc_day, 'count': 0}

    api = PublicAPI('/var/lib/demon-radar/track-cache', ttl=300)
    long_api = PublicAPI('/var/lib/demon-radar/track-long-cache', ttl=3600)
    alerts = []
    sq_events = []

    # 并行拉取 S 档数据(兼容扩大后的 10-18 个 S 档)
    s_data = {}
    if s_tier:
        def _fetch_s(m):
            futs = m.get('futures', m['symbol'] + 'USDT')
            return m['symbol'], fetch_price(api, futs), fetch_funding(api, futs), fetch_oi(api, futs)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            for sym, price, frs, oi in pool.map(_fetch_s, s_tier):
                s_data[sym] = (price, frs, oi)

    for m in s_tier:
        sym = m['symbol']
        futs = m.get('futures', sym + 'USDT')
        price, frs, oi = s_data.get(sym, (None, [], None))
        if price:
            first, last, peak = price['first'], price['last'], price['peak_3d']
            if first and first > 0:
                mult = last / first
                if mult >= TP2 and sym + ':tp2' not in tp_hit:
                    _msg = f"💰 第二档止盈 · {sym}\n较候选基准价(合约首日收盘) {first:.6g} 已涨 {mult:.1f}x (现价 {last:.6g})。\n建议再出 1/3 锁定利润, 剩 1/3 博更高。"
                    alerts.append(_msg)
                    sq_events.append({"kind": "止盈2", "symbol": sym, "futures": futs, "text": _msg, "ts": now, "mult": mult, "price": last, "base": first, "address": m.get('address')})
                    tp_hit.add(sym + ':tp2')
                elif mult >= TP1 and sym + ':tp1' not in tp_hit:
                    _msg = f"💰 第一档止盈 · {sym}\n较候选基准价(合约首日收盘) {first:.6g} 已涨 {mult:.1f}x (现价 {last:.6g})。\n建议出 1/3 锁定利润, 剩 2/3 继续持有。"
                    alerts.append(_msg)
                    sq_events.append({"kind": "止盈1", "symbol": sym, "futures": futs, "text": _msg, "ts": now, "mult": mult, "price": last, "base": first, "address": m.get('address')})
                    tp_hit.add(sym + ':tp1')
            if peak and last:
                dd = (peak - last) / peak
                if dd >= DRAWDOWN_PCT:
                    _last_dd = drawn_dd.get(sym, 0.0)
                    _last_ts = drawn_ts.get(sym, 0.0)
                    _deepened = (dd - _last_dd) >= DRAWDOWN_STEP
                    _cooled = (now - _last_ts) >= DRAWDOWN_COOLDOWN
                    if sym not in drawn or _deepened or _cooled:
                        _msg = f"⚠️ 回撤预警 · {sym}\n从3日高点 {peak:.6g} 回落 {dd*100:.1f}% 至 {last:.6g}。瀑布或已开始, 注意止损/止盈。"
                        alerts.append(_msg)
                        sq_events.append({"kind": "回撤", "symbol": sym, "futures": futs, "text": _msg, "ts": now, "peak": peak, "last": last, "drop_pct": dd, "address": m.get('address')})
                        drawn.add(sym)
                        drawn_dd[sym] = dd
                        drawn_ts[sym] = now
                else:
                    drawn.discard(sym)
                    drawn_dd.pop(sym, None)
        if tdb is not None and price:
            try:
                _record_track(tdb, sym, m.get('address'), futs, price,
                              sym + ':tp1' in tp_hit, sym + ':tp2' in tp_hit, now,
                              api=api)
            except Exception:
                pass
        if CONVEX_ALERTS and tdb is not None and price:
            try:
                _tr = tdb.execute('SELECT entry, peak FROM alpha_tracks WHERE symbol=? AND closed=0 ORDER BY first_seen DESC LIMIT 1', (sym,)).fetchone()
                if _tr and _tr[0] and _tr[0] > 0:
                    _e, _pk = float(_tr[0]), float(_tr[1] or _tr[0])
                    _cur_m = last / _e
                    _pk_m = max(_pk, last) / _e
                    if _pk_m >= BE_TRIGGER:
                        be_armed.add(sym)
                    _d5_cache = None

                    def _d5_line():
                        nonlocal _d5_cache
                        if _d5_cache is None:
                            _d5_cache = fetch_depth5_ask(api, futs, tdb, sym)
                        return f"\n5档卖盘深度≈${_d5_cache:.0f}（建议单笔不超过此额防滑点）" if _d5_cache else ""

                    if sym in be_armed and _cur_m <= BE_STOP and sym not in be_fired:
                        alerts.append(f"🛡️ 保本止损预警 · {sym}\n入选价 {_e:.6g}，峰值 {_pk:.6g} ({_pk_m:.2f}x) 已回落至 {_cur_m:.2f}x ({last:.6g})。{_d5_line()}")
                        be_fired.add(sym)
                    if _cur_m >= ENTRY_TP3 and sym + ':etp3' not in entry_tp_hit:
                        alerts.append(f"🚀 10x Moonbag 止盈 · {sym}\n较入选价 {_e:.6g} 已达 {_cur_m:.2f}x ({last:.6g})，建议出 15%，留 15% Moonbag 博 50x-100x。{_d5_line()}")
                        entry_tp_hit.add(sym + ':etp3')
                    elif _cur_m >= ENTRY_TP2 and sym + ':etp2' not in entry_tp_hit:
                        alerts.append(f"💰 入选4x分批止盈 · {sym}\n较入选价 {_e:.6g} 已达 {_cur_m:.2f}x ({last:.6g})，建议再出 35%，留 30% Moonbag。{_d5_line()}")
                        entry_tp_hit.add(sym + ':etp2')
                    elif _cur_m >= ENTRY_TP1 and sym + ':etp1' not in entry_tp_hit:
                        alerts.append(f"💰 入选1.6x锁利 · {sym}\n较入选价 {_e:.6g} 已达 {_cur_m:.2f}x ({last:.6g})，建议先出 35% 并将止损上移至保本 1.02x。{_d5_line()}")
                        entry_tp_hit.add(sym + ':etp1')
            except Exception:
                pass
        if frs:
            cur = frs[-1]
            if cur is not None and cur < FR_NEG and sym not in fr_alerted:
                _msg = f"🚀 启动信号 · {sym}\n资金费率转负 {cur*100:.3f}%, 可能逼空拉升。"
                alerts.append(_msg)
                sq_events.append({"kind": "启动", "symbol": sym, "futures": futs, "text": _msg, "ts": now, "rate": cur, "price": last, "address": m.get('address')})
                fr_alerted.add(sym)
        prev = oi_snap.get(sym)
        if oi is not None:
            if prev and prev > 0 and oi > prev * OI_SURGE:
                _msg = f"📈 持仓异动 · {sym}\n合约持仓 {oi/1e6:.1f}M, 较前期 {prev/1e6:.1f}M 增 {oi/prev-1:+.1%}。"
                alerts.append(_msg)
                sq_events.append({"kind": "持仓", "symbol": sym, "futures": futs, "text": _msg, "ts": now, "oi": oi, "prev": prev, "address": m.get('address')})
            oi_snap[sym] = oi

    a_tier = [m for m in matches if m.get('tier') == 'A']
    if tdb is not None and a_tier:
        def _fetch_a(am):
            futs = am.get('futures', am['symbol'] + 'USDT')
            return am, fetch_price(api, futs)

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            for am, _ap in pool.map(_fetch_a, a_tier):
                if _ap and _ap.get('last'):
                    try:
                        _record_track_a(tdb, am['symbol'], am.get('address'), am.get('futures', am['symbol'] + 'USDT'), _ap['last'], now)
                    except Exception:
                        pass
        try:
            tdb.commit()
        except Exception:
            pass

    # ---------------------------------------------------------------- v3 全池 5 分钟盘中点火引擎
    ignition_alerts = []
    if IGNITION_V3 and matches:
        ticker_map, prem_map, fi_map = {}, {}, {}
        try:
            tks = api.get(FUTURES + '/fapi/v1/ticker/24hr')
            if isinstance(tks, list):
                for x in tks:
                    if isinstance(x, dict) and x.get('symbol'):
                        ticker_map[x['symbol']] = {
                            'price': num(x.get('lastPrice')),
                            'chg24h': num(x.get('priceChangePercent')),
                            'quoteVol': num(x.get('quoteVolume')),
                        }
        except Exception as e:
            print('ticker/24hr fail:', str(e)[:120])
        try:
            prs = api.get(FUTURES + '/fapi/v1/premiumIndex')
            if isinstance(prs, list):
                for x in prs:
                    if isinstance(x, dict) and x.get('symbol'):
                        prem_map[x['symbol']] = {'fr': num(x.get('lastFundingRate'))}
        except Exception as e:
            print('premiumIndex fail:', str(e)[:120])
        try:
            fis = long_api.get(FUTURES + '/fapi/v1/fundingInfo')
            if isinstance(fis, list):
                for x in fis:
                    if isinstance(x, dict) and x.get('symbol'):
                        fi_map[x['symbol']] = int(x.get('fundingIntervalHours') or 8)
        except Exception:
            pass

        if tdb is not None and ticker_map:
            try:
                _update_ignition_tracks(tdb, ticker_map, now)
            except Exception:
                pass

        prescreen = []
        for m in matches:
            top10 = m.get('cleaned_top10') or 0.0
            if top10 < 0.65:
                continue
            futs = m.get('futures', m['symbol'] + 'USDT')
            tk = ticker_map.get(futs) or {}
            pr = prem_map.get(futs) or {}
            chg = tk.get('chg24h')
            qv = tk.get('quoteVol') or 0.0
            fr = pr.get('fr') if pr.get('fr') is not None else 0.0
            fi_h = fi_map.get(futs) or m.get('funding_interval_h') or 8
            net4h = m.get('vol4h_net_bn') or 0.0
            if chg is None:
                continue
            if ((chg >= 4.0 and qv >= 5_000_000)
                    or (fr <= -0.0003 and chg >= 0.0)
                    or (fi_h == 1 and chg >= 0.0)
                    or (net4h >= 100_000 and chg >= 2.0)):
                prescreen.append((m, tk, pr, fi_h))

        if prescreen:
            snaps = []
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                futs_map = {
                    pool.submit(_fetch_ignition_detail, api, m, tk, pr, fi_h): (m, fi_h)
                    for m, tk, pr, fi_h in prescreen
                }
                for fut in concurrent.futures.as_completed(futs_map):
                    m, fi_h = futs_map[fut]
                    try:
                        snaps.append((m, fut.result()))
                    except Exception:
                        pass

            emoji_map = {'抢筹共振': '🔥', '放量突破': '🚀', '逼空点火': '⚡', '链上净买': '🐋'}
            for m, snap in snaps:
                res = evaluate_ignition_signal(m, snap)
                if not res:
                    continue
                sym = m['symbol']
                kind = res['kind']
                k_key = f'{sym}:{kind}'
                if (now - float(ignition_ts.get(k_key, 0))) < IGNITION_COOLDOWN:
                    continue
                if (now - float(ignition_sym_ts.get(sym, 0))) < IGNITION_SYM_COOLDOWN:
                    continue

                futs = m.get('futures', sym + 'USDT')
                price = snap.get('price') or 0.0
                chg24h = snap.get('chg24h') or 0.0
                oi_now = snap.get('oi_now') if snap.get('oi_now') is not None else (m.get('oi_notional') or 0.0)
                oi_chg = snap.get('oi_1d_chg') or 0.0
                vol_ratio = snap.get('vol_ratio') or 0.0
                fr = snap.get('fr') if snap.get('fr') is not None else 0.0
                fi_h = snap.get('fi_h') or m.get('funding_interval_h') or 8
                net4h = snap.get('net4h') or 0.0
                top10 = m.get('cleaned_top10') or 0.0
                mc = m.get('market_cap') or 0.0
                oi_mc = (oi_now / mc) if (oi_now and mc > 0) else (m.get('oi_mc_ratio') or 0.0)
                d5 = fetch_depth5_ask(api, futs, tdb, sym)

                if tdb is not None:
                    try:
                        ig_key = f"{sym}:{kind}:{time.strftime('%Y%m%d%H', time.gmtime(now))}"
                        tdb.execute('''INSERT OR IGNORE INTO ignition_signals
                            (key,symbol,futures,address,chain_id,tier,kind,ts,entry,last,peak,trough,
                             oi,oi_mc,top10,vol_ratio,chg24h,fr,fi_h,net4h,depth5_ask,closed)
                            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,0)''',
                            (ig_key, sym, futs, m.get('address'), m.get('chain_id', ''), m.get('tier', ''),
                             kind, now, price, price, price, price,
                             oi_now, oi_mc, top10, vol_ratio, chg24h, fr, fi_h, net4h, d5))
                        tdb.commit()
                    except Exception:
                        pass

                ignition_ts[k_key] = now
                ignition_sym_ts[sym] = now

                em = emoji_map.get(kind, '🎯')
                extra = f" (+{'+'.join(res['confirmations'])})" if res['confirmations'] else ''
                lines = [
                    f"{em} 盘中{kind}{extra} · {sym} [{m.get('tier','?')}] ch={m.get('chain_id','?')}",
                    f"现价 {price:.6g} ({chg24h:+.1f}%) | 控盘 {top10*100:.1f}%",
                    f"OI {oi_now/1e6:.1f}M ({oi_chg:+.0%}) | OI/MC {oi_mc*100:.0f}% | 量比 {vol_ratio:.1f}x",
                    f"费率 {fr*100:+.3f}% ({fi_h}h)" + (f" | BN 4h净买 +${net4h/1e3:.0f}K" if net4h > 0 else ""),
                ]
                if d5:
                    lines.append(f"5档卖盘深度≈${d5:.0f}")
                _msg = '\n'.join(lines)
                ignition_alerts.append(_msg)

                if sq_ig_day['count'] < SQUARE_IGNITION_DAILY_CAP:
                    sq_events.append({
                        'kind': kind,
                        'symbol': sym,
                        'futures': futs,
                        'address': m.get('address'),
                        'ts': now,
                        'text': _msg,
                        'price': price,
                        'top10': top10,
                        'oi': oi_now,
                        'oi_mc': oi_mc,
                        'oi_chg': oi_chg,
                        'vol_ratio': vol_ratio,
                        'chg24h': chg24h,
                        'fr': fr,
                        'fi_h': fi_h,
                        'net4h': net4h,
                    })
                    sq_ig_day['count'] += 1

    _alive = {m['symbol'] for m in s_tier}
    oi_snap = {k: v for k, v in oi_snap.items() if k in _alive}
    state.update({
        'drawn_symbols': list(drawn),
        'drawn_dd': drawn_dd,
        'drawn_ts': drawn_ts,
        'fr_alerted': list(fr_alerted),
        'oi_snap': oi_snap,
        'tp_hit': list(tp_hit),
        'be_armed': list(be_armed),
        'be_fired': list(be_fired),
        'entry_tp_hit': list(entry_tp_hit),
        'ignition_ts': ignition_ts,
        'ignition_sym_ts': ignition_sym_ts,
        'sq_ig_day': sq_ig_day,
        'last_run': now,
    })
    STATE.write_text(json.dumps(state, ensure_ascii=False))
    if tdb is not None:
        try:
            tdb.close()
        except Exception:
            pass
    if sq_events:
        with (DATA / 'square_queue.jsonl').open('a', encoding='utf-8') as _qf:
            for _e in sq_events:
                _qf.write(json.dumps(_e, ensure_ascii=False) + '\n')

    all_alerts = ignition_alerts + alerts
    if all_alerts:
        header = f"🎯 妖币v3实时跟踪 @ {time.strftime('%m-%d %H:%M UTC', time.gmtime(now))}\nS级({len(s_tier)}): {', '.join(m['symbol'] for m in s_tier[:12])}" + ('…' if len(s_tier) > 12 else '') + "\n"
        body = header + '\n\n'.join(all_alerts)
        print(body)
        notify(env, token, chat, body)
    else:
        print(f'监控 S={len(s_tier)} / 全池={len(matches)} 个币, 无异动。')

    if s_tier and now - state.get('last_summary', 0) >= 24 * 3600:
        lines = [f'📊 S级妖币日更 @ {time.strftime("%m-%d %H:%M UTC", time.gmtime(now))}']
        for m in s_tier:
            sym = m['symbol']
            futs = m.get('futures', sym + 'USDT')
            price, frs, oi = s_data.get(sym, (None, [], None))
            fr = frs[-1] if frs else None
            px = price['last'] if price else None
            mult = (px / price['first']) if (price and price['first']) else None
            px_s = f'{px:.6g}' if px else '?'
            mult_s = f'{mult:.1f}x' if mult else '?'
            fr_s = f'{fr*100:.4f}%' if fr is not None else '?'
            oi_s = f'{oi/1e6:.1f}M' if oi else '?'
            lines.append(f"• {sym}: {px_s} ({mult_s}) 费率 {fr_s} 持仓 {oi_s}")
        notify(env, token, chat, '\n'.join(lines))
        state['last_summary'] = now
        STATE.write_text(json.dumps(state, ensure_ascii=False))


if __name__ == '__main__':
    main()
