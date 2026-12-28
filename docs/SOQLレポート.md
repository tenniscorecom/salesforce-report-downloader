# SOQL レポートの書き方

Report API は 2000 件までしか取れない。それを超えるレポートは、同じ内容を取る SOQL を書いて置き換える。

---

## 手順

1. soql-collector でレポートを調べる。`SOQLレポート/report_{管理番号}.py` ができる
2. それを `src/reports/` に置く。手で書くときは `src/reports/_template.py` をコピーする
3. ファイルの「要確認」と `【未完成】` の印を見て、SOQL を直す
4. 管理表の「SOQL」を `○` にする

`src/reports/` に 1 レポート 1 ファイルで置けば登録される（`_` で始まるファイルは対象外）。
URL・保存先・0 件を許すかは管理表で決まるので、ここには書かない。

```python
class LargeSalesReport(SoqlReport):
    KEY = "9001"  # 管理表の ID

    def soql(self) -> str:
        return """
            SELECT
                Id,
                Name,
                Amount
            FROM Opportunity
            WHERE
                CloseDate = LAST_N_DAYS:30
        """
```

動く例は [examples/soql_report_migration](../examples/soql_report_migration) にある。

| 書くもの | 意味 |
|---|---|
| `KEY` | 管理番号。空や重複は読み込みのときに止まる |
| `soql()` | SOQL。三重引用符の文字列にそのまま書く |
| `COLUMN_NAMES`（任意） | 見出しの置き換え |
| `USE_BULK`（任意、既定 `True`） | 取り方 |
| `CHECK_COUNT`（任意、既定 `True`） | レポートと件数を比べるか |
| `transform()`（任意） | 取った表の加工 |

処理の順番は、**取得 → 件数の比較 → 見出しの置き換え → `transform()` → 保存**。

---

## 日付を差し込む

`LAST_N_DAYS:30` のような相対日付で書けるものは、そのまま書く。書けない日付（前営業日など）だけを
f-string で差し込む。例は `_template.py` の `soql()` にある。

- 日付型の項目は `YYYY-MM-DD`、日時型の項目は `+09:00` を付けて書く。`Z` を付けると 9 時間ずれる
- 今日の日付は `comken.core.dates.clock.today()` で取る

## 見出しの置き換え（`COLUMN_NAMES`）

SOQL の結果の見出しは API 名（`Account.Name`）なので、表示名（`取引先名`）に置き換える。

- 表示名は、soql-collector が作る `列名の対応.csv` から、最初の `FROM` のオブジェクトで引く。
  置き場所は `src/paths.py` の `COLUMN_NAMES_CSV_PATH`
- `COLUMN_NAMES` には、そのレポートだけ変えたい列を書く。両方にあれば `COLUMN_NAMES` を使う
- どちらにも無い列は、API 名のまま出る。`列名の対応.csv` が無いときも、警告を出して API 名のまま保存する
- 置き換えたあとの見出しが重なったとき、`列名の対応.csv` の形式が違うときは失敗になる

## 取り方（`USE_BULK`）

| | `True`（Bulk API 2.0） | `False`（REST の `query()`） |
|---|---|---|
| 向いているもの | 件数が多い | 集計する、件数が少ない |
| 集計関数・`GROUP BY`・`OFFSET`・SELECT の中の子サブクエリ | 使えない | 使える |
| 値 | すべて文字列 | 数値・真偽値のまま |
| 0 件のとき | 見出しが残る | 見出しも無い（0 バイトのファイルになり、警告が出る） |
| 全行が空の参照項目 | 列が残る | 列が出ない |

## 件数の比較（`CHECK_COUNT`）

SOQL の条件を書き間違えてもエラーにはならないので、取るたびにレポートの総件数と比べる。

- 合わなければ失敗にして、保存しない
- レポートの総件数が分からないときは、警告を出して保存する
- 件数が合っていても、中身が同じとは限らない
- 集計する SOQL や、わざと範囲を変えた SOQL は `CHECK_COUNT = False` にし、理由をコメントに書く

## 加工（`transform()`）

サマリーレポートと同じ集計を Python で作るときなどに使う。受け取る表の見出しは、置き換えたあとの表示名。
`Table` を返す。中で起きた例外は、そのレポートだけの失敗になる。

## `【未完成】` の印

soql-collector が作れなかった部分のある SOQL は、1 行目に `【未完成】` が付いている。
印があるうちは、Salesforce に問い合わせる前に止まる。足りない部分を直してから、印の行を消す。

印の文字列は soql-collector の `INCOMPLETE_MARKER` とそろえてある。変えるときは両方を同時に変える。
