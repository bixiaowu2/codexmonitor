#!/usr/bin/env python3
"""币安广场发帖(官方 OpenAPI)。

复用雷达数据组装"妖币观察池"/"每日复盘", 配图后经官方 square-post skill 发布。
官方接口每日上限 100 帖, 全自动无需人工, 零封号风险。
用法:
  square_publish.py --scan     发"妖币观察池"(图文)
  square_publish.py --review   发"每日复盘"(图文)
  square_publish.py --text "…" 发纯文字
  square_publish.py --test     发测试帖
"""
from __future__ import annotations
import datetime, json, os, subprocess, sys, time, argparse
from pathlib import Path

DATA = Path('/var/lib/demon-radar')
CHARTS = Path('/var/lib/x-publisher/charts')
SKILL = Path('/opt/square-post')
BUN = '/home/ubuntu/.bun/bin/bun'
KEYFILE = Path('/etc/square-post.env')




def _oi(m):
    """baseline.json 的字段名中途从 `oi` 改成了 `oi_notional`, 旧文件仍是 `oi`。
    两处 review 只读 `oi_notional` → 旧 baseline 全读到 0 → 复盘永远"无可发内容"。
    这里兼容两种名字。"""
    return m.get('oi_notional') or m.get('oi') or 0

def api_key():
    k = os.environ.get('BINANCE_SQUARE_OPENAPI_KEY', '').strip()
    if k:
        return k
    if KEYFILE.exists():
        for line in KEYFILE.read_text(encoding='utf-8').splitlines():
            if line.startswith('BINANCE_SQUARE_OPENAPI_KEY='):
                return line.split('=', 1)[1].strip()
    return ''


def run_script(script, args, timeout=180):
    env = dict(os.environ)
    env['BINANCE_SQUARE_OPENAPI_KEY'] = api_key()
    r = subprocess.run([BUN, str(SKILL / 'scripts' / script)] + args,
                       cwd=str(SKILL), capture_output=True, text=True,
                       timeout=timeout, env=env)
    return r.returncode, (r.stdout or '') + (r.stderr or '')


def _relay_square(text, kind='帖子'):
    """广场发帖成功后，同步到群（内容 bot）。失败不影响主流程。"""
    try:
        import sys as _s
        _s.path.insert(0, '/opt/content-push')
        import relay
        body = f'📮 [广场] 已自动发布 · {kind}\n\n' + text[:900]
        relay.send(body)
        print('  已同步到群')
    except Exception as e:
        print(f'  同步到群失败: {str(e)[:80]}')


def _relay_fail(kind, out):
    """发布失败必须吵。

    2026-10-19 广场复盘图片上传超时, post_image 只 print 一下就退出 0,
    systemd 报 success —— 帖子根本没发出去, 没人知道。
    """
    try:
        import sys as _s
        _s.path.insert(0, '/opt/content-push')
        import relay
        relay.send(f'⚠️ [广场] 发布失败 · {kind}\n\n{(out or "")[:700]}\n\n'
                   '这条**没发出去**, 需要手动补发或重跑。')
        print('  已推失败告警')
    except Exception as e:
        print(f'  失败告警也发不出去: {str(e)[:80]}')


# 广场发帖台账 —— 两路（服务器脚本 + 总指挥保管箱通道）共用，发前先读、发后即记。
# 2026-10-25 总指挥裁定：square-scan 每天发的观察池图帖必须登记，
# 否则另一路看不到，看起来像撞车。
LEDGER = Path('/var/lib/content-queue/video-requests/chat/square-log.md')
_CST = datetime.timezone(datetime.timedelta(hours=8))


def _extract_post_id(out):
    import re as _re
    m = _re.search(r'id[=:\s]+([0-9]{10,})', out or '', _re.I)
    return m.group(1) if m else '?'


def _log_ledger(kind, out, note=''):
    """发成功后登记台账。失败不记 —— 记了却没发出去比不记更糟。"""
    pid = _extract_post_id(out)
    now = datetime.datetime.now(_CST).strftime('%Y-%m-%d %H:%M')
    line = (f'{now} CST | 服务器脚本(square_publish --{kind}) | {note} | '
            f'id={pid} | 活动贴：否\n')
    try:
        with LEDGER.open('a', encoding='utf-8') as f:
            f.write(line)
        print(f'  已登记台账: id={pid}')
    except Exception as e:
        # 登记失败不能影响发帖本身，但必须吵 —— 不然后面查重会漏
        print(f'  ⚠️ 台账登记失败({type(e).__name__}) —— 请手动补记 id={pid}')


def _sc_mod():
    """加载合规闸门模块。"""
    if '/opt/alpha-radar' not in sys.path:
        sys.path.insert(0, '/opt/alpha-radar')
    import square_compliance
    return square_compliance


def _compliance_gate(text, images=None, kind='post', symbol='', signal_kind='', do_quota=True):
    sc = _sc_mod()
    if not sc.is_strict():
        return True, []
    ok, reasons = sc.validate_post(text, images=images, kind=kind)
    if do_quota:
        q_ok, q_reason = sc.check_quota(kind=kind, symbol=symbol, signal_kind=signal_kind)
        if not q_ok:
            reasons.append(q_reason)
            ok = False
    if not ok:
        print(f'[COMPLIANCE SKIP · {kind}] {"; ".join(reasons)}')
        sc.log_skipped(kind, reasons, text)
    return ok, reasons


def _publish_checked(script, args, text, images=None, kind='post',
                     symbol='', signal_kind='', label='帖子'):
    ok, reasons = _compliance_gate(
        text, images=images, kind=kind, symbol=symbol, signal_kind=signal_kind, do_quota=True
    )
    if not ok:
        return 0, 'SKIPPED: ' + '; '.join(reasons)
    import post_style as _ps
    for _w in _ps.audit(text, platform='square'):
        print(f'[风格告警·square] {_w}')
    code, out = run_script(script, args)
    if 'Success' in (out or ''):
        pid = _extract_post_id(out)
        try:
            _sc_mod().record_posted(kind=kind, symbol=symbol, signal_kind=signal_kind, post_id=pid)
        except Exception:
            pass
        _relay_square(text, label)
    else:
        _relay_fail(label, out)
    return code, out


def post_text(text, title=None, kind='post', symbol='', signal_kind=''):
    args = ['--text', text]
    if title:
        args += ['--title', title]
    return _publish_checked(
        'post-text.mjs', args, text, images=None,
        kind=kind, symbol=symbol, signal_kind=signal_kind, label='帖子'
    )


def post_image(text, images, kind='post', symbol='', signal_kind=''):
    return _publish_checked(
        'post-image.mjs', ['--text', text, '--images', ','.join(images)],
        text, images=images, kind=kind, symbol=symbol, signal_kind=signal_kind, label='图文帖'
    )


def cashtag(symbol):
    """币安广场 cashtag: $SYMBOL(大写标准格式)。

    规则(宁缺毋滥——错误的 cashtag 比没有更糟, 会指向不存在的币):
      - 非 ASCII(中文/韩文/emoji/Cyrillic 混写) 无法成 cashtag → 原样返回
      - 含空格/连字符等非字母数字 → 原样返回(不做清洗! 清洗会造出别的符号)
      - 纯数字 → 原样返回
      - 合法: 纯字母数字且含字母, 长度 1-15 → 统一大写, 加 $
    """
    sym = str(symbol or '').strip()
    if not sym or not sym.isascii():
        return sym
    if not sym.isalnum():
        return sym
    if not any(c.isalpha() for c in sym):
        return sym
    if len(sym) > 15:
        return sym
    return '$' + sym.upper()


_ALPHA_CA = None


def alpha_contracts():
    """币安 Alpha 代币的合约地址集合(缓存 1 次/进程)。

    为什么需要: 聪明钱/链上信号的 ticker 是 **DEX 代币**, 不是币安上币符号。
    直接加 $ 会让 `$DOGE` 指向币安上的**狗狗币** —— 同名但完全不同的币。
    错误的 cashtag 比没有更糟(会误导读者去点错币), 所以必须用**合约地址**核对:
    只有该 DEX 代币的合约地址确实出现在币安 Alpha 名录里, 才认为它是同一个币、才加 $。
    """
    global _ALPHA_CA
    if _ALPHA_CA is not None:
        return _ALPHA_CA
    out = set()
    try:
        import sys as _sys
        _sys.path.insert(0, '/opt/alpha-radar')
        from radar import PublicAPI, TOKENS
        from binance_official import token_list
        api = PublicAPI('/var/lib/demon-radar/bnsym-cache', ttl=1800)
        tokens, _ = token_list(api.data(TOKENS, {}))
        for t in tokens:
            ca = str(t.get('contractAddress') or '').strip().lower()
            if ca:
                out.add(ca)
    except Exception:
        pass
    _ALPHA_CA = out
    return out


def safe_cashtag(symbol, contract=None, futures_sym=None):
    """内容挖矿硬核对：必须在币安现货/合约真实 TRADING，且经合约地址或合约交易对确认归属才加 $。"""
    raw = str(symbol or '').strip()
    tag = cashtag(raw)
    if not tag.startswith('$'):
        return raw
    sc = _sc_mod()
    bases = sc.binance_tradable_bases()
    sym_u = tag[1:]
    if not bases or sym_u not in bases or sym_u in sc.STABLE_ONLY_TAGS:
        return raw
    ca = str(contract or '').strip().lower()
    if ca and ca in alpha_contracts():
        return tag
    fut = str(futures_sym or '').strip().upper()
    if fut and fut.endswith('USDT'):
        return tag
    return raw


def _inline_square_topic(text, topic='#BinanceAlpha'):
    """币安广场话题解析铁则（见 CAMPAIGN.md 2026-10-22 实证）：
    单独吊在文末的纯 #话题 行不会解析（仅显示黑字）；嵌在首行行内且后跟文字才会变黄进入话题流。
    """
    import re as _re
    cleaned = []
    for line in str(text or '').splitlines():
        s = line.strip()
        words = [w for w in s.split() if w]
        if words and all(w.startswith(('#', '＃')) for w in words):
            continue
        cleaned.append(line)
    body = _re.sub(r'\n{3,}', '\n\n', '\n'.join(cleaned)).strip()
    if not body:
        return body
    lines = body.splitlines()
    for i, ln in enumerate(lines):
        if ln.strip():
            if not ln.lstrip().startswith(topic):
                lines[i] = f'{topic} {ln.lstrip()}'
            break
    return '\n'.join(lines)


def _pv_mod():
    """加载变体池。square_publish 不一定从 /opt/alpha-radar 启动，显式补路径。"""
    import sys as _s
    if '/opt/alpha-radar' not in _s.path:
        _s.path.insert(0, '/opt/alpha-radar')
    import post_variants
    return post_variants


def compose_scan():
    """观察池: 文字 + 集中度/持仓图。风格见 post_style。"""
    import post_style as ps
    try:
        m = json.loads((DATA / 'matches.json').read_text())
    except Exception:
        return None, []
    sa = [x for x in m if x.get('tier') in ('S', 'A')]
    if not sa:
        return None, []
    try:
        import sys
        sys.path.insert(0, '/opt/alpha-radar')
        import x_chart
        chart = x_chart.chart_scan(watermark=x_chart.SQUARE_WATERMARK)
    except Exception:
        chart = None
    sa.sort(key=lambda x: (-x.get('rec_score', x.get('demon_score', 0)), -x.get('oi_notional', 0)))
    picks = sa[:8]
    _pv = _pv_mod()
    _cands = [
        safe_cashtag(str(x['symbol']), x.get('address'), futures_sym=x.get('futures'))
        for x in picks
    ]
    _valid_idxs = [i for i, c in enumerate(_cands) if c.startswith('$')]
    if not _valid_idxs:
        return None, []
    # 2+1 内容挖矿黄金分配：前2名给推荐度最高标的，第3名给剩余里 OI 最高的热门活跃合约币
    _chosen = set(_valid_idxs[:2])
    _rest_idxs = [i for i in _valid_idxs if i not in _chosen]
    if _rest_idxs:
        _top_oi_idx = max(_rest_idxs, key=lambda i: _oi(picks[i]))
        _chosen.add(_top_oi_idx)
    _tags_used = len(_chosen)
    _p = []
    for i, x in enumerate(picks):
        _sym_disp = _cands[i] if i in _chosen else str(x['symbol'])
        _p.append({
            'symbol': _sym_disp,
            'conc': x['cleaned_top10'] * 100,
            'oi': x['oi_notional'] / 1e6,
            'tag': x.get('rec_tag', ''),
            'oimc': round((x.get('oi_mc_ratio') or 0) * 100),
            'lo14': x.get('from_lo14'),
        })
    _spread = ((max(x['conc'] for x in _p) - min(x['conc'] for x in _p)) / 100) if len(_p) > 1 else 0.0
    _vid = _pv.pick('square_scan', n=len(_p), spread=_spread)
    head, items, tail = _pv.alpha_pool(_vid, _p)
    print(f"  [变体] 广场观察池 -> V{_vid} (n={len(_p)}, tags={_tags_used}, spread={_spread:.2f})")
    tail += ("\n\n评论区留你想查控盘度的币，明早优先过雷达\n"
             "点关注追 11:00 观察池 + 21:00 复盘\n"
             "数据筛选，不构成投资建议。")
    text = _inline_square_topic(ps.compose(head, items, tail, limit=2000), '#BinanceAlpha')
    imgs = [str(chart)] if chart and Path(chart).exists() else []
    return text, imgs


def _ignition_track_summary():
    """当近30日盘中信号样本充足(>=5)且有有效命中时，输出客观实盘战绩统计，增强复访信任与关注转化。"""
    try:
        d = json.loads((DATA / 'ignition_review.json').read_text(encoding='utf-8'))
        ov = d.get('overall') or {}
        n = int(ov.get('n') or 0)
        hit = int(ov.get('hit_1_25x') or 0)
        if n < 5 or hit <= 0:
            return ''
        rate = hit / n * 100
        return f"📊 近30日盘中异动实盘记录\n共触发 {n} 次，最高涨超25%占 {rate:.0f}%"
    except Exception:
        return ''


def compose_review():
    """复盘: 文字 + 持仓变化图。风格见 post_style。"""
    import post_style as ps
    try:
        b = json.loads((DATA / 'baseline.json').read_text())
    except Exception:
        return None, []
    import oi_now
    ups, downs = oi_now.review_moves(b.get('matches', []))
    if not ups and not downs:
        return None, []
    try:
        cur = json.loads((DATA / 'matches.json').read_text())
    except Exception:
        cur = []
    _meta = {m['symbol']: m for m in cur if m.get('symbol')}
    try:
        import sys
        sys.path.insert(0, '/opt/alpha-radar')
        import x_chart
        chart = x_chart.chart_review(watermark=x_chart.SQUARE_WATERMARK)
    except Exception:
        chart = None
    used = 0
    _order = []
    for _k in range(max(len(ups), len(downs))):
        if _k < len(ups):
            _order.append(('u', _k))
        if _k < len(downs):
            _order.append(('d', _k))
    _tagged = {'u': {}, 'd': {}}
    for _side, _i in _order:
        _row = ups[_i] if _side == 'u' else downs[_i]
        _info = _meta.get(_row[0], {})
        _tag = safe_cashtag(_row[0], _row[4] or _info.get('address'), futures_sym=_info.get('futures'))
        if _tag.startswith('$') and used < 3:
            used += 1
            _tagged[_side][_i] = _tag
    _u4 = [(_tagged['u'].get(i) or r[0], r[1], r[2], r[3]) for i, r in enumerate(ups)]
    _d4 = [(_tagged['d'].get(i) or r[0], r[1], r[2], r[3]) for i, r in enumerate(downs)]
    _pv = _pv_mod()
    _vid, head, items, tail = _pv.alpha_review(_u4, _d4)
    print(f"  [变体] 广场复盘 -> V{_vid} (加仓{len(ups)} 撤退{len(downs)} tags={used})")
    if cur:
        cur_top = [x for x in cur if x.get('tier') in ('S', 'A')] or list(cur)
        cur_top.sort(key=lambda x: (-x.get('rec_score', x.get('demon_score', 0)), -_oi(x)))
        pool = ["📌 当前观察池(TOP8)"]
        for m in cur_top[:8]:
            cand = safe_cashtag(m['symbol'], m.get('address'), futures_sym=m.get('futures'))
            if cand.startswith('$'):
                if used >= 3:
                    cand = m['symbol']
                else:
                    used += 1
            ct = m.get('cleaned_top10')
            ct_s = f"  控盘 {ct*100:.0f}%" if ct else ''
            pool.append(f"{cand}  持仓 {_oi(m)/1e6:.1f}M USDT{ct_s}")
        items.append('\n'.join(pool))
    if used == 0:
        return None, []
    _ig_sum = _ignition_track_summary()
    if _ig_sum:
        items.append(_ig_sum)
    tail += ("\n\n带 $ 可看实时盘口，留币名明早帮查。\n"
             "点关注追每日 11:00 观察池与盘中异动。\n"
             "数据筛选，不构成投资建议。")
    text = _inline_square_topic(ps.compose(head, items, tail, limit=2000), '#BinanceAlpha')
    imgs = [str(chart)] if chart and Path(chart).exists() else []
    return text, imgs


SIGNAL_STATE = Path('/var/lib/demon-radar/square_posted.json')
SIGNAL_QUEUE = Path('/var/lib/demon-radar/square_queue.jsonl')

SIGNAL_TITLE = {
    '启动': '🚀 启动信号',
    '回撤': '⚠️ 回撤预警',
    '止盈1': '💰 第一档止盈',
    '止盈2': '💰 第二档止盈',
    '持仓': '📈 持仓异动',
    '抢筹共振': '🔥 抢筹共振点火',
    '放量突破': '🚀 放量破14日新高',
    '逼空点火': '⚡ 逼空燃料点火',
    '链上净买': '🐋 币安链上净买',
}


def _num(v):
    """安全转 float；拿不到就返回 None。"""
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _signal_body(ev, tag):
    """按信号类型生成结构化文案。

    优先用事件里的结构化字段；字段缺失(旧事件)返回 None, 由调用方退回原行为。
    风格依据 post_style: 首行钩子 / 第一人称 / 具体数字 / 结尾开放循环。
    """
    kind = ev.get('kind', '')

    if kind == '启动':
        rate = _num(ev.get('rate'))
        if rate is None:
            return None
        return (
            f"{tag} 资金费率刚转负 {rate * 100:.2f}%\n"
            "\n"
            "空头开始付钱给多头。\n"
            "\n"
            "我盯的 Alpha 池里\n"
            "这是最新一个转负的\n"
            "\n"
            "费率转负不等于马上涨\n"
            "它说明多空分歧在加大\n"
            "\n"
            "这种时候你会上车吗？👇"
        )

    if kind == '回撤':
        peak = _num(ev.get('peak'))
        last = _num(ev.get('last'))
        dd = _num(ev.get('drop_pct'))
        if peak is None or last is None or dd is None:
            return None
        return (
            f"{tag} 三天从 {peak:.6g} 到 {last:.6g}\n"
            f"回撤 {dd * 100:.1f}%\n"
            "\n"
            "这个速度不是回调\n"
            "是杠杆在连环爆\n"
            "\n"
            "我盯的池子里\n"
            "它是跌得最快的一个\n"
            "\n"
            "快跌之后通常两种走法：\n"
            "横盘消化，或者继续瀑布\n"
            "\n"
            "区别在今晚的成交量\n"
            "你怎么看？👇"
        )

    if kind in ('止盈1', '止盈2'):
        mult = _num(ev.get('mult'))
        price = _num(ev.get('price'))
        if mult is None:
            return None
        tier = '第一档' if kind == '止盈1' else '第二档'
        px = f"现价 {price:.6g}\n" if price is not None else ''
        return (
            f"{tag} 较基准价已经 {mult:.1f}x\n"
            f"{px}"
            "\n"
            f"我的{tier}止盈信号触发了\n"
            "\n"
            "翻倍之后最容易犯的错\n"
            "是舍不得卖\n"
            "\n"
            "分批止盈是纪律\n"
            "不是判断 ——\n"
            "\n"
            "你会怎么处理这一档？👇"
        )

    if kind == '持仓':
        oi = _num(ev.get('oi'))
        prev = _num(ev.get('prev'))
        if oi is None or not prev:
            return None
        return (
            f"{tag} 合约持仓 {oi / 1e6:.1f}M\n"
            f"较前期 {prev / 1e6:.1f}M 增 {oi / prev - 1:+.1%}\n"
            "\n"
            "钱在往这个币里加。\n"
            "\n"
            "我看的是持仓增速\n"
            "不是价格\n"
            "\n"
            "持仓先动，价格后动 ——\n"
            "\n"
            "你盯过这个信号吗？👇"
        )

    if kind == '抢筹共振':
        oi = _num(ev.get('oi'))
        oi_chg = _num(ev.get('oi_chg'))
        vr = _num(ev.get('vol_ratio'))
        t10 = _num(ev.get('top10'))
        if oi is None or oi_chg is None or vr is None:
            return None
        t10_line = f"大户控盘 {t10 * 100:.0f}%\n" if t10 is not None else ''
        return (
            f"{tag} 持仓暴增 {oi_chg * 100:+.0f}%\n"
            f"成交放量 {vr:.1f}x\n"
            "\n"
            f"合约持仓已到 {oi / 1e6:.1f}M\n"
            f"{t10_line}"
            "\n"
            "我盯的信号里\n"
            "放量抢筹最容易起主升\n"
            "\n"
            "这波启动你会跟进吗？👇"
        )

    if kind == '放量突破':
        chg = _num(ev.get('chg24h'))
        vr = _num(ev.get('vol_ratio'))
        t10 = _num(ev.get('top10'))
        if chg is None or vr is None:
            return None
        t10_line = f"筹码控盘 {t10 * 100:.0f}%\n" if t10 is not None else ''
        return (
            f"{tag} 放量 {vr:.1f}x\n"
            "刚破 14 日新高\n"
            "\n"
            f"24h 涨幅 {chg:+.1f}%\n"
            f"{t10_line}"
            "\n"
            "我盯的高控盘池子里\n"
            "破前高往往不回头\n"
            "\n"
            "这根突破能走多远？👇"
        )

    if kind == '逼空点火':
        fr = _num(ev.get('fr'))
        fi_h = ev.get('fi_h') or 8
        oi = _num(ev.get('oi'))
        if fr is None or oi is None:
            return None
        fi_line = "费率已缩成 1h 结算\n" if int(fi_h) == 1 else f"合约持仓 {oi / 1e6:.1f}M\n"
        return (
            f"{tag} 费率 {fr * 100:+.3f}%\n"
            "正在逼空点火\n"
            "\n"
            f"{fi_line}"
            "\n"
            "我盯的是空头燃料\n"
            "高控盘遇负费率最猛\n"
            "\n"
            "空头扛得住这波吗？👇"
        )

    if kind == '链上净买':
        net4h = _num(ev.get('net4h'))
        oi = _num(ev.get('oi'))
        if net4h is None or oi is None:
            return None
        net_s = f"+{net4h / 1e6:.2f}M" if net4h >= 1e6 else f"+{net4h / 1e3:.0f}K"
        return (
            f"{tag} 4h 链上净买 {net_s}U\n"
            "币安买盘已站上成本\n"
            "\n"
            f"合约持仓 {oi / 1e6:.1f}M\n"
            "\n"
            "我实测过 Alpha 资金流\n"
            "链上先买往往合约后跟\n"
            "\n"
            "这次聪明钱押对了吗？👇"
        )

    return None


SIGNAL_CHART_META = {
    '启动': ('启动信号触发', '启动 ≠ 上涨，只说明资金费率转负'),
    '回撤': ('回撤预警', '短线回撤仅作风险观察，不构成投资建议'),
    '止盈1': ('第一档止盈', '分批纪律信号 · 数据筛选不构成投资建议'),
    '止盈2': ('第二档止盈', '分批纪律信号 · 数据筛选不构成投资建议'),
    '持仓': ('持仓异动', '合约持仓增速信号 · 数据筛选不构成投资建议'),
    '抢筹共振': ('抢筹共振点火', '高控盘量仓共振 · 数据筛选不构成投资建议'),
    '放量突破': ('放量破14日新高', '量价突破信号 · 数据筛选不构成投资建议'),
    '逼空点火': ('逼空燃料点火', '负费率挤压观察 · 数据筛选不构成投资建议'),
    '链上净买': ('币安链上净买', '链上净买流观察 · 数据筛选不构成投资建议'),
}


def compose_signal(ev):
    """把 demon-track 的信号事件转成广场帖(带 cashtag + 走势图)。"""
    kind = ev.get('kind', '其他')
    sym = ev.get('symbol', '')
    futs = ev.get('futures', sym + 'USDT')
    tag = safe_cashtag(sym, ev.get('address'), futures_sym=futs)
    if not tag.startswith('$'):
        return None, []

    body = _signal_body(ev, tag)
    if body is None:
        title = SIGNAL_TITLE.get(kind, '📊 雷达信号')
        raw = str(ev.get('text', ''))
        old = raw.split('\n', 1)[1].strip() if '\n' in raw else raw
        body = f'{title} · {tag}\n{old}'

    lines = [
        body,
        '',
        '点上方 $ 看实时盘口与费率，\n点关注接收盘中异动与每日观察池。\n数据筛选，不构成投资建议。',
    ]
    text = _inline_square_topic('\n\n'.join(x for x in lines if x), '#BinanceAlpha')
    chart = None
    try:
        import sys
        sys.path.insert(0, '/opt/alpha-radar')
        import x_chart
        tsuf, foot = SIGNAL_CHART_META.get(kind, ('雷达信号', '数据筛选，不构成投资建议'))
        chart = x_chart.chart_signal(
            sym, futs,
            watermark=x_chart.SQUARE_WATERMARK,
            footer=foot,
            title_suffix=tsuf,
        )
    except Exception:
        chart = None
    imgs = [str(chart)] if chart and Path(chart).exists() else []
    return text, imgs


def post_signals(max_posts=3, dry_run=False):
    """消费信号队列, 每次最多发 max_posts 条（受日配额与冷却硬约束）。"""
    if not SIGNAL_QUEUE.exists():
        print('无信号队列')
        return
    try:
        posted = set(json.loads(SIGNAL_STATE.read_text())) if SIGNAL_STATE.exists() else set()
    except Exception:
        posted = set()
    events = []
    for line in SIGNAL_QUEUE.read_text(encoding='utf-8').splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except Exception:
            continue
        key = f"{ev.get('kind')}:{ev.get('symbol')}:{int(ev.get('ts', 0))}"
        if key in posted:
            continue
        events.append((key, ev))
    if not events:
        print('无新信号')
        return
    sc = _sc_mod()
    _SIGNAL_PRIORITY = {
        '抢筹共振': 3, '逼空点火': 3, '放量突破': 3, '链上净买': 3,
        '启动': 2, '止盈1': 2, '止盈2': 2, '持仓': 2,
        '回撤': 1,
    }
    events.sort(
        key=lambda item: (
            -_SIGNAL_PRIORITY.get(str(item[1].get('kind', '')), 1),
            -float(item[1].get('oi') or 0.0),
            -float(item[1].get('ts') or 0.0),
        )
    )
    events = events[:max_posts]
    sent = 0
    for key, ev in events:
        kind = str(ev.get('kind', ''))
        sym = str(ev.get('symbol', ''))
        if sc.is_strict():
            q_ok, q_reason = sc.check_quota(kind='signal', symbol=sym, signal_kind=kind)
            if not q_ok:
                print(f'[COMPLIANCE SKIP · signal] {kind} {sym}: {q_reason}')
                if not dry_run:
                    sc.log_skipped('signal', [q_reason], ev.get('text', ''))
                    posted.add(key)
                continue
        text, imgs = compose_signal(ev)
        if not text:
            print(f'[COMPLIANCE SKIP · signal] {kind} {sym}: 无法生成有效挖矿$cashtag')
            if not dry_run:
                sc.log_skipped('signal', ['无法生成有效挖矿$cashtag'], ev.get('text', ''))
                posted.add(key)
            continue
        if dry_run:
            ok, reasons = sc.validate_post(text, images=imgs, kind='signal')
            print(f'[DRY-RUN] signal {kind} {sym}: validate={"PASS" if ok else "BLOCK"} reasons={reasons} imgs={imgs}')
            print(text)
            continue
        if imgs:
            code, out = post_image(text, imgs, kind='signal', symbol=sym, signal_kind=kind)
        else:
            code, out = post_text(text, kind='signal', symbol=sym, signal_kind=kind)
        if 'Success' in (out or ''):
            posted.add(key)
            sent += 1
            _log_ledger('signal', out, f'{kind} {sym}')
            print(f"[OK] {kind} {sym}")
        elif str(out or '').startswith('SKIPPED:'):
            posted.add(key)
            print(f"[SKIP] {kind} {sym}: {out}")
        else:
            print(f"[FAIL] {kind} {sym}: {(out or '').strip()[:150]}")
            break
    if not dry_run:
        SIGNAL_STATE.write_text(json.dumps(sorted(posted), ensure_ascii=False))
        print(f'本轮发送 {sent} 条信号帖')


STOCK_TAG = 'Tokenized Stocks Launch Platform'
_STOCK_CA = None


def _is_tokenized_stock(row):
    """代币化美股 —— 加密栏目里不该出现（读者要的是币，不是股票）。"""
    return STOCK_TAG in (row.get('tokenTag') or {})


def tokenized_stock_contracts():
    """代币化美股的合约地址集合（缓存 1 次/进程）。

    为什么需要：`smart_live` 用的链上成交流水接口**不带 tag**，没法直接判，
    只能拿 trading-signal 里带 tag 的那批合约地址来对。
    （覆盖不到「当前没被信号跟踪」的股票币，但比完全不筛强。）
    """
    global _STOCK_CA
    if _STOCK_CA is not None:
        return _STOCK_CA
    out = set()
    try:
        import bn_skills
        for _chain, _cid in (('bsc', bn_skills.CHAIN_BSC),
                             ('solana', bn_skills.CHAIN_SOL)):
            try:
                for r in bn_skills.smart_money(chain_id=_cid, page_size=100):
                    if _is_tokenized_stock(r):
                        ca = str(r.get('contractAddress') or '').strip().lower()
                        if ca:
                            out.add(ca)
            except Exception:
                continue
    except Exception:
        pass
    _STOCK_CA = out
    return out


def smart_live_picks(max_mc=50e6, size=50):
    """币安链上追踪器的最新**买入**, 已按成交额降序。

    返回 [{sym, cn, qsym, amt, n, wallets, mc, ca, tag}]
      n       = 成交笔数（txHash 去重后）
      wallets = 去重后的**不同钱包数**（文案说「N 个地址」只能用这个）
      ca      = 合约地址**原样大小写**（SOL 是 base58, lower() 会得到另一个不存在的地址）

    数据源: 币安官方链上追踪 address-tracker/trades。
    ⚠️ trackerType=1 是**币安自己维护的追踪器**, 不是我们自建的钱包池
       (实测 2026-10-21: SOL 侧与我们 90 个地址的池子重合 0/32, BSC 侧 5/27)。
       文案不可以说「我盯的钱包池」。
    方向: 只保留买入 —— tradeType 3/5 已用链上 Transfer 事件反推确认(见 T3.1)。
    市值上限: 读者要的是"还没涨起来的", 报一个 35 亿的成熟币没意义。
    """
    import sys as _sys
    _sys.path.insert(0, '/opt/alpha-radar')
    try:
        import web3_client as _w3
    except Exception:
        return []

    TT_BUY = {'3', '5'}
    _stocks = tokenized_stock_contracts()
    CH = {'56': ('BSC', 'BNB'), 'CT_501': ('SOL', 'SOL')}
    seen_tx = set()
    agg = {}
    for cid, (cn, qsym) in CH.items():
        try:
            d = _w3.call('GET', '/api/v1/dex/market/address-tracker/trades',
                         {'binanceChainId': cid, 'trackerType': '1', 'page': 1, 'size': size})
        except Exception:
            continue
        for t in (d or {}).get('trades') or []:
            if str(t.get('tradeType')) not in TT_BUY:
                continue
            tx = str(t.get('txHash') or '')
            if tx:
                if tx in seen_tx:          # 接口会给重复行, 不去重会重复计数
                    continue
                seen_tx.add(tx)
            amt = _f(t.get('quoteTokenAmount'))
            mc = _f(t.get('marketCap'))
            if not amt or not mc or mc > max_mc:
                continue
            ca_raw = str(t.get('tokenContractAddress') or '').strip()
            ca = ca_raw.lower()        # SOL 是 base58, 大小写敏感 —— 小写版只用于查表/去重
            if ca and ca in _stocks:
                continue               # 代币化美股, 不是币
            sym = t.get('tokenSymbol') or '?'
            k = ca or f'{cn}:{sym.lower()}'
            wa = str(t.get('walletAddress') or '').lower()
            if k in agg:
                agg[k]['amt'] += amt
                agg[k]['n'] += 1
                agg[k]['wallets'].add(wa)
                agg[k]['mc'] = mc          # 市值取最新
            else:
                agg[k] = {'sym': sym, 'cn': cn, 'qsym': qsym, 'amt': amt, 'n': 1, 'mc': mc,
                          'ca': ca_raw, 'wallets': {wa},
                          'tag': safe_cashtag(sym, ca_raw)}
    out = list(agg.values())
    for x in out:
        # wallets = 去重后的钱包数，n = 成交笔数。文案只能用 wallets ——
        # 一个钱包连买 9 笔不等于 9 个地址在买
        # (2026-10-21 实测 Heyi: 10 笔来自 2 个钱包, 草稿却写「8 个地址」)。
        x['wallets'] = len(x['wallets'])
    out.sort(key=lambda x: -x['amt'])
    return out


def compose_smart_live():
    """新栏目「链上追踪器刚买了什么」—— 来自币安官方 address-tracker/trades。

    与已有的「聪明钱买入榜」不同: 那个是 trading-signal 的每笔信号;
    这个是**币安自己维护的链上追踪器**的最新成交, 且带买卖方向
    (方向由链上 Transfer 事件反推: 钱包在 to=买入 / 在 from=卖出)。

    ⚠️ 不是我们自建的钱包池 —— 实测 2026-10-21 SOL 侧重合 0/32、BSC 侧 5/27。

    只取买入 —— "聪明钱刚买了什么"才有信息量; 卖出是他们的获利了结, 对读者参考价值低。
    """
    import post_style as ps
    picks = smart_live_picks()
    if not picks:
        return None, []
    # 广场单帖 cashtag 上限 3 个：只给「前两名 + V2 会聚焦的那一名」挂 $。
    # 各变体渲染的都是 picks[:4]，所以单帖里最多同时出现 {0,1,argmax} 三个 $，不超限。
    # V2「最集中」现在按钱包数选, 这里挂 $ 必须用同一口径, 否则 V2 聚焦的那个币挂不上 $。
    _am = max(range(len(picks)), key=lambda i: (int(picks[i].get('wallets') or 0),
                                                int(picks[i].get('n') or 0)))
    _keep = {0, 1, _am}
    picks = [dict(p, tag=(p['tag'] if i in _keep else p['sym']))
             for i, p in enumerate(picks)]
    # 变体池：按笔数 / 市值分布选结构（清单 / 聚焦 / 对比 / 观察），排除上次用过的
    _pv = _pv_mod()
    _vid, head, items, tail = _pv.smart_live(picks)
    print(f"  [变体] 广场聪明钱实时 -> V{_vid} (n={len(picks)})")
    tail += "\n\n数据筛选, 不构成投资建议。"
    return ps.compose(head, items, tail, limit=2000), []


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def smart_money_picks():
    """币安 trading-signal 的聪明钱**买入**信号 → 按币聚合。

    返回 {'fresh': [...], 'done': [...], 'hook': {...}} 或 None。
    fresh = 刚触发还没怎么涨的; done = 已兑现(信号历史战绩)。
    抽出来供两个 composer 共用(广场版 + X 版), 数据逻辑只写一份。
    """
    try:
        import bn_skills
    except Exception:
        return None
    rows = []
    for chain, cid in (('bsc', bn_skills.CHAIN_BSC), ('solana', bn_skills.CHAIN_SOL)):
        try:
            for r in bn_skills.smart_money(chain_id=cid, page_size=100):
                rows.append(r)
        except Exception:
            continue
    buys = [r for r in rows if str(r.get('direction', '')).lower() == 'buy']
    # 剔代币化美股（Backpack / PreStocks 上的 CHWY / TSM / OPENAI 等）——
    # 这是加密栏目, 发「聪明钱在买 CHWY」对读者没意义。
    buys = [r for r in buys if not _is_tokenized_stock(r)]
    if not buys:
        return None

    def gain(r):
        ap = bn_skills.num(r.get('alertPrice'))
        cp = bn_skills.num(r.get('currentPrice'))
        if ap and cp and ap > 0:
            return (cp / ap - 1) * 100
        return None

    def cnt(r):
        return int(bn_skills.num(r.get('smartMoneyCount')) or 0)

    best = {}
    for r in buys:
        t = str(r.get('ticker') or '').strip()
        if not t:
            continue
        k = t.lower()
        if k not in best or cnt(r) > cnt(best[k]):
            best[k] = r
    pool = list(best.values())

    fresh, done = [], []
    for r in pool:
        g = gain(r)
        if g is None:
            continue
        if g >= 25:
            done.append(r)
        elif g >= -10:
            fresh.append(r)
    fresh.sort(key=lambda r: -cnt(r))
    done.sort(key=lambda r: -(gain(r) or 0))

    hook = fresh[0] if fresh else (done[0] if done else (pool[0] if pool else None))
    if hook is None:
        return None
    return {'fresh': fresh, 'done': done, 'hook': hook, 'cnt': cnt, 'gain': gain}


def compose_smart_money():
    """广场版: 注意 cashtag 服务端上限 3 个(实测>3 报 220095)。风格见 post_style。"""
    import post_style as ps
    d = smart_money_picks()
    if not d:
        return None, []
    fresh, done, cnt, gain = d['fresh'], d['done'], d['cnt'], d['gain']
    # 广场单帖 cashtag 上限 3 个 —— 名额给「刚触发前两名 + 已兑现第一名」。
    # 正好覆盖各变体的取数方式：V1 渲染 fresh[:2]+done[:2]（3 个 $）、
    # V2 取 fresh 里人最多的（= fresh[0]，列表已按人数降序）、
    # V3 取 done 里涨幅最高的（= done[0]，列表已按涨幅降序）。
    _budget = {('f', 0), ('f', 1), ('d', 0)}

    def _tag_rows(rows, side):
        return [dict(r, ticker=safe_cashtag(r.get('ticker'), r.get('contractAddress')))
                if (side, i) in _budget else r
                for i, r in enumerate(rows)]

    fresh, done = _tag_rows(fresh, 'f'), _tag_rows(done, 'd')
    # 变体池：按信号形状（有进有出 / 只有一边 / 很少）选结构，排除上次用过的
    _pv = _pv_mod()
    _vid, head, items, tail = _pv.smart_money(fresh, done, cnt, gain)
    print(f"  [变体] 广场聪明钱信号 -> V{_vid} (fresh={len(fresh)} done={len(done)})")
    tail += "\n\n数据筛选, 不构成投资建议。"
    return ps.compose(head, items, tail, limit=2000), []


def _dry_run_report(kind, text, imgs):
    sc = _sc_mod()
    ok, reasons = sc.validate_post(text or '', images=imgs, kind=kind)
    tags = sc.extract_cashtags(text or '')
    print(f'[DRY-RUN] kind={kind} validate={"PASS" if ok else "BLOCK"} cashtags={tags} imgs={imgs}')
    if reasons:
        print(f'[DRY-RUN] reasons={reasons}')
    print(text or '')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--scan', action='store_true')
    ap.add_argument('--review', action='store_true')
    ap.add_argument('--test', action='store_true', help='仅本地合规自检干跑，不发真帖')
    ap.add_argument('--dry-run', action='store_true', help='仅生成与合规审计，不调用广场OpenAPI发帖')
    ap.add_argument('--signal', action='store_true', help='消费信号队列发广场')
    ap.add_argument('--smart-money', action='store_true', help='发聪明钱买入榜')
    ap.add_argument('--smart-live', action='store_true', help='发聪明钱最新买入(链上追踪)')
    ap.add_argument('--text', type=str)
    args = ap.parse_args()

    if args.test:
        sample = '币安Alpha雷达 · 连接测试 ✅\n后续将日更妖币观察池与复盘。数据筛选, 不构成投资建议。'
        _dry_run_report('test', sample, [])
        return

    if not args.dry_run and not api_key():
        print('缺少 BINANCE_SQUARE_OPENAPI_KEY(env 或 /etc/square-post.env)')
        return

    if getattr(args, 'smart_live', False):
        text, imgs = compose_smart_live()
        if not text:
            print('无聪明钱买入记录')
            return
        if args.dry_run:
            _dry_run_report('smart_live', text, imgs)
            return
        code, out = post_text(text, kind='smart_live')
        print('Success' if 'Success' in out else out.strip()[:200])
        return

    if args.smart_money:
        text, imgs = compose_smart_money()
        if not text:
            print('无聪明钱数据')
            return
        if args.dry_run:
            _dry_run_report('smart_money', text, imgs)
            return
        code, out = post_text(text, kind='smart_money')
        print(out)
        return

    if args.signal:
        post_signals(dry_run=args.dry_run)
        return

    if args.text:
        if args.dry_run:
            _dry_run_report('text', args.text, [])
            return
        code, out = post_text(args.text, kind='text')
        print(out)
        return

    text = imgs = None
    _kind = 'scan' if args.scan else 'review'
    if args.scan:
        text, imgs = compose_scan()
    elif args.review:
        text, imgs = compose_review()
    if not text:
        print('无可发内容(无有效挖矿cashtag或无异动，跳过)')
        return

    if args.dry_run:
        _dry_run_report(_kind, text, imgs)
        return

    if imgs:
        code, out = post_image(text, imgs, kind=_kind)
    else:
        code, out = post_text(text, kind=_kind)
    print(out)
    if str(out or '').startswith('SKIPPED:'):
        return
    # 别让 systemd 报 success —— 发失败就是失败
    if 'Success' not in (out or ''):
        sys.exit(1)
    # 发成功才登记台账（总指挥 2026-10-25 裁定）
    _label = '妖币观察池图帖' if args.scan else '每日复盘图帖'
    _log_ledger(_kind, out, _label)


if __name__ == '__main__':
    main()
