"""予約の削除を学習して、削除されそうな予約を当てる。

このツールで予約を削除するたびに、そのとき一覧にあった予約を全部記録する（learn/<レコーダー>.jsonl）。
削除したものが正例。残した予約は、放送時刻が過ぎても削除されなかったものだけを負例にする（削除したときに
一覧にあっただけの放送前の予約は、まだ判断されていないので数えない。数えると、同じシリーズの残りの回が
「残した」側に入り、当てたい予約ほど確率が下がる）。同じ予約（局＋開始時刻＋タイトル）は1件に数え、一度でも
削除されていれば正例とする。

予測は特徴ごとの削除率をラプラス平滑化したナイーブベイズ。チェックを最初から入れるのは、確率が高く、かつ
同じシリーズか同じ局×ジャンルで削除の実績があるものだけ（特徴の組み合わせの偶然で高くなったものは入れない）。
レコーダー本体やアプリで消した予約は、おまかせの入れ替えと見分けられないので学習しない。
"""
import json
import math
import os
import re
import time

import bdrec

DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'learn')
PRECHECK_P = 0.7
FEATURES = ('series', 'channel', 'genre', 'creator', 'repeat', 'hour', 'ch_genre')


def _path(recorder_id):
    return os.path.join(DIR, re.sub(r'[^0-9A-Za-z_.-]', '_', recorder_id) + '.jsonl')


def features(s):
    """schedule_json の1件から特徴を作る。"""
    cond = s.get('condition', '')
    repeat = '1回' if cond == '1回' else 'シリーズ' if cond == 'シリーズ' else '繰り返し'
    h = int(s.get('start', '0000-00-00 00')[11:13] or 0)
    hour = '深夜' if h < 5 else '朝' if h < 12 else '昼' if h < 17 else '夜' if h < 23 else '深夜'
    return {
        'key': f'{s.get("key", "")}|{s.get("title", "")}',
        'series': bdrec.series(s.get('title', '')),
        'channel': s.get('channel', ''),
        'genre': s.get('genre', ''),
        'creator': 'おまかせ' if s.get('creator') == 'おまかせ' else '予約',
        'repeat': repeat,
        'hour': hour,
        'ch_genre': f'{s.get("channel", "")}×{s.get("genre", "")}',
        'title': s.get('title', ''),
        'start': s.get('start', ''),
    }


def record(recorder_id, shown, deleted_ids):
    """削除の1回分を記録する。shown は削除前の一覧（schedule_json）、deleted_ids は実際に消えた id。"""
    if not deleted_ids:
        return
    os.makedirs(DIR, exist_ok=True)
    ev = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S'),
          'deleted': [features(s) for s in shown if s['id'] in deleted_ids],
          'kept': [features(s) for s in shown if s['id'] not in deleted_ids]}
    with open(_path(recorder_id), 'a') as f:
        f.write(json.dumps(ev, ensure_ascii=False) + '\n')


def record_confirm(recorder_id, s):
    """おまかせ予約を「確定」した＝残すと決めた。放送前でも負例として数える。"""
    os.makedirs(DIR, exist_ok=True)
    ev = {'ts': time.strftime('%Y-%m-%dT%H:%M:%S'), 'deleted': [], 'kept': [], 'confirmed': [features(s)]}
    with open(_path(recorder_id), 'a') as f:
        f.write(json.dumps(ev, ensure_ascii=False) + '\n')


def _dismiss_path(recorder_id):
    return _path(recorder_id)[:-len('.jsonl')] + '.dismissed.json'


def dismissed(recorder_id, now=None):
    """利用者が削除候補から外した予約の key（局＋開始時刻＋番組名）→ 開始時刻。放送時刻を過ぎたものは除く。"""
    now = now or time.strftime('%Y-%m-%d %H:%M')
    try:
        with open(_dismiss_path(recorder_id)) as f:
            d = json.load(f)
    except FileNotFoundError:
        return {}
    return {k: v for k, v in d.items() if v >= now}


def dismiss(recorder_id, shown):
    """最初からチェックした予約を、利用者が外した。学習の負例にはせず、放送時刻まで削除候補に出さないだけ。"""
    d = dismissed(recorder_id)
    for s in shown:
        d[features(s)['key']] = s.get('start', '')
    os.makedirs(DIR, exist_ok=True)
    p = _dismiss_path(recorder_id)
    with open(p + '.tmp', 'w') as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(p + '.tmp', p)
    return len(d)


def _examples(recorder_id, now=None):
    now = now or time.strftime('%Y-%m-%d %H:%M')
    label = {}
    try:
        with open(_path(recorder_id)) as f:
            for line in f:
                ev = json.loads(line)
                for x in ev['kept']:
                    if x.get('start', '') and x['start'] < now:
                        label.setdefault(x['key'], (x, False))
                for x in ev.get('confirmed', []):
                    label[x['key']] = (x, False)
                for x in ev['deleted']:
                    label[x['key']] = (x, True)
    except FileNotFoundError:
        pass
    return list(label.values())


class Model:
    def __init__(self, recorder_id, now=None):
        ex = _examples(recorder_id, now)
        self.n_pos = sum(1 for _, y in ex if y)
        self.n_neg = len(ex) - self.n_pos
        self.counts = {f: {} for f in FEATURES}
        for x, y in ex:
            for f in FEATURES:
                c = self.counts[f].setdefault(x[f], [0, 0])
                c[0 if y else 1] += 1

    def predict(self, s):
        """(確率, 理由, 最初からチェックするか)。学習データが無ければ None。
        要らない番組（bdrec.unwanted。吹替版）の予約は、学習によらず最初からチェックする。"""
        why = bdrec.unwanted(s.get('title', ''))
        if why:
            return {'p': 1.0, 'reason': why, 'precheck': True}
        if self.n_pos == 0:
            return None
        x = features(s)
        # 事前の対数オッズに、特徴ごとの尤度比（ラプラス平滑化）を足す
        lo = math.log((self.n_pos + 1) / (self.n_neg + 1))
        for f in FEATURES:
            pos, neg = self.counts[f].get(x[f], (0, 0))
            k = len(self.counts[f]) + 1
            lo += math.log((pos + 1) / (self.n_pos + k)) - math.log((neg + 1) / (self.n_neg + k))
        p = 1 / (1 + math.exp(-max(-30, min(30, lo))))
        sp, sn = self.counts['series'].get(x['series'], (0, 0))
        cp, cn = self.counts['ch_genre'].get(x['ch_genre'], (0, 0))
        if sp:
            reason = f'同じシリーズを{sp}回削除' + (f'・{sn}回残した' if sn else '')
        elif cp:
            reason = f'{x["channel"]}の{x["genre"]}を{cp}回削除' + (f'・{cn}回残した' if cn else '')
        else:
            reason = ''
        # 根拠が「同じシリーズを2回以上」か「同じ局×ジャンルを3回以上」削除していて、残した回数より多いときだけ。
        # 1回の削除では、残した例がまだ無いうちは確率が 0.9 を超えてしまう（学習の初期に同じシリーズ全部にチェックが付く）
        precheck = p >= PRECHECK_P and ((sp >= 2 and sp > sn) or (cp >= 3 and cp > cn))
        return {'p': round(p, 3), 'reason': reason, 'precheck': bool(precheck)}

    def stats(self):
        return {'deleted': self.n_pos, 'kept': self.n_neg}
