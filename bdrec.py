#!/usr/bin/env python3
"""Sony BDZ レコーダーの録画一覧表示と削除。

  bdrec.py list [-g 文字列] [--old]       録画一覧（番号・TitleID・ディスク・日時・長さ・タイトル）
  bdrec.py delete <番号|TitleID> ...      確認のうえ削除（--yes で確認省略）
  bdrec.py protect <番号|TitleID> ...     プロテクトを掛ける（--off で外す）
  bdrec.py schedule [-g 文字列]          予約一覧（おまかせ含む）と、おまかせ・まる録の条件
  bdrec.py discover [--save]             LAN の BDZ を探す（--save で recorders.json に追記）
  共通: -r <名前|IP> で recorders.json のレコーダーを選ぶ（既定は先頭）

番号は実行時に取り直した一覧（list と同じ並び・同じ絞り込み）に対して解決する。
プロテクト中・録画中のタイトルは削除しない。
内蔵 HDD と USB HDD の両方を扱う（X_GetTitleList を録画先ごとに読み、X_DeleteTitle で削除）。
"""
import argparse
import html
import json
import os
import re
import socket
import sys
import unicodedata
from datetime import datetime, timedelta
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

HOST = os.environ.get('BDREC_HOST', '192.168.1.14')
PORT = int(os.environ.get('BDREC_PORT', '64220'))
XSRS = ('/XSRS', 'urn:schemas-xsrs-org:service:X_ScheduledRecording:2')
PVR = ('/X_PvrControl', 'urn:schemas-s-bras-org:service:X_PvrControl:1')
NS = '{urn:schemas-xsrs-org:metadata-1-0/x_srs/}'


RECORDERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'recorders.json')


class SoapError(Exception):
    pass


# --- レコーダーの選択 ---
def load_recorders():
    """recorders.json の [{name, host, port}]。無ければ BDREC_HOST の1台。"""
    try:
        with open(RECORDERS_FILE) as f:
            rs = json.load(f)
    except FileNotFoundError:
        rs = [{'name': HOST, 'host': HOST, 'port': PORT}]
    for r in rs:
        r.setdefault('port', 64220)
        r.setdefault('name', r['host'])
        r['id'] = f'{r["host"]}:{r["port"]}'
    return rs


def use(rec):
    """以後の call() の接続先を切り替える。"""
    global HOST, PORT
    HOST, PORT = rec['host'], int(rec['port'])


def probe(host, port=64220, timeout=1.5):
    """host が BDZ なら description.xml の要点を返す。違えば None。"""
    try:
        with urllib.request.urlopen(f'http://{host}:{port}/description.xml', timeout=timeout) as r:
            x = r.read(20000).decode('utf-8', 'replace')
    except (OSError, ValueError):
        return None
    g = lambda t: (re.search(rf'<{t}>([^<]*)</{t}>', x) or [None, ''])[1].strip()
    if 'Sony' not in g('manufacturer') and 'BDZ' not in g('modelName'):
        return None
    return {'host': host, 'port': port, 'friendlyName': g('friendlyName'), 'modelName': g('modelName'),
            'modelDescription': g('modelDescription')}


def discover(subnet=None):
    """同じ /24 の全アドレスに description.xml を聞く。待機中で 64220 が閉じているレコーダーは見つからない。"""
    from concurrent.futures import ThreadPoolExecutor
    if subnet is None:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(('192.0.2.1', 9))
            subnet = s.getsockname()[0].rsplit('.', 1)[0]
        finally:
            s.close()
    with ThreadPoolExecutor(64) as ex:
        found = ex.map(lambda i: probe(f'{subnet}.{i}'), range(1, 255))
    return [f for f in found if f]


def cmd_discover(a):
    found = discover()
    for f in found:
        print(f'{f["host"]}:{f["port"]}  {f["friendlyName"]}  ({f["modelDescription"]})')
    print(f'-- {len(found)} 台（電源が入っているレコーダーだけが見つかる）', file=sys.stderr)
    if a.save:
        try:
            with open(RECORDERS_FILE) as fh:
                rs = json.load(fh)
        except FileNotFoundError:
            rs = []
        known = {(r['host'], int(r.get('port', 64220))) for r in rs}
        added = [f for f in found if (f['host'], f['port']) not in known]
        rs += [{'name': f['friendlyName'] or f['host'], 'host': f['host'], 'port': f['port']} for f in added]
        with open(RECORDERS_FILE, 'w') as fh:
            json.dump(rs, fh, ensure_ascii=False, indent=2)
        print(f'{RECORDERS_FILE} に {len(added)} 台を追加（計 {len(rs)} 台）。name は自由に書き換えてよい', file=sys.stderr)


def call(service, action, args):
    path, stype = service
    a = ''.join(f'<{k}>{html.escape(str(v))}</{k}>' for k, v in args.items())
    body = ('<?xml version="1.0" encoding="utf-8"?>'
            '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body>'
            f'<u:{action} xmlns:u="{stype}">{a}</u:{action}></s:Body></s:Envelope>')
    req = urllib.request.Request(
        f'http://{HOST}:{PORT}{path}', body.encode(),
        # 公式アプリと同じく Accept-Language: ja を付ける
        {'Content-Type': 'text/xml; charset="utf-8"', 'Accept-Language': 'ja', 'SOAPACTION': f'"{stype}#{action}"'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        x = e.read().decode('utf-8', 'replace')
        code = re.search(r'<errorCode>([^<]*)', x)
        desc = re.search(r'<errorDescription>([^<]*)', x)
        raise SoapError(f'{action}: HTTP {e.code} errorCode={code and code.group(1)} '
                        f'{desc and desc.group(1) or ""}'.strip()) from None
    except OSError as e:
        raise SoapError(f'{HOST}:{PORT} に接続できない（電源・待機状態を確認）: {e}') from None


# 録画先ごとの X_GetTitleList の検索条件。空だと内蔵 HDD だけを返す。
# 読めない条件は全件扱いになる（bdzbridge docs/xsrs-api.md）ので、受け取った行は recordDestinationID で絞り直す
DESTS = {'HDD': '', 'USBHDD': 'recordDestinationID="USBHDD"'}
DEST_LABEL = {'HDD': '内蔵', 'USBHDD': 'USB'}


def fetch_all():
    """内蔵 HDD と USB HDD の録画をまとめて返す。USB HDD が読めなくても内蔵 HDD の分は返す。"""
    titles = fetch_titles('HDD')
    try:
        titles += fetch_titles('USBHDD')
    except SoapError as e:
        print(f'警告: USB HDD を読めない: {e}', file=sys.stderr)
    return titles


def fetch_titles(dest='HDD'):
    titles, start, total = [], 0, None
    while total is None or start < total:
        x = call(XSRS, 'X_GetTitleList', {'SearchCriteria': DESTS[dest], 'Filter': '*', 'StartingIndex': start,
                                          'RequestedCount': 100, 'SortCriteria': ''})
        total = int(re.search(r'<TotalMatches>(\d+)', x).group(1))
        res = html.unescape(re.search(r'<Result>(.*?)</Result>', x, re.S).group(1))
        items = ET.fromstring(res.encode()).findall(NS + 'item')
        if not items:
            break
        for it in items:
            d = {'id': it.get('id')}
            for c in it:
                d[c.tag.replace(NS, '')] = (c.text or '').strip()
                if c.tag == NS + 'scheduledChannelID':
                    d['broadcastingType'] = c.get('broadcastingType')
            titles.append(d)
        start += len(items)
    if len(titles) != total:
        print(f'警告: {dest} の TotalMatches={total} に対し {len(titles)} 件しか取れていない', file=sys.stderr)
    return [t for t in titles if t.get('recordDestinationID', 'HDD') == dest]


def media_info(dest='HDD'):
    x = html.unescape(call(PVR, 'X_GetMediaInfo', {'recordDestinationID': dest}))
    return {k: int(v) for k, v in re.findall(r'<(remain|total|recordableRemain)>(\d+)<', x)}


def clean(s):
    # 末尾の ARIB 外字（[字][デ] など）は私用領域なので落とす
    return re.sub(r'[-]', '', s).strip()


# --- グループ化 ---
# 話数・副題の始まり。ここより後ろを落とすとシリーズ名になる
_EP = re.compile(r'(第\s*[\d一二三四五六七八九十百〇]+\s*[話回夜部章]|[#＃]\s*\d+|\(\s*\d+\s*\)|episode\s*\d+'
                 r'|ep\.?\s*\d+|request\s*\d+|file\.?\s*\d+|\s\d{1,3}(\s|$)|[「“▽~〜<])', re.I)
# 「」の前がこれなら枠の名前なので、「」の中を番組名とみなす（映画「…」、日5「…」など）
_FRAME = re.compile(r'^(映画|シネマ|ドラマ|(TV|テレビ)?アニメ|日曜アニメ劇場|特別編集版|劇場版|[月火水木金土日]\d'
                    r'|金曜ロードショー|土曜プレミアム|スペシャルドラマ)$', re.I)
# 先頭の枠表示（[新] 【土曜ドラマ】 <ノイタミナ> など）。括弧の外へ食い込まないよう中身は閉じ括弧以外に限る
_LEAD = re.compile(r'^(\s*([\[【(<]\s*(新|終|再|字|解|デ|二|無料|映画|アニメ|夜ドラ|[^\]】)>]{0,6}ドラマ[^\]】)>]{0,3}'
                   r'|連続テレビ小説)[^\]】)>]*[\]】)>]|<[^>]{1,12}>)\s*)+')
_TAIL = re.compile(r'\s*[\[【][^\]】]*[\]】]\s*$')


def series(title):
    """タイトルからシリーズ名を推定する。同じ番組の各話が同じ名前になればよい。"""
    s = unicodedata.normalize('NFKC', clean(title))
    s = _LEAD.sub('', s)
    m = re.match(r'\s*([^「]{1,12}?)\s*「([^」]+)」', s)
    if m and _FRAME.match(m.group(1).strip()):
        s = m.group(2)
    m = _EP.search(s)
    if m and m.start() > 0:
        s = s[:m.start()]
    while _TAIL.search(s):
        s = _TAIL.sub('', s)
    s = re.sub(r'\s+', ' ', s).strip(' ・:-')
    return s or unicodedata.normalize('NFKC', clean(title))


def series_map(titles):
    """id → シリーズ名。series() で1件にしかならなかったものは、先頭の語（4文字以上、末尾の「選」は除く）が
    他の1件と同じならまとめる（「ドキュメント72時間 ○○」のように番組名と副題が空白で区切られる番組）。"""
    first = {t['id']: series(t.get('title', '')) for t in titles}
    count = {}
    for s in first.values():
        count[s] = count.get(s, 0) + 1

    def head(s):
        w = s.split(' ')
        h = ' '.join(w[:2]) if _FRAME.match(w[0]) and len(w) > 1 else w[0]
        h = re.sub(r'\s*選$', '', h)
        return h if len(h) >= 4 and h != s else None

    heads = {}
    for s, n in count.items():
        if n == 1 and head(s):
            heads[head(s)] = heads.get(head(s), 0) + 1
    out = {}
    for i, s in first.items():
        h = head(s) if count[s] == 1 else None
        out[i] = h if h and heads.get(h, 0) > 1 else s
    return out


# genreID（type=3）の上位4ビットが ARIB の大分類
GENRES = ['ニュース／報道', 'スポーツ', '情報／ワイドショー', 'ドラマ', '音楽', 'バラエティ', '映画', 'アニメ／特撮',
          'ドキュメンタリー／教養', '劇場／公演', '趣味／教育', '福祉']


def genre(t):
    g = t.get('genreID', '')
    if not g.isdigit():
        return 'その他'
    major = int(g) >> 4
    return GENRES[major] if major < len(GENRES) else 'その他'


def select(titles, grep=None, old_first=False):
    L = sorted(titles, key=lambda t: t.get('scheduledStartDateTime', ''), reverse=not old_first)
    if grep:
        g = unicodedata.normalize('NFKC', grep).lower()
        L = [t for t in L if g in unicodedata.normalize('NFKC', t.get('title', '')).lower()]
    return L


def fmt(n, t):
    dt = t.get('scheduledStartDateTime', '')[:16].replace('T', ' ')
    sec = int(t.get('scheduledDuration') or 0)
    flags = ('P' if t.get('titleProtectFlag') == '1' else ' ') + ('R' if t.get('recordingFlag') == '1' else ' ')
    return f'{n:4d}  {t["id"]}  {DEST_LABEL.get(t.get("recordDestinationID"), "?"):4}  {dt}  {sec // 3600}:{sec % 3600 // 60:02d}  {flags}  {clean(t.get("title", ""))}'


def cmd_list(a):
    titles = fetch_all()
    L = select(titles, a.grep, a.old)
    for n, t in enumerate(L, 1):
        print(fmt(n, t))
    n = {d: sum(t.get('recordDestinationID') == d for t in titles) for d in DESTS}
    print(f'-- {len(L)} 件表示 / 内蔵 {n["HDD"]} 件・USB {n["USBHDD"]} 件（P=プロテクト R=録画中）', file=sys.stderr)


def cmd_delete(a):
    titles = fetch_all()
    L = select(titles, a.grep, a.old)
    by_id = {t['id'].lower(): t for t in titles}
    targets = []
    for s in a.targets:
        if s.lower().startswith('0x'):
            t = by_id.get(s.lower())
        elif s.isdigit() and 1 <= int(s) <= len(L):
            t = L[int(s) - 1]
        else:
            t = None
        if t is None:
            sys.exit(f'見つからない: {s}（list で番号か TitleID を確認）')
        if t not in targets:
            targets.append(t)
    blocked = [t for t in targets if blocked_reason(t)]
    if blocked:
        for t in blocked:
            print('削除しない（プロテクト中か録画中）:', fmt(0, t), file=sys.stderr)
        sys.exit(1)
    print('次のタイトルを削除します（元に戻せません）:')
    for t in targets:
        print(fmt(L.index(t) + 1 if t in L else 0, t))
    if not a.yes and input(f'{len(targets)} 件を削除しますか？ [y/N] ').strip().lower() != 'y':
        sys.exit('中止しました')
    r = delete_titles(targets)
    for x in r['results']:
        if x['error']:
            print('失敗:', x['id'], x['error'], file=sys.stderr)
        else:
            print('削除要求OK:', x['id'], x['title'])
    print(f'確認: {r["gone"]}/{len(targets)} 件が一覧から消えた（残り {r["remaining"]} 件）')
    if r['gone'] != len(targets):
        sys.exit(1)


# 削除の失敗コード。877/880 は bdzbridge（BDZ-FBT4100）の実測。
# 820 は「ID が無い」とされるが、BDZ-ZT2000 ではレコーダーでメニュー（機器登録画面）を開いている間、
# 実在するタイトルにも返った。メニューを閉じたら同じタイトルが消せた（2026-11-22）
DELETE_ERRORS = {
    '820': 'レコーダーのメニューを閉じてから再試行。この録画をダビング中のときも断られる',
    '877': 'プロテクト中',
    '880': 'レコーダーが待機中（電源を入れる）',
}


CREATE_ERRORS = {
    '830': 'チューナーが空いていない（同じ時間に通常の予約が 3 本）',
    '831': '受信できない局',
    '836': '本体の予約が満杯（予約が録画に入るたびに 1 枠空く）',
    '884': '同じ局・同じ日の予約が上限らしい（15 件で断られた。推定）',
}
FULL = '836'


def error_code(err):
    m = re.search(r'errorCode=(\d+)', str(err))
    return m and m.group(1)


def create_error(err):
    """予約の作成で断られた理由。分かっている番号は意味を添える。"""
    why = CREATE_ERRORS.get(error_code(err))
    return f'{why}（{err}）' if why else str(err)


def dubbing(titles):
    """USB HDD へダビング中の内蔵の録画。{内蔵の id: USB の id}。
    ダビング先（USB）は、ダビングが終わるまで長さ（scheduledDuration）が 0 で、局・開始時刻は元と同じ
    （2026-12-20、「エルヴィス（字幕版）」。終わった「竜とそばかすの姫」は長さが戻り、ムーブなので本体が元を消した）。
    ダビング中の元を消そうとすると errorCode=820 で断られる。"""
    slot = lambda t: (t.get('broadcastingType'), t.get('scheduledChannelID'), t.get('scheduledStartDateTime'))
    dst = {slot(t): t['id'] for t in titles
           if t.get('recordDestinationID') == 'USBHDD' and int(t.get('scheduledDuration') or 0) == 0}
    return {t['id']: dst[slot(t)] for t in titles
            if t.get('recordDestinationID', 'HDD') == 'HDD' and slot(t) in dst}


def blocked_reason(t, busy=()):
    if t.get('titleProtectFlag') == '1':
        return 'プロテクト中'
    if t.get('recordingFlag') == '1':
        return '録画中'
    if t['id'] in busy:
        return 'USB へダビング中（終わってから。ムーブなら本体が元を消す）'
    return None


def delete_titles(targets):
    """X_DeleteTitle を送り、一覧を取り直して消えたかを確かめる。
    プロテクト中・録画中・ダビング中は送らない。応答のOKだけでは成功扱いにしない。"""
    results = []
    busy = dubbing(fetch_all()) if any(t.get('recordDestinationID', 'HDD') == 'HDD' for t in targets) else {}
    for t in targets:
        err = blocked_reason(t, busy)
        if not err:
            try:
                call(XSRS, 'X_DeleteTitle', {'TitleID': t['id']})
            except SoapError as e:
                err = str(e)
                for code, why in DELETE_ERRORS.items():
                    if f'errorCode={code} ' in err + ' ':
                        err = f'{why}（{err}）'
        results.append({'id': t['id'], 'title': clean(t.get('title', '')), 'error': err})
    # 確かめる側は読めなかったら止める（読めないディスクの行を「消えた」と数えないため）
    dests = {t.get('recordDestinationID', 'HDD') for t in targets} | {'HDD'}
    remain = {t['id'] for d in dests for t in fetch_titles(d)}
    for x in results:
        x['gone'] = x['id'] not in remain
        if not x['error'] and not x['gone']:
            x['error'] = '応答はOKだったが一覧に残っている'
    return {'results': results, 'gone': sum(x['gone'] for x in results), 'remaining': len(remain)}


def protect_titles(targets, protect):
    """X_UpdateTitle で titleProtectFlag だけを送る（bdzbridge の titleUpdate と同じ形。変える要素だけを入れる）。
    録画中は送らない（USB HDD の録画は終わると id が変わる。bdzbridge 実測）。もうその状態のものも送らない。
    送ったあとそのディスクの一覧を読み直し、フラグが変わったかで判定する。応答のOKだけでは成功扱いにしない。"""
    flag = '1' if protect else '0'
    results = []
    for t in targets:
        r = {'id': t['id'], 'title': clean(t.get('title', '')), 'error': None, 'sent': False}
        if t.get('recordingFlag') == '1':
            r['error'] = '録画中'
        elif t.get('titleProtectFlag', '0') == flag:
            r['error'] = 'もうプロテクト中' if protect else 'プロテクトされていない'
        else:
            elements = (f'<xsrs xmlns="urn:schemas-xsrs-org:metadata-1-0/x_srs/"><item id="{html.escape(t["id"])}">'
                        f'<titleProtectFlag>{flag}</titleProtectFlag></item></xsrs>')
            try:
                call(XSRS, 'X_UpdateTitle', {'Elements': elements})
                r['sent'] = True
            except SoapError as e:
                r['error'] = str(e)
                for code, why in DELETE_ERRORS.items():
                    if code != '877' and f'errorCode={code} ' in r['error'] + ' ':
                        r['error'] = f'{why}（{r["error"]}）'
        results.append(r)
    dests = {t.get('recordDestinationID', 'HDD') for t in targets}
    now = {t['id']: t for d in dests for t in fetch_titles(d)}
    for r in results:
        got = now.get(r['id'])
        r['protect'] = got is not None and got.get('titleProtectFlag') == '1'
        if r['sent'] and not r['error']:
            if got is None:
                r['error'] = '送ったあと一覧に見つからない'
            elif got.get('titleProtectFlag', '0') != flag:
                r['error'] = '応答はOKだったが、プロテクトの状態が変わっていない'
    return {'results': results, 'changed': sum(r['sent'] and not r['error'] for r in results)}


def cmd_protect(a):
    titles = fetch_all()
    L = select(titles, a.grep, a.old)
    by_id = {t['id'].lower(): t for t in titles}
    targets = []
    for s in a.targets:
        t = by_id.get(s.lower()) if s.lower().startswith('0x') else \
            L[int(s) - 1] if s.isdigit() and 1 <= int(s) <= len(L) else None
        if t is None:
            sys.exit(f'見つからない: {s}（list で番号か TitleID を確認）')
        if t not in targets:
            targets.append(t)
    r = protect_titles(targets, not a.off)
    for x in r['results']:
        print(('失敗: ' if x['error'] else '') + f'{x["id"]} {x["title"]}  プロテクト={"あり" if x["protect"] else "なし"}'
              + (f'（{x["error"]}）' if x['error'] else ''))
    if any(x['error'] for x in r['results']):
        sys.exit(1)


# --- 予約 ---
CDS = ('/DMSContentDirectory', 'urn:schemas-upnp-org:service:ContentDirectory:1')
# 予約の scheduledChannelID の broadcastingType と、DLNA ライブチューナのコンテナ・id 接頭辞の対応
TUNERS = {'2': ('VideoTuner00', 'TUNTRD', '地デジ'), '3': ('VideoTuner01', 'TUNBSD', 'BS'),
          '4': ('VideoTuner02', 'TUNCSD', 'CS')}
# reservationCreatorID。1100 は全件が単発で mediaRemainAlertID=s01（bdzbridge の実測でもおまかせ・まる録）。
# 2200 は毎週・シリーズ予約が中心。2100 は1件しか見ておらず出どころ不明（BDZ-ZT2000, 2026-11-22）
CREATORS = {'1100': 'おまかせ', '2200': '予約', '2100': '予約(2100)'}
WEEKDAYS = '月火水木金土日'
# 毎回録画（scheduledConditionID）。w1..w7 は開始日の曜日と照合済み、d/w15/w16 は bdzbridge の表から
CONDITIONS = {'1': '1回', 'S001': 'シリーズ', 'd': '毎日', **{f'w{i}': '毎週' + WEEKDAYS[i - 1] for i in range(1, 8)},
              'w15': '月−金', 'w16': '月−土'}


def channel_names():
    """(broadcastingType, サービスID) → 局名。DLNA のライブチューナ一覧の id 末尾が10進のサービスID。"""
    names = {}
    for bt, (cid, prefix, _) in TUNERS.items():
        try:
            x = call(CDS, 'Browse', {'ObjectID': cid, 'BrowseFlag': 'BrowseDirectChildren', 'Filter': '*',
                                     'StartingIndex': 0, 'RequestedCount': 200, 'SortCriteria': ''})
        except SoapError:
            continue
        res = html.unescape(re.search(r'<Result>(.*?)</Result>', x, re.S).group(1))
        for iid, body in re.findall(rf'<item id="{prefix}_(\d+)"[^>]*>(.*?)</item>', res, re.S):
            m = re.search(r'<upnp:channelName>([^<]*)<', body)
            if m:
                names[(bt, int(iid))] = unicodedata.normalize('NFKC', m.group(1))
    return names


def condition(c):
    """scheduledConditionID の表示。w1..w7 は月..日（開始日の曜日と照合済み）。ほかは値のまま。"""
    return CONDITIONS.get(c, 'シリーズ' if (c or '').startswith('S') else c or '')


def fetch_schedules():
    rows, start, total = [], 0, None
    while total is None or start < total:
        x = call(XSRS, 'X_GetRecordScheduleList', {'SearchCriteria': '', 'Filter': '*', 'StartingIndex': start,
                                                   'RequestedCount': 100, 'SortCriteria': '+scheduledStartDateTime'})
        total = int(re.search(r'<TotalMatches>(\d+)', x).group(1))
        items = ET.fromstring(html.unescape(re.search(r'<Result>(.*?)</Result>', x, re.S).group(1)).encode()).findall(NS + 'item')
        if not items:
            break
        for it in items:
            d = {'id': it.get('id')}
            for c in it:
                d[c.tag.replace(NS, '')] = (c.text or '').strip()
                if c.tag == NS + 'scheduledChannelID':
                    d['broadcastingType'] = c.get('broadcastingType')
            rows.append(d)
        start += len(items)
    return rows


def fetch_pref():
    """おまかせ・まる録の条件。Filter は * でないと画質と録画先が落ちる（bdzbridge docs/xsrs-api.md）。"""
    x = call(PVR, 'X_GetPrefRecSettingList', {'SearchCriteria': '', 'Filter': '*', 'StartingIndex': 0,
                                              'RequestedCount': 100, 'SortCriteria': '', 'Format': ''})
    out = []
    for o in ET.fromstring(html.unescape(re.search(r'<Result>(.*?)</Result>', x, re.S).group(1)).encode()).findall(NS + 'object'):
        s = o.find(NS + 'searchSetting')
        d = {'id': o.get('id'), 'quality': o.findtext(NS + 'desiredQualityMode', ''),
             'dest': o.findtext(NS + 'recordDestinationID', ''), 'type': s.get('type') if s is not None else '',
             'logic': s.get('logic', '') if s is not None else '', 'genres': []}
        if s is not None:
            for c in s:
                k = c.tag.replace(NS, '')
                if k in ('keyword', 'excludeKeyword'):
                    d.setdefault(k, []).append(c.text or '')
                elif k == 'genreID':
                    d['genres'].append({'type': c.get('type', ''), 'value': c.text or ''})
                else:
                    d[k] = c.text or ''
        # 大分類だけの指定（type=3 の 0xN*）なら番号。中分類などはそのまま書き戻すため None
        m = re.fullmatch(r'0x([0-9a-f])\*', d['genres'][0]['value'], re.I) if len(d['genres']) == 1 else None
        d['genreMajor'] = int(m.group(1), 16) if m and d['genres'][0]['type'] == '3' else None
        d['editable'] = d['type'] == 'MULTIPLE'
        out.append(d)
    return out


# おまかせ・まる録の条件を作るときの選択肢（bdzbridge docs/xsrs-api.md の実測値）。
# 放送波は知らない値を送るとエラーにならず ALL（いちばん広い条件）になるので、ここに無い値は送らない
PREF_BANDS = {'ALL': 'すべての放送', 'TRD': '地上デジタル', 'BSD': 'BS', 'CSD': '110度CS'}
PREF_TIMES = {'ALL': 'すべての時間帯', 'MORNING': '朝', 'AFTERNOON': '昼', 'NIGHT': '夜', 'MIDNIGHT': '深夜'}
QUALITIES = {'100': 'DR', '210': 'XR', '220': 'XSR', '230': 'SR', '240': 'LSR', '250': 'LR', '260': 'ER', '270': 'EER'}


def _pref_elements(keywords, exclude, logic, time, band, quality, dest, genre, keep_genres=None, pref_id=None):
    """条件の Elements を組み立てる。値は許可リストで検証する（知らない放送波は ALL になるため）。
    genre: None / 大分類番号 / 'keep'（keep_genres をそのまま書き戻す。中分類の指定を落とさないため）"""
    keywords = [k.strip() for k in keywords if k and k.strip()]
    exclude = [k.strip() for k in exclude if k and k.strip()]
    if genre == 'keep':
        genres = [(g['type'], g['value']) for g in (keep_genres or [])]
    elif genre is None:
        genres = []
    elif isinstance(genre, int) and 0 <= genre < len(GENRES):
        genres = [('3', f'0x{genre:x}*')]
    else:
        raise ValueError('ジャンルの値が不正')
    if not keywords and not genres:
        raise ValueError('キーワードかジャンルが要る')
    if len(keywords) > 5 or len(exclude) > 2:
        raise ValueError('キーワードは5つ、除外ワードは2つまで')
    # 1文字のキーワードは「いずれかを含む」でほぼ全番組に当たり、おまかせ予約が大量に入る（2026-11-22 に実際に起きた）
    short = [k for k in keywords if len(k) < 2]
    if short:
        raise ValueError(f'1文字のキーワードは使えない: {" ".join(short)}')
    if logic not in ('OR', 'AND') or time not in PREF_TIMES or band not in PREF_BANDS \
            or str(quality) not in QUALITIES or dest not in DESTS:
        raise ValueError('選択肢に無い値')
    if any(not re.fullmatch(r'\d', t) or not re.fullmatch(r'0x[0-9a-fA-F]{1,2}\*?', v) for t, v in genres):
        raise ValueError('ジャンルの値が不正')
    e = html.escape
    parts = [f'<name>{e(" ".join(keywords) or "ジャンル")}</name>']  # name はレコーダーが付け直す
    parts += [f'<genreID type="{t}">{v}</genreID>' for t, v in genres]
    parts += [f'<keyword>{e(k)}</keyword>' for k in keywords]
    parts += [f'<excludeKeyword>{e(k)}</excludeKeyword>' for k in exclude]
    parts += [f'<timeScope>{time}</timeScope>', f'<broadcastTypeScope>{band}</broadcastTypeScope>']
    oid = f' id="{e(pref_id)}"' if pref_id else ''
    return ('<?xml version="1.0" encoding="UTF-8"?><xsrs xmlns="urn:schemas-xsrs-org:metadata-1-0/x_srs/">'
            f'<object type="SEARCH"{oid}><desiredQualityMode>{quality}</desiredQualityMode>'
            f'<recordDestinationID>{dest}</recordDestinationID>'
            f'<searchSetting type="MULTIPLE" logic="{logic}">{"".join(parts)}</searchSetting></object></xsrs>')


def create_pref(keywords, exclude=(), logic='OR', time='ALL', band='ALL', quality='230', dest='HDD', genre=None):
    """X_CreatePrefRecSetting で条件を1つ作り、一覧を読み直して入ったことを確かめる。
    対象チャンネルは送らない（この系統の機種は受理したふりをして捨てる）。"""
    elements = _pref_elements(keywords, exclude, logic, time, band, quality, dest, genre)
    before = {p['id'] for p in fetch_pref()}
    x = call(PVR, 'X_CreatePrefRecSetting', {'Elements': elements, 'Format': ''})
    m = re.search(r'<SearchSettingID>([^<]*)<', x)
    after = fetch_pref()
    added = [p for p in after if p['id'] not in before]
    if not added:
        raise SoapError('応答はOKだったが条件の一覧に増えていない')
    return {'id': (m.group(1) if m else None) or added[0]['id'], 'pref': added[0], 'count': len(after)}


def update_pref(pref_id, keywords, exclude=(), logic='OR', time='ALL', band='ALL', quality='230', dest='HDD',
                genre=None):
    """X_UpdatePrefRecSetting。変更すると id が振り直されるので、直前に一覧を取り直して今の id を確かめ、
    応答の新しい id で結果を確かめる。キーワード型（MULTIPLE）以外は変えない（プリセット型を別物に変えてしまう）。"""
    current = {p['id']: p for p in fetch_pref()}
    old = current.get(pref_id)
    if old is None:
        raise ValueError('その条件はもう無い（本体で編集されたか消された。再読み込みしてください）')
    if not old['editable']:
        raise ValueError('キーワード型ではない条件（レコーダーのプリセット）は変更しない')
    elements = _pref_elements(keywords, exclude, logic, time, band, quality, dest, genre,
                              keep_genres=old['genres'], pref_id=pref_id)
    x = call(PVR, 'X_UpdatePrefRecSetting', {'Elements': elements, 'Format': '', 'SearchSettingID': pref_id})
    m = re.search(r'<SearchSettingID>([^<]*)<', x)
    after = {p['id']: p for p in fetch_pref()}
    new_id = m.group(1) if m and m.group(1) in after else None
    if new_id is None:
        added = [i for i in after if i not in current]
        new_id = added[0] if len(added) == 1 else (pref_id if pref_id in after else None)
    if new_id is None:
        raise SoapError('応答はOKだったが、変更後の条件が一覧に見つからない')
    got = after[new_id]
    want = [k.strip() for k in keywords if k and k.strip()]
    if got.get('keyword', []) != want or got['quality'] != str(quality) or got.get('broadcastTypeScope') != band:
        raise SoapError(f'変更後の条件が送った内容と違う: {got}')
    return {'id': new_id, 'old_id': pref_id, 'pref': got, 'count': len(after)}


def schedule_json(s, names):
    bt = s.get('broadcastingType', '')
    sid = int(s.get('scheduledChannelID') or '0', 16)
    sec = int(s.get('scheduledDuration') or 0)
    return {
        'id': s['id'],
        'key': schedule_key(s),
        'title': clean(s.get('title', '')),
        'start': s.get('scheduledStartDateTime', '')[:16].replace('T', ' '),
        'duration': sec,
        'channel': names.get((bt, sid)) or f'{TUNERS.get(bt, ("", "", bt))[2]} 0x{sid:04x}',
        'band': TUNERS.get(bt, ('', '', bt))[2],
        'condition': condition(s.get('scheduledConditionID')),
        'creator': CREATORS.get(s.get('reservationCreatorID'), s.get('reservationCreatorID', '')),
        'conflict': s.get('conflictID', '0') not in ('', '0'),
        'dest': s.get('recordDestinationID', ''),
        'recording': s.get('recordingFlag') == '1',
        'genre': genre(s),
        'quality': s.get('desiredQualityMode', ''),
        'conditionID': s.get('scheduledConditionID', ''),
        'editable': s.get('reservationCreatorID') != '1100' and s.get('recordingFlag') != '1',
    }


def schedule_key(s):
    """局＋開始時刻。おまかせ予約は ID がまとめて振り直されるので、引き直しにはこちらを使う（bdzbridge 実測）。"""
    return f'{s.get("broadcastingType", "")}:{s.get("scheduledChannelID", "")}:{s.get("scheduledStartDateTime", "")}'


def delete_schedules(wanted):
    """wanted: [{'id':…, 'key':…}]。一覧を取り直して ID、無ければ局＋開始時刻で引き直し、X_DeleteRecordSchedule を送る。
    録画中は送らない。送ったあとに一覧を読み直し、ID が消えたかで判定する。"""
    current = fetch_schedules()
    results = []
    for w in wanted:
        s = _resolve_schedule(current, w.get('id', ''), w.get('key', ''))
        if s is None:
            results.append({'id': w.get('id'), 'title': w.get('title', ''), 'error': '予約が見つからない（再読み込みしてください）',
                            'gone': False})
            continue
        r = {'id': s['id'], 'title': clean(s.get('title', '')), 'error': None}
        if s.get('recordingFlag') == '1':
            r['error'] = '録画中'
        else:
            try:
                call(XSRS, 'X_DeleteRecordSchedule', {'RecordScheduleID': s['id']})
            except SoapError as e:
                r['error'] = ('予約が見つからない（' + str(e) + '）') if 'errorCode=804 ' in str(e) + ' ' else str(e)
        results.append(r)
    remain = {s['id'] for s in fetch_schedules()}
    for r in results:
        if 'gone' not in r:
            r['gone'] = r['id'] not in remain
            if not r['error'] and not r['gone']:
                r['error'] = '応答はOKだったが一覧に残っている'
    return {'results': results, 'gone': sum(r['gone'] for r in results), 'remaining': len(remain)}


def _resolve_schedule(current, sid, key):
    s = next((x for x in current if x['id'].lower() == str(sid).lower()), None)
    if s is None:
        cands = [x for x in current if schedule_key(x) == key]
        s = cands[0] if len(cands) == 1 else None
    return s


def _schedule_elements(s, condition, quality, dest, item_id=''):
    """予約1件の Elements（作成は item_id=''、変更はその予約の id）。s は fetch_schedules の1件で、
    タイトル・開始時刻・長さ・局・番組追従はそこから取る。値の形は公式アプリと同じ（bdzbridge 実測）。"""
    start = s.get('scheduledStartDateTime', '')
    if re.search(r'[+-]\d{4}$', start):  # 一覧の +0900 は送ると 402 なので +09:00 に直す
        start = start[:-2] + ':' + start[-2:]
    e = html.escape
    matching = ''
    if s.get('desiredMatchingID'):
        matching = f'<desiredMatchingID type="SI_PROGRAMID">{e(s["desiredMatchingID"])}</desiredMatchingID>'
    return (f'<xsrs xmlns="urn:schemas-xsrs-org:metadata-1-0/x_srs/"><item id="{e(item_id)}">'
            f'<title>{e(s.get("title", ""), quote=False)}</title>'
            f'<scheduledStartDateTime>{e(start)}</scheduledStartDateTime>'
            f'<scheduledDuration>{int(s.get("scheduledDuration") or 0)}</scheduledDuration>'
            f'<scheduledConditionID>{condition}</scheduledConditionID>'
            f'<scheduledChannelID broadcastingType="{e(s.get("broadcastingType", ""))}" channelType="2">'
            f'{e(s.get("scheduledChannelID", ""))}</scheduledChannelID>'
            f'{matching}<desiredQualityMode>{quality}</desiredQualityMode><priorityFlag>0</priorityFlag>'
            f'<recordDestinationID>{dest}</recordDestinationID>'
            '<portableRecordFile target="preselect" transferPath="none"></portableRecordFile></item></xsrs>')


# 題名にこの語がある番組は要らない（利用者の決定、2026-12-19）。このツールは予約を作らず（キーワード予約・追うシリーズ・
# 新作の待ち）、予約一覧ではいつも削除候補にする（learn.py）。番組表から手で押す予約は止めない
UNWANTED = [('吹替', '吹替版')]


def unwanted(title):
    """要らない番組なら理由（「吹替版」）、そうでなければ None。全角・半角はそろえて比べる。"""
    t = unicodedata.normalize('NFKC', title or '')
    return next((why for word, why in UNWANTED if word in t), None)


# ZT2000 のチューナー数。予約 105 件（2026-11-29）で同時に録る予約は最大 3 本、本体の重複判定 0 件
TUNER_COUNT = 3


def overlapping(schedules, start, duration):
    """[start, start+duration) に重なる通常の予約（おまかせ以外）と、その間に同時に録る本数の最大。
    おまかせ予約は通常の予約に譲るので数えない。"""
    a = datetime.strptime(start[:19], '%Y-%m-%dT%H:%M:%S')
    b = a + timedelta(seconds=int(duration or 0))
    L = []
    for s in schedules:
        if s.get('reservationCreatorID') == '1100' or not s.get('scheduledStartDateTime'):
            continue
        x = datetime.strptime(s['scheduledStartDateTime'][:19], '%Y-%m-%dT%H:%M:%S')
        y = x + timedelta(seconds=int(s.get('scheduledDuration') or 0))
        if x < b and y > a:
            L.append((x, y, s))
    cut = sorted({a} | {x for x, _, _ in L if a < x < b})
    peak = max((sum(1 for x, y, _ in L if x <= t < y) for t in cut), default=0)
    return peak, [s for _, _, s in sorted(L, key=lambda v: v[0])]


def confirm_schedule(sid, key, condition='1', quality=None, dest=None):
    """おまかせ予約を通常の予約（condition。既定は1回）として作り直す。画質・録画先は指定が無ければ引き継ぐ。"""
    current = fetch_schedules()
    s = _resolve_schedule(current, sid, key)
    if s is None:
        raise ValueError('予約が見つからない（再読み込みしてください）')
    if s.get('reservationCreatorID') != '1100':
        raise ValueError('おまかせの予約ではない（すでに通常の予約）')
    if s.get('recordingFlag') == '1':
        raise ValueError('録画中の予約は確定しない')
    return _make_normal(s, condition, quality or s.get('desiredQualityMode'), dest or s.get('recordDestinationID'), current)


def overlap_text(schedules, start, duration, names=None):
    """[start, start+duration) に重なる通常の予約を1行で（予約できなかったときに見せる）。"""
    _, L = overlapping(schedules, start, duration)
    if not L:
        return '重なっている通常の予約は一覧に無い'
    if names is None:
        try:
            names = channel_names()
        except SoapError:
            names = {}
    J = [schedule_json(y, names) for y in L]
    return f'重なっている予約 {len(J)} 本: ' + '、'.join(f'{j["start"][5:]}〜{_end(j)} {j["channel"]} {j["title"]}' for j in J)


def _end(j):
    a = datetime.strptime(j['start'], '%Y-%m-%d %H:%M') + timedelta(seconds=j['duration'])
    return a.strftime('%H:%M')


def create_from_event(ev, condition, quality, dest):
    """番組表の1件（epg.events の要素）から、番組追従の通常の予約を作る。
    desiredMatchingID は ,,0x<service_id>,0x<event_id>（bdzbridge 実測。付けると番組追従）。"""
    s = {'title': ev['title'], 'scheduledStartDateTime': ev['start'], 'scheduledDuration': ev['duration'],
         'broadcastingType': ev['bt'], 'scheduledChannelID': f'0x{ev["sid"]:04x}',
         'desiredMatchingID': f',,0x{ev["sid"]:x},0x{ev["eid"]:x}'}
    r = _make_normal(s, condition, quality, dest, fetch_schedules())
    # 形が崩れた desiredMatchingID は、エラーにならずに時刻指定の予約になる（bdzbridge）。番組追従になったかを読み直す
    got = next((y for y in fetch_schedules() if y['id'] == r['id']), {})
    m = got.get('desiredMatchingID', '').split(',')
    if len(m) < 4 or not re.fullmatch(r'0x[0-9a-fA-F]+', m[3]) or int(m[3], 16) != ev['eid']:
        raise SoapError(f'予約はできたが番組追従になっていない（desiredMatchingID={got.get("desiredMatchingID")!r}、'
                        f'予約 {r["id"]}）。本体で確かめてください')
    return r


def _make_normal(s, condition, quality, dest, current):
    """s の番組を通常の予約として作り、一覧で確かめる。それから同じ番組（局＋開始時刻）のおまかせ予約が
    あれば消す（逆順だと、作成に失敗したとき番組の予約が無くなる）。"""
    if condition not in CONDITIONS:
        raise ValueError('毎回録画の値が選択肢に無い')
    if str(quality) not in QUALITIES or dest not in DESTS:
        raise ValueError('画質か録画先が知らない値なので作らない')
    before = {x['id'] for x in current}
    try:
        x = call(XSRS, 'X_CreateRecordSchedule', {'Elements': _schedule_elements(s, condition, quality, dest)})
    except SoapError as err:
        if error_code(err) == '830':  # チューナーが埋まっている。どの予約と重なったかを添える（利用者の要望、2026-12-24）
            raise SoapError(f'{err}。{overlap_text(current, s["scheduledStartDateTime"], s["scheduledDuration"])}') from err
        raise
    m = re.search(r'<RecordScheduleID>([^<]*)<', x)
    after = fetch_schedules()
    same = [y for y in after if schedule_key(y) == schedule_key(s)]
    new = next((y for y in same if m and y['id'] == m.group(1)), None) or \
        next((y for y in same if y['id'] not in before and y.get('reservationCreatorID') != '1100'), None)
    if new is None or new.get('reservationCreatorID') == '1100':
        raise SoapError('応答はOKだったが、通常の予約が一覧に見つからない')
    removed = None
    old = next((y for y in same if y.get('reservationCreatorID') == '1100'), None)
    if old is not None:
        call(XSRS, 'X_DeleteRecordSchedule', {'RecordScheduleID': old['id']})
        removed = old['id']
    final = fetch_schedules()
    if not any(y['id'] == new['id'] for y in final):
        raise SoapError('おまかせ予約を消したあと、通常の予約まで一覧から消えた')
    got = (new.get('scheduledConditionID'), new.get('desiredQualityMode'), new.get('recordDestinationID'))
    if got != (condition, str(quality), dest):
        raise SoapError(f'予約はできたが、送った値と違う（毎回録画・画質・録画先 = {got}、予約 {new["id"]}）')
    return {'id': new['id'], 'title': clean(new.get('title', '')), 'removed_auto': removed,
            'condition': new.get('scheduledConditionID', ''),
            'auto_remaining': any(schedule_key(y) == schedule_key(s) and y.get('reservationCreatorID') == '1100'
                                  for y in final)}


def update_schedule(sid, key, quality, condition, dest):
    """X_UpdateRecordSchedule。毎回録画・録画モード・録画先だけを変える。ほかの項目は直前に読み直した値をそのまま
    送る（録画先は送った値に黙って移るので、変えないときも今の値を送る。bdzbridge 実測）。
    おまかせ（1100）と録画中は変えない。送ったあと読み直して、送った値になったかを確かめる。"""
    if str(quality) not in QUALITIES or condition not in CONDITIONS or dest not in DESTS:
        raise ValueError('選択肢に無い値')
    s = _resolve_schedule(fetch_schedules(), sid, key)
    if s is None:
        raise ValueError('予約が見つからない（再読み込みしてください）')
    if s.get('reservationCreatorID') == '1100':
        raise ValueError('おまかせの予約は変えない（レコーダーが作り直すと戻る。おまかせ・まる録の条件で変える）')
    if s.get('recordingFlag') == '1':
        raise ValueError('録画中の予約は変えない')
    elements = _schedule_elements(s, condition, quality, dest, s['id'])
    call(XSRS, 'X_UpdateRecordSchedule', {'Elements': elements})
    after = next((x for x in fetch_schedules() if x['id'] == s['id']), None)
    if after is None:
        raise SoapError('応答はOKだったが、変更後の予約が一覧に見つからない')
    got = (after.get('desiredQualityMode'), after.get('scheduledConditionID'), after.get('recordDestinationID'))
    if got != (str(quality), condition, dest):
        raise SoapError(f'変更後の予約が送った値と違う（画質・毎回録画・録画先 = {got}）')
    return {'id': after['id'], 'title': clean(after.get('title', '')), 'quality': got[0], 'condition': got[1], 'dest': got[2]}


def cmd_schedule(a):
    names = channel_names()
    S = [schedule_json(s, names) for s in fetch_schedules()]
    if a.grep:
        g = unicodedata.normalize('NFKC', a.grep).lower()
        S = [s for s in S if g in unicodedata.normalize('NFKC', s['title']).lower()]
    for s in S:
        flags = ('!' if s['conflict'] else ' ') + ('R' if s['recording'] else ' ')
        print(f'{s["start"]}  {s["duration"] // 3600}:{s["duration"] % 3600 // 60:02d}  {flags}  {s["creator"]:<5} '
              f'{s["condition"]:<5} {DEST_LABEL.get(s["dest"], s["dest"]):<4} {s["channel"][:12]:<12}  {s["title"]}')
    c = {}
    for s in S:
        c[s['creator']] = c.get(s['creator'], 0) + 1
    print(f'-- 予約 {len(S)} 件 ' + ' '.join(f'{k} {v}' for k, v in c.items()) + '（!=重複 R=録画中）', file=sys.stderr)
    for p in fetch_pref():
        kw = ' '.join(p.get('keyword', [])) + (' 除外:' + ' '.join(p['excludeKeyword']) if p.get('excludeKeyword') else '')
        print(f'おまかせ条件: {p.get("name", "")}  [{p["type"]}{" " + p["presetID"] if p.get("presetID") else ""}'
              f'{" " + kw if kw.strip() else ""}] 放送波 {p.get("broadcastTypeScope", "")} 録画先 {p["dest"]}', file=sys.stderr)


# --- 内蔵 HDD ⇔ USB HDD の移動 ---
# 録画済みタイトルを移す命令は無い（docs/findings.md）。移す録画をリストに控え、利用者が本体でダビングしたあと、
# 両方の一覧を読み直して移ったかを確かめる。ダビングで TitleID が変わるので、移動先では局＋開始時刻で探す
MOVE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'move')
OTHER = {'HDD': 'USBHDD', 'USBHDD': 'HDD'}
MOVE_STATUS = {
    'waiting': '未移動',
    'copied': '両方にある（元が残っている）',
    'moved': '移動済み',
    'missing': '元が消え、移動先にも見つからない',
    'ambiguous': '移動先に候補が複数ある',
}


def title_key(t):
    return f'{t.get("broadcastingType", "")}:{t.get("scheduledChannelID", "")}:{t.get("scheduledStartDateTime", "")}'


def _move_path(recorder_id):
    return os.path.join(MOVE_DIR, re.sub(r'[^0-9A-Za-z_.-]', '_', recorder_id) + '.json')


def load_moves(recorder_id):
    try:
        with open(_move_path(recorder_id)) as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def save_moves(recorder_id, entries):
    os.makedirs(MOVE_DIR, exist_ok=True)
    p = _move_path(recorder_id)
    with open(p + '.tmp', 'w') as f:
        json.dump(entries, f, ensure_ascii=False, indent=1)
    os.replace(p + '.tmp', p)


def add_moves(recorder_id, ids):
    """今の一覧にある TitleID をリストに足す。移したあとで元が消えても照合できるよう、局・開始時刻などを控える。"""
    current = {t['id'].lower(): t for t in fetch_all()}
    missing = [i for i in ids if i.lower() not in current]
    if missing:
        raise ValueError(f'一覧に無いIDがある（再読み込みしてください）: {", ".join(missing)}')
    entries = load_moves(recorder_id)
    have = {e['id'].lower() for e in entries}
    added = []
    for i in dict.fromkeys(ids):
        t = current[i.lower()]
        if t['id'].lower() in have or t.get('recordingFlag') == '1':
            continue
        entries.append({'id': t['id'], 'key': title_key(t), 'src': t.get('recordDestinationID', 'HDD'),
                        'title': clean(t.get('title', '')), 'start': t.get('scheduledStartDateTime', '')[:16].replace('T', ' '),
                        'duration': int(t.get('scheduledDuration') or 0), 'size': int(t.get('recordSize') or 0),
                        'broadcastingType': t.get('broadcastingType', ''), 'channelID': t.get('scheduledChannelID', '')})
        added.append(t['id'])
    save_moves(recorder_id, entries)
    return {'added': added, 'total': len(entries)}


def remove_moves(recorder_id, ids):
    drop = {i.lower() for i in ids}
    entries = load_moves(recorder_id)
    keep = [e for e in entries if e['id'].lower() not in drop]
    save_moves(recorder_id, keep)
    return {'removed': len(entries) - len(keep), 'total': len(keep)}


def move_status(entries, titles):
    """リストの各録画が、元のディスクと移動先のどちらにあるか。titles は両方のディスクを読めたときの一覧。
    移動先の照合は局＋開始時刻だけで行う。同じ名前の録画は hint に出すが、判定（と元の削除）には使わない。"""
    by_id = {t['id'].lower(): t for t in titles}
    by_key = {}
    for t in titles:
        by_key.setdefault((t.get('recordDestinationID', 'HDD'), title_key(t)), []).append(t)
    out = []
    for e in entries:
        dst = OTHER[e['src']]
        src_t = by_id.get(e['id'].lower())
        if src_t is not None and src_t.get('recordDestinationID', 'HDD') != e['src']:
            src_t = None
        found = by_key.get((dst, e['key']), [])
        if len(found) > 1:
            status = 'ambiguous'
        elif found:
            status = 'copied' if src_t else 'moved'
        else:
            status = 'waiting' if src_t else 'missing'
        name = unicodedata.normalize('NFKC', e['title'])
        hint = [t for t in titles if t.get('recordDestinationID', 'HDD') == dst and not found
                and unicodedata.normalize('NFKC', clean(t.get('title', ''))) == name]
        out.append({**e, 'dst': dst, 'status': status, 'src_title': src_t, 'found': found, 'hint': hint})
    return out


def fetch_both():
    """両方のディスクの録画。片方でも読めなければ例外（読めないディスクを「無い」と判定しないため）。"""
    return fetch_titles('HDD') + fetch_titles('USBHDD')


def finish_moves(recorder_id, ids):
    """移動先に同じ録画（局＋開始時刻が一致する1件）があり、元も残っているものだけ、元を削除する。
    判定は直前に両方の一覧を読み直して行う。"""
    want = {i.lower() for i in ids}
    st = [x for x in move_status(load_moves(recorder_id), fetch_both()) if x['id'].lower() in want]
    targets = [x['src_title'] for x in st if x['status'] == 'copied']
    skipped = [{'id': x['id'], 'title': x['title'], 'status': MOVE_STATUS[x['status']]}
               for x in st if x['status'] != 'copied']
    r = delete_titles(targets) if targets else {'results': [], 'gone': 0, 'remaining': None}
    r['skipped'] = skipped
    return r


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    for name, f in [('list', cmd_list), ('delete', cmd_delete), ('protect', cmd_protect), ('schedule', cmd_schedule)]:
        s = sub.add_parser(name)
        s.add_argument('-g', '--grep', help='タイトルの部分一致で絞り込む')
        s.add_argument('--old', action='store_true', help='古い順')
        s.set_defaults(func=f)
    sub.add_parser('discover').set_defaults(func=cmd_discover)
    sub.choices['discover'].add_argument('--save', action='store_true', help='見つかったものを recorders.json に追記')
    p.add_argument('-r', '--recorder', help='recorders.json の name か host（既定は先頭）')
    sub.choices['delete'].add_argument('targets', nargs='+', help='番号（list と同じ絞り込みで）または TitleID')
    sub.choices['delete'].add_argument('-y', '--yes', action='store_true', help='確認を省略')
    sub.choices['protect'].add_argument('targets', nargs='+', help='番号（list と同じ絞り込みで）または TitleID')
    sub.choices['protect'].add_argument('--off', action='store_true', help='プロテクトを外す')
    a = p.parse_args()
    rs = load_recorders()
    rec = next((r for r in rs if a.recorder in (r['name'], r['host'], r['id'])), None) if a.recorder else rs[0]
    if rec is None:
        sys.exit(f'レコーダーが無い: {a.recorder}（候補: {", ".join(r["name"] for r in rs)}）')
    use(rec)
    try:
        a.func(a)
    except SoapError as e:
        sys.exit(str(e))


if __name__ == '__main__':
    main()
