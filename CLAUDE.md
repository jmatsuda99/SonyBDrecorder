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
- 置き場（すべて gitignore）: `.token`（`--lan` の合言葉）、`recorders.json`（レコーダーの一覧）、
  `learn/`（削除の学習データ）

## 動かし方

```sh
./server.py --lan        # Mac などから使うとき。起動時に ?k=<トークン> 付き URL が出る
./bdrec.py list | schedule | discover
```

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
