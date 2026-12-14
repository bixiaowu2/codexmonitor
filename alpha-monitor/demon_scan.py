#!/usr/bin/env python3
"""妖币候选扫描(只读) v3。

全链覆盖(BSC/ETH/SOL/Base/Sui等 Alpha + 合约 + 未上现货):
  - 主控盘与链上资金源: Binance Web3 dynamic/info/ai (无80%空数据/合约过度剔除盲区);
  - 辅助兜底: BSC 且 Web3 缺失时退回 GoPlus cleaned_top10;
  - 合约结构: 叠加 OI/MarketCap 挤压度 与 1h 资金费率周期识别。
  - 回滚开关: /etc/alpha-radar.env 设置 DEMON_V3_ENABLED=0 即可秒切回旧版(仅BSC+GoPlus)。

通知:
  - 仅 S 档命中集合变化(新进/退出) → Telegram + 钉钉 各推一条(避免 A/B 档抖动刷屏);
  - 无变化 → 静默, 按间隔推排序摘要; 超过 24 小时无任何推送 → 仅 Telegram 轻提醒。
"""
from __future__ import annotations
import sys, json, time, os, concurrent.futures, types, urllib.request, urllib.parse
from pathlib import Path
sys.path.insert(0, '/opt/alpha-radar')
from radar import PublicAPI, TOKENS, FUTURES, universe, num
from binance_official import token_list
import dingtalk
import spot_new_listings

DATA = Path('/var/lib/demon-radar')
SNAPSHOT = DATA / 'matches.json'
STATE = DATA / 'notify_state.json'
WEB3_CACHE = DATA / 'web3-cache'
GOPLUS_DELAY = 0.6
WEB3_TTL = 3600
HEARTBEAT_SECONDS = 24 * 3600
RUN_UTC = None  # 本轮进程启动时刻, 全轮共用(lead 4081: 小时级精度, 非公告时间)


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
    body = json.dumps({'chat_id': chat, 'text': text, 'disable_web_page_preview': True}).encode()
    req = urllib.request.Request('https://api.telegram.org/bot' + token + '/sendMessage',
                                 data=body, headers={'Content-Type': 'application/json'})
    urllib.request.urlopen(req, timeout=15).read()


def dingtalk_send(env, text):
    # 返回 True 才算真发出去(见 demon_track.py 同名函数注释)。2026-10-21 修。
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


def cleaned_top10(raw):
    holders = raw.get('holders') or []
    vals = []
    for h in holders:
        if not isinstance(h, dict):
            continue
        v = num(h.get('percent'))
        if v is None:
            continue
        if str(h.get('is_contract')) in ('1', 'true'):
            continue
        # 数据合理性: 单个 holder 占比不应超过 100%(GoPlus 偶发脏数据)。
        if v > 1.0:
            return None
        vals.append(v)
    s = sum(sorted(vals, reverse=True)[:10])
    if s > 1.0:
        return None
    return s


def goplus(api, addr, cache_dir):
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    f = cache_dir / (str(addr).lower() + '.json')
    cached_raw = None
    if f.exists():
        try:
            c = json.loads(f.read_text(encoding='utf-8'))
            cached_raw = c.get('raw')
            # 持币集中度变化慢, 缓存 6 小时, 减少 GoPlus 偶发空响应导致的抖动。
            if time.time() - c.get('ts', 0) < 21600:
                return cached_raw
        except Exception:
            pass
    raw = {}
    for _ in range(2):
        try:
            r = api.get('https://api.gopluslabs.io/api/v1/token_security/56',
                        {'contract_addresses': addr})
            raw = r.get('result', {}).get(str(addr).lower()) or r.get('result', {}).get(addr) or {}
            if isinstance(raw, dict) and raw:
                break
        except Exception:
            raw = {}
        time.sleep(1.5)
    if isinstance(raw, dict) and raw:
        f.write_text(json.dumps({'ts': time.time(), 'raw': raw}))
        return raw
    # 空响应回退到旧缓存(即使过期), 避免一次空结果抹掉有效数据。
    if cached_raw:
        return cached_raw
    return {}


def fetch_bn_web3_dynamic(chain_id, addr, cache_dir=WEB3_CACHE, ttl=WEB3_TTL):
    """查询 Binance Web3 公开动态链上数据(控盘/站内净买/市值/流动性)。保留地址原始大小写(兼容 SOL)。"""
    if not chain_id or not addr:
        return {}
    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    safe_cid = ''.join(ch for ch in str(chain_id) if ch.isalnum() or ch in ('_', '-'))
    safe_addr = ''.join(ch for ch in str(addr) if ch.isalnum() or ch in ('_', '-'))
    f = cache_dir / f'{safe_cid}_{safe_addr}.json'
    cached = None
    if f.exists():
        try:
            c = json.loads(f.read_text(encoding='utf-8'))
            cached = c.get('data')
            if isinstance(cached, dict) and cached and (time.time() - float(c.get('ts', 0)) < ttl):
                return cached
        except Exception:
            pass
    url = (
        'https://web3.binance.com/bapi/defi/v4/public/wallet-direct/buw/wallet/market/'
        f'token/dynamic/info/ai?chainId={urllib.parse.quote(str(chain_id))}'
        f'&contractAddress={urllib.parse.quote(str(addr))}'
    )
    headers = {'User-Agent': 'Mozilla/5.0', 'clienttype': 'web', 'clientversion': '1.2.0'}
    data = {}
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers=headers)
            raw_bytes = urllib.request.urlopen(req, timeout=10).read()
            payload = json.loads(raw_bytes)
            d = payload.get('data') if isinstance(payload, dict) else None
            if isinstance(d, dict) and d:
                data = d
                break
        except Exception:
            data = {}
        if attempt == 0:
            time.sleep(0.5)
    if data:
        try:
            f.write_text(json.dumps({'ts': time.time(), 'data': data}, ensure_ascii=False))
        except Exception:
            pass
        return data
    if isinstance(cached, dict) and cached:
        return cached
    return {}


def _legacy_main(env, token, chat):
    min_oi = num(env.get('DEMON_MIN_OI_USDT', '5000000')) or 5000000
    min_top10 = num(env.get('DEMON_MIN_CLEANED_TOP10', '0.40')) or 0.40

    api = PublicAPI('/var/lib/demon-radar/cache', ttl=300)
    tokens, _ = token_list(api.data(TOKENS, {}))
    fx = api.get(FUTURES + '/fapi/v1/exchangeInfo')
    pairs, _ = universe(tokens, fx)
    spot = api.get('https://api.binance.com/api/v3/exchangeInfo')
    spot_bases = {s.get('baseAsset') for s in spot.get('symbols', []) if s.get('status') == 'TRADING'}
    try:
        spot_new_listings.run(spot, RUN_UTC)
    except Exception as e:
        print('spot-new-listings failed:', str(e)[:160], flush=True)

    def phase1(p):
        t, f = p['token'], p['future']
        sym = f['symbol']
        if f.get('baseAsset', '').upper() in spot_bases:
            return None
        oi_notional = None
        try:
            oih = api.get(FUTURES + '/futures/data/openInterestHist',
                          {'symbol': sym, 'period': '1d', 'limit': 2})
            if isinstance(oih, list) and oih:
                oi_notional = num(oih[-1].get('sumOpenInterestValue'))
        except Exception:
            pass
        if oi_notional is None or oi_notional < min_oi:
            return None
        return {'symbol': t.get('symbol'), 'futures': sym, 'address': t.get('contractAddress', ''),
                'oi_notional': oi_notional}

    candidates = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
        for r in pool.map(phase1, pairs):
            if r:
                candidates.append(r)
    candidates.sort(key=lambda r: -r['oi_notional'])
    print(f'阶段1: OI≥{min_oi/1e6:.0f}M 且未上现货的候选 {len(candidates)} 个', flush=True)

    matches = []
    for c in candidates:
        raw = goplus(api, c['address'], DATA / 'goplus')
        ct = cleaned_top10(raw)
        if ct is not None and ct >= min_top10:
            c['cleaned_top10'] = round(ct, 4)
            c['tier'] = 'S' if ct >= 0.60 else ('A' if ct >= 0.50 else 'B')
            matches.append(c)
        time.sleep(GOPLUS_DELAY)

    matches.sort(key=lambda r: (-r['cleaned_top10'], -r['oi_notional']))
    _finish_output(env, token, chat, matches, min_oi=min_oi, min_top10=min_top10, v3=False)


def _v3_main(env, token, chat):
    pool_min_oi = num(env.get('DEMON_POOL_MIN_OI_USDT', '1500000')) or 1500000
    min_oi = num(env.get('DEMON_MIN_OI_USDT', '5000000')) or 5000000

    api = PublicAPI('/var/lib/demon-radar/cache', ttl=300)
    tokens, _ = token_list(api.data(TOKENS, {}))
    fx = api.get(FUTURES + '/fapi/v1/exchangeInfo')
    pairs, issues = universe(tokens, fx, chain='all')
    spot = api.get('https://api.binance.com/api/v3/exchangeInfo')
    spot_bases = {s.get('baseAsset') for s in spot.get('symbols', []) if s.get('status') == 'TRADING'}
    try:
        spot_new_listings.run(spot, RUN_UTC)
    except Exception as e:
        print('spot-new-listings failed:', str(e)[:160], flush=True)

    fi_map = {}
    try:
        finfo = api.get(FUTURES + '/fapi/v1/fundingInfo')
        if isinstance(finfo, list):
            for x in finfo:
                if isinstance(x, dict) and x.get('symbol'):
                    fi_map[x['symbol']] = int(x.get('fundingIntervalHours') or 8)
    except Exception as e:
        print('fundingInfo failed:', str(e)[:120], flush=True)

    tks_map, prs_map = {}, {}
    try:
        tks = api.get(FUTURES + '/fapi/v1/ticker/24hr')
        if isinstance(tks, list):
            for x in tks:
                if isinstance(x, dict) and x.get('symbol'):
                    tks_map[x['symbol']] = {
                        'price': num(x.get('lastPrice')) or 0.0,
                        'chg24h': num(x.get('priceChangePercent')) or 0.0,
                        'qv': num(x.get('quoteVolume')) or 0.0,
                    }
    except Exception as e:
        print('ticker/24hr failed:', str(e)[:120], flush=True)
    try:
        prs = api.get(FUTURES + '/fapi/v1/premiumIndex')
        if isinstance(prs, list):
            for x in prs:
                if isinstance(x, dict) and x.get('symbol'):
                    prs_map[x['symbol']] = {'fr': num(x.get('lastFundingRate')) or 0.0}
    except Exception as e:
        print('premiumIndex failed:', str(e)[:120], flush=True)

    def phase1(p):
        t, f = p['token'], p['future']
        sym = f['symbol']
        if f.get('baseAsset', '').upper() in spot_bases:
            return None
        oi_notional = None
        try:
            oih = api.get(FUTURES + '/futures/data/openInterestHist',
                          {'symbol': sym, 'period': '1d', 'limit': 2})
            if isinstance(oih, list) and oih:
                oi_notional = num(oih[-1].get('sumOpenInterestValue'))
        except Exception:
            pass
        if oi_notional is None or oi_notional < pool_min_oi:
            return None
        return {
            'symbol': t.get('symbol'),
            'futures': sym,
            'address': t.get('contractAddress', ''),
            'chain_id': str(t.get('chainId', '')),
            'oi_notional': oi_notional,
        }

    candidates = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for r in pool.map(phase1, pairs):
            if r:
                candidates.append(r)
    candidates.sort(key=lambda r: -r['oi_notional'])
    print(f'阶段1(全链): 总配对 {len(pairs)} (隔离 {len(issues)}), OI≥{pool_min_oi/1e6:.1f}M 且未上现货候选 {len(candidates)} 个', flush=True)

    web3_map = {}
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        futs = {pool.submit(fetch_bn_web3_dynamic, c['chain_id'], c['address']): i for i, c in enumerate(candidates)}
        for fut in concurrent.futures.as_completed(futs):
            idx = futs[fut]
            try:
                web3_map[idx] = fut.result() or {}
            except Exception:
                web3_map[idx] = {}

    matches = []
    w3_ok = 0
    gp_fb = 0
    for i, c in enumerate(candidates):
        d = web3_map.get(i) or {}
        raw_t10 = num(d.get('top10HoldersPercentage'))
        top10 = (raw_t10 / 100.0) if (raw_t10 is not None and 0.0 <= raw_t10 <= 100.0) else None
        top10_source = 'binance_web3'
        if top10 is not None:
            w3_ok += 1
        elif c['chain_id'] == '56':
            raw_gp = goplus(api, c['address'], DATA / 'goplus')
            top10 = cleaned_top10(raw_gp)
            top10_source = 'goplus'
            if top10 is not None:
                gp_fb += 1
            time.sleep(GOPLUS_DELAY)

        if top10 is None:
            continue

        oi = c['oi_notional']
        tk = tks_map.get(c['futures']) or {}
        pr = prs_map.get(c['futures']) or {}
        qv = tk.get('qv') or 0.0
        px = tk.get('price') or 0.0
        chg24h = tk.get('chg24h') or 0.0
        fr_cur = pr.get('fr') or 0.0
        market_cap = num(d.get('marketCap')) or 0.0
        liquidity = num(d.get('liquidity')) or 0.0
        bn_holding_pct = round((num(d.get('bnHoldingPercent')) or 0.0) / 100.0, 4)
        vol4h_net_bn = num(d.get('volume4hNetBinance')) or 0.0
        vol24h_net_bn = num(d.get('volume24hNetBinance')) or 0.0
        bn_avg_buy = num(d.get('bnAvgBuyPrice')) or 0.0
        oi_mc_ratio = round(oi / market_cap, 4) if market_cap > 0 else 0.0
        fi_h = fi_map.get(c['futures'], 8)
        demon_score = round(
            top10 * 50.0 + min(oi_mc_ratio, 3.0) * 20.0 + min(oi / 1e6, 50.0) * 0.5 + (15.0 if fi_h == 1 else 0.0),
            1,
        )

        if top10 >= 0.70 and ((oi >= min_oi and oi_mc_ratio >= 0.50) or (oi >= 20_000_000) or (oi >= 2_000_000 and fi_h == 1)):
            tier = 'S'
        elif top10 >= 0.70 and ((oi >= min_oi and oi_mc_ratio >= 0.25) or (oi >= 3_000_000 and oi_mc_ratio >= 1.00) or (oi >= 2_000_000 and oi_mc_ratio >= 1.50 and qv >= 2_000_000)):
            tier = 'A'
        elif (top10 >= 0.60 and oi >= pool_min_oi) or (top10 >= 0.40 and oi >= min_oi):
            tier = 'B'
        else:
            continue

        row = dict(c)
        row.update({
            'cleaned_top10': round(top10, 4),
            'tier': tier,
            'top10_source': top10_source,
            'bn_holding_pct': bn_holding_pct,
            'market_cap': round(market_cap, 2),
            'liquidity': round(liquidity, 2),
            'oi_mc_ratio': oi_mc_ratio,
            'funding_interval_h': fi_h,
            'vol4h_net_bn': round(vol4h_net_bn, 2),
            'vol24h_net_bn': round(vol24h_net_bn, 2),
            'bn_avg_buy': bn_avg_buy,
            'demon_score': demon_score,
            'vol24h_usdt': round(qv, 2),
            'chg24h_pct': round(chg24h, 2),
            'funding_rate': round(fr_cur, 6),
            '_px': px,
        })
        matches.append(row)

    print(f'阶段2(链上控盘): Web3命中 {w3_ok}/{len(candidates)}, GoPlus兜底 {gp_fb}', flush=True)

    # 拉取 S/A 及 Top B 14日区间，计算低位高挤压推荐分(rec_score)与标签(rec_tag)
    sa_rows = [r for r in matches if r['tier'] in ('S', 'A')]
    b_top = sorted([r for r in matches if r['tier'] == 'B'], key=lambda x: -x['demon_score'])[:10]
    enrich_targets = sa_rows + b_top

    def _kl14(r):
        futs = r['futures']
        px = r.get('_px') or 0.0
        try:
            kl = api.get(FUTURES + '/fapi/v1/klines', {'symbol': urllib.parse.quote(futs), 'interval': '1d', 'limit': 15})
            if isinstance(kl, list) and kl:
                lows = [num(k[3]) for k in kl if isinstance(k, list) and len(k) >= 5 and num(k[3]) and num(k[3]) > 0]
                highs = [num(k[2]) for k in kl if isinstance(k, list) and len(k) >= 5 and num(k[2]) and num(k[2]) > 0]
                if not px:
                    px = num(kl[-1][4]) or 0.0
                if lows and highs and px > 0:
                    return round(px / min(lows), 3), round(max(highs) / px, 3)
        except Exception:
            pass
        return None, None

    if enrich_targets:
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            fmap = {pool.submit(_kl14, r): r for r in enrich_targets}
            for fut in concurrent.futures.as_completed(fmap):
                r = fmap[fut]
                try:
                    lo_r, hi_r = fut.result()
                    if lo_r is not None:
                        r['from_lo14'] = lo_r
                        r['to_hi14'] = hi_r
                except Exception:
                    pass

    for r in matches:
        r.pop('_px', None)
        rec_score, rec_tag = compute_rec(r)
        r['rec_score'] = rec_score
        r['rec_tag'] = rec_tag

    tier_rank = {'S': 0, 'A': 1, 'B': 2}
    matches.sort(key=lambda r: (tier_rank.get(r['tier'], 9), -r['rec_score'], -r['oi_notional']))
    _finish_output(env, token, chat, matches, min_oi=min_oi, min_top10=0.40, v3=True)


def compute_rec(row):
    """综合控盘/挤压/低位弹性/流动性/逼空燃料生成推荐排序分与标签。"""
    t10 = row.get('cleaned_top10') or 0.0
    oimc = row.get('oi_mc_ratio') or 0.0
    oi = row.get('oi_notional') or 0.0
    qv = row.get('vol24h_usdt') or 0.0
    fi_h = row.get('funding_interval_h') or 8
    fr = row.get('funding_rate') or 0.0
    from_lo14 = row.get('from_lo14')
    lo_val = from_lo14 if (from_lo14 and from_lo14 > 0) else 1.5

    sc = t10 * 35.0 + min(oimc, 3.0) * 18.0 + min(oi / 1e6, 30.0) * 0.6
    if lo_val <= 1.35:
        sc += 25.0
        tag = '低位蓄势'
    elif lo_val <= 1.80:
        sc += 12.0
        tag = '中继蓄势'
    elif lo_val <= 3.00:
        tag = '趋势活跃'
    else:
        sc -= 12.0
        tag = '高位强妖'

    if qv >= 10_000_000:
        sc += 12.0
    elif qv >= 3_000_000:
        sc += 6.0
    elif qv < 1_000_000:
        sc -= 8.0

    if fi_h == 1:
        sc += 14.0
        tag = '高位逼空' if lo_val > 2.5 else '1h逼空'
    if fr <= -0.0003:
        sc += 10.0

    return round(sc, 1), tag


def _finish_output(env, token, chat, matches, min_oi, min_top10, v3=True):
    cur = {r['symbol']: r for r in matches}
    prev = {}
    if SNAPSHOT.exists():
        try:
            prev = {x['symbol']: x for x in json.loads(SNAPSHOT.read_text(encoding='utf-8'))}
        except Exception:
            prev = {}
    DATA.mkdir(parents=True, exist_ok=True)
    SNAPSHOT.write_text(json.dumps(matches, ensure_ascii=False, indent=2))

    header = f'妖币候选 @ {time.strftime("%m-%d %H:%M UTC", time.gmtime())}'
    if v3:
        cond = '条件(v3全链): Alpha+合约+未上现货, 币安链上控盘+OI/MC挤压+1h费率\n分级: S(主监控) / A(强观察) / B(5m盘中蓄势池)'
    else:
        cond = (f'条件: Alpha+合约+未上现货, 持仓≥{min_oi/1e6:.0f}M, 清洗Top10≥{min_top10*100:.0f}%\n'
                '分级: S(≥60%)触发启动/回撤信号, A(50-60%)观察, B(40-50%)仅记录')

    sa = [r for r in matches if r.get('tier') in ('S', 'A')]
    n_s = sum(1 for r in matches if r.get('tier') == 'S')
    n_a = sum(1 for r in matches if r.get('tier') == 'A')
    n_b = sum(1 for r in matches if r.get('tier') == 'B')
    if sa:
        body_lines = [header, cond,
                      f'完整清单: {len(matches)}个候选, 筛出 S={n_s}/A={n_a}/B={n_b}']
        if v3:
            medals = ('🥇', '🥈', '🥉', '4.', '5.')
            rec_sa = sorted(sa, key=lambda r: (-r.get('rec_score', r.get('demon_score', 0)), -r['oi_notional']))
            body_lines.append('🔥 今日重点推荐排序(低位高挤压优先):')
            for idx, r in enumerate(rec_sa[:5]):
                lo_s = f"{r['from_lo14']:.2f}x" if r.get('from_lo14') else '?'
                body_lines.append(
                    f"{medals[idx]} [{r.get('tier','?')}/{r.get('rec_tag','')}] {r['symbol']}  "
                    f"控盘{r['cleaned_top10']*100:.0f}%  OI/MC {r.get('oi_mc_ratio',0)*100:.0f}%  "
                    f"距14d低{lo_s}  量{r.get('vol24h_usdt',0)/1e6:.1f}M"
                )
            body_lines.append('全档名单(按档位+推荐分):')
        else:
            body_lines.append('妖币候选排序(按档位+妖币分):')
        show = sa[:15] if v3 else sa
        for i, r in enumerate(show, 1):
            if v3:
                tag_1h = ' [1h费率]' if r.get('funding_interval_h') == 1 else ''
                body_lines.append(
                    f"{i}. [{r.get('tier','?')}] {r['symbol']}({r.get('rec_tag','')})  控盘{r['cleaned_top10']*100:.1f}%  "
                    f"OI {r['oi_notional']/1e6:.1f}M  OI/MC {r.get('oi_mc_ratio',0)*100:.0f}%{tag_1h}"
                )
            else:
                body_lines.append(
                    f"{i}. [{r.get('tier','?')}] {r['symbol']}  清洗Top10 {r['cleaned_top10']*100:.1f}%  持仓 {r['oi_notional']/1e6:.1f}M"
                )
        if v3 and len(sa) > 15:
            body_lines.append(f'(其余 {len(sa)-15} 个 A 级略)')
        if n_b:
            if v3:
                body_lines.append(f'(B级盘中蓄势监控池 {n_b} 个，触发点火实时推送)')
            else:
                b_only = [r for r in matches if r.get('tier') == 'B']
                body_lines.append(f"(仅记录不推送的B级 {n_b} 个: {', '.join(x['symbol'] for x in b_only)})")
    else:
        body_lines = [header, cond, '当前无 S/A 级命中']
    full = '\n'.join(body_lines)
    print(full)

    state = {}
    if STATE.exists():
        try:
            state = json.loads(STATE.read_text(encoding='utf-8'))
        except Exception:
            state = {}
    last_notify = state.get('last_notify', 0)

    if v3:
        prev_s = {s: x for s, x in prev.items() if x.get('tier') == 'S'}
        cur_s = {s: x for s, x in cur.items() if x.get('tier') == 'S'}
        new = [s for s in cur_s if s not in prev_s]
        gone = [s for s in prev_s if s not in cur_s]
        changed = bool(new or gone) and bool(prev_s)
        cur_label = '当前S级: ' + ', '.join(
            f"{r['symbol']}({r['cleaned_top10']*100:.0f}%)" for r in matches if r.get('tier') == 'S'
        ) if cur_s else '当前无S级命中'
    else:
        new = [s for s in cur if s not in prev]
        gone = [s for s in prev if s not in cur]
        changed = bool(new or gone) and bool(prev)
        cur_label = '当前命中: ' + ', '.join(f"{r['symbol']}({r['cleaned_top10']*100:.0f}%)" for r in matches) if matches else '当前无命中'

    if changed:
        diff = []
        if new:
            diff.append(('新增S级: ' if v3 else '新增: ') + ', '.join(f"{cur[s]['symbol']}({cur[s]['cleaned_top10']*100:.0f}%)" for s in sorted(new)))
        if gone:
            diff.append(('退出S级: ' if v3 else '退出: ') + ', '.join(sorted(gone)))
        msg = header + '\n' + '\n'.join(diff) + '\n\n' + cur_label
        if token and chat:
            try:
                telegram_send(token, chat, msg)
                print('telegram: sent')
            except Exception as e:
                print('telegram send failed:', str(e)[:120])
        try:
            if dingtalk_send(env, msg):
                print('dingtalk: sent')
        except Exception as e:
            print('dingtalk send failed:', str(e)[:120])
        state['last_notify'] = time.time()
    elif not prev and matches:
        if token and chat:
            try:
                telegram_send(token, chat, full)
                print('telegram: sent (首次)')
            except Exception as e:
                print('telegram send failed:', str(e)[:120])
        try:
            dingtalk_send(env, full)
            print('dingtalk: sent (首次)')
        except Exception as e:
            print('dingtalk send failed:', str(e)[:120])
        state['last_notify'] = time.time()
    elif time.time() - last_notify >= HEARTBEAT_SECONDS:
        if token and chat:
            try:
                telegram_send(token, chat, header + '\n监控正常, 今日无妖币候选。')
                print('telegram: heartbeat sent')
            except Exception as e:
                print('telegram heartbeat failed:', str(e)[:120])
        state['last_notify'] = time.time()
    else:
        rank_every = num(env.get('DEMON_RANK_EVERY_SECONDS', str(HEARTBEAT_SECONDS))) or HEARTBEAT_SECONDS
        if time.time() - state.get('last_rank_notify', 0) >= rank_every:
            body = full if sa else (header + '\n监控正常, 当前无妖币候选。')
            if token and chat:
                try:
                    telegram_send(token, chat, body)
                    print('telegram: ranking sent')
                except Exception as e:
                    print('telegram ranking failed:', str(e)[:120])
            try:
                dingtalk_send(env, body)
                print('dingtalk: ranking sent')
            except Exception as e:
                print('dingtalk ranking failed:', str(e)[:120])
            state['last_rank_notify'] = time.time()
        else:
            print('无变化, 静默(不推送)')

    STATE.write_text(json.dumps(state))


def main():
    global RUN_UTC
    RUN_UTC = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
    env = load_env()
    token = secret(env, 'TELEGRAM_BOT_TOKEN')
    chat = secret(env, 'TELEGRAM_CHAT_ID')
    v3_enabled = env.get('DEMON_V3_ENABLED', '1').strip() != '0'
    if v3_enabled:
        _v3_main(env, token, chat)
    else:
        _legacy_main(env, token, chat)


if __name__ == '__main__':
    main()
