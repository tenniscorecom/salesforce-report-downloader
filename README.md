# Salesforceレポートダウンローダー

**定期取得の対象になっている Salesforce レポートを、まとめて落とすバッチ。**

管理表（Excel）に「どれを・いつ取るか」を書いておくと、スケジュールに従って
Salesforce からレポートを取り、CSV に保存する。何を取っているかは管理表に、
いつ何を取ったかは履歴（CSV）に集まる。

```
レポート管理表.xlsx（人が編集）        ダウンロード履歴.csv（プログラムが追記）
        ↓                                      ↑
  Salesforceレポートダウンローダー       ←→ Salesforce
        ↓
  各プロジェクト（read_report() / report_path() で履歴の最新を引く）
```

---

## ドキュメント（読む人で分かれています）

| 読む人 | ファイル |
|---|---|
| 運用する人（管理表を書く・失敗を調べる） | [docs/使い方.md](docs/使い方.md) |
| 保守する人（中身を直す） | [docs/仕様書.md](docs/仕様書.md) |
| 2000件超のレポートを SOQL で取る人 | [docs/SOQLレポート.md](docs/SOQLレポート.md) |
| 管理表の列を足す・直す人 | [docs/master-table.md](docs/master-table.md) |
| 設計の理由を知りたい人 | [docs/HISTORY.md](docs/HISTORY.md) |

---

## はじめて使うとき

上から順に進める。

1. **置き場所を決める。** `comken/services/salesforce_downloader/paths.py` の
   `SALESFORCE_DOWNLOADER_FOLDER` を、実際の共有フォルダに書き換える。
   管理表も履歴もここに置かれる。書き換えるのはこの 1 か所だけ
2. **認証情報を登録する。** `認証情報の登録.bat` を実行し、API の `client_id` / `client_secret` を入れる。
   登録した Windows ユーザーとその PC でしか読めない。`python -m comken sf check` で接続を確かめる
3. **管理表の雛形を作る。** `python -m src.cli init`。既にファイルがあれば上書きしない
4. **管理表を書く。** 書き方は [使い方](docs/使い方.md#管理表の書き方)。保存先のベースフォルダは先に作っておく
5. **書き方を確かめる。** `python -m src.cli check`（Salesforce にはつながない）
6. **1 件だけ取ってみる。** 1 件だけ「有効」を `○` にして `実行.bat` を動かす。
   ファイルも履歴も書かずに試すときは、`main.py` の `dry_run(False)` を `dry_run()` にする
7. **定期実行に組み込む。** WinActor（社内 RPA 基盤）から `実行.bat` を 1 時間おきなどで呼ぶ

「2000件超」が `○` のレポートは、別プロジェクト `salesforce-report-browser` がブラウザで取る。
使うときは、そちらの README に従って準備する。
