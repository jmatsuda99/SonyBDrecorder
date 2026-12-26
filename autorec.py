"""このツールが持つキーワード予約（本体のおまかせ・まる録の代わり）。本体の条件は全体で10件までで
（11件目は errorCode=896、2026-11-22）、利用者の条件で埋まっているので、11件目からはこのツールが番組表で探す。

  条件     キーワード（いずれか／すべて）・除外ワード・ジャンル・放送波・時間帯・探す範囲（番組名／番組内容も）
  予約     番組表（8日分）で当たった回を、1回ずつ番組 ID 付き（番組追従）の通常の予約にする
  作らない  通常の予約がすでにある回、本体の毎回録画が録る見込みの回（作っても 830 で断られる）、
           その時間に通常の予約が USE 本以上重なる回（本体のおまかせと違い、作るのは通常の予約で、あとから入れた
           予約に譲らない。ZT2000 は同時に3つまで（2026-11-29 の予約 105 件で最大 3、重複 0）なので、利用者が
           あとで手で入れる分に1つ空けておく）、
           録画済みの回（題名か話数が同じ録画がある。条件に関係なくいつも除く。昔の作品は全回が再放送なので
           「再放送を除く」を切る利用者がいて、切ると録画済みの回まで予約し直していた。2026-12-19）、
           同じ回を2回予約しない条件（rerun）なら、予約済み・先に予約する回と題名か話数が同じ回。
           「再」の印だけでは除かない（録画が無ければ再放送でも録る。利用者の決定、2026-12-19）
  対象の局  本体のチューナー一覧（DLNA）に局名がある局だけ。外す局（exclude_channels）は除く。予約を errorCode=831
           （受信できない局の番組 ID 付き予約、bdzbridge）で断られた局は、外す局に自動で入れる（2026-11-29、
           BSアニマックスと CS 0x0125 で 6 回断られた。契約していない局は番組表には載る）
  このツールが予約した回を利用者が消しても、作り直さない（回は reserved に控えてある）。
  作ったあと本体が重複と判定したら、作った予約を消し、その回は以後作らない。

サーバーが動いている間、30分ごとに進める（server.py）。置き場は autorec/<レコーダー>.json。
"""
import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta

import bdrec
import epg

HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.join(HERE, 'autorec')
LOG_MAX = 50
TUNERS = 3
USE = TUNERS - 1  # このツールの予約で埋めてよいチューナーの数
# 1つの条件が1回の確認で作る予約の上限。超えたら条件が広すぎるとみなし、1件も作らない
# （本体のおまかせは全体で約60件に収まっていた。1文字のキーワードが全番組に当たった 2026-11-22 の件を繰り返さない）
MAX_NEW = 30
MAX_KEYWORDS = 10
# 時間帯は本体の定義が分からないので、このツールの定義（開始時刻の時）。画面にも時刻で出す
TIMES = {'ALL': (0, 24), 'MORNING': (5, 11), 'AFTERNOON': (11, 17), 'NIGHT': (17, 23), 'MIDNIGHT': (23, 29)}
TIME_LABEL = {'ALL': 'すべての時間帯', 'MORNING': '朝（5〜11時）', 'AFTERNOON': '昼（11〜17時）',
              'NIGHT': '夜（17〜23時）', 'MIDNIGHT': '深夜（23〜5時）'}
BANDS = {'ALL': None, 'TRD': '2', 'BSD': '3', 'CSD': '4'}
SCOPES = {'title': '番組名', 'all': '番組名と番組内容'}


def _path(recorder_id):
    return os.path.join(DIR, re.sub(r'[^0-9A-Za-z_.-]', '_', recorder_id) + '.json')


def load(recorder_id):
    try:
        with open(_path(recorder_id)) as f:
            return json.load(f)
    except FileNotFoundError:
        return {'entries': []}


def save(recorder_id, w):
    os.makedirs(DIR, exist_ok=True)
    p = _path(recorder_id)
    with open(p + '.tmp', 'w') as f:
        json.dump(w, f, ensure_ascii=False, indent=1)
    os.replace(p + '.tmp', p)


def _log(c, text):
    c['log'] = (c.get('log', []) + [f'{time.strftime("%m/%d %H:%M")} {text}'])[-LOG_MAX:]
    print('autorec:', bdrec.HOST, name(c), text, file=sys.stderr)


def name(c):
    return (' ' if c['logic'] == 'OR' else '＋').join(c['keywords']) or bdrec.GENRES[c['genre']]


def validate(body):
    """画面から来た条件を、許可した値だけの dict にする。区切りは「,」「、」だけ（空白で分けると「ツール ド フランス」の
    「ド」が単独のキーワードになり、ほぼ全番組に当たった。2026-11-22）。"""
    def words(v):
        if isinstance(v, str):
            v = re.split(r'[,，、]', v)
        return list(dict.fromkeys(str(k).strip() for k in v if str(k).strip()))
    kw, ex = words(body.get('keywords', [])), words(body.get('exclude', []))
    g = body.get('genre')
    genre = None if g in (None, '') else int(g)
    if genre is not None and not 0 <= genre < len(bdrec.GENRES):
        raise ValueError('ジャンルの値が不正')
    if not kw and genre is None:
        raise ValueError('キーワードかジャンルが要る')
    if len(kw) > MAX_KEYWORDS or len(ex) > MAX_KEYWORDS:
        raise ValueError(f'キーワードと除外ワードは、それぞれ {MAX_KEYWORDS} 個まで')
    short = [k for k in kw if len(epg._norm(k)) < 2]
    if short:
        raise ValueError(f'1文字のキーワードは使えない: {" ".join(short)}')
    c = {'keywords': kw, 'exclude': ex, 'logic': str(body.get('logic', 'OR')), 'genre': genre,
         'band': str(body.get('band', 'ALL')), 'time': str(body.get('time', 'ALL')), 'scope': str(body.get('scope', 'title')),
         'rerun': bool(body.get('rerun', True)), 'quality': str(body.get('quality', '230')), 'dest': str(body.get('dest', 'HDD'))}
    if c['logic'] not in ('OR', 'AND') or c['band'] not in BANDS or c['time'] not in TIMES or c['scope'] not in SCOPES \
            or c['quality'] not in bdrec.QUALITIES or c['dest'] not in bdrec.DESTS:
        raise ValueError('選択肢に無い値')
    return c


# --- 照合 ---
def _text(x, scope):
    """照合用の文字列。番組表の「再」「初」などの印は題名から外れているので、[再] の形で頭に付ける
    （本体の条件「[初]」は、題名に文字で入っている番組 96 件と、印だけの番組 69 件の両方がある。2026-11-29 の8日分）。"""
    s = ''.join(f'[{m}]' for m in x['marks']) + x['title']
    if scope == 'all':
        s += '\n' + x['desc'] + '\n' + x['detail']
    return epg._norm(s)


def matches(c, x):
    if BANDS[c['band']] and x['bt'] != BANDS[c['band']]:
        return False
    if c['genre'] is not None and x['genre'] != c['genre']:
        return False
    a, b = TIMES[c['time']]
    h = int(x['start'][11:13])
    if not (a <= h < b or a <= h + 24 < b):
        return False
    s = _text(x, c['scope'])
    kw = [epg._norm(k) for k in c['keywords']]
    if kw and not (any if c['logic'] == 'OR' else all)(k in s for k in kw):
        return False
    return not any(epg._norm(k) in s for k in c['exclude'])


def _span(start, sec):
    a = datetime.strptime(start[:19], '%Y-%m-%dT%H:%M:%S')
    return a, a + timedelta(seconds=int(sec or 0))


def _busy(spans, a, b):
    """[a, b) のあいだに同時に録る通常の予約の最大数。"""
    cut = sorted({a} | {s for s, e in spans if a < s < b})
    return max((sum(1 for s, e in spans if s <= t < e and s < b and e > a) for t in cut), default=0)


# 傑作選・アンコールの「選」。録画は「新日本風土記 選「奥信濃…」」、番組表の再放送は「新日本風土記「奥信濃…」」で、
# 題名では同じ回に見えなかった（2026-12-19、6 件中 3 件。それまでは「再」の印で除けていた）。照合のときだけ落とす
_SEN = re.compile(r'\s*選(?=\s|「|『|“)')
_TAIL = re.compile(r'(\s*[\[【(](?:[^\]】)\d]{0,8}|pg12|r15\+|r18\+)[\]】)])+\s*$')


def _ep(title):
    """同じ回かを見分ける目印。題名そのもの（頭の［無料］などと末尾の【字】などを落とす）と、話数から取れたときは
    シリーズ＋話数。話数の無い「クイズ！まるごとグランツール」は J SPORTS 1〜4 で8日に11回流れた（2026-11-29）。
    話数の無い副題だけでは比べない（毎回同じ副題がある）。
    末尾の括弧は、数字を含まないもの（【字】・（字幕版））と年齢区分（［ＰＧ１２］）だけを落とす。年や話数の括弧まで落とすと
    「ゴーストバスターズ（１９８４）」と「（２０１６）」が同じ回になった（2026-12-19）。"""
    title = _SEN.sub('', unicodedata.normalize('NFKC', title))
    t = _TAIL.sub('', epg.title_head(title)).replace(' ', '')
    k, marked = epg.episode_key(title, source=True)
    return [x for x in (t and 't:' + t, k and marked and f'e:{epg.series_key(title)}|{k}') if x]


def recorded_index(events, titles):
    """(目印の関数, 録画済みの目印 → 説明)。目印は _ep（題名そのもの・シリーズ＋話数）。
    題名そのものが毎回同じ番組（「孤独のグルメ全話イッキ見！【過去作一挙放送・Ｓｅａｓｏｎ６】」は8日のうち3日、回は毎日違う。
    2026-12-19）は、題名では同じ回と見なさない。番組表で3日以上に出る題名と、同じ題名の録画が2本以上あるもの。"""
    days, nrec = {}, {}
    for x in events:
        for k in _ep(x['title']):
            if k.startswith('t:'):
                days.setdefault(k, set()).add(x['start'][:10])
    for t in titles:
        for k in _ep(t.get('title', '')):
            if k.startswith('t:'):
                nrec[k] = nrec.get(k, 0) + 1
    common = {k for k, d in days.items() if len(d) >= 3} | {k for k, n in nrec.items() if n >= 2}

    def eps(title):
        return [k for k in _ep(title) if k not in common]
    have = {}
    for t in titles:
        for k in eps(t.get('title', '')):
            have.setdefault(k, f'{t.get("scheduledStartDateTime", "")[:10]} の録画あり')
    return eps, have


def recorded_schedules(schedules, titles, events):
    """1回だけ録る予約のうち、同じ回の録画がもうあるもの。{予約の id: 説明}。予約一覧の削除候補にする（利用者の要望、2026-12-26）。
    同じ回は recorded_index（題名そのもの・シリーズ＋話数）に加えて、頭に枠の名前が付いただけの題名も同じと見る
    （録画「日曜アニメ劇場　機動戦士ガンダム　哀・戦士編」と予約「機動戦士ガンダム　哀・戦士編」）。短いほうが 6 文字以上のときだけ。
    毎回録画（シリーズ・毎週）の予約は、消すと先の回まで消えるので出さない。録画中の予約は、その録画自身と比べない。"""
    eps, _ = recorded_index(events, titles)
    rec = [(t, (t.get('scheduledChannelID'), t.get('scheduledStartDateTime', '')[:16]), set(eps(t.get('title', ''))))
           for t in titles]
    out = {}
    for s in schedules:
        if s.get('scheduledConditionID') != '1':
            continue
        slot = (s.get('scheduledChannelID'), s.get('scheduledStartDateTime', '')[:16])
        mine = set(eps(s.get('title', '')))
        heads = [k[2:] for k in mine if k.startswith('t:') and len(k) >= 8]
        for t, tslot, ks in rec:
            if tslot == slot or not ks:
                continue
            same = mine & ks or any(a.endswith(b) or b.endswith(a)
                                    for a in heads for b in (k[2:] for k in ks if k.startswith('t:') and len(k) >= 8))
            if same:
                out[s['id']] = f'録画済み（{t.get("scheduledStartDateTime", "")[:10]} の「{bdrec.clean(t.get("title", ""))}」）'
                break
    return out


def duplicates(titles):
    """二重に録画された番組。{id: {'keep': 残すほうか, 'why': 説明, 'others': [同じ回のほかの id]}}。
    同じ回は、題名そのもの（_ep の t:）かシリーズ＋話数（e:）が同じもの。どちらかでつながれば同じ組にする。
    3日以上にわたって同じ題名で録られている組は、毎回同じ題名の番組（「孤独のグルメ全話イッキ見！」）とみなして組にしない。
    残すのは1本:
      同じ局・同じ開始時刻で内蔵と USB にある組  ダビングの元が残っているとみて USB を残す（移動の「完了」と同じ）
      それ以外                                長いほう（途中で切れた録画を候補にする。CITY THE ANIMATION ＃13 の 98 秒）
      長さも同じなら（大きさが最大の9割以上）   プロテクト中、USB 上、古いほうの順で残す
    録画中の録画と、USB へダビング中の組（bdrec.dubbing）は候補にしない（ムーブなら終わると本体が元を消す）。
    2026-12-20 の 650 本で 3 組。"""
    parent = {}

    def find(a):
        while parent.setdefault(a, a) != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a
    for t in titles:
        for k in _ep(t.get('title', '')):
            parent[find('id:' + t['id'])] = find(k)
    groups = {}
    for t in titles:
        groups.setdefault(find('id:' + t['id']), []).append(t)
    out = {}
    busy = bdrec.dubbing(titles)
    for G in groups.values():
        if len(G) < 2 or len({t.get('scheduledStartDateTime', '')[:10] for t in G}) >= 3 and len(G) >= 3:
            continue
        dest = lambda t: t.get('recordDestinationID', 'HDD')
        slot = lambda t: (t.get('broadcastingType'), t.get('scheduledChannelID'), t.get('scheduledStartDateTime'))
        copies = len({slot(t) for t in G}) == 1 and len({dest(t) for t in G}) > 1
        if copies and any(t['id'] in busy for t in G):
            for t in G:
                out[t['id']] = {'keep': True, 'dubbing': True, 'others': [x['id'] for x in G if x is not t],
                                'why': 'USB へダビング中。終わると、ムーブなら本体が元を消す（消えなければ、そのとき削除候補にする）'}
            continue
        if copies:
            keep = next(t for t in G if dest(t) == 'USBHDD')
            why = 'ダビングの元（同じ局・開始時刻の録画が USB にある）'
        else:
            # 大きさが最大の9割以上なら同じ長さとみなす（同じ回でも数十 MB は違う。ベルルスコーニは 3156 と 3136）
            top = max(int(t.get('recordSize') or 0) for t in G)
            full = [t for t in G if int(t.get('recordSize') or 0) >= 0.9 * top]
            keep = min(full, key=lambda t: (t.get('titleProtectFlag') != '1', dest(t) != 'USBHDD',
                                            t.get('scheduledStartDateTime', '')))
            why = None
        for t in G:
            others = [x['id'] for x in G if x is not t]
            if t is keep:
                out[t['id']] = {'keep': True, 'why': f'同じ回の録画がほかに {len(others)} 本ある（これを残す）', 'others': others}
            elif t.get('recordingFlag') != '1':
                w = why or ('途中で切れているか短い' if int(t.get('recordSize') or 0) < 0.9 * int(keep.get('recordSize') or 0)
                            else '同じ回の録画が残る')
                out[t['id']] = {'keep': False, 'why': w, 'others': others}
    return out


def plan(c, events, schedules, titles, now=None):
    """書き込みをせずに、当たった番組をどうするかを決める。[(番組, 判定, 説明)]。
    判定: reserve（予約する）、reserved（予約がある）、gone（このツールが予約したが一覧に無い。作り直さない）、
    conflict（作ったら重複になったので外した）、device（本体の毎回録画が録る見込み）、busy（チューナーが埋まっている）、
    recorded（録画済みの回）、rerun（再放送として除く）"""
    now = now or time.strftime('%Y-%m-%dT%H:%M:%S')
    idx, cov = epg.reserved_index(schedules), epg.covering(schedules)
    spans = [_span(s.get('scheduledStartDateTime', ''), s.get('scheduledDuration'))
             for s in schedules if s.get('reservationCreatorID') != '1100' and s.get('scheduledStartDateTime')]
    eps, have = recorded_index(events, titles)
    seen = {}
    if c['rerun']:
        for s in schedules:
            if s.get('reservationCreatorID') != '1100':
                for k in eps(s.get('title', '')):
                    seen.setdefault(k, f'{s.get("scheduledStartDateTime", "")[5:16].replace("T", " ")} に予約あり')
    mine = c.get('reserved', {})
    out = []
    for x in sorted((x for x in events if x['start'][:19] > now and matches(c, x)), key=lambda x: x['start']):
        key = f'{x["bt"]}:{x["sid"]}:{x["eid"]}'
        s = epg.find_reserved(x, idx)
        normal = s is not None and s.get('reservationCreatorID') != '1100'
        ks = eps(x['title'])
        got = next((have[k] for k in ks if k in have), None)
        dup = next((seen[k] for k in ks if k in seen), None) if c['rerun'] else None
        if key in mine and mine[key].get('conflict'):
            out.append((x, 'conflict', '作ったら重複になったので外した'))
        elif key in mine and not normal:
            out.append((x, 'gone', 'このツールが予約したが、今は一覧に無い（消された）。作り直さない'))
        elif normal:
            out.append((x, 'reserved', ('' if key in mine else 'ほかの予約あり') + (f'。{got}' if got else '')))
            for k in ks:
                seen.setdefault(k, '予約あり')
        elif got:
            out.append((x, 'recorded', got))
        elif dup:
            out.append((x, 'rerun', f'同じ回（{dup}）'))
        elif (why := bdrec.unwanted(x['title'])):
            out.append((x, 'skip', why + 'なので予約しない'))
        elif cov(x) is not None:
            out.append((x, 'device', '本体の毎回録画が録る見込み'))
            for k in ks if c['rerun'] else ():
                seen.setdefault(k, f'{x["start"][5:16].replace("T", " ")} を本体の毎回録画が録る見込み')
        else:
            a, b = _span(x['start'], x['duration'])
            n = _busy(spans, a, b)
            if n >= USE:
                out.append((dict(x, overlap=bdrec.overlapping(schedules, x['start'], x['duration'])[1]), 'busy',
                            f'その時間は予約が {n} 本重なる（チューナー {TUNERS} つのうち1つは空けておく）'))
                continue
            out.append((x, 'reserve', ''))
            spans.append((a, b))
            for k in ks if c['rerun'] else ():
                seen[k] = f'{x["start"][5:16].replace("T", " ")} の回'
    return out


def _too_many(c, P):
    new = [x for x, what, _ in P if what == 'reserve']
    if len(new) <= MAX_NEW:
        return None
    ex = '、'.join(dict.fromkeys(x['title'][:20] for x in new))
    return (f'予約する回が {len(new)} 件あり、上限（{MAX_NEW} 件）を超えるので作らなかった。'
            f'条件が広すぎないか確かめてください（当たった番組: {ex[:200]}）')


# --- 書き込み ---
def add(recorder_id, body):
    w = load(recorder_id)
    c = validate(body)
    if any({k: x.get(k) for k in c} == c for x in w['entries']):
        raise ValueError('同じ条件がもうある')
    c |= {'id': f'a{int(time.time() * 1000):x}', 'added': time.strftime('%Y-%m-%d %H:%M'), 'reserved': {}, 'log': []}
    _log(c, '条件を追加した（' + describe(c) + '）')
    w['entries'].append(c)
    save(recorder_id, w)
    return c


def update(recorder_id, cid, body):
    """条件を変える。作った予約はそのまま（消したいものは予約の一覧で消す）。"""
    w = load(recorder_id)
    c = next((x for x in w['entries'] if x['id'] == cid), None)
    if c is None:
        raise ValueError('その条件はもう無い（再読み込みしてください）')
    c.update(validate(body))
    c.pop('error', None)
    _log(c, '条件を変えた（' + describe(c) + '）')
    save(recorder_id, w)
    return c


def remove(recorder_id, cid):
    """条件を消す（作った予約は消さない）。"""
    w = load(recorder_id)
    n = len(w['entries'])
    w['entries'] = [x for x in w['entries'] if x['id'] != cid]
    save(recorder_id, w)
    return {'removed': len(w['entries']) < n}


def describe(c):
    return ' ・ '.join(filter(None, [
        ('いずれか: ' if c['logic'] == 'OR' and len(c['keywords']) > 1 else '') + ' '.join(c['keywords']),
        ' '.join('−' + k for k in c['exclude']), bdrec.GENRES[c['genre']] if c['genre'] is not None else '',
        bdrec.PREF_BANDS[c['band']] if c['band'] != 'ALL' else '', TIME_LABEL[c['time']] if c['time'] != 'ALL' else '',
        SCOPES[c['scope']] + 'から探す', '同じ回を2回予約しない' if c['rerun'] else '',
        bdrec.QUALITIES[c['quality']], bdrec.DEST_LABEL[c['dest']]]))


def targets(w, events, names):
    """対象の局の番組だけにする。names は局名（epg.saved_names）。局名を一度も取っていなければ局では絞らない。"""
    off = {(x['bt'], x['sid']) for x in w.get('exclude_channels', [])}
    return [x for x in events if (x['bt'], x['sid']) not in off and (not names or (x['bt'], x['sid']) in names)]


def set_channel(recorder_id, bt, sid, exclude, names, why='利用者が外した'):
    """局を外す（exclude=True）・戻す。"""
    if bt not in epg.FILES or not isinstance(sid, int):
        raise ValueError('局の値が不正')
    w = load(recorder_id)
    _exclude(w, bt, sid, names, why) if exclude else \
        w.update(exclude_channels=[x for x in w.get('exclude_channels', []) if (x['bt'], x['sid']) != (bt, sid)])
    print('autorec-channel:', bdrec.HOST, bt, sid, '外した' if exclude else '戻した', why, file=sys.stderr)
    save(recorder_id, w)
    return {'exclude_channels': w.get('exclude_channels', [])}


def _exclude(w, bt, sid, names, why):
    L = w.setdefault('exclude_channels', [])
    if not any((x['bt'], x['sid']) == (bt, sid) for x in L):
        L.append({'bt': bt, 'sid': sid, 'name': epg.channel({'bt': bt, 'sid': sid}, names), 'why': why,
                  'added': time.strftime('%Y-%m-%d %H:%M')})


def _conflicts(schedules):
    return {s['id'] for s in schedules if s.get('conflictID', '0') not in ('', '0')}


def step(recorder_id, ids=None):
    """条件を1回進める。番組表で当たった回を予約する（書き込みはこれと、重複になったときの取り消しだけ）。
    予約の作成は bdrec.create_from_event が一覧を読み直して確かめる。1件の失敗で他を止めない。"""
    w = load(recorder_id)
    active = [c for c in w['entries'] if ids is None or c['id'] in ids]
    if not active:
        return {'stepped': [], 'entries': w['entries']}
    schedules = bdrec.fetch_schedules()
    titles = bdrec.fetch_all()
    need = {BANDS[c['band']] for c in active}
    bts = sorted(epg.FILES if None in need else need)
    names = epg.saved_names(recorder_id)
    events = targets(w, [x for bt in bts for x in epg.events(bt)], names)
    made = 0
    off = set()  # この回の確認で 831 になった局
    full = False  # 836（本体の予約が満杯）が出たら、この回の確認ではもう送らない
    for c in active:
        try:
            P = plan(c, events, schedules, titles)
            msg = _too_many(c, P)
            if msg:
                if c.get('error') != msg:
                    _log(c, msg)
                c['error'] = msg
                continue
            c.pop('error', None)
            prev = c.pop('failed', {})  # 回ごとの前回の失敗。同じ失敗は記録に1回だけ書く
            failed = {}
            for x, what, _ in P:
                if what != 'reserve' or (x['bt'], x['sid']) in off:
                    continue
                key = f'{x["bt"]}:{x["sid"]}:{x["eid"]}'
                if full:
                    if key in prev:
                        failed[key] = prev[key]
                    continue
                label = f'{x["start"][5:16].replace("T", " ")} {epg.channel(x, names)} {x["title"]}'
                before = _conflicts(schedules)
                try:
                    r = bdrec.create_from_event(x, '1', c['quality'], c['dest'])
                except bdrec.SoapError as err:
                    if 'errorCode=831 ' in str(err) + ' ':
                        off.add((x['bt'], x['sid']))
                        _exclude(w, x['bt'], x['sid'], names, f'831 で断られた（受信できない局）: {label}')
                        _log(c, f'{epg.channel(x, names)} は受信できない局として断られた（831）ので、対象の局から外した: {label}')
                        continue
                    msg = f'予約できなかった: {label}（{bdrec.create_error(err)}）'
                    if prev.get(key) != msg:  # 30分ごとに同じ失敗を書き連ねない
                        _log(c, msg)
                    failed[key] = msg
                    full = full or bdrec.error_code(err) == bdrec.FULL
                    continue
                c.setdefault('reserved', {})[key] = {'start': x['start'], 'title': x['title'], 'schedule_id': r['id']}
                schedules = bdrec.fetch_schedules()
                new_conf = _conflicts(schedules) - before
                if new_conf:
                    # 本体の判定で重複になった。作った予約を消して、ほかの予約を守る。その回は以後作らない
                    s = next((y for y in schedules if y['id'] == r['id']), None)
                    d = bdrec.delete_schedules([{'id': r['id'], 'key': bdrec.schedule_key(s) if s else ''}])
                    c['reserved'][key]['conflict'] = True
                    _log(c, f'予約したが重複（{len(new_conf)} 件）になったので' +
                         ('外した' if d['gone'] else f'外そうとしたが外せなかった（{d["results"][0]["error"]}）') + f': {label}')
                    schedules = bdrec.fetch_schedules()
                    continue
                made += 1
                _log(c, f'予約した: {label}' + ('。同じ番組のおまかせ予約を外した' if r.get('removed_auto') else ''))
            if failed:
                c['failed'] = failed
                c['error'] = next(iter(failed.values())) + (f' ほか {len(failed) - 1} 回' if len(failed) > 1 else '')
        except (bdrec.SoapError, ValueError) as err:
            c['error'] = str(err)
            _log(c, f'失敗: {err}')
    # 終わった回の控えは、8日より前のものを捨てる（同じ回の照合は録画一覧で足りる）
    old = (datetime.now() - timedelta(days=8)).strftime('%Y-%m-%dT%H:%M:%S')
    for c in active:
        c['reserved'] = {k: v for k, v in c.get('reserved', {}).items() if v['start'][:19] > old}
    save(recorder_id, w)
    return {'stepped': [c['id'] for c in active], 'made': made, 'entries': w['entries']}


# --- 画面用（書き込みはしない） ---
_titles = {}


def recorded(recorder_id, max_age=600):
    hit = _titles.get(recorder_id)
    if not hit or time.time() - hit[0] > max_age:
        hit = _titles[recorder_id] = (time.time(), bdrec.fetch_all())
    return hit[1]


def _events(recorder_id):
    """本体の今の番組表。待機中で読めなければ保存した番組表（その旨を返す）。"""
    try:
        return [x for bt in epg.FILES for x in epg.events(bt)], None
    except bdrec.SoapError as e:
        rows = epg.saved(recorder_id)
        if not rows:
            raise
        return [x for x, _, _ in rows], f'本体の番組表を読めないので、保存した番組表で見ています（{e}）'


def _plan_json(P, names):
    return [{'start': x['start'][:16].replace('T', ' '), 'channel': epg.channel(x, names), 'title': x['title'],
             'what': what, 'why': why, 'overlap': [bdrec.schedule_json(s, names) for s in x.get('overlap', ())]}
            for x, what, why in P]


def preview(recorder_id, body, names):
    """条件を保存する前に、当たる番組と判定を見せる。"""
    c = validate(body) | {'reserved': {}}
    ev, note = _events(recorder_id)
    ev = targets(load(recorder_id), ev, names)
    P = plan(c, ev, bdrec.fetch_schedules(), recorded(recorder_id))
    return {'plan': _plan_json(P, names), 'error': _too_many(c, P), 'note': note, 'describe': describe(c)}


def status(recorder_id, names, schedules=None):
    w = load(recorder_id)
    if not w['entries']:
        return w
    try:
        ev, note = _events(recorder_id)
        ev = targets(w, ev, names)
        schedules = schedules if schedules is not None else bdrec.fetch_schedules()
        titles = recorded(recorder_id)
    except bdrec.SoapError as e:
        ev, note = None, str(e)
    for c in w['entries']:
        c['name'], c['describe'] = name(c), describe(c)
        P = plan(c, ev, schedules, titles) if ev is not None else []
        c['plan'] = _plan_json(P, names)
        over = _too_many(c, P)
        if over and not c.get('error'):
            c['error'] = over
        c['made'] = len([v for v in c.pop('reserved', {}).values() if not v.get('conflict')])
    w['note'] = note
    return w
