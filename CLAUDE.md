# 作業ガイド

Sony BDZ レコーダーを LAN から操作するツール。機能と使い方は README.md、実機で分かったことと
**試して失敗したこと**は docs/findings.md にある。手を入れる前に findings.md を読む。

## 構成

- `bdrec.py` — SOAP 呼び出し、一覧・削除・予約・条件の処理と CLI。`server.py` と `learn.py` もこれを使う
- `server.py` — Web UI のサーバー（標準ライブラリの HTTPServer。1 要求ずつ処理するので、要求ごとに
  `bdrec.use()` で接続先を切り替えても混ざらない）
- `ui.html` — 画面。要求のたびにファイルから読むので、変更してもサーバーの再起動は要らない。
  Python 側を変えたら再起動する
- `learn.py` — 予約の削除を学習して、削除候補を出す
- `newshow.py` — 新作アニメ・ドラマのリスト（しょぼいカレンダー・クランクイン！）と、番組表に載ったら予約する「待ち」
- `epg.py` — 本体が LAN（60151 番）に出している8日分の番組表を読む
- 置き場（すべて gitignore）: `.token`（`--lan` の合言葉）、`recorders.json`（レコーダーの一覧）、
  `learn/`（削除の学習データと、削除候補から外した予約）、`move/`（移動リスト）、`watch/`（新作の待ち）

## 動かし方

```sh
systemctl --user restart bdrec    # サーバー（--lan）。Python 側を変えたらこれで再起動する
journalctl --user -u bdrec -f     # サーバーの記録（書き込みの結果 delete:・watch: などの行）
./bdrec.py list | schedule | discover
```

サーバーは systemd のユーザーサービス `~/.config/systemd/user/bdrec.service` で動かす（2026-11-23〜）。
入口は `/usr/bin/python3.14` を名指しする（PATH の `python3` は別ツールの仮想環境を指していた）。
セッションの中で `./server.py --lan` を起動すると、8765 番が使用中で失敗する。

WSL2 で動かして別の端末から開くには、Windows の Hyper-V ファイアウォールで 8765 番を許可しておく
（`New-NetFirewallHyperVRule`、管理者権限が要る）。

## 書き込みの決まり

- **書き込み（削除・作成・変更）は、送ったあとに一覧を読み直して確かめる。** 応答の OK だけでは成功にしない。
- **直前に一覧を取り直してから送る。** おまかせ予約と条件は、id が振り直される。
- **レコーダーに送る値は、許可した値のリストで検証してから送る。** 知らない値を黙って広い設定として受け付ける
  項目がある（放送波の綴りを間違えると「すべての放送」になる）。
- **新しい書き込みを実機で初めて試すときは、利用者が選んだ消えてもよい対象 1 件で行う。**
- 本体でメニューを開いていると、書き込みが 820 で断られる。

## 確認のしかた

- `ui.html` のスクリプトの構文:
  `python3 -c "import re;print(re.search(r'<script>(.*)</script>',open('ui.html').read(),re.S).group(1))" > /tmp/x.js && node --check /tmp/x.js`
- 画面のロジックは、`ui.html` から関数を切り出して、実データ（`/api/schedules` の JSON）を node で処理して確かめる。
  ブラウザでの見た目は確認できないので、「画面で見えた」とは報告しない。
- 学習の確認は、`learn.DIR` を一時フォルダに向けて行う（本物の `learn/` を汚さない）。
