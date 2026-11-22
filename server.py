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
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import bdrec  # noqa: E402
import learn  # noqa: E402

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
                                       'host': bdrec.HOST})
            except bdrec.SoapError as e:
                return self.send(502, {'error': str(e)})
        if path == '/api/schedules':
            try:
                names = bdrec.channel_names()
                S = [bdrec.schedule_json(x, names) for x in bdrec.fetch_schedules()]
                model = learn.Model(self.rec['id'])
                for x in S:
                    x['predict'] = model.predict(x)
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
        if u.path not in ('/api/delete', '/api/schedules/delete', '/api/schedules/update', '/api/schedules/confirm',
                          '/api/pref/create',
                          '/api/pref/update'):
            return self.send(404, {'error': 'not found'})
        if (not self.authorized() or self.headers.get('X-Bdrec') != '1'
                or 'json' not in (self.headers.get('Content-Type') or '')):
            return self.send(403, {'error': 'forbidden'})
        if not self.select_recorder(u):
            return self.send(404, {'error': 'そのレコーダーは recorders.json に無い'})
        try:
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)))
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
                try:
                    r = bdrec.update_schedule(str(body['id']), str(body.get('key', '')), str(body['quality']),
                                              str(body['condition']), str(body['dest']))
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
    HTTPServer(('0.0.0.0' if lan else '127.0.0.1', PORT), H).serve_forever()
