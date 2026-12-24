"""再放送を除くシリーズ予約。本体のシリーズ予約（S001）には再放送を除く設定が無く（2026-11-23、予約の項目と XSRS.xml を確認）、
回ごとに外すこともできない（予約を消すとシリーズの設定ごと消える）ので、シリーズはこのツールが追う。

  追う対象  局（放送波＋サービスID）と、照合用の題名（epg.series_key）。番組の題名の照合用がこれで始まれば同じシリーズ
  予約     番組表（8日分）に載った回を、1回ずつ番組 ID 付き（番組追従）の通常の予約にする
  作らない  その時間に通常の予約がチューナーの数（3）だけ重なっている回（本体は 830 で断る）
  除くもの  同じ回（epg.episode_key が同じ、または題名そのものが同じ）の2回目以降。前に予約した回・録画済みの回・
           ほかの通常の予約がある回を含む。「再」の印だけでは除かない（録画が無ければ再放送でも録る。利用者の決定、2026-12-19）
           本体の毎回録画（シリーズ・毎週など）が録る見込みの回（作っても 830 で断られる）
  このツールが予約した回を利用者が消しても、作り直さない（回は episodes に控えてある）。

サーバーが動いている間、30分ごとに進める（server.py）。置き場は follow/<レコーダー>.json。
"""
import json
import os
import re
import sys
import time

import autorec
import bdrec
import epg

HERE = os.path.dirname(os.path.abspath(__file__))
DIR = os.path.join(HERE, 'follow')
LOG_MAX = 50
# 1回の確認で作る予約の上限。超えたら題名の頭が短すぎて別の番組に当たっているとみなし、作らない。
# 2026-11-23 の8日分で、1日に数回ある「ＮＨＫニュース　おはよう日本」が正しく 24 回、頭を「ＮＨＫニュース」にすると 38 回だった
MAX_NEW = 30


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


def _log(e, text):
    e['log'] = (e.get('log', []) + [f'{time.strftime("%m/%d %H:%M")} {text}'])[-LOG_MAX:]
    print('follow:', bdrec.HOST, e['title'], text, file=sys.stderr)


def _new_entry(bt, sid, title, quality, dest, w, head=None):
    """head は利用者が確かめた「追う題名の頭」。無ければ epg.series_key の推定。"""
    if str(quality) not in bdrec.QUALITIES or dest not in bdrec.DESTS:
        raise ValueError('選択肢に無い値')
    key = epg.title_head(head) if head else epg.series_key(title)
    if len(key) < 3:
        raise ValueError(f'題名の頭が短すぎて別の番組に当たる（「{key}」）')
    eid = f'{bt}:{sid}:{key}'
    if any(e['id'] == eid for e in w['entries']):
        raise ValueError('このシリーズはもう追っている')
    e = {'id': eid, 'bt': bt, 'sid': sid, 'key': key, 'title': bdrec.clean(title), 'quality': str(quality),
         'dest': dest, 'added': time.strftime('%Y-%m-%d %H:%M'), 'episodes': {}, 'skipped': [], 'log': []}
    if not _match(e, title, bt, sid):
        raise ValueError(f'「{key}」はこの番組の題名の頭と合わない')
    return e


def _check(e, events, schedules, titles):
    """書き込む前に、当たる新しい回が多すぎないかを見る。"""
    new = [x for x, what, _ in plan(e, events, schedules, titles) if what == 'reserve']
    if len(new) > MAX_NEW:
        ex = '、'.join(dict.fromkeys(x['title'][:20] for x in new))
        raise ValueError(f'「{e["key"]}」で始まる新しい回が {len(new)} 件あり、上限（{MAX_NEW} 件）を超える。'
                         f'別の番組に当たっていないか、題名の頭を確かめてください（当たった番組: {ex[:200]}）')
    return new


def add(recorder_id, ev, quality, dest, head=None):
    """番組表の番組 ev のシリーズを追い始める。予約は続けて step で作る。"""
    w = load(recorder_id)
    e = _new_entry(ev['bt'], ev['sid'], ev['title'], quality, dest, w, head)
    _check(e, epg.events(e['bt']), bdrec.fetch_schedules(), bdrec.fetch_all())
    _log(e, f'追い始めた（「{e["key"]}」で始まる番組・{bdrec.QUALITIES[e["quality"]]}・{bdrec.DEST_LABEL[e["dest"]]}）')
    w['entries'].append(e)
    save(recorder_id, w)
    return e


def convert(recorder_id, schedule_id, key='', quality=None, dest=None, head=None, exclude=()):
    """予約の画面の予約を、このツールが追う形に切り替える。値の検証と重複の確認は、書き込みの前に済ませる。
      シリーズ・毎週などの本体の毎回録画  本体の予約を消してから追い始める（残すと、その回の予約が 830 で断られ、
                                       再放送も録られる）。消えたことを一覧で確かめる
      1回の通常予約                     予約は残し、その回を予約済みの回として控える（画質・録画先が違えば変更する）
      おまかせ予約                       選んだ画質・録画先の通常の予約（1回）にしてから、同じく控える
    """
    current = bdrec.fetch_schedules()
    s = next((x for x in current if x['id'] == schedule_id), None) or \
        next((x for x in current if bdrec.schedule_key(x) == key), None)
    if s is None:
        raise ValueError('予約が見つからない（再読み込みしてください）')
    if s.get('recordingFlag') == '1':
        raise ValueError('録画中の予約は切り替えない')
    quality = str(quality or s.get('desiredQualityMode'))
    dest = dest or s.get('recordDestinationID')
    w = load(recorder_id)
    e = _new_entry(s['broadcastingType'], int(s['scheduledChannelID'], 16), s.get('title', ''), quality, dest, w, head)
    e['excluded'] = [int(x) for x in exclude]  # 予約予定の回を外すために切り替えるときの、その回の event_id
    cond, auto = s.get('scheduledConditionID', ''), s.get('reservationCreatorID') == '1100'
    # 毎回録画の予約は消す前提で数える（残すと、その予約が録る回は「本体が録る」に数えられる）
    _check(e, epg.events(e['bt']), [x for x in current if x['id'] != s['id'] or cond in ('', '1')], bdrec.fetch_all())
    if auto:
        c = bdrec.confirm_schedule(s['id'], bdrec.schedule_key(s), '1', quality, dest)
        s = next((x for x in bdrec.fetch_schedules() if x['id'] == c['id']), None)
        if s is None:
            raise bdrec.SoapError('おまかせ予約を通常の予約にしたが、一覧に見つからない')
        _log(e, f'おまかせ予約を通常の予約（{s["id"]}）にした')
    elif cond not in ('', '1'):
        r = bdrec.delete_schedules([{'id': s['id'], 'key': bdrec.schedule_key(s)}])
        if not r['gone']:
            raise bdrec.SoapError('本体の毎回録画の予約を消せなかった: ' + (r['results'][0]['error'] or ''))
        _log(e, f'本体の{bdrec.condition(cond)}の予約（{s["id"]}）を外して切り替えた')
        s = None
    elif (s.get('desiredQualityMode'), s.get('recordDestinationID')) != (quality, dest):
        bdrec.update_schedule(s['id'], bdrec.schedule_key(s), quality, '1', dest)
        _log(e, f'予約（{s["id"]}）の画質・録画先を変えた')
    if s is not None:
        m = s.get('desiredMatchingID', '').split(',')
        eid = int(m[3], 16) if len(m) >= 4 and re.fullmatch(r'0x[0-9a-fA-F]+', m[3]) else None
        k = epg.episode_key(s.get('title', '')) or f'eid:{eid}'
        start = s.get('scheduledStartDateTime', '')
        e['episodes'][k] = {'start': start, 'eid': eid, 'schedule_id': s['id'],
                            'why': f'{start[5:16].replace("T", " ")} に予約した'}
        _log(e, f'予約（{s["id"]}・{start[5:16].replace("T", " ")}）をこのシリーズの回として控えた')
    w['entries'].append(e)
    save(recorder_id, w)
    return e


def exclude(recorder_id, entry_id, eid):
    """予約予定の回を外す（以後その回と、同じ回の再放送を予約しない）。予約がもうある回は、予約の削除で外す。"""
    w = load(recorder_id)
    e = next((x for x in w['entries'] if x['id'] == entry_id), None)
    if e is None:
        raise ValueError('そのシリーズはもう追っていない（再読み込みしてください）')
    if eid not in e.setdefault('excluded', []):
        e['excluded'] = (e['excluded'] + [eid])[-200:]
        ev = next((x for x in epg.events(e['bt']) if x['sid'] == e['sid'] and x['eid'] == eid), None)
        _log(e, '予約予定から外した: ' + (f'{ev["start"][5:16].replace("T", " ")} {ev["title"]}' if ev else f'event {eid}'))
    save(recorder_id, w)
    return {'excluded': len(e['excluded'])}


def planned(recorder_id, schedules):
    """予約一覧に並べる「シリーズで予約予定」の回。まだ予約になっていない、この先の回。
      follow  このツールが追うシリーズで、次の確認で予約する回
      device  本体のシリーズ・毎週などの予約が録る見込みの回（題名と時刻からの推定）"""
    now = time.strftime('%Y-%m-%dT%H:%M:%S')
    out = []
    w = load(recorder_id)
    if w['entries']:
        titles = recorded(recorder_id)
        for e in w['entries']:
            for x, what, _ in plan(e, epg.events(e['bt']), schedules, titles):
                if what == 'reserve':
                    out.append((x, 'follow', e))
    idx, cov = epg.reserved_index(schedules), epg.covering(schedules)
    bts = {s.get('broadcastingType') for s in schedules if s.get('scheduledConditionID', '1') not in ('', '1')}
    have = {(x['bt'], x['sid'], x['eid']) for x, _, _ in out}
    for bt in sorted(b for b in bts if b in epg.FILES):
        for x in epg.events(bt):
            if x['start'][:19] <= now or (x['bt'], x['sid'], x['eid']) in have or epg.find_reserved(x, idx):
                continue
            c = cov(x)
            if c is not None:
                out.append((x, 'device', c))
    return sorted(out, key=lambda t: t[0]['start'])


def remove(recorder_id, entry_id):
    """追うのをやめる（作った予約は消さない）。"""
    w = load(recorder_id)
    n = len(w['entries'])
    w['entries'] = [x for x in w['entries'] if x['id'] != entry_id]
    save(recorder_id, w)
    return {'removed': len(w['entries']) < n}


def _match(e, title, bt, sid):
    """同じ局で、照合用の題名の頭が一致するもの。年度などの付記で追う側のほうが長いこともある（「ＵＣＩシクロクロスＷ杯２６／２７」
    から追い始めると、生中継の「［生］ＵＣＩシクロクロスＷ杯 第１戦」が外れた）ので、逆向きも見る。ただし番組側が
    追う側の 6 割より短いときは採らない（「ニュース」が「ニュースウオッチ９」に当たらないように）。"""
    if bt != e['bt'] or sid != e['sid']:
        return False
    if epg.title_head(title).startswith(e['key']):  # 利用者が確かめた題名の頭
        return True
    k = epg.series_key(title)
    return k.startswith(e['key']) or (len(k) >= max(4, 0.6 * len(e['key'])) and e['key'].startswith(k))


def plan(e, events, schedules, titles, now=None):
    """書き込みをせずに、追っているシリーズの各回をどうするかを決める。[(番組, 判定, 説明)]。
    判定: reserve（予約する）、reserved（予約がある）、rerun（再放送として除く）、device（本体の毎回録画が録る）、
    gone（このツールが予約した回が一覧に無い。作り直さない）、excluded（利用者が予約予定から外した。同じ回の再放送も録らない）"""
    now = (now or time.strftime('%Y-%m-%dT%H:%M:%S'))
    idx, cov = epg.reserved_index(schedules), epg.covering(schedules)
    # すでにある回: 前にこのツールが予約した回、録画済みの回、同じシリーズの通常の予約
    seen = {k: v.get('why', '予約した') for k, v in e['episodes'].items()}

    def key(title):  # 録画・予約との照合では、毎回同じかもしれない短い副題（8文字未満）は目印にしない
        k, marked = epg.episode_key(title, source=True)
        return k if k and (marked or len(k) >= 8) else None
    for t in titles:
        k = key(t.get('title', ''))
        if k and _match(e, t.get('title', ''), t.get('broadcastingType'), int(t.get('scheduledChannelID') or '0', 16)):
            seen.setdefault(k, '録画済み')
    for s in schedules:
        k = key(s.get('title', ''))
        if k and s.get('reservationCreatorID') != '1100' and \
                _match(e, s.get('title', ''), s.get('broadcastingType'), int(s.get('scheduledChannelID') or '0', 16)):
            seen.setdefault(k, f'{s.get("scheduledStartDateTime", "")[5:16].replace("T", " ")} に予約あり')
    # 題名そのものが同じ録画（話数の無い番組でも拾う。毎回同じ題名は除く。autorec と同じ判定）
    rec_t, have = autorec.recorded_index(events, titles) if titles else (None, {})
    out = []
    mine_ev = sorted((x for x in events if _match(e, x['title'], x['bt'], x['sid'])), key=lambda x: x['start'])
    # 副題から取った目印が3日以上に出るなら、毎回同じ副題（「おはよう日本」）とみなして目印にしない
    days = {}
    for x in mine_ev:
        k, marked = epg.episode_key(x['title'], source=True)
        if k and not marked:
            days.setdefault(k, set()).add(x['start'][:10])
    common = {k for k, d in days.items() if len(d) >= 3}
    for x in mine_ev:
        if x['start'][:19] <= now:
            continue
        k = epg.episode_key(x['title'])
        if k in common:
            k = None
        s = epg.find_reserved(x, idx)
        mine = any(v.get('eid') == x['eid'] for v in e['episodes'].values())  # このツールが予約したその回
        if mine and (s is None or s.get('reservationCreatorID') == '1100'):
            out.append((x, 'gone', 'このツールが予約したが、今は一覧に無い（消された）。作り直さない'))
        elif x['eid'] in e.get('excluded', []):
            out.append((x, 'excluded', '予約予定から外した'))
            if k:
                seen.setdefault(k, '予約予定から外した回')
        elif s is not None and s.get('reservationCreatorID') != '1100':
            out.append((x, 'reserved', ''))
            if k:
                seen.setdefault(k, '予約あり')
        elif rec_t and next((have[t] for t in rec_t(x['title']) if t in have), None):
            out.append((x, 'rerun', '同じ回（' + next(have[t] for t in rec_t(x['title']) if t in have) + '）'))
        elif k and k in seen:
            out.append((x, 'rerun', f'同じ回（{seen[k]}）'))
        elif (why := bdrec.unwanted(x['title'])):
            out.append((x, 'skip', why + 'なので予約しない'))
        elif cov(x) is not None:
            out.append((x, 'device', '本体の毎回録画が録る見込み'))
            if k:  # 本体が録る回の再放送（朝ドラの昼の回など）を別に予約しない
                seen.setdefault(k, f'{x["start"][5:16].replace("T", " ")} を本体の毎回録画が録る見込み')
        else:
            # その時間にチューナーの数だけ通常の予約が重なっていると、本体は 830 で断る（2026-12-20、「旅する地球レストラン！」
            # 12-21 00:00 の回）。送らずに見せる。同じ回の控えには入れない（後日の再放送を、録画が無ければ予約する）
            peak, L = bdrec.overlapping(schedules, x['start'], x['duration'])
            if peak >= bdrec.TUNER_COUNT:
                out.append((dict(x, overlap=L), 'busy', '予約が重なっていて入らない: ' + '、'.join(
                    f'{s.get("scheduledStartDateTime", "")[11:16]} {bdrec.clean(s.get("title", ""))[:20]}' for s in L)))
                continue
            out.append((x, 'reserve', ''))
            if k:
                seen[k] = f'{x["start"][5:16].replace("T", " ")} の回'
    return out


def step(recorder_id, ids=None):
    """追っているシリーズを1回進める。番組表に載った新しい回を予約する（書き込みはこれだけ）。
    予約の作成は bdrec.create_from_event が一覧を読み直して確かめる。1件の失敗で他を止めない。"""
    w = load(recorder_id)
    active = [e for e in w['entries'] if ids is None or e['id'] in ids]
    if not active:
        return {'stepped': [], 'entries': w['entries']}
    schedules = bdrec.fetch_schedules()
    titles = bdrec.fetch_all()
    events = {bt: epg.events(bt) for bt in {e['bt'] for e in active}}
    for e in active:
        try:
            P = plan(e, events[e['bt']], schedules, titles)
            if sum(what == 'reserve' for _, what, _ in P) > MAX_NEW:
                msg = f'新しい回が上限の {MAX_NEW} 件を超えたので、予約を作らなかった（題名の頭「{e["key"]}」が別の番組に当たっていないか確かめてください）'
                if e.get('error') != msg:
                    _log(e, msg)
                e['error'] = msg
                continue
            prev = e.pop('error', None)  # 今回失敗が無ければ消える（前の 830 などを残し続けない）
            for x, what, why in P:
                k = epg.episode_key(x['title']) or f'eid:{x["eid"]}'
                label = f'{x["start"][5:16].replace("T", " ")} {x["title"]}'
                if what == 'rerun' and x['eid'] not in e['skipped']:
                    e['skipped'] = (e['skipped'] + [x['eid']])[-200:]
                    _log(e, f'除いた: {label}（{why}）')
                elif what == 'busy' and x['eid'] not in e.setdefault('busy', []):
                    e['busy'] = (e['busy'] + [x['eid']])[-200:]  # 同じ回は1回だけ書く
                    _log(e, f'予約しなかった: {label}（{why}）')
                elif what == 'reserve':
                    try:
                        r = bdrec.create_from_event(x, '1', e['quality'], e['dest'])
                    except bdrec.SoapError as err:
                        msg = f'予約できなかった: {label}（{bdrec.create_error(err)}）'
                        if prev != msg:  # 30分ごとに同じ失敗を書き連ねない
                            _log(e, msg)
                        e['error'] = msg
                        continue
                    e['episodes'][k] = {'start': x['start'], 'eid': x['eid'], 'schedule_id': r['id'],
                                        'why': f'{x["start"][5:16].replace("T", " ")} に予約した'}
                    e.pop('error', None)
                    _log(e, f'予約した: {label}' + ('。同じ番組のおまかせ予約を外した' if r.get('removed_auto') else ''))
                    schedules = bdrec.fetch_schedules()
        except (bdrec.SoapError, ValueError) as err:
            e['error'] = str(err)
            _log(e, f'失敗: {err}')
    save(recorder_id, w)
    return {'stepped': [e['id'] for e in active], 'entries': w['entries']}


_titles = {}


def recorded(recorder_id, max_age=600):
    """画面用の録画一覧（10分キャッシュ）。予約を作る step では使わず、毎回読み直す。"""
    hit = _titles.get(recorder_id)
    if not hit or time.time() - hit[0] > max_age:
        hit = _titles[recorder_id] = (time.time(), bdrec.fetch_all())
    return hit[1]


def marks(recorder_id, events, schedules):
    """番組表の検索結果用。(放送波, 局, event_id) → (判定, 説明, 追っているシリーズの題名)。書き込みはしない。"""
    w = load(recorder_id)
    if not w['entries']:
        return {}
    titles = recorded(recorder_id)
    out = {}
    for e in w['entries']:
        for x, what, why in plan(e, events, schedules, titles):
            out[(x['bt'], x['sid'], x['eid'])] = (what, why, e['title'])
    return out


def status(recorder_id, names):
    """画面用。書き込みはせず、今の番組表と予約一覧で、各回をどうするかを見せる。"""
    w = load(recorder_id)
    if not w['entries']:
        return w
    schedules = bdrec.fetch_schedules()
    titles = recorded(recorder_id)
    for e in w['entries']:
        try:
            ev = epg.events(e['bt'])
            e['plan'] = [{'start': x['start'][:16].replace('T', ' '), 'title': x['title'], 'what': what, 'why': why,
                          'overlap': [bdrec.schedule_json(s, names) for s in x.get('overlap', ())]}
                         for x, what, why in plan(e, ev, schedules, titles)]
        except bdrec.SoapError as err:
            e['plan'], e['plan_error'] = [], str(err)
        e['channel'] = epg.channel(e, names)
    return w
