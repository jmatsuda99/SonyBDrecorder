"""レコーダーが LAN に出している番組表（8日分）を読む。

  http://<レコーダー>:60151//EPG_{TRD,BS,CS}EPG_FILE.dat   （パスはホストの直後に / が2つ）

形式は bdzbridge の docs/epg-format.md（BDZ-FBT4100 の実測）。BDZ-ZT2000 でも同じで、event_id・開始時刻・長さが
予約一覧の desiredMatchingID と 104 件すべて一致した（2026-11-22）。全バイトを 0x9D で XOR した zlib ストリームの
連結（1ストリーム＝1サービス）。時刻は JST の壁時計の秒（UNIX 時刻 + 32400）。題名は UTF-8 で、英数字は全角が多い。
"""
import struct
import time
import urllib.request
import zlib
from datetime import datetime, timezone

import bdrec

FILES = {'2': 'TRD', '3': 'BS', '4': 'CS'}  # broadcastingType → ファイル名
CACHE_SEC = 3600  # 本体は毎日 00:51 ごろに作り直す（bdzbridge）
_cache = {}
# ARIB の追加記号（私用領域）。待ちで使うものだけ印として残し、ほかは捨てる
MARKS = {'': '新', '': '初', '': '再', '': '終'}


def _decode(raw):
    data = bytes(b ^ 0x9D for b in raw)
    while data:
        d = zlib.decompressobj()
        yield d.decompress(data)
        data = d.unused_data


def _clean(title):
    marks = {m for c, m in MARKS.items() if c in title}
    return ''.join(c for c in title if not '' <= c <= '').strip(), marks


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
                tl = struct.unpack('>H', srv[q + 44:q + 46])[0]
                title, marks = _clean(srv[q + 56:q + 56 + tl].decode('utf-8', 'replace'))
                out.append({'bt': bt, 'sid': sid, 'eid': eid, 'title': title, 'marks': sorted(marks),
                            'start': datetime.fromtimestamp(st, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S+0900'),
                            'duration': en - st, 'genre': srv[q + 30] >> 4})
            if elen == 0:
                break
            q += elen
        p = end
    return out


def events(bt):
    """その放送波の全番組。1時間キャッシュする（レコーダーごと）。"""
    key = (bdrec.HOST, bt)
    hit = _cache.get(key)
    if hit and time.time() - hit[0] < CACHE_SEC:
        return hit[1]
    url = f'http://{bdrec.HOST}:60151//EPG_{FILES[bt]}EPG_FILE.dat'
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            raw = r.read()
    except OSError as e:
        raise bdrec.SoapError(f'番組表を読めない（{url}）: {e}') from None
    ev = [x for srv in _decode(raw) for x in _parse(srv, bt)]
    _cache[key] = (time.time(), ev)
    return ev
