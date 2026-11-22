#!/usr/bin/env python3
"""Sony BDZ レコーダーの録画一覧表示と削除。

  bdrec.py list [-g 文字列] [--old]       内蔵HDDの録画一覧（番号・TitleID・日時・長さ・タイトル）
  bdrec.py delete <番号|TitleID> ...      確認のうえ削除（--yes で確認省略）

番号は実行時に取り直した一覧（list と同じ並び・同じ絞り込み）に対して解決する。
プロテクト中・録画中のタイトルは削除しない。
削除は XSRS の X_DeleteTitle を使うため、対象は X_GetTitleList に出る内蔵HDDの録画のみ。
"""
import argparse
import html
import os
import re
import sys
import unicodedata
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET

HOST = os.environ.get('BDREC_HOST', '192.168.1.14')
PORT = int(os.environ.get('BDREC_PORT', '64220'))
XSRS = ('/XSRS', 'urn:schemas-xsrs-org:service:X_ScheduledRecording:2')
PVR = ('/X_PvrControl', 'urn:schemas-s-bras-org:service:X_PvrControl:1')
NS = '{urn:schemas-xsrs-org:metadata-1-0/x_srs/}'


class SoapError(Exception):
    pass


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


def fetch_titles():
    titles, start, total = [], 0, None
    while total is None or start < total:
        x = call(XSRS, 'X_GetTitleList', {'SearchCriteria': '', 'Filter': '*', 'StartingIndex': start,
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
            titles.append(d)
        start += len(items)
    if len(titles) != total:
        print(f'警告: TotalMatches={total} に対し {len(titles)} 件しか取れていない', file=sys.stderr)
    return titles


def media_info(dest='HDD'):
    x = html.unescape(call(PVR, 'X_GetMediaInfo', {'recordDestinationID': dest}))
    return {k: int(v) for k, v in re.findall(r'<(remain|total|recordableRemain)>(\d+)<', x)}


def clean(s):
    # 末尾の ARIB 外字（[字][デ] など）は私用領域なので落とす
    return re.sub(r'[-]', '', s).strip()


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
    return f'{n:4d}  {t["id"]}  {dt}  {sec // 3600}:{sec % 3600 // 60:02d}  {flags}  {clean(t.get("title", ""))}'


def cmd_list(a):
    titles = fetch_titles()
    L = select(titles, a.grep, a.old)
    for n, t in enumerate(L, 1):
        print(fmt(n, t))
    print(f'-- {len(L)} 件表示 / 内蔵HDD {len(titles)} 件（P=プロテクト R=録画中）', file=sys.stderr)


def cmd_delete(a):
    titles = fetch_titles()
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
    print(f'確認: {r["gone"]}/{len(targets)} 件が一覧から消えた（内蔵HDD {r["remaining"]} 件）')
    if r['gone'] != len(targets):
        sys.exit(1)


# 削除の失敗コード。877/880 は bdzbridge（BDZ-FBT4100）の実測。
# 820 は「ID が無い」とされるが、BDZ-ZT2000 ではレコーダーでメニュー（機器登録画面）を開いている間、
# 実在するタイトルにも返った。メニューを閉じたら同じタイトルが消せた（2026-11-22）
DELETE_ERRORS = {
    '820': 'レコーダーのメニューを閉じてから再試行',
    '877': 'プロテクト中',
    '880': 'レコーダーが待機中（電源を入れる）',
}


def blocked_reason(t):
    if t.get('titleProtectFlag') == '1':
        return 'プロテクト中'
    if t.get('recordingFlag') == '1':
        return '録画中'
    return None


def delete_titles(targets):
    """X_DeleteTitle を送り、一覧を取り直して消えたかを確かめる。
    プロテクト中・録画中は送らない。応答のOKだけでは成功扱いにしない。"""
    results = []
    for t in targets:
        err = blocked_reason(t)
        if not err:
            try:
                call(XSRS, 'X_DeleteTitle', {'TitleID': t['id']})
            except SoapError as e:
                err = str(e)
                for code, why in DELETE_ERRORS.items():
                    if f'errorCode={code} ' in err + ' ':
                        err = f'{why}（{err}）'
        results.append({'id': t['id'], 'title': clean(t.get('title', '')), 'error': err})
    remain = {t['id'] for t in fetch_titles()}
    for x in results:
        x['gone'] = x['id'] not in remain
        if not x['error'] and not x['gone']:
            x['error'] = '応答はOKだったが一覧に残っている'
    return {'results': results, 'gone': sum(x['gone'] for x in results), 'remaining': len(remain)}


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    for name, f in [('list', cmd_list), ('delete', cmd_delete)]:
        s = sub.add_parser(name)
        s.add_argument('-g', '--grep', help='タイトルの部分一致で絞り込む')
        s.add_argument('--old', action='store_true', help='古い順')
        s.set_defaults(func=f)
    sub.choices['delete'].add_argument('targets', nargs='+', help='番号（list と同じ絞り込みで）または TitleID')
    sub.choices['delete'].add_argument('-y', '--yes', action='store_true', help='確認を省略')
    a = p.parse_args()
    try:
        a.func(a)
    except SoapError as e:
        sys.exit(str(e))


if __name__ == '__main__':
    main()
