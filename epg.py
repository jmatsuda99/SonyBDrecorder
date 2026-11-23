#!/usr/bin/env python3
"""レコーダーが LAN に出している番組表（8日分）を読む・保存する・検索する。

  ./epg.py fetch                          番組表を取得して epg/<レコーダー>/ に保存する
  ./epg.py search 語 [語 …] [-b BS] [-g 7] [--title] [--past] [--all]
                                          ● は予約済み、○ は毎回録画の予約が録る見込みの回（推定）
                                          保存した番組表を検索する（語は AND、-語 は除外。全角・半角はそろえる）
  共通: -r <名前|IP> で recorders.json のレコーダーを選ぶ（既定は先頭）

  http://<レコーダー>:60151//EPG_{TRD,BS,CS}EPG_FILE.dat   （パスはホストの直後に / が2つ）

形式は bdzbridge の docs/epg-format.md（BDZ-FBT4100 の実測）。BDZ-ZT2000 でも同じで、event_id・開始時刻・長さが
予約一覧の desiredMatchingID と 104 件すべて一致した（2026-11-22）。全バイトを 0x9D で XOR した zlib ストリームの
連結（1ストリーム＝1サービス）。時刻は JST の壁時計の秒（UNIX 時刻 + 32400）。題名は UTF-8 で、英数字は全角が多い。
@EVT の 44〜55 バイトは 6 個の uint16（題名の長さ、概要の長さ、概要の位置、詳細の位置、詳細の長さ、終わり）。
位置は 56 バイト目から数える。2026-11-23 の 26,911 件すべてで、概要・詳細の位置がこの並びと合った。
詳細は「番組内容」「出演者」などの見出しつきの文。

保存は本体が出したファイルをそのまま置く（解釈を変えても取り直さずに済むように）。60151 番は待機中は閉じているので、
保存した番組表なら待機中でも検索できる。局名も取得のときに控える。
"""
import argparse
import json
import os
import re
import struct
import sys
import time
import unicodedata
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone

import bdrec

HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.join(HERE, 'epg')
FILES = {'2': 'TRD', '3': 'BS', '4': 'CS'}  # broadcastingType → ファイル名
BANDS = {'2': '地デジ', '3': 'BS', '4': 'CS'}
CACHE_SEC = 3600  # 本体は毎日 00:51 ごろに作り直す（bdzbridge）
_cache = {}
_saved = {}  # 保存した番組表の読み込み結果。(フォルダ, 放送波) → (mtime, [(番組, 照合用の文字列)])
# ARIB の追加記号（私用領域）。待ちで使うものだけ印として残し、ほかは捨てる。
# 画面に出ない文字なので、直に書くと書き直しのときに消える（2026-11-23 に一度消え、全番組が「再」になった）。\u で書く
MARKS = {'\ue193': '新', '\ue194': '初', '\ue192': '再', '\ue195': '終'}


def _decode(raw):
    data = bytes(b ^ 0x9D for b in raw)
    while data:
        d = zlib.decompressobj()
        yield d.decompress(data)
        data = d.unused_data


def _clean(title):
    marks = {m for c, m in MARKS.items() if c in title}
    return ''.join(c for c in title if not '\ue000' <= c <= '\uf8ff').strip(), marks


def _text(b):
    return _clean(b.decode('utf-8', 'replace'))[0]


def _parse(srv, bt):
    if srv[:4] != b'@SRV':
        return []
    sid = struct.unpack('>H', srv[8:10])[0]
    out, p = [], 156
    while p + 16 <= len(srv) and srv[p:p + 4] == b'@DAY':
        end = p + struct.unpack('>I', srv[p + 8:p + 12])[0]
        q = p + 16
        while q + 56 <= end and srv[q:q + 4] == b'@EVT':
            eid, elen = struct.unpack('>HH', srv[q + 6:q + 10])
            flags = srv[q + 10]
            if not (flags & 0x40 and not flags & 0x20):  # 参照形（サブチャンネルの同時放送）は親の側で拾う
                st, en = struct.unpack('>II', srv[q + 16:q + 24])
                tl, sl, so, do, dl = struct.unpack('>5H', srv[q + 44:q + 54])
                b = q + 56
                title, marks = _clean(srv[b:b + tl].decode('utf-8', 'replace'))
                out.append({'bt': bt, 'sid': sid, 'eid': eid, 'title': title, 'marks': sorted(marks),
                            'start': datetime.fromtimestamp(st, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S+0900'),
                            'duration': en - st, 'genre': srv[q + 30] >> 4,
                            'desc': _text(srv[b + so:b + so + sl]), 'detail': _text(srv[b + do:b + do + dl])})
            if elen == 0:
                break
            q += elen
        p = end
    return out


def _parse_file(raw, bt):
    return [x for srv in _decode(raw) for x in _parse(srv, bt)]


def _download(bt):
    url = f'http://{bdrec.HOST}:60151//EPG_{FILES[bt]}EPG_FILE.dat'
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            return r.read()
    except OSError as e:
        raise bdrec.SoapError(f'番組表を読めない（{url}）: {e}') from None


def events(bt):
    """その放送波の全番組を本体から読む。1時間キャッシュする（レコーダーごと）。"""
    key = (bdrec.HOST, bt)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SEC:
        return hit[1]
    ev = _parse_file(_download(bt), bt)
    _cache[key] = (time.time(), ev)
    return ev


# --- 保存 ---
def _dir(recorder_id):
    return os.path.join(DIR, re.sub(r'[^0-9A-Za-z_.-]', '_', recorder_id))


def _write(path, data):
    with open(path + '.tmp', 'wb') as f:
        f.write(data)
    os.replace(path + '.tmp', path)


def fetch(recorder_id):
    """3つの放送波の番組表を本体から読んで保存する。読めない放送波や番組が0件の放送波は、前に保存したものを残す
    （読めなかったことで保存が減らないように）。局名も控える（読めなければ前のものを残す）。"""
    d = _dir(recorder_id)
    os.makedirs(d, exist_ok=True)
    bands = {}
    for bt, name in FILES.items():
        try:
            raw = _download(bt)
            ev = _parse_file(raw, bt)
            if not ev:
                raise bdrec.SoapError('番組が0件だった')
            _write(os.path.join(d, name + '.dat'), raw)
            _cache[(bdrec.HOST, bt)] = (time.time(), ev)
            bands[bt] = {'events': len(ev), 'error': None}
        except (bdrec.SoapError, zlib.error, struct.error) as e:
            bands[bt] = {'events': None, 'error': str(e)}
    # 読めない放送波は飛ばされ、局の数も読むたびに 61〜62 と揺れた（2026-11-23）ので、前の控えに足す形にする
    names = bdrec.channel_names()
    if names:
        _write(os.path.join(d, 'names.json'), json.dumps(
            [[bt, sid, n] for (bt, sid), n in sorted((saved_names(recorder_id) | names).items())],
            ensure_ascii=False).encode())
    return {'bands': bands, 'names': len(names), 'saved': info(recorder_id)}


def info(recorder_id):
    """保存した放送波ごとの取得時刻（ファイルの更新時刻）。"""
    d = _dir(recorder_id)
    out = {}
    for bt, name in FILES.items():
        p = os.path.join(d, name + '.dat')
        if os.path.exists(p):
            out[bt] = datetime.fromtimestamp(os.path.getmtime(p)).strftime('%Y-%m-%d %H:%M')
    return out


def saved_names(recorder_id):
    try:
        with open(os.path.join(_dir(recorder_id), 'names.json')) as f:
            return {(bt, sid): n for bt, sid, n in json.load(f)}
    except FileNotFoundError:
        return {}


def _norm(s):
    return unicodedata.normalize('NFKC', s).lower()


def saved(recorder_id):
    """保存した番組表の [(番組, 照合用の題名, 照合用の題名＋概要＋詳細)]。ファイルが変わったときだけ読み直す。"""
    d = _dir(recorder_id)
    out = []
    for bt, name in FILES.items():
        p = os.path.join(d, name + '.dat')
        try:
            mt = os.path.getmtime(p)
        except FileNotFoundError:
            continue
        hit = _saved.get((d, bt))
        if not hit or hit[0] != mt:
            with open(p, 'rb') as f:
                ev = _parse_file(f.read(), bt)
            hit = (mt, [(x, _norm(x['title']), _norm('\n'.join((x['title'], x['desc'], x['detail'])))) for x in ev])
            _saved[(d, bt)] = hit
        out += hit[1]
    return out


# --- 検索 ---
def words(q):
    """空白で区切った語。-語 は除外。番組表の中を探すだけなので、空白で分けても機器の条件のような害は無い。"""
    inc, exc = [], []
    for w in _norm(q).split():
        if w.startswith('-') and len(w) > 1:
            exc.append(w[1:])
        elif w != '-':
            inc.append(w)
    return inc, exc


def search(rows, q='', bt=None, genre=None, sid=None, title_only=False, past=False, channels=None, now=None):
    """rows は saved() の結果。語はすべて含み、除外語はどれも含まない番組を、開始時刻の順で返す。
    past=False なら、終わった番組は除く。channels（(放送波, 局) の集合）を渡すと、その局だけにする。"""
    inc, exc = words(q)
    now = (now or datetime.now()).strftime('%Y-%m-%dT%H:%M:%S')
    out = []
    for x, t, full in rows:
        if bt and x['bt'] != bt or genre is not None and x['genre'] != genre or sid is not None and x['sid'] != sid:
            continue
        if channels is not None and (x['bt'], x['sid']) not in channels:
            continue
        if not past and _end(x) <= now:
            continue
        s = t if title_only else full
        if all(w in s for w in inc) and not any(w in s for w in exc):
            out.append(x)
    return sorted(out, key=lambda x: (x['start'], x['bt'], x['sid']))


def _end(x):
    st = datetime.strptime(x['start'][:19], '%Y-%m-%dT%H:%M:%S')
    return (st + timedelta(seconds=x['duration'])).strftime('%Y-%m-%dT%H:%M:%S')


def reserved_index(schedules):
    """予約一覧から、番組 ID（放送波・局・event_id）と、局＋開始時刻の引き当て表を作る。
    本体の予約は desiredMatchingID の第3欄が 0x0 なので、局は scheduledChannelID から取る。"""
    by_eid, by_key = {}, {}
    for s in schedules:
        bt = s.get('broadcastingType', '')
        sid = int(s.get('scheduledChannelID') or '0', 16)
        m = s.get('desiredMatchingID', '').split(',')
        if len(m) >= 4 and re.fullmatch(r'0x[0-9a-fA-F]+', m[3]):
            by_eid[(bt, sid, int(m[3], 16))] = s
        by_key[(bt, sid, s.get('scheduledStartDateTime', '')[:16])] = s
    return by_eid, by_key


def find_reserved(x, index):
    by_eid, by_key = index
    return by_eid.get((x['bt'], x['sid'], x['eid'])) or by_key.get((x['bt'], x['sid'], x['start'][:16]))


# シリーズ予約の照合用の題名。番組表の見出しにシリーズの番号は無く（2026-11-23、どの番組も同じ値）、本体が何で
# 追っているかは見えないので、題名で推定する。bdrec.series は「ドラマ１０『会社員』…」を「ドラマ10」にまとめるほど広く、
# ここでは使わない。頭の［生］などを落とし、話数（第1戦・#9・(7)・▼）の手前までを取る
_HEAD = re.compile(r'^\s*([\[【(][^\]】)]{0,8}[\]】)]\s*)+')
_CUT = re.compile(r'\s*(第\s*\d|[#＃]\s*\d|\(\s*\d|[▼▽])')


def series_key(title):
    s = _HEAD.sub('', unicodedata.normalize('NFKC', _clean(title)[0]))
    # 「テレビアニメ『鬼滅の刃』…」のような枠の名前は、かぎかっこの中を使う（枠の名前だと同じ局の別番組に当たる）
    m = re.match(r'([^「]{1,12}?)\s*「([^」]+)」', s)
    if m and bdrec._FRAME.match(m.group(1).strip()):
        return m.group(2).strip().lower()
    m = _CUT.search(s)
    if m and m.start() > 0:
        s = s[:m.start()]
    else:
        # 話数が無い題名は、副題が毎回変わる（「英雄たちの選択　十二代将軍・…」）ので最初の空白で切る。
        # 頭が「アニメ」のような枠の名前なら、その次の語を使う。話数の手前まで空白で切ると「ＮＨＫニュース」が
        # 局の別のニュース番組 38 件に当たったので、話数があるときは切らない
        t = s.split()
        if len(t) > 1 and bdrec._FRAME.match(t[0]):
            t = t[1:]
        if t:
            s = t[0] if len(t[0]) >= 3 else ' '.join(t[:2])
    return s.strip(' (・:-').lower()


def title_head(title):
    """前方一致で比べる題名（頭の［生］などを落とし、全角・半角と空白をそろえる）。"""
    return re.sub(r'\s+', ' ', _HEAD.sub('', unicodedata.normalize('NFKC', _clean(title)[0]))).strip().lower()


def episode_key(title, source=False):
    """同じ回かを見分ける題名の後ろ半分（話数から後ろ。空白と末尾の【字】などを落とす）。話数が無ければ、series_key と
    同じく最初の空白（頭が枠の名前ならその次）から後ろの副題。どちらも無ければ None。
    source=True なら (目印, 話数から取ったか) を返す。副題は毎回同じこともある（「ＮＨＫニュース　おはよう日本」）ので、
    使う側で、多くの日に出る副題は目印にしない。
    J SPORTS は生中継のあと同じ回を「再」の印なしで流し、題名の頭も「［生］ＵＣＩシクロクロスＷ杯」と
    「ＵＣＩシクロクロスＷ杯２６／２７」で違うが、「第１戦 オストラバ」から後ろは同じだった（2026-11-23）。"""
    s = _HEAD.sub('', unicodedata.normalize('NFKC', _clean(title)[0]))
    m = _CUT.search(s)
    marked = bool(m and m.start() > 0)
    if marked:
        ep = s[m.start():]
    else:
        t = s.split()
        if len(t) > 1 and bdrec._FRAME.match(t[0]):
            t = t[1:]
        n = 1 if t and len(t[0]) >= 3 else 2
        ep = ' '.join(t[n:])
    ep = re.sub(r'(\s*[\[【][^\]】]*[\]】])+\s*$', '', ep)
    k = re.sub(r'\s+', '', ep).lower() or None
    return (k, marked) if source else k


DAYS = {'d': range(1, 8), 'w15': range(1, 6), 'w16': range(1, 7), **{f'w{i}': (i,) for i in range(1, 8)}}


def covering(schedules):
    """毎回録画の予約（シリーズ・毎週・毎日など）が、後の回として録る見込みの番組を引く関数を返す。
    シリーズ（S…）は同じ局で、番組の照合用の題名が予約のもので始まるもの。毎週・毎日などは同じ局・同じ開始時刻で、
    その曜日に当たるもの。どちらも予約の開始以後の番組だけ。本体の判定を見たわけではない（推定）。"""
    rec = [s for s in schedules if s.get('scheduledConditionID', '1') not in ('', '1')]
    by_ch = {}
    for s in rec:
        k = (s.get('broadcastingType', ''), int(s.get('scheduledChannelID') or '0', 16))
        by_ch.setdefault(k, []).append((s, series_key(s.get('title', ''))))

    def find(x):
        for s, key in by_ch.get((x['bt'], x['sid']), []):
            st, c = s.get('scheduledStartDateTime', ''), s.get('scheduledConditionID', '')
            if x['start'][:16] < st[:16]:
                continue
            if c.startswith('S'):
                if len(key) >= 3 and series_key(x['title']).startswith(key):
                    return s
            elif c in DAYS and x['start'][11:16] == st[11:16]:
                if datetime.strptime(x['start'][:10], '%Y-%m-%d').isoweekday() in DAYS[c]:
                    return s
        return None
    return find


def channel(x, names):
    return names.get((x['bt'], x['sid'])) or f'{BANDS[x["bt"]]} 0x{x["sid"]:04x}'


# --- CLI ---
def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('-r', '--recorder', help='recorders.json の name か host（既定は先頭）')
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('fetch')
    s = sub.add_parser('search')
    s.add_argument('words', nargs='*', help='語（AND）。-語 で除外')
    s.add_argument('-b', '--band', choices=['TRD', 'BS', 'CS'], help='放送波')
    s.add_argument('-g', '--genre', type=int, help='ジャンルの番号（0=ニュース … 7=アニメ／特撮）')
    s.add_argument('--title', action='store_true', help='番組名だけを探す（既定は番組内容・出演者も）')
    s.add_argument('--past', action='store_true', help='終わった番組も出す')
    s.add_argument('--all', action='store_true', help='本体の局一覧に無い局（未契約の CS・サブチャンネルなど）も出す')
    s.add_argument('-v', '--verbose', action='store_true', help='概要も出す')
    a = p.parse_args()
    rs = bdrec.load_recorders()
    rec = next((r for r in rs if a.recorder in (r['name'], r['host'], r['id'])), None) if a.recorder else rs[0]
    if rec is None:
        sys.exit(f'レコーダーが無い: {a.recorder}（候補: {", ".join(r["name"] for r in rs)}）')
    bdrec.use(rec)
    if a.cmd == 'fetch':
        r = fetch(rec['id'])
        for bt, b in r['bands'].items():
            print(f'{BANDS[bt]}: ' + (f'{b["events"]} 番組' if b['error'] is None else f'失敗（{b["error"]}）'))
        print(f'局名: {r["names"]} 局' if r['names'] else '局名: 読めなかった（前に控えたものを使う）')
        if any(b['error'] for b in r['bands'].values()):
            sys.exit(1)
        return
    if not info(rec['id']):
        sys.exit('番組表が保存されていない。先に ./epg.py fetch')
    bt = {v: k for k, v in FILES.items()}.get(a.band)
    names = saved_names(rec['id'])
    R = search(saved(rec['id']), ' '.join(a.words), bt=bt, genre=a.genre, title_only=a.title, past=a.past,
               channels=None if a.all or not names else set(names))
    try:
        S = bdrec.fetch_schedules()
        idx, cov = reserved_index(S), covering(S)
    except bdrec.SoapError:
        idx = None
    for x in R:
        mark = '' if idx is None else '●' if find_reserved(x, idx) else '○' if cov(x) else '　'
        print(f'{mark}{x["start"][5:16].replace("T", " ")} {x["duration"] // 60:>4}分 {channel(x, names)[:12]:<12} {x["title"]}')
        if a.verbose and x['desc']:
            print('      ' + x['desc'][:120])
    got = ', '.join(f'{BANDS[k]} {v}' for k, v in info(rec['id']).items())
    print(f'{len(R)} 件（保存した番組表: {got}）' + ('' if idx is not None else '。予約一覧を読めないので予約済みの印は無し'),
          file=sys.stderr)


if __name__ == '__main__':
    main()
