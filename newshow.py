"""新作アニメ・新作ドラマのリストと、番組表に載ったら予約する「待ち」。

リスト
  アニメ: しょぼいカレンダーの db.php。分類がアニメ（Cat=1）で、初放送の年月が今月以降の作品と、
          新番組の印（Flag の 2）が付いた放送。局と初回の日時は放送の登録があれば出す
  ドラマ: クランクイン！の季節ごとの新ドラマ一覧（/drama/<winter|spring|summer|autumn><年>）の今期と次期
  どちらも6時間キャッシュする（取りに行くのは画面を開いたときだけ）。

待ち
  待ちはこのアプリが持つ（本体の条件は使わない。条件は本体全体で10件までで、利用者の条件で埋まっている）。
  本体が LAN に出している8日分の番組表（epg.py）を読み、キーワード・局・ジャンル・初回の日時が合う番組が
  載ったら、その番組 ID を付けた番組追従のシリーズ予約（作れなければその曜日の毎週）を作る。
  キーワードは全角・半角をそろえて（NFKC）照合する。番組表の題名は英数字が全角のことが多いため。

  waiting   番組表にまだ無い
  found     番組表に載った（自動にしていなければ、ここで利用者の操作を待つ）
  reserved  通常の予約がある
  notfound  初回の日時から7日過ぎても番組表に無かった
"""
import html
import json
import os
import re
import sys
import time
import unicodedata
import urllib.request
from datetime import datetime, timedelta

import bdrec
import epg

HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.join(HERE, 'watch')
UA = 'bdRecorder/1.0 (personal use; https://github.com/jmatsuda99/SonyBDrecorder)'
CACHE_SEC = 6 * 3600
_cache = {}

KINDS = {'アニメ': 7, 'ドラマ': 3}  # ARIB ジャンルの大分類（bdrec.GENRES の番号）
STATUS = {'waiting': '番組表に載るのを待っている', 'found': '予約できます', 'reserved': '予約済み',
          'busy': '予約が重なっていて入らない', 'notfound': '見つからなかった'}
BAND_BT = {'TRD': ['2'], 'BSD': ['3'], 'CSD': ['4'], 'ALL': ['2', '3', '4']}


def _get(url):
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode('utf-8', 'replace')


def _cached(key, fn):
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SEC:
        return hit[1]
    v = fn()
    _cache[key] = (time.time(), v)
    return v


# --- 局名の突き合わせ ---
ALIAS = {'日本テレビ': '日テレ', 'テレビ東京': 'テレ東', 'nhkeテレ': 'nhkeテレ', 'eテレ': 'nhkeテレ', 'tbsテレビ': 'tbs'}
BANDS = {'2': 'TRD', '3': 'BSD', '4': 'CSD'}


def _n(s):
    s = unicodedata.normalize('NFKC', s).lower()
    return re.sub(r'[\s・\-‐]', '', s)


def match_channel(name, names):
    """外部の局名 → (局名, 放送波)。names は bdrec.channel_names()。系列名（「フジテレビ系」「中京テレビ・日本テレビ系」）は
    「・」で分けて、どれかが本体の局名と前方一致すればよい。見つからなければ None。"""
    for part in re.split(r'[・/／、]', re.sub(r'（.*?）|\(.*?\)|系', '', name)):
        p = _n(part)
        p = _n(ALIAS.get(p, ALIAS.get(part.strip(), part)))
        if len(p) < 2:
            continue
        for (bt, _), rn in names.items():
            r = _n(rn)
            if r.startswith(p) or (len(r) >= 3 and p.startswith(r)):
                return rn, BANDS.get(bt, 'ALL')
    return None


def default_keyword(title):
    """条件のキーワードの初期値。番組表の表記は副題や記号が付いたり全角・半角が違ったりするので、
    先頭の区切りまでを使う。短すぎると他の番組に当たるので、3文字未満なら作品名をそのまま使う。"""
    t = re.sub(r'^\s*[\[【(（<＜][^\]】)）>＞]*[\]】)）>＞]\s*', '', title).strip()
    # 期・シーズンの付記は番組表では書き方が違う（「第2期」「2nd season」「#13」など）ので落とす
    t = re.sub(r'\s*[(（][^)）]*[)）]\s*$|\s*(season\s*\d+|第\s*\d+\s*期|\d+(st|nd|rd|th)\s*season)\s*$', '', t, flags=re.I).strip()
    t = re.sub(r'^((TV|テレビ)?アニメ|ドラマ|夜ドラ|連続テレビ小説|土曜ドラマ|特集ドラマ|映画)[\s　]+(?=\S)', '', t)
    m = re.match(r"[A-Za-z0-9][A-Za-z0-9 ×&'.!-]*[A-Za-z0-9!]", t)
    if m:  # 英字の作品名は単語の間の空白で切らない（ONE PIECE が ONE になる）
        return m.group(0) if len(m.group(0)) >= 3 else t
    # 「アニメ　恐怖コレクター」「夜ドラ　○○」のような枠の名前は飛ばす
    words = [x for x in re.split(r'[\s　、。！!？?「」『』（）()～〜:：\-―]', t) if x]
    while len(words) > 1 and (bdrec._FRAME.match(words[0]) or words[0] in ('夜ドラ', '連続テレビ小説', '土曜ドラマ', '特集ドラマ')):
        words.pop(0)
    head = words[0] if words else t
    return head if len(head) >= 3 else t


# --- アニメ（しょぼいカレンダー） ---
SYOBOI = 'https://cal.syoboi.jp/db.php?'


def _x(item, tag):
    m = re.search(f'<{tag}>(.*?)</{tag}>', item, re.S)
    return html.unescape(m.group(1)) if m else ''


def fetch_anime(names, now=None):
    now = now or datetime.now()

    def load():
        start = now - timedelta(days=7)
        rng = f'{start:%Y%m%d}_000000-{now + timedelta(days=75):%Y%m%d}_000000'
        progs = re.findall(r'<ProgItem[^>]*>(.*?)</ProgItem>', _get(SYOBOI + f'Command=ProgLookup&Range={rng}'), re.S)
        chs = {i: _x(b, 'ChName') for i, b in
               re.findall(r'<ChItem id="(\d+)">(.*?)</ChItem>', _get(SYOBOI + 'Command=ChLookup'), re.S)}
        upd = f'{now - timedelta(days=120):%Y%m%d}_000000-'
        # TID=* に LastUpdate を付けると TID だけが返るので、詳細は100件ずつ引き直す
        tids = re.findall(r'<TitleItem id="(\d+)"', _get(SYOBOI + f'Command=TitleLookup&TID=*&LastUpdate={upd}'))
        tids = sorted(set(tids) | {_x(p, 'TID') for p in progs}, key=int)
        titles = []
        for i in range(0, len(tids), 100):
            titles += re.findall(r'<TitleItem[^>]*>(.*?)</TitleItem>',
                                 _get(SYOBOI + 'Command=TitleLookup&TID=' + ','.join(tids[i:i + 100])), re.S)
        return progs, chs, titles

    progs, chs, titles = _cached('syoboi', load)
    month = now.year * 12 + now.month - 1
    T = {}
    for it in titles:
        if _x(it, 'Cat') != '1':
            continue
        y, m = _x(it, 'FirstYear'), _x(it, 'FirstMonth')
        new = y.isdigit() and m.isdigit() and month <= int(y) * 12 + int(m) - 1 <= month + 3
        T[_x(it, 'TID')] = {'title': _x(it, 'Title'), 'new': new, 'first_month': f'{y}-{m.zfill(2)}' if new else ''}
    out = {}
    for it in progs:
        tid = _x(it, 'TID')
        if tid not in T or not (int(_x(it, 'Flag') or 0) & 2 or T[tid]['new']):
            continue
        st = _x(it, 'StTime')[:16]
        if st < f'{now - timedelta(days=1):%Y-%m-%d %H:%M}':
            continue
        e = out.setdefault(tid, {'id': f'syoboi:{tid}', 'kind': 'アニメ', 'title': T[tid]['title'], 'first': '', 'channels': [],
                                 'url': f'https://cal.syoboi.jp/tid/{tid}'})
        ch = chs.get(_x(it, 'ChID'), '')
        hit = match_channel(ch, names)
        c = {'name': ch, 'recorder': hit[0] if hit else None, 'band': hit[1] if hit else None, 'start': st}
        old = next((x for x in e['channels'] if x['name'] == ch), None)
        if old is None:
            e['channels'].append(c)
        elif st < old['start']:
            old['start'] = st
    # 初回は、受信できる局の最も早い放送（無ければ全体で最も早い放送）
    for e in out.values():
        rx = [c['start'] for c in e['channels'] if c['recorder']] or [c['start'] for c in e['channels']]
        e['first'] = min(rx)
    # 放送の登録がまだ無い新作も、初放送の年月だけで出す
    for tid, t in T.items():
        if t['new'] and tid not in out:
            out[tid] = {'id': f'syoboi:{tid}', 'kind': 'アニメ', 'title': t['title'], 'first': '', 'month': t['first_month'],
                        'channels': [], 'url': f'https://cal.syoboi.jp/tid/{tid}'}
    return [_finish(e) for e in out.values()]


# --- ドラマ（クランクイン！） ---
SEASONS = ['winter', 'spring', 'summer', 'autumn']


def seasons(now):
    i = (now.month - 1) // 3
    return [f'{SEASONS[i]}{now.year}', f'{SEASONS[(i + 1) % 4]}{now.year + (i == 3)}']


def parse_crankin(page, slug):
    out = []
    for card in re.findall(r'<article class="drm-card">(.*?)</article>', page, re.S):
        m = re.search(r'<a href="/drama/[^"/]+/(\d+)" class="drm-title-link">(.*?)</a>', card, re.S)
        if not m:
            continue
        tm = re.search(r'<span class="drm-time">(.*?)</span>', card, re.S)
        ch = re.search(r'<span class="drm-channel">(.*?)</span>', card, re.S)
        ad = re.search(r'<p class="drm-airdate">\s*(\d{4})年(\d{2})月(\d{2})日', card)
        hm = re.search(r'(\d{1,2})時(\d{2})分', tm.group(1)) if tm else None
        first = ''
        if ad:
            d = datetime(int(ad.group(1)), int(ad.group(2)), int(ad.group(3)))
            if hm:
                d += timedelta(hours=int(hm.group(1)), minutes=int(hm.group(2)))  # 24時45分 は翌日 0:45
            first = d.strftime('%Y-%m-%d %H:%M') if hm else d.strftime('%Y-%m-%d')
        out.append({'id': f'crankin:{slug}/{m.group(1)}', 'kind': 'ドラマ', 'title': html.unescape(m.group(2)).strip(),
                    'first': first, 'time': html.unescape(tm.group(1)).strip() if tm else '',
                    'network': html.unescape(ch.group(1)).strip() if ch else '',
                    'url': f'https://www.crank-in.net/drama/{slug}/{m.group(1)}'})
    return out


def fetch_drama(names, now=None):
    now = now or datetime.now()
    out = []
    for slug in seasons(now):
        try:
            page = _cached('crankin:' + slug, lambda: _get(f'https://www.crank-in.net/drama/{slug}'))
        except OSError:
            continue  # 次期の一覧はまだ無いことがある
        out += parse_crankin(page, slug)
    today = f'{now - timedelta(days=7):%Y-%m-%d}'
    res = []
    for e in out:
        if e['first'] and e['first'] < today:
            continue  # 始まって1週間以上たったものは新作として出さない
        hit = match_channel(e['network'], names)
        e['channels'] = [{'name': e['network'], 'recorder': hit[0] if hit else None, 'band': hit[1] if hit else None,
                          'start': e['first']}]
        res.append(_finish(e))
    return res


def _finish(e):
    e['receivable'] = any(c['recorder'] for c in e['channels']) or not e['channels']
    e['keyword'] = default_keyword(e['title'])
    return e


# --- 待ち ---
def _path(recorder_id):
    return os.path.join(DIR, re.sub(r'[^0-9A-Za-z_.-]', '_', recorder_id) + '.json')


def load(recorder_id):
    try:
        with open(_path(recorder_id)) as f:
            return json.load(f)
    except FileNotFoundError:
        return {'auto': False, 'quality': '230', 'dest': 'HDD', 'entries': []}


def save(recorder_id, w):
    os.makedirs(DIR, exist_ok=True)
    p = _path(recorder_id)
    with open(p + '.tmp', 'w') as f:
        json.dump(w, f, ensure_ascii=False, indent=1)
    os.replace(p + '.tmp', p)


def _log(e, text):
    e.setdefault('log', []).append(f'{time.strftime("%m/%d %H:%M")} {text}')
    print('watch:', bdrec.HOST, e['title'], text, file=sys.stderr)


def add(recorder_id, item, keyword):
    """リストの1件を待ちに入れる。キーワードは利用者が直したもの。条件の作成は次の step で行う。"""
    keyword = (keyword or '').strip()
    if len(keyword) < 2:
        raise ValueError('キーワードは2文字以上にしてください（短いと他の番組に当たります）')
    if item.get('kind') not in KINDS:
        raise ValueError('種類が不正')
    w = load(recorder_id)
    if any(e['id'] == item['id'] for e in w['entries']):
        raise ValueError('もう待ちに入っています')
    bands = {c.get('band') for c in item.get('channels', []) if c.get('band')}
    e = {'id': str(item['id']), 'kind': item['kind'], 'title': str(item['title']), 'keyword': keyword,
         'first': str(item.get('first') or ''), 'band': bands.pop() if len(bands) == 1 else 'ALL',
         'channels': [c.get('recorder') or c.get('name') for c in item.get('channels', [])],
         # 受信できる局が分かっていれば、その局の番組だけを採る（同じ語を含む別の局の番組を拾わない）
         'rx': [c['recorder'] for c in item.get('channels', []) if c.get('recorder')],
         'url': str(item.get('url', '')), 'status': 'waiting', 'schedule_id': None,
         'added': time.strftime('%Y-%m-%d %H:%M')}
    if e['band'] not in bdrec.PREF_BANDS:
        e['band'] = 'ALL'
    _log(e, f'待ちに追加（キーワード「{keyword}」・{bdrec.PREF_BANDS[e["band"]]}・{e["kind"]}）')
    w['entries'].append(e)
    save(recorder_id, w)
    return e


def _norm(t):
    return unicodedata.normalize('NFKC', t).lower()


def _lo(e):
    """初回の12時間前。これより前の番組は採らない（前のシリーズや再放送を拾わない）。"""
    first = e['first'][:16]
    if not first:
        return ''
    if len(first) == 10:
        first += ' 00:00'
    return (datetime.strptime(first, '%Y-%m-%d %H:%M') - timedelta(hours=12)).strftime('%Y-%m-%dT%H:%M')


def _hit(e, title, bt, genre_major, start, channel):
    return (_norm(e['keyword']) in _norm(title) and bt in BAND_BT[e['band']] and genre_major == KINDS[e['kind']]
            and start >= _lo(e) and (not e.get('rx') or channel in e['rx']))


def find_reserved(e, schedules, names):
    """待ちに当たる通常の予約（おまかせ以外）。"""
    for s in sorted(schedules, key=lambda s: s.get('scheduledStartDateTime', '')):
        if s.get('reservationCreatorID') == '1100':
            continue
        g = int(s['genreID']) >> 4 if s.get('genreID', '').isdigit() else -1
        ch = names.get((s.get('broadcastingType'), int(s.get('scheduledChannelID') or '0', 16)))
        if _hit(e, s.get('title', ''), s.get('broadcastingType'), g, s.get('scheduledStartDateTime', ''), ch):
            return s
    return None


def find_event(e, events, names):
    """待ちに当たる番組表の番組。再放送の印が付いたものは除き、最も早いもの。"""
    C = [ev for ev in events if '再' not in ev['marks'] and not bdrec.unwanted(ev['title'])
         and _hit(e, ev['title'], ev['bt'], ev['genre'], ev['start'], names.get((ev['bt'], ev['sid'])))]
    return min(C, key=lambda ev: ev['start']) if C else None


def _events(entries):
    bts = sorted({bt for e in entries for bt in BAND_BT[e['band']]})
    return [ev for bt in bts for ev in epg.events(bt)]


def evaluate(e, schedules, events, names):
    """書き込みをせずに状態を決める。(状態, 予約または番組)"""
    if e['status'] == 'notfound':
        return 'notfound', None
    s = find_reserved(e, schedules, names)
    if s:
        return 'reserved', s
    if e['status'] == 'reserved':
        return 'reserved', None  # 予約を本体で消したなど。待ちには戻さない
    ev = find_event(e, events, names)
    if ev is None:
        return 'waiting', None
    # その時間にチューナーの数だけ通常の予約が重なっていると、本体は errorCode=830 で断る（2026-12-19、
    # 「風を継ぐもの」の 00:00 に 3 本重なっていて、シリーズ・毎週の両方が 830）。送らずに、重なる予約を見せる
    peak, _ = bdrec.overlapping(schedules, ev['start'], ev['duration'])
    return ('busy' if peak >= bdrec.TUNER_COUNT else 'found'), ev


def _expired(e, now):
    f = e['first'][:10]
    return bool(f) and f < (now - timedelta(days=7)).strftime('%Y-%m-%d')


def step(recorder_id, ids=None, reserve=False, now=None):
    """待ちを1回進める。番組表に載っていて、reserve=True か自動なら予約を作る（書き込みはこれだけ）。
    予約の作成は bdrec 側で一覧を読み直して確かめる。1件の失敗で他を止めない。"""
    now = now or datetime.now()
    w = load(recorder_id)
    active = [e for e in w['entries'] if e['status'] in ('waiting', 'found', 'busy') and (ids is None or e['id'] in ids)]
    if not active:
        return {'stepped': [], 'entries': w['entries']}
    schedules = bdrec.fetch_schedules()
    names = bdrec.channel_names()
    events = _events(active)
    for e in active:
        try:
            st, x = evaluate(e, schedules, events, names)
            if st == 'reserved':
                e['status'], e['schedule_id'] = 'reserved', x['id']
                _log(e, f'通常の予約がある（{x["scheduledStartDateTime"][:16]}・{bdrec.condition(x.get("scheduledConditionID"))}）')
            elif st == 'found' and (reserve or w['auto']):
                r = _reserve(e, x, w)
                e['status'], e['schedule_id'] = 'reserved', r['id']
                schedules = bdrec.fetch_schedules()
            elif st == 'busy':
                if e['status'] != 'busy':  # 30分ごとに書き連ねない
                    _, L = bdrec.overlapping(schedules, x['start'], x['duration'])
                    _log(e, f'番組表に載ったが、その時間は予約が {len(L)} 本重なっていて入らない'
                            f'（{x["start"][:16].replace("T", " ")} {x["title"]}）。どれかを消すと次の確認で予約する')
                e['status'] = 'busy'
            elif st == 'found':
                if e['status'] != 'found':
                    _log(e, f'番組表に載った（{x["start"][:16].replace("T", " ")} {names.get((x["bt"], x["sid"]), "")} {x["title"]}）')
                e['status'] = 'found'
            elif _expired(e, now):
                e['status'] = 'notfound'
                _log(e, '初回から7日過ぎても番組表に無かった')
            e.pop('error', None)
        except (bdrec.SoapError, ValueError) as err:
            e['error'] = str(err)
            _log(e, f'失敗: {err}')
    save(recorder_id, w)
    return {'stepped': [e['id'] for e in active], 'entries': w['entries']}


def _reserve(e, ev, w):
    """番組表の番組 ev を、番組追従のシリーズ予約にする。シリーズで作れなければ、その曜日の毎週で作る。"""
    wd = datetime.strptime(ev['start'][:10], '%Y-%m-%d').isoweekday()  # 1=月
    last = None
    for cond in ('S001', f'w{wd}'):
        try:
            r = bdrec.create_from_event(ev, cond, w['quality'], w['dest'])
            _log(e, f'予約した（{bdrec.condition(r["condition"] or cond)}・{ev["start"][:16].replace("T", " ")}・{ev["title"]}）'
                    + ('。同じ番組のおまかせ予約も残っている' if r['auto_remaining'] else ''))
            return r
        except bdrec.SoapError as err:
            _log(e, f'{bdrec.condition(cond)}で作れなかった: {err}')
            # 本体が作成を断ったときだけ次の形で作り直す。「予約はできたが…」のときに作り直すと二重予約になる
            if 'errorCode=' not in str(err):
                raise
            last = err
    raise last


def remove(recorder_id, entry_id):
    """待ちから外す（予約は消さない）。"""
    w = load(recorder_id)
    n = len(w['entries'])
    w['entries'] = [x for x in w['entries'] if x['id'] != entry_id]
    save(recorder_id, w)
    return {'removed': len(w['entries']) < n}


def status(recorder_id):
    """画面用。書き込みはせず、今の予約一覧と番組表で状態を見直す。"""
    w = load(recorder_id)
    schedules = bdrec.fetch_schedules()
    names = bdrec.channel_names()
    active = [e for e in w['entries'] if e['status'] in ('waiting', 'found', 'busy')]
    try:
        events = _events(active) if active else []
        w['epg_error'] = None
    except bdrec.SoapError as err:
        events, w['epg_error'] = [], str(err)
    for e in w['entries']:
        st, x = evaluate(e, schedules, events, names)
        if st == 'waiting' and w['epg_error']:
            st = e['status'] if e['status'] in STATUS else 'waiting'
        e['live'], e['label'] = st, STATUS[st]
        e['busy'] = None
        if st == 'busy':
            _, L = bdrec.overlapping(schedules, x['start'], x['duration'])
            e['busy'] = [bdrec.schedule_json(s, names) for s in L]
        if x is None:
            e['schedule'] = None
        elif 'eid' in x:
            e['schedule'] = {'start': x['start'][:16].replace('T', ' '), 'channel': names.get((x['bt'], x['sid']), ''),
                             'title': x['title'], 'creator': '番組表', 'condition': '番組表'}
        else:
            e['schedule'] = bdrec.schedule_json(x, names)
    return w
