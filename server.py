#!/usr/bin/env python3
"""bdrec の Web UI。

  ./server.py         → http://localhost:8765/  （この PC からのみ）
  ./server.py --lan   → LAN に公開。起動時に表示される ?k=<トークン> 付き URL を一度開いたブラウザだけが使える

--lan ではトークン（.token、初回生成）を Cookie で確かめ、無ければ全リクエストを 403 にする。
削除は POST /api/delete に JSON と X-Bdrec ヘッダが要る（他サイトからのフォーム送信で叩かれないように）。
"""
import hmac
import json
import os
import secrets
import socket
import sys
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bdrec  # noqa: E402
import learn  # noqa: E402
import newshow  # noqa: E402

PORT = int(os.environ.get('BDREC_UI_PORT', '8765'))
HERE = os.path.dirname(os.path.abspath(__file__))
UI = os.path.join(HERE, 'ui.html')
TOKEN_FILE = os.path.join(HERE, '.token')
TOKEN = None  # --lan のときだけ設定


def load_token():
    if not os.path.exists(TOKEN_FILE):
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, 'w') as f:
            f.write(secrets.token_urlsafe(24))
    with open(TOKEN_FILE) as f:
        return f.read().strip()


def title_json(t, series):
    lp = t.get('lastPlaybackTime', '')
    return {
        'id': t['id'],
        'title': bdrec.clean(t.get('title', '')),
        'series': series,
        'genre': bdrec.genre(t),
        'dest': t.get('recordDestinationID', 'HDD'),
        'start': t.get('scheduledStartDateTime', '')[:16].replace('T', ' '),
        'duration': int(t.get('scheduledDuration') or 0),
        'size': int(t.get('recordSize') or 0),
        'protect': t.get('titleProtectFlag') == '1',
        'recording': t.get('recordingFlag') == '1',
        'played': bool(lp) and lp != 'notplayed',
    }


def moves_json(recorder_id):
    """移動リストと、両方のディスクを読み直した結果の状態。"""
    titles = bdrec.fetch_both()
    names = bdrec.channel_names()
    sm = bdrec.series_map(titles)
    tj = lambda t: title_json(t, sm[t['id']])
    out = []
    for x in bdrec.move_status(bdrec.load_moves(recorder_id), titles):
        sid = int(x['channelID'] or '0', 16)
        out.append({k: x[k] for k in ('id', 'src', 'dst', 'status', 'title', 'start', 'duration', 'size')} | {
            'label': bdrec.MOVE_STATUS[x['status']],
            'channel': names.get((x['broadcastingType'], sid)) or f'0x{sid:04x}',
            'current': tj(x['src_title']) if x['src_title'] else None,
            'found': [tj(t) for t in x['found']], 'hint': [tj(t) for t in x['hint']]})
    media = {}
    for d in bdrec.DESTS:
        try:
            media[d] = bdrec.media_info(d)
        except bdrec.SoapError:
            pass
    return {'entries': out, 'media': media}


class H(BaseHTTPRequestHandler):
    def send(self, code, body, ctype='application/json; charset=utf-8'):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def authorized(self):
        if TOKEN is None:
            return True
        c = SimpleCookie(self.headers.get('Cookie') or '')
        return 'bdrec' in c and hmac.compare_digest(c['bdrec'].value, TOKEN)

    def do_GET(self):
        u = urlsplit(self.path)
        k = parse_qs(u.query).get('k', [''])[0]
        if TOKEN is not None and u.path == '/' and k:
            if not hmac.compare_digest(k, TOKEN):
                return self.send(403, {'error': 'forbidden'})
            # URL からトークンを消すため Cookie に移してリダイレクト
            self.send_response(303)
            self.send_header('Set-Cookie', f'bdrec={TOKEN}; Path=/; HttpOnly; SameSite=Strict; Max-Age=31536000')
            self.send_header('Location', '/')
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        if not self.authorized():
            return self.send(403, 'トークン付きの URL を開いてください'.encode(), 'text/plain; charset=utf-8')
        path = u.path
        if path == '/api/recorders':
            return self.send(200, {'recorders': [{'id': r['id'], 'name': r['name']} for r in bdrec.load_recorders()]})
        if path.startswith('/api/') and not self.select_recorder(u):
            return self.send(404, {'error': 'そのレコーダーは recorders.json に無い'})
        if path == '/':
            with open(UI, 'rb') as f:
                return self.send(200, f.read(), 'text/html; charset=utf-8')
        if path == '/api/titles':
            try:
                titles = bdrec.fetch_all()
                media = {}
                for d in bdrec.DESTS:
                    try:
                        media[d] = bdrec.media_info(d)
                    except bdrec.SoapError:
                        pass
                sm = bdrec.series_map(titles)
                return self.send(200, {'titles': [title_json(t, sm[t['id']]) for t in titles], 'media': media,
                                       'host': bdrec.HOST,
                                       'moves': [e['id'] for e in bdrec.load_moves(self.rec['id'])]})
            except bdrec.SoapError as e:
                return self.send(502, {'error': str(e)})
        if path == '/api/moves':
            try:
                return self.send(200, moves_json(self.rec['id']))
            except bdrec.SoapError as e:
                return self.send(502, {'error': str(e)})
        if path == '/api/new':
            lists, errors = {}, {}
            try:
                names = bdrec.channel_names()
                for k, fn in (('anime', newshow.fetch_anime), ('drama', newshow.fetch_drama)):
                    try:
                        lists[k] = fn(names)
                    except (OSError, ValueError) as e:
                        lists[k], errors[k] = [], str(e)
                return self.send(200, {'lists': lists, 'errors': errors, 'watch': newshow.status(self.rec['id']),
                                       'choices': {'qualities': bdrec.QUALITIES, 'dests': bdrec.DEST_LABEL}})
            except bdrec.SoapError as e:
                return self.send(502, {'error': str(e)})
        if path == '/api/schedules':
            try:
                names = bdrec.channel_names()
                S = [bdrec.schedule_json(x, names) for x in bdrec.fetch_schedules()]
                model = learn.Model(self.rec['id'])
                dis = learn.dismissed(self.rec['id'])
                for x in S:
                    # 利用者が候補から外した予約は、放送時刻まで候補に出さない
                    x['dismissed'] = learn.features(x)['key'] in dis
                    x['predict'] = None if x['dismissed'] else model.predict(x)
                try:
                    pref = bdrec.fetch_pref()
                except bdrec.SoapError:
                    pref = None
                return self.send(200, {'schedules': S, 'pref': pref, 'learn': model.stats(), 'choices': {
                    'bands': bdrec.PREF_BANDS, 'times': bdrec.PREF_TIMES, 'qualities': bdrec.QUALITIES,
                    'genres': bdrec.GENRES, 'dests': bdrec.DEST_LABEL, 'conditions': bdrec.CONDITIONS}})
            except bdrec.SoapError as e:
                return self.send(502, {'error': str(e)})
        self.send(404, {'error': 'not found'})

    def select_recorder(self, u):
        # サーバーは1要求ずつ処理する（HTTPServer）ので、要求ごとに接続先を切り替えても混ざらない
        rid = parse_qs(u.query).get('r', [''])[0]
        rs = bdrec.load_recorders()
        rec = next((r for r in rs if r['id'] == rid), None) if rid else rs[0]
        if rec is None:
            return False
        bdrec.use(rec)
        self.rec = rec
        return True

    def do_POST(self):
        u = urlsplit(self.path)
        if u.path not in ('/api/delete', '/api/schedules/delete', '/api/schedules/update', '/api/schedules/confirm', '/api/schedules/dismiss',
                          '/api/pref/create', '/api/pref/update',
                          '/api/moves/add', '/api/moves/remove', '/api/moves/finish',
                          '/api/watch/add', '/api/watch/remove', '/api/watch/reserve', '/api/watch/run',
                          '/api/watch/settings'):
            return self.send(404, {'error': 'not found'})
        if (not self.authorized() or self.headers.get('X-Bdrec') != '1'
                or 'json' not in (self.headers.get('Content-Type') or '')):
            return self.send(403, {'error': 'forbidden'})
        if not self.select_recorder(u):
            return self.send(404, {'error': 'そのレコーダーは recorders.json に無い'})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)))
            if u.path.startswith('/api/watch/'):
                rid, op = self.rec['id'], u.path.rsplit('/', 1)[1]
                try:
                    if op == 'add':
                        e = newshow.add(rid, body['item'], str(body.get('keyword', '')))
                        r = newshow.step(rid, ids={e['id']})  # 条件はすぐ作る
                    elif op == 'remove':
                        r = newshow.remove(rid, str(body['id']))
                    elif op == 'reserve':
                        r = newshow.step(rid, ids={str(body['id'])}, reserve=True)
                    elif op == 'run':
                        r = newshow.step(rid)
                    else:
                        w = newshow.load(rid)
                        if str(body['quality']) not in bdrec.QUALITIES or body['dest'] not in bdrec.DESTS:
                            raise ValueError('選択肢に無い値')
                        w.update(auto=bool(body['auto']), quality=str(body['quality']), dest=body['dest'])
                        newshow.save(rid, w)
                        print('watch-settings:', bdrec.HOST, json.dumps(w | {'entries': len(w['entries'])}), file=sys.stderr)
                        r = {'auto': w['auto'], 'quality': w['quality'], 'dest': w['dest']}
                except ValueError as e:
                    return self.send(409, {'error': str(e)})
                return self.send(200, r)
            if u.path.startswith('/api/moves/'):
                ids = [str(i) for i in body['ids']]
                try:
                    r = {'add': bdrec.add_moves, 'remove': bdrec.remove_moves,
                         'finish': bdrec.finish_moves}[u.path.rsplit('/', 1)[1]](self.rec['id'], ids)
                except ValueError as e:
                    return self.send(409, {'error': str(e)})
                print(u.path.rsplit('/', 1)[1] + '-move:', bdrec.HOST, json.dumps(r, ensure_ascii=False), file=sys.stderr)
                return self.send(200, r)
            if u.path in ('/api/pref/create', '/api/pref/update'):
                g = body.get('genre')
                genre = None if g in (None, '') else 'keep' if g == 'keep' else int(g)
                args = ([str(k) for k in body.get('keywords', [])], [str(k) for k in body.get('exclude', [])],
                        str(body.get('logic', 'OR')), str(body.get('time', 'ALL')), str(body.get('band', 'ALL')),
                        str(body.get('quality', '230')), str(body.get('dest', 'HDD')), genre)
                try:
                    if u.path == '/api/pref/create':
                        r = bdrec.create_pref(*args)
                    else:
                        r = bdrec.update_pref(str(body['id']), *args)
                except ValueError as e:
                    return self.send(400, {'error': str(e)})
                print(u.path.rsplit('/', 1)[1] + '-pref:', bdrec.HOST, json.dumps(r, ensure_ascii=False), file=sys.stderr)
                return self.send(200, r)
            if u.path == '/api/schedules/dismiss':
                # おまかせ予約は id が振り直されるので、id で見つからなければ局＋開始時刻で引き直す
                names = bdrec.channel_names()
                cur = [bdrec.schedule_json(x, names) for x in bdrec.fetch_schedules()]
                by_id, by_key = {x['id']: x for x in cur}, {x['key']: x for x in cur}
                shown = [by_id.get(str(i['id'])) or by_key.get(str(i.get('key', ''))) for i in body['items']]
                shown = [x for x in shown if x]
                n = learn.dismiss(self.rec['id'], shown)
                print('dismiss-schedule:', bdrec.HOST, json.dumps([x['title'] for x in shown], ensure_ascii=False), file=sys.stderr)
                return self.send(200, {'dismissed': len(shown), 'total': n})
            if u.path == '/api/schedules/confirm':
                names = bdrec.channel_names()
                shown = {x['id']: bdrec.schedule_json(x, names) for x in bdrec.fetch_schedules()}
                try:
                    r = bdrec.confirm_schedule(str(body['id']), str(body.get('key', '')))
                except ValueError as e:
                    return self.send(400, {'error': str(e)})
                if str(body['id']) in shown:
                    learn.record_confirm(self.rec['id'], shown[str(body['id'])])
                print('confirm-schedule:', bdrec.HOST, json.dumps(r, ensure_ascii=False), file=sys.stderr)
                return self.send(200, r)
            if u.path == '/api/schedules/update':
                args = (str(body['id']), str(body.get('key', '')))
                vals = {'quality': str(body['quality']), 'condition': str(body['condition']), 'dest': str(body['dest'])}
                try:
                    if body.get('auto'):
                        # おまかせ予約は書き換えても作り直しで戻るので、選んだ設定で通常の予約にして、おまかせ側を外す
                        if vals['quality'] not in bdrec.QUALITIES or vals['dest'] not in bdrec.DESTS:
                            raise ValueError('選択肢に無い値')
                        names = bdrec.channel_names()
                        shown = {x['id']: bdrec.schedule_json(x, names) for x in bdrec.fetch_schedules()}
                        c = bdrec.confirm_schedule(*args, **vals)
                        if args[0] in shown:
                            learn.record_confirm(self.rec['id'], shown[args[0]])
                        r = {'id': c['id'], 'title': c['title'], 'quality': vals['quality'], 'dest': vals['dest'],
                             'condition': c['condition'], 'confirmed': True, 'auto_remaining': c['auto_remaining']}
                    else:
                        r = bdrec.update_schedule(*args, vals['quality'], vals['condition'], vals['dest'])
                except ValueError as e:
                    return self.send(400, {'error': str(e)})
                print('update-schedule:', bdrec.HOST, json.dumps(r, ensure_ascii=False), file=sys.stderr)
                return self.send(200, r)
            if u.path == '/api/schedules/delete':
                items = [{'id': str(x['id']), 'key': str(x.get('key', '')), 'title': str(x.get('title', ''))}
                         for x in body['items']]
                # 削除前の一覧を学習用に控える（消えたものが正例、残ったものが負例）
                names = bdrec.channel_names()
                shown = [bdrec.schedule_json(x, names) for x in bdrec.fetch_schedules()]
                r = bdrec.delete_schedules(items)
                learn.record(self.rec['id'], shown, {x['id'] for x in r['results'] if x['gone']})
                print('delete-schedule:', bdrec.HOST, json.dumps(r, ensure_ascii=False), file=sys.stderr)
                return self.send(200, r)
            ids = body['ids']
            current = {t['id'].lower(): t for t in bdrec.fetch_all()}
            missing = [i for i in ids if i.lower() not in current]
            if missing:
                return self.send(409, {'error': '一覧に無いIDがある（再読み込みしてください）', 'missing': missing})
            targets = [current[i.lower()] for i in dict.fromkeys(ids)]
            r = bdrec.delete_titles(targets)
            print('delete:', bdrec.HOST, json.dumps(r, ensure_ascii=False), file=sys.stderr)
            return self.send(200, r)
        except bdrec.SoapError as e:
            return self.send(502, {'error': str(e)})
        except (ValueError, KeyError, TypeError):
            return self.send(400, {'error': 'bad request'})


class Server(HTTPServer):
    """新作の待ちを「自動」にしたレコーダーは、30分ごとに進める。要求の処理と同じスレッドで動くので、
    bdrec.use() の接続先の切り替えが要求と混ざらない（そのあいだ要求は待たされる）。"""
    WATCH_SEC = 1800
    next_watch = time.time() + 60

    def service_actions(self):
        if time.time() < self.next_watch:
            return
        self.next_watch = time.time() + self.WATCH_SEC
        for rec in bdrec.load_recorders():
            if not newshow.load(rec['id'])['auto']:
                continue
            try:
                bdrec.use(rec)
                newshow.step(rec['id'])
            except Exception as e:  # 1台の失敗でサーバーを止めない
                print('watch: 失敗', rec['id'], e, file=sys.stderr)


def lan_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((bdrec.HOST, 9))
        return s.getsockname()[0]
    finally:
        s.close()


if __name__ == '__main__':
    lan = '--lan' in sys.argv[1:]
    if lan:
        TOKEN = load_token()
        print(f'LAN 公開: http://{lan_ip()}:{PORT}/?k={TOKEN}', file=sys.stderr)
    else:
        print(f'http://localhost:{PORT}/', file=sys.stderr)
    print('レコーダー: ' + ', '.join(f'{r["name"]} ({r["id"]})' for r in bdrec.load_recorders()), file=sys.stderr)
    Server(('0.0.0.0' if lan else '127.0.0.1', PORT), H).serve_forever()
