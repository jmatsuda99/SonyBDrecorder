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


def title_json(t):
    lp = t.get('lastPlaybackTime', '')
    return {
        'id': t['id'],
        'title': bdrec.clean(t.get('title', '')),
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
        if self.path == '/':
            with open(UI, 'rb') as f:
                return self.send(200, f.read(), 'text/html; charset=utf-8')
        if self.path == '/api/titles':
            try:
                titles = bdrec.fetch_titles()
                try:
                    media = bdrec.media_info('HDD')
                except bdrec.SoapError:
                    media = None
                return self.send(200, {'titles': [title_json(t) for t in titles], 'media': media,
                                       'host': bdrec.HOST})
            except bdrec.SoapError as e:
                return self.send(502, {'error': str(e)})
        self.send(404, {'error': 'not found'})

    def do_POST(self):
        if self.path != '/api/delete':
            return self.send(404, {'error': 'not found'})
        if (not self.authorized() or self.headers.get('X-Bdrec') != '1'
                or 'json' not in (self.headers.get('Content-Type') or '')):
            return self.send(403, {'error': 'forbidden'})
        try:
            ids = json.loads(self.rfile.read(int(self.headers.get('Content-Length') or 0)))['ids']
            current = {t['id'].lower(): t for t in bdrec.fetch_titles()}
            missing = [i for i in ids if i.lower() not in current]
            if missing:
                return self.send(409, {'error': '一覧に無いIDがある（再読み込みしてください）', 'missing': missing})
            targets = [current[i.lower()] for i in dict.fromkeys(ids)]
            r = bdrec.delete_titles(targets)
            print('delete:', json.dumps(r, ensure_ascii=False), file=sys.stderr)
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
    print(f'（レコーダー {bdrec.HOST}:{bdrec.PORT}）', file=sys.stderr)
    HTTPServer(('0.0.0.0' if lan else '127.0.0.1', PORT), H).serve_forever()
