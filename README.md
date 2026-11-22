# SonyBDrecorder

Sony BD レコーダー（BDZ シリーズ）の録画一覧を表示し、選んだ録画を削除するツール。
CLI とブラウザ UI がある。Python 標準ライブラリだけで動く。

動作を確かめた機種: BDZ-ZT2000（内蔵 HDD）

## 使い方

```sh
# CLI
./bdrec.py list                 # 内蔵 HDD の録画一覧（新しい順。--old で古い順）
./bdrec.py list -g 箱根          # タイトルで絞り込み
./bdrec.py delete 3             # 一覧の番号で削除（確認あり）
./bdrec.py delete 0x00000100000369b5

# Web UI
./server.py                     # http://localhost:8765/ （この PC からのみ）
./server.py --lan               # LAN に公開。起動時に表示される ?k=<トークン> 付き URL を一度開く
```

レコーダーのアドレスは環境変数 `BDREC_HOST`（既定 `192.168.1.14`）と `BDREC_PORT`（既定 `64220`）で指定する。
UI のポートは `BDREC_UI_PORT`（既定 `8765`）。

## 仕組み

- 一覧: `X_ScheduledRecording:2` の `X_GetTitleList`（`/XSRS`）
- 削除: 同じサービスの `X_DeleteTitle(TitleID)`。送ったあとに一覧を取り直し、消えたことを確かめる
- 空き容量: `X_PvrControl` の `X_GetMediaInfo(HDD)`
- 機器の説明は `http://<レコーダー>:64220/description.xml`

## 注意

- **レコーダーでメニュー（機器登録画面など）を開いていると、削除は `errorCode=820` で断られる。**
  閉じてから再試行すると通る。
- プロテクト中・録画中のタイトルは削除しない（ツール側で拒否する）。
- レコーダーが待機中だと 64220 番ポートが閉じていて、接続できない。電源を入れる。
- USB 外付け HDD の録画は `X_GetTitleList` の既定の検索に出ないため、まだ対象外。
- `--lan` では、トークンを持たないブラウザからの要求はすべて 403 になる。トークンは `.token`（初回に生成）にあり、
  消すと次の起動で作り直される。WSL2 で動かす場合は、Windows 側の Hyper-V ファイアウォールで受信を許可する必要がある。

## 参考

- [hiroaki0923/bdzbridge](https://github.com/hiroaki0923/bdzbridge) — XSRS API の実測資料（`docs/xsrs-api.md`）
