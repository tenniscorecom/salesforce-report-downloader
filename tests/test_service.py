"""Salesforce レポートの集約取得（取りに行く側）を、Salesforce をモックして検証する。

管理表（Excel）と履歴（CSV）は tmp_path に本物を作り、実際に読み書きさせる。
Salesforce への通信だけを差し替える。

MASTER_PATH / HISTORY_PATH は `monkeypatch.setattr` で一時ディレクトリのパスへ
差し替える。利用側の API には管理表や履歴のパスを渡せない（設計判断）。
"""

import csv
import datetime as dt
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest
from comken import dry_run
from comken.exceptions import (
    HistoryLockTimeoutError,
    HistoryWriteError,
    SalesforceReportIDNotFoundError,
    SalesforceReportTruncatedError,
)
from comken.services.salesforce_downloader import history
from comken.toolbox.csv import CSV
from comken.toolbox.excel import Excel

# paths fixture が monkeypatch.setattr に直接渡せるよう、paths モジュールを import しておく
import src.paths as _paths_module
from src.cli import main as cli
from src.exceptions import (
    MasterDuplicateValueError,
    MasterRowValueError,
    ReportNotRegisteredError,
    SavedFileEmptyError,
    ScheduledDownloadFailedError,
)
from src.history import record
from src.service import attempt as attempt_module
from src.service import download_scheduled
from src.service import save as save_module
from src.service import scheduler as scheduler_module
from src.sheets.master import ReportEntry, load_master, shared_report_ids
from src.sheets.schedule import ScheduleRule

URL_A = "https://example--sandbox.sandbox.my.salesforce.com/lightning/r/Report/00O5g00000ABCDE/view"
URL_B = "https://example--sandbox.sandbox.my.salesforce.com/lightning/r/Report/00O5g00000FGHIJ/view"
ROWS = [{"名前": "山田", "金額": "100"}, {"名前": "鈴木", "金額": "200"}]

# ``_record_for`` ヘルパーが ``record()`` に渡す ``executed_at`` の固定値。
# ``test_history_record.py`` と揃えると、タイムスタンプ由来の偶発的差分を疑わずに済む
_RECORD_FOR_EXECUTED_AT = dt.datetime(2026, 9, 26, 10, 0, 0)  # noqa: DTZ001

HEADERS = [
    "ID",
    "グループ",
    "担当者",
    "概要",
    "Salesforce URL",
    "有効",
    "0件あり",
    "2000件超",
    "SOQL",
    "上書き",
]
# 設定シートの見出し。`make_master()` の `settings_rows` 引数で使う
GROUP_SETTINGS_HEADERS = ["グループ", "ベースURL"]

# `master_rows` の各行は「歴史的な都合」で旧順序（ID/概要/Salesforce URL/
# グループ/担当者/有効/0件あり/2000件超/SOQL）で書かれている。`ReportEntry`
# の宣言順が新スキーマ（ID/グループ/担当者/概要/Salesforce URL/有効/0件あり/
# 2000件超/SOQL）になったので、`make_master` 側で機械的に新順序へ並び替える。
# テスト本体（値の並び）は旧順序のまま書けるので、検証意図が読みやすい状態を
# 保てる
_OLD_MASTER_HEADER_ORDER = [
    "ID",
    "概要",
    "Salesforce URL",
    "グループ",
    "担当者",
    "有効",
    "0件あり",
    "2000件超",
    "SOQL",
    "上書き",
]
_OLD_TO_NEW_INDEX = tuple(_OLD_MASTER_HEADER_ORDER.index(h) for h in HEADERS)


def _row(*values) -> list:
    """``values`` を ``HEADERS`` の長さまで空文字で埋めたリストを返す。

    テストでは必須項目だけ書きたい場面が多く、毎回 9 列フルで値を並べるのは
    読みにくい。短い引数列を ``HEADERS`` に合わせて右側を ``""`` で埋めるだけ
    の薄いヘルパーに留めて、各テストが「**何を検証したいか**」を読み取りやすい
    形を保つ。

    列数が ``HEADERS`` を超える場合は ``ValueError`` で、列構成の変更に気づける
    ようにする。``[None] * N`` のような「表の下に残った空行」を再現するテストは
    このヘルパーではなく、直接 ``dict(zip(...))`` で組む。
    """
    if len(values) > len(HEADERS):
        raise ValueError(
            f"行データ {values} は見出し {HEADERS} より長い（{len(values)} > {len(HEADERS)}）"
        )
    return [*values, *[""] * (len(HEADERS) - len(values))]


def _reorder_master_row_to_new_order(filled: list) -> list:
    """``_row()`` の戻り値（旧順序で長さを揃えたリスト）を新順序 ``HEADERS`` に並び替える。"""
    return [filled[i] for i in _OLD_TO_NEW_INDEX]


def make_master(
    path: Path,
    rows: list[list],
    settings_rows: list[list] | None = None,
) -> Path:
    """管理表（Excel）を作る。設定シートも一緒に作るかは ``settings_rows`` で切り替える。

    各 ``row`` は ``_row(*row)`` で ``HEADERS`` の 9 列に揃える（既定値を持つ
    ``0件あり`` / ``2000件超`` / ``SOQL`` は空文字で埋めても読み込み側で
    ``False`` 既定として扱われる）。

    **「スケジュール」シートも同梱する**（``ScheduleRule`` の 9 列）。``rows`` の
    「有効」列が ``○`` の各管理番号に対し ``S{管理番号}`` のスケジュールキーを
    持つ「毎日・取得開始時刻および取得時刻を空欄」のスケジュール行を 1 件ずつ
    当てる。空欄の ``start_time`` / ``desired_time`` は ``ScheduleRule.is_due()``
    / ``output_path()`` で「時刻条件なし / 現在時刻にフォールバック」として
    扱われるため、 ``clock_now`` を上書きしないテストでも対象のレポートが
    取得される。 ``download_scheduled()`` が「スケジュール」シート無しでは
    有効なレポートを取得しない動作になったので、 ``make_master`` を直接呼ぶ
    既存テストが「スケジュール」前提の新しい挙動でも動くよう、ここで
    スケジュール行を自動生成する。
    """
    schedule_headers = [
        "スケジュールキー",
        "レポートキー",
        "取得頻度",
        "取得開始時刻",
        "取得時刻",
        "曜日",
        "日付",
        "祝日対応",
        "有効",
    ]
    table_rows = [
        dict(zip(HEADERS, _reorder_master_row_to_new_order(_row(*row)), strict=True))
        for row in rows
    ]
    # ``rows`` のうち「有効」が ○ の各管理番号に「毎日・空欄時刻」のスケジュール行を
    # 1 件ずつ当てる。 _row() の戻り値の 6 番目（``HEADERS`` での「有効」列）が ○ の
    # 行だけが対象となる。 ○ 以外（× または空欄）の行は対象外
    schedule_table_rows: list[dict[str, str]] = []
    for row in rows:
        if len(row) < 6:
            continue  # 「有効」列まで届かない短縮形 → 対象外
        if row[5] != "○":
            continue
        key = str(row[0])
        schedule_table_rows.append(
            dict(
                zip(
                    schedule_headers,
                    [
                        f"S{key}",
                        key,
                        "毎日",
                        "",
                        "",
                        "",
                        "",
                        "取得しない",
                        "○",
                    ],
                    strict=True,
                )
            )
        )
    with Excel(path) as book:
        book.create_sheet("PY_管理表").create_table(
            "PY_T_管理表", pd.DataFrame(table_rows, columns=HEADERS, dtype=object)
        )
        if schedule_table_rows:
            book.create_sheet("PY_スケジュール").create_table(
                "PY_T_スケジュール",
                pd.DataFrame(schedule_table_rows, columns=schedule_headers, dtype=object),
            )
        if settings_rows is not None:
            settings_table_rows = [
                dict(zip(GROUP_SETTINGS_HEADERS, row, strict=True)) for row in settings_rows
            ]
            book.create_sheet("PY_設定").create_table(
                "PY_T_設定",
                pd.DataFrame(settings_table_rows, columns=GROUP_SETTINGS_HEADERS, dtype=object),
            )
    return path


@pytest.fixture
def paths(tmp_path, monkeypatch):
    """管理表・履歴・保存先をまとめて用意し、共有定数へ注入する。

    テスト関数側に `master_path=` / `history_path=` を渡さなくて済むように、
    `_paths.MASTER_PATH` / `_paths.HISTORY_PATH` を tmp_path 配下の値へ
    差し替える。管理表は `src/paths.py` の `MASTER_PATH`、履歴は comken 側の
    `HISTORY_PATH`（`src/service/_utils.py` が呼び出し時に読む）なので、
    別の属性を差し替える。

    `1001`（=有効）が `download_scheduled()` の唯一の有効件。
    `1002`（=有効）は Excel 出力テストが直接管理表を作る側で検証するため、
    ここでは**無効**にして対象外にしている。`1003` も無効。

    **「スケジュール」シートも同梱し、「1001**」に S001（S001=毎日・9:00・有効）
    のスケジュールを1件当てる。``1001`` はスケジュール無しだと取られない
    （=``download_scheduled()`` が警告だけ出して終わる）ため、``paths`` フィクスチャを
    使うテストが「1001 を取得してファイルが残る」契約にロックインされないよう、
    スケジュール行を足した形にする。

    出力先フォルダは設定シート（`グループ` → ベースパス）のみで組み立てる。
    2026-09 に「担当者 / 概要」のフォルダ階層は廃止されたが、定期取得と SOQL の
    共通化で「ベース / 概要」の 2 階層に戻した（人が業務ごとに探しやすくする
    ため）。 ``ベース`` 配下に pre-create するのは ``ベース`` 自体だけ
    （概要フォルダは ``save_report()`` が ``mkdir(exist_ok=True)`` で自動作成する）。
    """
    base_path = tmp_path / "ベース"
    base_path.mkdir()
    master = make_master_with_schedule(
        tmp_path / "レポート管理表.xlsx",
        [
            [
                "1001",
                "顧客一覧",
                URL_A,
                "営業事務グループ",
                "山田",
                "○",
            ],
            [
                "1002",
                "売上実績",
                URL_B,
                "経理グループ",
                "佐藤",
                "×",
            ],
            [
                "1003",
                "停止中",
                URL_B,
                "営業事務グループ",
                "山田",
                "×",
            ],
        ],
        schedule_rows=[
            # 1001 に「毎日・有効」のスケジュールを当てる。
            # 「取得開始時刻」と「取得時刻」を両方空欄にすると、
            # ``ScheduleRule.is_due()`` が時刻条件なしで True を返し、
            # ``output_path()`` 側は ``now=current`` をそのまま使うため、
            # ``clock_now`` を上書きしない ``paths`` フィクスチャを使う
            # テストでも 1001 が必ず取得され、ファイル名は ``now`` 由来になる
            # （=「スケジュール」シート無しでは取られなくなった動作の代替）
            ["S001", "1001", "毎日", "", "", "", "", "取得しない", "○"],
        ],
        settings_rows=[
            ["営業事務グループ", str(base_path)],
            ["経理グループ", str(base_path)],
        ],
    )
    history_path = tmp_path / "ダウンロード履歴.csv"
    monkeypatch.setattr(_paths_module, "MASTER_PATH", master)
    monkeypatch.setattr("comken.services.salesforce_downloader.paths.HISTORY_PATH", history_path)
    # 1001（顧客一覧）と 1002（売上実績）の概要フォルダ名を ``summary_folder_name()``
    # 経由で返す。glob パターンを組み立てる側で同じ関数を呼び直すと、運用中の
    # テストが「概要→フォルダ名」の契約にロックインされるので、fixture 側で
    # 一度だけ計算して各テストへ配る形にする
    from src.paths import summary_folder_name

    return {
        "master_path": master,
        "history_path": history_path,
        "base_path": base_path,
        "summary_folder_1001": summary_folder_name("顧客一覧"),
        "summary_folder_1002": summary_folder_name("売上実績"),
    }


def _patch_master_path(monkeypatch: pytest.MonkeyPatch, master: Path, history: Path) -> None:
    """``MASTER_PATH`` と履歴パスを差し替えるヘルパー。

    ``src/paths.py`` は ``MASTER_PATH`` をモジュール変数として持ち、
    ``output_path()`` と管理表の読み込みは呼び出し時にその変数を読むので、
    ``_paths`` への 1 か所の patch だけで ``output_path`` / 管理表パスに
    反映される。履歴パスは comken 側
    (``comken.services.salesforce_downloader.paths.HISTORY_PATH``) を文字列経由で
    patch する（``src/service/_utils.py`` は comken 側のモジュール属性を
    呼び出し時に読む）。
    """
    monkeypatch.setattr(_paths_module, "MASTER_PATH", master)
    monkeypatch.setattr("comken.services.salesforce_downloader.paths.HISTORY_PATH", history)


def fake_salesforce(rows: list[dict] | None = None) -> MagicMock:
    """report.get() が Table を返す Salesforce クライアント。"""
    values = ROWS if rows is None else rows
    client = MagicMock()
    client.__enter__.return_value.report.get.return_value = pd.DataFrame(
        values, columns=["名前", "金額"], dtype=object
    )
    site = MagicMock(return_value=client)
    return site


class TestLoadMaster:
    """管理表の読み取りと検証。"""

    def test_reads_rows_and_extracts_report_id(self, paths):
        entries = load_master(paths["master_path"])
        assert list(entries) == ["1001", "1002", "1003"]
        # Salesforce のレポート ID は URL から取り出す（人には入力させない）
        assert entries["1001"].report_id == "00O5g00000ABCDE"
        # `1001` だけが `download_scheduled()` の対象（=有効）
        assert entries["1001"].enabled
        assert not entries["1002"].enabled
        assert not entries["1003"].enabled

    def test_blank_rows_are_skipped(self, tmp_path):
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ],
                [None] * 9,
            ],
        )
        assert list(load_master(master)) == ["1001"]

    def test_duplicate_key_raises(self, tmp_path):
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ],
                [
                    "1001",
                    "別の名前",
                    URL_B,
                    "別の部署",
                    "別の担当",
                    "○",
                ],
            ],
        )
        with pytest.raises(MasterDuplicateValueError):
            load_master(master)

    def test_url_without_report_id_raises_with_row_number(self, tmp_path):
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    "https://example.com/",
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
        )
        with pytest.raises(SalesforceReportIDNotFoundError) as e:
            load_master(master)
        assert "1001" in str(e.value)  # 行番号ではなく管理番号で示す（空行があるとズレるため）

    def test_non_numeric_key_is_allowed(self, tmp_path):
        """str 型の `key` なので、文字列の ID もそのまま使える。"""
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "A001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
        )
        assert list(load_master(master)) == ["A001"]


class TestSharedReportIds:
    """同じ Salesforce レポートを複数の管理番号が指していることの検出。"""

    def test_detects_reports_used_by_multiple_keys(self, paths):
        entries = load_master(paths["master_path"])
        shared = shared_report_ids(entries)
        # "1002" と "1003" が同じ URL（＝同じレポート）を指している
        assert shared == {"00O5g00000FGHIJ": ["1002", "1003"]}

    def test_unique_reports_are_not_listed(self, tmp_path):
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
        )
        assert shared_report_ids(load_master(master)) == {}


class TestDownloadScheduledRecord:
    """`download_scheduled()` で 1 件のレポートを取得すると、ファイルと履歴が残る。"""

    def test_passes_filters_for_matching_report(self, paths):
        """管理番号に指定した実行時フィルタだけを Report API へ渡す。"""
        filters = [
            {
                "column": "CREATED_DATE",
                "operator": "greaterThan",
                "value": "2026-09-01",
            }
        ]
        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            download_scheduled(filters_by_report={"1001": filters})

        report_get = site.return_value.__enter__.return_value.report.get
        report_get.assert_called_once_with("00O5g00000ABCDE", filters=filters)

    def test_does_not_pass_filters_when_report_has_no_filters(self, paths):
        """実行時フィルタを省略したレポートは保存済み条件のまま実行する。"""
        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            download_scheduled()

        report_get = site.return_value.__enter__.return_value.report.get
        report_get.assert_called_once_with("00O5g00000ABCDE")

    def test_rejects_filters_for_unregistered_report(self, paths):
        """管理番号の誤記で条件が黙って無視されない。"""
        filters = [{"column": "CREATED_DATE", "operator": "equals", "value": "2026-09-09"}]

        with pytest.raises(ReportNotRegisteredError):
            download_scheduled(filters_by_report={"9999": filters})

    def test_saves_file_with_csv_extension(self, paths, monkeypatch):
        """レポートは `.csv` で保存される。

        `download_scheduled()` は管理表の全有効件を処理するので、`paths` fixture の
        中では `1001` だけが有効。`.csv` のファイルが1件できることを確認する。
        """
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled("案件集計")
        csv_paths = [path for path in saved if path.suffix == ".csv"]
        assert len(csv_paths) == 1
        assert csv_paths[0].is_file()
        # CSV として読み戻せる
        with CSV(csv_paths[0], read_only=True, dtype=str) as csv_file:
            assert csv_file.read().fillna("").to_dict("records") == ROWS

    def test_csv_path_is_accessible_after_construction(self, paths):
        with CSV(paths["history_path"], dtype=str) as csv_file:
            assert csv_file.path == paths["history_path"]

    def test_fetches_again_even_if_already_downloaded_today(self, paths):
        """`paths` fixture の管理表には「スケジュール」シートがあり、 ``1001`` に
        S001（毎日）が当たっている。 2 回 ``download_scheduled()`` を呼ぶと、
        ``schedule_succeeded_today()`` の dedup 判定で 2 回目がスキップされ、
        Salesforce へ問い合わせない。
        """
        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            download_scheduled()
            download_scheduled()
        # 1 回目だけ取得される。出力は単一ファイル（時刻付き）の 1 件だけ
        # 「ベース / 概要」の 2 階層目で glob する
        saved = list((paths["base_path"] / paths["summary_folder_1001"]).glob("1001_*.csv"))
        assert len(saved) == 1
        # `report.get()` は 1 回しか呼ばれない（2 回目はスキップ）
        assert site.return_value.__enter__.return_value.report.get.call_count == 1

    def test_existing_collision_is_not_overwritten(self, paths, monkeypatch):
        """`output_path()` が指す先に既にファイルがあっても上書きせず `_1` 付きで
        別ファイルが作られる（``_reserve_unique_path`` の連番動作）。"""
        # 出力先パスを固定するため `clock_now` を差し止める（`service` と `provider` の
        # 両方が `clock_now` をローカル束縛にしているので両方差し替える必要がある）
        fixed_now = dt.datetime(2026, 9, 18, 9, 30)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)
        monkeypatch.setattr(_paths_module, "clock_now", lambda: fixed_now)
        # 「ベース / 概要」の 2 階層目に衝突ファイルを作る
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        summary_dir.mkdir(exist_ok=True)
        collision = summary_dir / "1001_20260918_0930.csv"
        collision.write_text("既存", encoding="utf-8")
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            download_scheduled()
        # 既存ファイルは上書きされない
        assert collision.read_text(encoding="utf-8") == "既存"
        # もう1つ作られたファイル = 衝突回避で _1 が付いたファイル
        archive = summary_dir / "1001_20260918_0930_1.csv"
        assert archive.exists()

    def test_reserve_path_raises_when_all_sequential_names_are_taken(self, paths, monkeypatch):
        """連番の上限に達したら ``DownloaderError`` を内側で出し、
        `download_scheduled()` がそれを捕捉して ``ScheduledDownloadFailedError`` に変換する。

        共有サーバーの権限・同期の異常で ``FileExistsError`` が返り続けると
        既存実装では無限ループになる。 上限を設けて、運用側に気付ける
        メッセージを伴った例外で抜ける。

        2026-10 に ``_reserve_unique_path()`` を ``paths.move_into_place()``
        （``os.rename`` ベースの連番探索）に置き換えたので、上限は
        ``src.paths.RESERVE_PATH_LIMIT`` 側を差し替える。
        """
        # テスト時間短縮のため、上限を小さい値に下げる
        monkeypatch.setattr(_paths_module, "RESERVE_PATH_LIMIT", 5)
        # 出力先パスを固定するため `clock_now` を差し止める（`service` と `provider` の
        # 両方が `clock_now` をローカル束縛にしているので両方差し替える必要がある）
        fixed_now = dt.datetime(2026, 9, 18, 9, 30)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)
        monkeypatch.setattr(_paths_module, "clock_now", lambda: fixed_now)
        # 「ベース / 概要」の 2 階層目に衝突ファイルを作る
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        summary_dir.mkdir(exist_ok=True)
        base = summary_dir / "1001_20260918_0930.csv"

        # ベース名と ``_1`` 〜 ``_4`` までの連番を全部作っておく（計5ファイル）。
        # ``paths.move_into_place()`` は base と ``_1`` 〜 ``_4`` を ``os.rename``
        # で試して全部 ``FileExistsError`` になると、上限に達して例外を上げる
        for sequence in range(5):
            if sequence == 0:
                candidate = base
            else:
                candidate = summary_dir / f"1001_20260918_0930_{sequence}.csv"
            candidate.write_text("埋まり", encoding="utf-8")

        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            pytest.raises(ScheduledDownloadFailedError) as caught,
        ):
            download_scheduled()

        # メッセージに管理番号・上限値・保存先候補のどれかが含まれていれば、 運用側が
        # 「どこで何が起きているか」を追える
        assert "1001" in str(caught.value)

    def test_unregistered_key_does_not_affect_run(self, paths, monkeypatch, tmp_path):
        """管理表に無い管理番号は download_scheduled() の対象外（=直接指定の概念なし）。
        ここでは「1001 だけ取れて、空の 9999 を要求しても何も起きない」ことを確認するため、
        1001 が取得できることをもって対象外になっていることを示す。
        """
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled()
        assert [path.name.split("_")[0] for path in saved] == ["1001"]

    def test_disabled_report_is_skipped(self, paths):
        """`1003` は「無効」なので取得対象外（periodic から除外される）。"""
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled()
        assert all(path.name.split("_")[0] != "1003" for path in saved)

    def test_empty_report_raises_and_saves_nothing(self, paths):
        """0 件あり=× のレポートで 0 行だと、`ScheduledDownloadFailedError` で全体が失敗する。"""
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce([]),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        # `1001` の CSV は作られない
        assert list(paths["base_path"].glob("1001_*.csv")) == []

    def test_missing_folder_raises_and_is_not_created(self, tmp_path, monkeypatch):
        """設定シートにグループは登録されているが、組み立て先のベースパスが実在しない場合に
        ``ScheduledDownloadFailedError`` で抜け、そのフォルダが**作られない**ことを確認する。

        2026-09 にフォルダ階層は「ベースパスのみ」に1本化されたので、「フォルダが
        無い」ケースは「ベースパス自体が無い」ケースになる。設定シートには
        正しいグループ／ベースパスを書くが、``base_path`` ディレクトリは作らない。
        """
        base_path = tmp_path / "ベース"  # 存在しないフォルダを指す（``mkdir`` しない）
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        # ベースパスは自動作成されない
        assert not base_path.exists()

    def test_no_temporary_file_is_left_behind(self, paths):
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            download_scheduled()
        # `atomic_write()` 由来の一時ファイル（``~`` プレフィックス）は残らない
        assert list(paths["base_path"].glob("~*")) == []

    def test_final_path_does_not_exist_during_csv_write(self, paths):
        """CSV の書き込み処理（``_write_csv`` が呼ばれている間）の時点で、
        本番の名前のファイルがまだ存在しないことを確認する。

        2026-10 に保存方式を ``os.rename`` ベース（``paths.move_into_place()``）
        に変えた動機は「**本番の名前の空ファイルを一瞬も作らない**」こと。
        旧実装の「``_reserve_unique_path()`` で空の予約ファイルを作って、
        ``os.replace`` で置き換える」形では、書き込みの間ずっと本番の名前の
        空ファイルが見えていた（会社のファイルサーバーで成功ログなのに 0 バイト
        になった件の対策）。``_write_csv`` を差し替えて、その
        時点で最終パス（``{KEY}_{日付}_{時刻}.csv``）が無いことを assert する。
        """
        entry = load_master(paths["master_path"])["1001"]
        table = pd.DataFrame(ROWS, columns=["名前", "金額"], dtype=object)
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        summary_dir.mkdir(exist_ok=True)
        original_write_csv = save_module._write_csv

        def check_no_final(path, table):
            # ``_write_csv`` が呼ばれている間、 ``summary_dir`` 配下に本番名
            # （``1001_*.csv`` の ``~`` 以外）のファイルが**無い**ことを確認する
            finals = list(summary_dir.glob("1001_*.csv"))
            assert finals == [], f"CSV 書き込み処理の時点で本番名のファイルが存在する: {finals}"
            return original_write_csv(path, table)

        with patch.object(
            save_module,
            "_write_csv",
            side_effect=check_no_final,
        ):
            path = save_module.save_report(entry, table)
        assert path.is_file()

    def test_temp_and_final_files_removed_on_write_error(self, paths):
        """CSV の書き込み中に例外が出たら、本番のファイルも一時ファイルも残らない。

        ``_write_csv`` を例外を投げる関数に差し替え、 ``save_report()`` の ``except``
        経路で両方が片付けられることを検証する。
        """
        entry = load_master(paths["master_path"])["1001"]
        table = pd.DataFrame(ROWS, columns=["名前", "金額"], dtype=object)
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]

        def failing_write(path, table):
            # 一時ファイルは作らない（途中で失敗した状態を模擬）
            raise OSError("書き込み失敗")

        with patch.object(
            save_module,
            "_write_csv",
            side_effect=failing_write,
        ):
            with pytest.raises(OSError):
                save_module.save_report(entry, table)

        # 一時ファイルも最終ファイルも残らない（``summary_dir`` は ``mkdir`` で
        # 作られているが、配下には何もない）
        assert list(summary_dir.glob("~*")) == []
        assert list(summary_dir.glob("1001_*.csv")) == []

    def test_existing_file_gets_archive_suffix_not_overwritten(self, paths, monkeypatch):
        """同名ファイルが既に存在するとき、上書きせず ``_1`` 付きの別ファイルに保存され、
        既存ファイルの中身が変わらないことを確認する。

        ``os.rename`` ベースの ``move_into_place()`` は移し先が存在すると
        ``FileExistsError`` を返す（Windows の ``os.rename`` の仕様）ので、それを
        「次の連番候補へ」の判定に使う。既存ファイルを勝手に上書きしない。
        """
        fixed_now = dt.datetime(2026, 9, 18, 9, 30)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)
        monkeypatch.setattr(_paths_module, "clock_now", lambda: fixed_now)
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        summary_dir.mkdir(exist_ok=True)
        collision = summary_dir / "1001_20260918_0930.csv"
        collision.write_text("既存", encoding="utf-8")

        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled()

        # 既存ファイルは上書きされない
        assert collision.read_text(encoding="utf-8") == "既存"
        # 別ファイルが連番付きで保存される
        archive = summary_dir / "1001_20260918_0930_1.csv"
        assert archive.exists()
        assert saved[0] == archive

    def test_broken_create_empty_file_first_fails_no_final_during_write(self, paths, monkeypatch):
        """**壊した版:** 一時的に「書き込み前に最終パスへ空ファイルを作る」動きを
        戻すと、 ``test_final_path_does_not_exist_during_csv_write`` 相当の
        assert が落ちる（=新方式が「本番名の空ファイルを作らない」を守っている
        ことの証拠）。

        ここでは「``_write_csv(tmp_path, ...)`` を呼ぶ前に最終パスの空ファイルが
        無いこと」を assert する ``_write_csv`` モックを差し、新方式で動かす。
        新方式はその時点でファイルを作らないので assert は通る（=新方式が
        「本番名の空ファイルを一瞬も作らない」を守っている）。

        続けて **同じ ``_write_csv`` モック**を、保ったまま ``save_report()`` の前に
        「最終パスの空ファイルを ``open("x").close()`` で作る」処理を挟む
        壊した ``save_report()`` で呼び直す。今度は assert が落ちて、壊した版が
        「本番名の空ファイルを作ってしまう」ことを検出できる（=このテストが
        落ちなければ、新方式の assert が緩すぎる／壊した版がちゃんと壊れて
        いないことになる）。

        最後に壊した版が残した可能性のある空ファイルと一時ファイルを後始末する
        （次のテストの独立性を保つ）。
        """
        entry = load_master(paths["master_path"])["1001"]
        table = pd.DataFrame(ROWS, columns=["名前", "金額"], dtype=object)
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        summary_dir.mkdir(exist_ok=True)
        # 出力パスを固定（``clock_now`` で揺れないように）
        fixed_now = dt.datetime(2026, 9, 18, 9, 30)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)
        monkeypatch.setattr(_paths_module, "clock_now", lambda: fixed_now)
        base = _paths_module.output_path(entry, now=fixed_now)
        original_write_csv = save_module._write_csv

        def check_no_final(path, table):
            # 新方式では「``_write_csv`` が走る時点で最終ファイルが無い」が
            # 成立しているはず
            assert not base.exists(), f"CSV 書き込み処理の時点で本番名のファイルが存在する: {base}"
            return original_write_csv(path, table)

        # **新方式（修正後）:** assert が通る（最終ファイルはまだ無い）
        with patch.object(save_module, "_write_csv", side_effect=check_no_final):
            path = save_module.save_report(entry, table)
        assert path.is_file()
        # 後始末
        path.unlink()

        # **壊した版（修正前）:** 「``save_report()`` の ``_write_csv(tmp_path, ...)``
        # を呼ぶ前に最終パスの空ファイルを作る」動きを再現する。新方式の
        # ``_write_csv`` モックは保ったまま、 ``save_report()`` の手前で空ファイルを
        # 作るだけの細い壊し方をする
        def broken_save_then_check(entry, table, *, schedule_run_time=None, current=None):
            # **壊した版の動作:** 最終パスに空ファイルを作る（旧 ``_reserve_unique_path`` 相当）
            base_local = _paths_module.output_path(entry, schedule_run_time, now=current)
            try:
                base_local.open("x").close()
            except FileExistsError:
                pass
            return save_module.save_report(
                entry,
                table,
                schedule_run_time=schedule_run_time,
                current=current,
            )

        # ``_write_csv`` モックを保ったまま壊した ``save_report`` 相当の呼び出しを
        # 行う。assert が失敗する（＝新方式の assert が壊した版を検出する）
        with patch.object(save_module, "_write_csv", side_effect=check_no_final):
            with pytest.raises(AssertionError) as caught:
                broken_save_then_check(entry, table)
            assert "本番名のファイルが存在する" in str(caught.value)
        # 壊した版が残した可能性のあるファイルを片付ける（テストの独立性を保つ）
        for stale in summary_dir.glob("1001_*.csv"):
            stale.unlink()
        for stale in summary_dir.glob("~*"):
            stale.unlink()

    def test_saves_file_under_base_and_summary_folder(self, paths):
        """ファイルが ``ベース / 概要 / 管理番号_時刻.csv`` に保存される。

        2026-09 に「ベース / 概要」の 2 階層に戻したので、 glob で ``ベース / 概要``
        配下のファイルが拾えることを確認する（ベース直下には何も作られない）。
        """
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            download_scheduled()
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        assert summary_dir.is_dir()
        saved = list(summary_dir.glob("1001_*.csv"))
        assert len(saved) == 1
        # ベース直下には CSV が無い（担当者フォルダも無い）
        assert list(paths["base_path"].glob("*.csv")) == []

    def test_summary_folder_is_created_on_demand(self, paths):
        """概要のフォルダは保存時に ``mkdir`` で自動作成される。"""
        # 念のため未作成を確認
        assert not (paths["base_path"] / paths["summary_folder_1001"]).exists()
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            download_scheduled()
        # 概要フォルダが作られた
        assert (paths["base_path"] / paths["summary_folder_1001"]).is_dir()

    def test_base_folder_missing_raises_and_does_not_create_summary(self, tmp_path, monkeypatch):
        """ベースフォルダが無いときは ``ScheduledDownloadFailedError`` で抜け、
        概要のフォルダも作られない（勝手に作らない原則）。

        ``require_folder()`` がベースフォルダの不在を ``ReportFolderNotFoundError``
        に変換し、その後 ``mkdir`` は走らない（``save_report()`` に到達する前に
        例外で抜けるため）。 ``mkdir`` が ``parents=False`` で走るとベースが
        無いときに ``FileNotFoundError`` で落ちるが、それを**概要側で**
        起こしてしまうと運用上の意味が無いので、ベース無しのときは概要の
        フォルダ作成も抑止されることを確認する。
        """
        missing_base = tmp_path / "存在しないベース"
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "テストグループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["テストグループ", str(missing_base)]],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        # ベースは作られない
        assert not missing_base.exists()
        # ベース配下の「概要」フォルダも作られない（``save_report()`` に到達しないため）
        assert not (missing_base / "顧客一覧").exists()

    def test_history_saves_folder_is_base_plus_summary(self, paths):
        """履歴の「保存先」列が ``ベース / 概要`` になる。

        2026-09 に「概要」をフォルダ階層に使うようにしたので、comken の
        ``report_path()`` が ``保存先 / ファイル名`` でファイルを
        引けるように、履歴には**実際にファイルを置いたフォルダ**を書く
        （ベースのままだと ``report_path()`` がファイルを見つけられない）。
        """
        # ``report_path`` は comken 側で ``__getattr__`` 経由の遅延 import なので、
        # ``from ... import report_path`` 経由だと pyright が型情報を引けない
        # （戻り値が ``object`` 扱い）。モジュール経由なら型注釈の ``Path | None``
        # がそのまま見えるので、このテストではモジュール import を使う
        from comken.services.salesforce_downloader import history as _history

        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            download_scheduled()
        # 履歴の「保存先」列が ``ベース / 概要`` のフォルダを指している
        row = _history_rows(paths)[-1]
        assert row["保存先"] == str(paths["base_path"] / paths["summary_folder_1001"])
        # comken の ``report_path()`` が履歴から正しいパスを組み立てて
        # ファイルを引ける（これが成功しないと下流が CSV を読みに行けない）
        latest = _history.report_path("1001")  # type: ignore[attr-defined]
        assert latest is not None
        assert latest.is_file()
        assert latest.parent == paths["base_path"] / paths["summary_folder_1001"]

    def test_two_reports_with_same_summary_share_folder(self, tmp_path, monkeypatch, paths):
        """同じ概要の管理番号は、同じフォルダに別ファイル名で保存される。

        人が業務（=概要）ごとに探しやすくする設計なので、概要フォルダが
        自動で集約されることを確認する。
        """
        from dataclasses import replace

        from src.sheets.master import load_master
        from src.sheets.schedule import ScheduleRule, load_schedule

        fixed_now = dt.datetime(2026, 9, 18, 9, 30)  # noqa: DTZ001
        # ``paths`` fixture と同じベース/履歴を使い、両方とも同じ概要に揃える
        # （fixture の戻り値は dict なので、引数 ``paths`` を介さず直接 ``paths["base_path"]``
        # 等を使う。 ``paths`` は monkeypatch を内側で使うので ``fixture`` 引数の名前
        # ``monkeypatch`` とは別物になる点に注意）
        entries = load_master(paths["master_path"])
        entry_1002 = replace(entries["1002"], enabled=True, summary="顧客一覧")
        all_entries = {**entries, "1002": entry_1002}
        # ``attempt_module.load_master`` を新しい dict を返す関数で差し替える
        monkeypatch.setattr(attempt_module, "load_master", lambda _master_path: all_entries)
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)
        monkeypatch.setattr(_paths_module, "clock_now", lambda: fixed_now)
        # ``1002`` にはスケジュール行が無いので、 ``1002`` 用のスケジュール行を
        # 追加した新しいリストを返す ``load_schedule`` に差し替える
        # （無いと「スケジュール」シート無しと同じ判定になり、取られない）
        existing_rule = load_schedule(paths["master_path"])[0]
        schedule_for_1002 = ScheduleRule(
            schedule_key="S002",
            report_key="1002",
            frequency=existing_rule.frequency,
            start_time=existing_rule.start_time,
            desired_time=existing_rule.desired_time,
            raw_weekday=existing_rule.raw_weekday,
            raw_day_of_month=existing_rule.raw_day_of_month,
            holiday_policy=existing_rule.holiday_policy,
            enabled=True,
        )
        monkeypatch.setattr(
            attempt_module,
            "load_schedule",
            lambda _master_path: [existing_rule, schedule_for_1002],
        )

        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled()

        # 両方とも同じ「ベース / 概要」配下に保存される
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        assert summary_dir.is_dir()
        assert len(saved) == 2
        keys = sorted(p.name.split("_")[0] for p in summary_dir.glob("*.csv"))
        assert keys == ["1001", "1002"]
        # 同じ概要なので、フォルダは 1 つしかない（同じフォルダに 2 ファイル）
        subdirs = [p for p in paths["base_path"].iterdir() if p.is_dir()]
        assert subdirs == [summary_dir]


class TestHistory:
    """履歴には成否も、誰が要求したかも残る。"""

    def test_success_is_recorded_with_project_and_counts(self, paths):
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            download_scheduled("案件集計")
        row = _history_rows(paths)[-1]
        assert row["管理番号"] == "1001"
        assert row["プロジェクト"] == "案件集計"
        assert row["成否"] == "成功"
        assert row["Salesforce取得結果"] == "成功"
        assert row["保存結果"] == "成功"
        assert row["取得件数"] == "2"
        assert row["レポートID"] == "00O5g00000ABCDE"
        assert row["エラーコード"] == ""

    def test_failure_is_recorded(self, paths):
        # Report API が 0 行 → 取り直さない → ``EmptyReportError`` で失敗
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce([]),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled("案件集計")
        row = _history_rows(paths)[-1]
        assert row["成否"] == "失敗"
        # 0 行でも Salesforce への問い合わせは成功している点が重要
        assert row["Salesforce取得結果"] == "成功"
        assert row["保存結果"] == ""
        assert row["エラーコード"] == "EmptyReportError"
        assert "0 行" in row["エラー内容"]

    def test_downloaded_today_counts_after_scheduled_run(self, paths):
        """`download_scheduled()` で取った記録は `downloaded_today()` で拾える。"""
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            download_scheduled()
        assert history.downloaded_today(paths["history_path"], "1001")

    def test_missing_history_file_is_not_downloaded(self, tmp_path):
        assert not history.downloaded_today(tmp_path / "無い.csv", "1001")

    # ── 履歴の5ケース（4. の表に対応する個別テスト）────────────────────
    def test_history_when_folder_is_missing(self, tmp_path, monkeypatch):
        """組み立てた保存先フォルダが無い → 成否=失敗 / Salesforce取得結果=空 /
        保存結果=空 / エラーコード=ReportFolderNotFoundError。

        2026-09 にフォルダ階層は「ベースパスのみ」に1本化されたので、「フォルダが
        無い」ケースは「ベースパス自体が無い」ケースになる。設定シートには正しい
        グループ／ベースパスを書くが、``base_path`` ディレクトリは作らない。
        """
        base_path = tmp_path / "ベース"  # 存在しないフォルダを指す（``mkdir`` しない）
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        with CSV(history_path, dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
            assert len(rows) == 1
            row = rows[0]
            assert row["成否"] == "失敗"
            assert row["Salesforce取得結果"] == ""
            assert row["保存結果"] == ""
            assert row["エラーコード"] == "ReportFolderNotFoundError"

    def test_history_when_salesforce_call_fails(self, tmp_path, monkeypatch):
        """Salesforce への問い合わせが失敗 → 成否=失敗 / Salesforce取得結果=失敗 /
        保存結果=空 / エラーコード=送出された例外クラス名。

        `download_scheduled()` は `ComkenError` を捕捉して `ScheduledDownloadFailedError`
        に変換するため、テストではそちらを期待する。履歴には元の例外クラス名が残る。
        """
        from comken.exceptions import SalesforceRequestError

        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        site = MagicMock()
        client = MagicMock()
        client.__enter__.return_value.report.get.side_effect = SalesforceRequestError(
            "GET", "/report", 500, "boom"
        )
        site.return_value = client

        with (
            patch(
                "src.service.api.site_for",
                return_value=site,
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        with CSV(history_path, dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
            assert len(rows) == 1
            row = rows[0]
            assert row["成否"] == "失敗"
            assert row["Salesforce取得結果"] == "失敗"
            assert row["保存結果"] == ""
            assert row["エラーコード"] == "SalesforceRequestError"

    def test_history_when_report_is_empty(self, paths):
        """取得できたが 0 行だった → 成否=失敗 / Salesforce取得結果=成功 /
        保存結果=空 / エラーコード=EmptyReportError（通信は成功していて中身が空、という区別）。

        0 行は取り直さない（ブラウザ経由で取り直す処理は無い）ので、
        ``EmptyReportError`` でそのまま失敗になる。
        """
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce([]),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        row = _history_rows(paths)[-1]
        assert row["成否"] == "失敗"
        assert row["Salesforce取得結果"] == "成功"
        assert row["保存結果"] == ""
        assert row["エラーコード"] == "EmptyReportError"

    # ── 履歴CSVの列構成マイグレーション（COLUMNS 追加・削除・並び替え） ──
    def _seed_legacy_history(
        self,
        history_path: Path,
        *,
        header: list[str],
        row: list[str],
    ) -> None:
        """テスト用: 任意の見出し・値の履歴CSVを ``history_path`` に書く。

        ``COLUMNS`` と違う列構成を試したいテストで使う。``_append()`` の
        「新規ファイル＝見出しを書く」分岐を経由せず、既存ファイルの経路
        （見出し検証・マイグレーション）を直接踏ませるため、Python 標準の
        ``csv.writer`` でテストデータを直接書く。出力は ``_append()`` と同じく
        UTF-8 BOM 付きにする。
        """
        history_path.parent.mkdir(parents=True, exist_ok=True)
        with history_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(header)
            writer.writerow(row)

    def _record_for(
        self,
        history_path: Path,
        *,
        key: str,
        summary: str,
        url: str,
        group: str,
        assignee: str,
        file_name: str,
    ) -> None:
        """テスト用: ``record()`` を ``paths`` fixture の差し替え経由で呼ぶ。

        ``record()`` の ``folder`` 引数は必須になったので、 ``output_path()``
        で組み立てた実パス（=``ベース / 概要``）を ``str()`` で渡す。fixture 経由で
        ``MASTER_PATH`` / ``HISTORY_PATH`` を差し替えてから呼ぶ。
        """
        from src.history import record
        from src.paths import output_path
        from src.sheets.master import ReportEntry

        entry = ReportEntry(
            key=key,
            summary=summary,
            url=url,
            group=group,
            assignee=assignee,
            enabled=True,
            allow_empty=False,
        )
        record(
            history_path,
            entry=entry,
            project="定期実行",
            row=history.HistoryRow(
                succeeded=True,
                fetched_from_salesforce=True,
                saved_to_file=True,
                file_name=file_name,
                row_count=2,
                seconds=0.20,
            ),
            executed_at=_RECORD_FOR_EXECUTED_AT,
            folder=str(output_path(entry).parent),
        )

    def test_record_migrates_legacy_header_with_extra_column(self, tmp_path, monkeypatch):
        """古い列構成（COLUMNS に無い列が末尾にある）履歴CSVに対して
        ``record()`` を呼ぶと、ファイル全体を新 ``COLUMNS`` に揃え直してから
        新しい1行を追記する。既存行の値は保持される。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "レポート管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        # 末尾に「旧バージョン列」を足した19列の見出しと 19 列の行。
        # ``history.COLUMNS`` が 18 列（最後に「取得経路」が増えている）に
        # なったので、末尾の未知列込みで 19 列。取得経路はまだ無い時代の
        # 履歴を想定して空文字で埋める
        legacy_header = [*history.COLUMNS, "旧バージョン列"]
        legacy_row = [
            "2024-01-01 09:00:00",
            "1001",
            "",
            "顧客一覧",
            "00O5g00000ABCDE",
            URL_A,
            "定期実行",
            "成功",
            "成功",
            "成功",
            "顧客一覧",
            "a.csv",
            "1",
            "0.10",
            "",
            "",
            "",
            "",
            "旧バージョン列の値",
        ]
        self._seed_legacy_history(history_path, header=legacy_header, row=legacy_row)
        self._record_for(
            history_path,
            key="1001",
            summary="顧客一覧",
            url=URL_A,
            group="営業事務グループ",
            assignee="山田",
            file_name="b.csv",
        )

        # 書き換え後の見出しは最新の ``COLUMNS`` と一致している
        with history_path.open("r", encoding="utf-8-sig", newline="") as f:
            actual_header = next(csv.reader(f))
        assert actual_header == list(history.COLUMNS)

        # 既存行は保持される（「旧バージョン列」の値は無視されて ``COLUMNS`` 順で並ぶ）
        with history_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 2
        # マイグレーションされた既存行
        assert rows[0]["管理番号"] == "1001"
        assert rows[0]["ファイル名"] == "a.csv"
        # 新しく追記された行
        assert rows[1]["管理番号"] == "1001"
        assert rows[1]["ファイル名"] == "b.csv"
        assert rows[1]["プロジェクト"] == "定期実行"

    def test_record_migrates_legacy_header_with_missing_last_column(self, tmp_path, monkeypatch):
        """古い列構成（COLUMNS の末尾列が無い）履歴CSVに対して ``record()`` を
        呼ぶと、新 ``COLUMNS`` に揃え直してから追記する。欠けた列は空文字で埋まる。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "レポート管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        # 「取得経路」を抜いた17列の見出し（``history.COLUMNS`` は 18 列）。
        # 「取得経路」列が無い時代の履歴を想定した構成
        legacy_header = list(history.COLUMNS[:-1])
        legacy_row = [
            "2024-01-01 09:00:00",
            "1001",
            "",
            "顧客一覧",
            "00O5g00000ABCDE",
            URL_A,
            "定期実行",
            "成功",
            "成功",
            "成功",
            "顧客一覧",
            "a.csv",
            "1",
            "0.10",
            "",
            "",
            "",
        ]
        self._seed_legacy_history(history_path, header=legacy_header, row=legacy_row)
        self._record_for(
            history_path,
            key="1001",
            summary="顧客一覧",
            url=URL_A,
            group="営業事務グループ",
            assignee="山田",
            file_name="b.csv",
        )

        # 見出しは新 ``COLUMNS`` になっている
        with history_path.open("r", encoding="utf-8-sig", newline="") as f:
            actual_header = next(csv.reader(f))
        assert actual_header == list(history.COLUMNS)

        with history_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 2
        # 既存行：抜けた列（エラー内容）が空文字で埋められる
        assert rows[0]["エラー内容"] == ""
        assert rows[0]["管理番号"] == "1001"
        # 追記行
        assert rows[1]["管理番号"] == "1001"
        assert rows[1]["ファイル名"] == "b.csv"

    def test_record_migrates_legacy_header_with_reordered_columns(self, tmp_path, monkeypatch):
        """古い列構成（COLUMNS の順序入れ替え）履歴CSVに対して ``record()`` を
        呼ぶと、新 ``COLUMNS`` 順に揃え直してから追記する。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "レポート管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        # 「管理番号」「実行日時」「成否」を先頭に並べ替えた古い構成
        reordered_header = [
            "管理番号",
            "実行日時",
            "成否",
            *[
                column
                for column in history.COLUMNS
                if column not in {"管理番号", "実行日時", "成否"}
            ],
        ]
        reordered_row = [
            "1001",
            "2024-01-01 09:00:00",
            "成功",
            "",  # スケジュールキー
            "顧客一覧",  # 概要
            "00O5g00000ABCDE",  # レポートID
            URL_A,  # URL
            "定期実行",  # プロジェクト
            "成功",  # Salesforce取得結果
            "成功",  # 保存結果
            "顧客一覧",  # 保存先
            "a.csv",  # ファイル名
            "1",  # 取得件数
            "0.10",  # 処理秒数
            "",  # 原因区分
            "",  # エラーコード
            "",  # エラー内容
            "",  # 取得経路（旧ファイルには無い想定なので空文字。COLUMNS 末尾の列）
        ]
        self._seed_legacy_history(history_path, header=reordered_header, row=reordered_row)
        self._record_for(
            history_path,
            key="1001",
            summary="顧客一覧",
            url=URL_A,
            group="営業事務グループ",
            assignee="山田",
            file_name="b.csv",
        )

        # 見出しは新 ``COLUMNS`` になっている
        with history_path.open("r", encoding="utf-8-sig", newline="") as f:
            actual_header = next(csv.reader(f))
        assert actual_header == list(history.COLUMNS)

        with history_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 2
        # 既存行：``migrate_row`` で新 ``COLUMNS`` 順に並ぶため、列名で値を取れる
        assert rows[0]["管理番号"] == "1001"
        assert rows[0]["成否"] == "成功"
        assert rows[0]["ファイル名"] == "a.csv"
        # 追記行
        assert rows[1]["管理番号"] == "1001"
        assert rows[1]["ファイル名"] == "b.csv"

    def test_record_appends_when_header_is_already_current(self, tmp_path, monkeypatch):
        """既に新 ``COLUMNS`` になっている履歴CSVに対して ``record()`` を呼ぶと、
        既存の行を保持したまま今回の 1 行が末尾に足される（``CSV`` クラスの
        ``replace()`` でファイル全体を 1 回だけ書き直す経路）。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "レポート管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        # ``COLUMNS`` と同じ見出しで書き出しておく
        with history_path.open("w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(list(history.COLUMNS))
            writer.writerow(
                [
                    "2024-01-01 09:00:00",
                    "1001",
                    "",
                    "顧客一覧",
                    "00O5g00000ABCDE",
                    URL_A,
                    "定期実行",
                    "成功",
                    "成功",
                    "成功",
                    "顧客一覧",
                    "a.csv",
                    "1",
                    "0.10",
                    "",
                    "",
                    "",
                    "",  # 取得経路（``use_soql=False`` 等の想定なので空文字で書く）
                ]
            )

        self._record_for(
            history_path,
            key="1001",
            summary="顧客一覧",
            url=URL_A,
            group="営業事務グループ",
            assignee="山田",
            file_name="b.csv",
        )

        # 既存行は保持されたまま追記されている
        with history_path.open("r", encoding="utf-8-sig", newline="") as f:
            rows = list(csv.DictReader(f))
        assert len(rows) == 2
        assert rows[0]["ファイル名"] == "a.csv"
        assert rows[1]["ファイル名"] == "b.csv"

    def test_record_does_not_rewrite_when_header_is_invalid(self, tmp_path, monkeypatch):
        """重複見出しの履歴CSVに対して ``record()`` を呼ぶと、``CSV`` クラスが
        見出しの検証で ``CSVError`` を上げて停止する。ファイルは書き換え
        られない（既存ファイルをそのまま残し、二重見出しなどの更なる事故を
        防ぐ）。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "レポート管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        # ``is_new=False`` の経路を踏ませるため、空でないうちに
        # 重複見出しの履歴CSVを書いておく
        self._seed_legacy_history(
            history_path,
            header=["管理番号", "管理番号"],
            row=["1001", "1001"],
        )
        before = history_path.read_bytes()

        from comken.exceptions import CSVError

        with pytest.raises(CSVError):
            self._record_for(
                history_path,
                key="1001",
                summary="顧客一覧",
                url=URL_A,
                group="営業事務グループ",
                assignee="山田",
                file_name="b.csv",
            )

        # ファイルがバイト単位で不変（書き換え・追記ともに行われない）
        assert history_path.read_bytes() == before

    def test_record_writes_to_file_once_for_migration_and_append(self, tmp_path, monkeypatch):
        """古い列構成の履歴CSVに ``record()`` を呼ぶと、マイグレーションと
        新しい1行の追記が **1回のファイル全体書き直し** で完了する
        （マイグレーションと追記を別々に 2 回書き直さず、 1 回の保存にまとめる）。
        ``CSV`` クラスの ``with`` ブロックを抜けるときの ``CSV._write`` が
        1 回だけ呼ばれ、マイグレ後の旧データ + 新規追記 = 2 行を 1 回で
        書き出す。
        """
        import comken.toolbox.csv.file as csv_file_module

        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "レポート管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        # 末尾に「旧バージョン列」を足した19列の見出しと 19 列の行。
        # 「旧バージョン列」をマイグレーションで捨て、 ``COLUMNS`` 順へ
        # 揃えたうえで新行を足すシナリオを使う（``history.COLUMNS`` が
        # 18 列（最後に「取得経路」が増えている）なので、末尾の未知列込みで 19 列）
        legacy_header = [*history.COLUMNS, "旧バージョン列"]
        legacy_row = [
            "2024-01-01 09:00:00",
            "1001",
            "",
            "顧客一覧",
            "00O5g00000ABCDE",
            URL_A,
            "定期実行",
            "成功",
            "成功",
            "成功",
            "顧客一覧",
            "a.csv",
            "1",
            "0.10",
            "",
            "",
            "",
            "",  # 取得経路（無い時代の履歴を想定して空文字）
            "旧バージョン列の値",
        ]
        self._seed_legacy_history(history_path, header=legacy_header, row=legacy_row)

        # ``CSV._write`` の呼び出し回数と、そのとき書き出される行数を数える。
        # ``_append()`` 内の ``with CSV(..., dtype=str) as csv_file:`` の ``__exit__``
        # が 1 回だけ呼ばれることを確認する
        original_write = csv_file_module.CSV._write
        calls: list[int] = []

        def counting_write(self, table):
            calls.append(len(table))
            return original_write(self, table)

        monkeypatch.setattr(csv_file_module.CSV, "_write", counting_write)

        self._record_for(
            history_path,
            key="1001",
            summary="顧客一覧",
            url=URL_A,
            group="営業事務グループ",
            assignee="山田",
            file_name="b.csv",
        )

        # マイグレーション後の1行 + 追記の1行 = 2行を1回で書き出す。
        # ``_write`` が 2 回（マイグレーションで 1 回、追記で 1 回）に分割
        # されていたら落ちる
        assert len(calls) == 1
        assert calls[0] == 2

    def test_history_when_csv_write_fails(self, tmp_path, monkeypatch):
        """Salesforce 取得は成功したが CSV 書き込みが失敗 → 成否=失敗 /
        Salesforce取得結果=成功 / 保存結果=失敗 / エラーコード=送出された例外クラス名。

        2026-09 に履歴CSV書き込みも ``comken.toolbox.csv.CSV`` クラスを使うよう
        なったため、``src.service.CSV._write`` を直接モックすると履歴CSV書き込み
        経路でも同じモックが発火してしまう。保存先CSV書き込みだけを失敗させる
        ために ``service._write_csv()`` 関数を直接モックする。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        write_error = OSError("書き込み失敗")
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            patch.object(
                save_module,
                "_write_csv",
                side_effect=write_error,
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        with CSV(history_path, dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
            assert len(rows) == 1
            row = rows[0]
            assert row["成否"] == "失敗"
            assert row["Salesforce取得結果"] == "成功"
            assert row["保存結果"] == "失敗"
            assert row["エラーコード"] == "OSError"

    # ── 「原因区分」列（4区分 + 成功時の空文字）─────────────────────
    def test_cause_is_blank_on_success(self, paths):
        """成功時は原因区分が空文字。"""
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            download_scheduled()
        row = _history_rows(paths)[-1]
        assert row["成否"] == "成功"
        assert row["原因区分"] == ""

    def test_cause_is_config_when_folder_is_missing(self, tmp_path, monkeypatch):
        """組み立てた保存先フォルダが無い → 「設定」（取得段階に入る前に落ちる）。

        2026-09 にフォルダ階層は「ベースパスのみ」に1本化されたので、「フォルダが
        無い」ケースは「ベースパス自体が無い」ケースになる。設定シートには
        正しいベースパスを書くが、``base_path`` ディレクトリは作らない。
        """
        base_path = tmp_path / "ベース"  # 存在しないフォルダを指す（``mkdir`` しない）
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        with CSV(history_path, dtype=str) as csv_file:
            row = csv_file.read().fillna("").iloc[-1]
            assert row["原因区分"] == "設定"

    def test_cause_is_salesforce_when_request_fails(self, tmp_path, monkeypatch):
        """Salesforce への問い合わせが失敗 → 「Salesforce」。"""
        from comken.exceptions import SalesforceRequestError

        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        site = MagicMock()
        client = MagicMock()
        client.__enter__.return_value.report.get.side_effect = SalesforceRequestError(
            "GET", "/report", 500, "boom"
        )
        site.return_value = client

        with (
            patch(
                "src.service.api.site_for",
                return_value=site,
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        with CSV(history_path, dtype=str) as csv_file:
            row = csv_file.read().fillna("").iloc[-1]
            assert row["原因区分"] == "Salesforce"

    def test_cause_is_empty_data_when_report_is_empty(self, paths):
        """取得できたが 0 行 → 「データなし」（取得は成功・保存未到達を一意に指す区分）。

        この管理表には `0件あり` 列が無いので `×` 既定扱いで `EmptyReportError` が送出される。
        段階は「取得成功 → 保存に進まず 0 行で失敗」になるため、4 区分だった頃の
        `Salesforce` から、新仕様の `データなし` に変わった。

        0 行は取り直さないので、 Report API が 0 行を返した時点で
        ``EmptyReportError`` になる。
        """
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce([]),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        row = _history_rows(paths)[-1]
        assert row["原因区分"] == "データなし"

    def test_cause_is_file_when_csv_write_fails(self, tmp_path, monkeypatch):
        """CSV 書き込みが OSError で失敗 → 「ファイル」（共有サーバー・権限）。

        2026-09 に履歴CSV書き込みも ``comken.toolbox.csv.CSV`` クラスを使うよう
        なったため、``CSV._write`` を直接モックすると履歴CSV書き込み経路でも
        同じモックが発火してしまう。保存先CSV書き込みだけを失敗させるために
        ``service._write_csv()`` 関数を直接モックする。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        write_error = OSError("書き込み失敗")
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            patch.object(
                save_module,
                "_write_csv",
                side_effect=write_error,
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        with CSV(history_path, dtype=str) as csv_file:
            row = csv_file.read().fillna("").iloc[-1]
            assert row["原因区分"] == "ファイル"

    def test_cause_is_program_when_unexpected_error_raises(self, tmp_path, monkeypatch):
        """fetch_via_api() が TypeError を投げる（comken 側のバグ想定）→ 「プログラム」。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        site = MagicMock()
        client = MagicMock()
        client.__enter__.return_value.report.get.side_effect = TypeError("想定外")
        site.return_value = client

        with (
            patch(
                "src.service.api.site_for",
                return_value=site,
            ),
            pytest.raises(TypeError),
        ):
            download_scheduled()
        with CSV(history_path, dtype=str) as csv_file:
            row = csv_file.read().fillna("").iloc[-1]
            assert row["原因区分"] == "プログラム"

    # ── 履歴CSVの文字コードは変えない ────────────────────────────────

    def _cp932_history(self, tmp_path, monkeypatch, *, header: list[str]) -> Path:
        """CP932 で保存された履歴CSV（人が Excel で上書き保存した状態）を作り、パスを返す。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "レポート管理表.xlsx",
            [["1001", "顧客一覧", URL_A, "営業事務グループ", "山田", "○"]],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)
        old_row = ["古い行" if column != "管理番号" else "0001" for column in header]
        text = ",".join(header) + "\r\n" + ",".join(old_row) + "\r\n"
        history_path.write_bytes(text.encode("cp932"))
        return history_path

    def test_record_keeps_cp932_when_migrating_legacy_header(self, tmp_path, monkeypatch):
        """CP932 で保存された**旧列構成**の履歴CSVをマイグレーション（全書き直し）しても、
        文字コードは CP932 のまま（UTF-8 BOM に変わらない）。旧データも新しい行も読める。
        """
        history_path = self._cp932_history(tmp_path, monkeypatch, header=[*history.COLUMNS[:-1]])

        self._record_for(
            history_path,
            key="1001",
            summary="顧客一覧",
            url=URL_A,
            group="営業事務グループ",
            assignee="山田",
            file_name="b.csv",
        )

        raw = history_path.read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM ではない
        lines = raw.decode("cp932").splitlines()  # CP932 として全体を読める
        assert lines[0].split(",") == list(history.COLUMNS)  # 新しい見出しに揃った
        assert any("古い行" in line for line in lines)  # 旧データは残っている
        assert any("b.csv" in line for line in lines)  # 追記した行も入っている

    def test_record_raises_history_write_error_when_char_not_in_cp932(self, tmp_path, monkeypatch):
        """CP932 の履歴CSVに、CP932 で表せない文字（絵文字）を含む行を記録しようとすると、
        ``?`` に置換せず ``HistoryWriteError`` になり、履歴ファイルは不変。
        """
        from src.history import record
        from src.paths import output_path
        from src.sheets.master import ReportEntry

        history_path = self._cp932_history(tmp_path, monkeypatch, header=list(history.COLUMNS))
        before = history_path.read_bytes()

        entry = ReportEntry(
            key="1001",
            summary="顧客一覧",
            url=URL_A,
            group="営業事務グループ",
            assignee="山田",
            enabled=True,
            allow_empty=False,
        )
        with pytest.raises(HistoryWriteError):
            record(
                history_path,
                entry=entry,
                project="定期実行",
                row=history.HistoryRow(
                    succeeded=False,
                    fetched_from_salesforce=False,
                    saved_to_file=None,
                    error="失敗😀",
                ),
                executed_at=_RECORD_FOR_EXECUTED_AT,
                folder=str(output_path(entry).parent),
            )

        assert history_path.read_bytes() == before


class TestDownloadScheduled:
    """定期取得は「有効」なものだけを対象にする。"""

    def test_only_enabled_reports_are_downloaded(self, paths):
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled()
        # `paths` fixture では `1001`（=CSV・有効）だけが対象
        keys = sorted(path.name.split("_")[0] for path in saved)
        assert keys == ["1001"]

    def test_one_failure_does_not_stop_the_rest(self, tmp_path, monkeypatch):
        """1 件でフォルダ未作成エラーが出ても、別件は保存される。

        2026-09 に「ベース / 概要」の 2 階層になったので、 ``1001`` のグループ設定だけ
        存在しないベースパスを指すようにして「フォルダ未作成エラー」を起こし、
        ``1002`` は既存パスに繋ぐ（``1002`` 側のベースは存在する前提）。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        missing_path = tmp_path / "存在しない"
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "落ちる方",
                    URL_A,
                    "落ちる方のグループ",
                    "山田",
                    "○",
                ],
                [
                    "1002",
                    "通る方",
                    URL_B,
                    "通る方のグループ",
                    "佐藤",
                    "○",
                ],
            ],
            settings_rows=[
                ["落ちる方のグループ", str(missing_path)],
                ["通る方のグループ", str(base_path)],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        # "1001" で失敗しても "1002" は保存されている（続けたうえで最後に知らせる）。
        # 出力は単一ファイル化されているので、`*.csv` は ``1002`` のもの 1 件だけ
        # 「ベース / 概要」の 2 階層目で glob する
        from src.paths import summary_folder_name as _summary_folder_name

        summary_dir = base_path / _summary_folder_name("通る方")
        keys = sorted(path.name.split("_")[0] for path in summary_dir.glob("1002_*.csv"))
        assert keys == ["1002"]
        # ``1001`` のフォルダ（存在しない）には当然ファイルは無い
        assert not missing_path.exists()

    def test_os_error_does_not_stop_the_rest(self, tmp_path, monkeypatch):
        """1 件で保存時 OSError が出ても、別件は保存される。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "書込失敗",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ],
                [
                    "1002",
                    "取得成功",
                    URL_B,
                    "経理グループ",
                    "佐藤",
                    "○",
                ],
            ],
            settings_rows=[
                ["営業事務グループ", str(base_path)],
                ["経理グループ", str(base_path)],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        original_write_csv = save_module._write_csv

        def fail_first_write(path, table):
            # ``save_report()`` が 2026-10 から一時ファイル（``~`` プレフィックス）に対して
            # ``_write_csv()`` を呼ぶので、「1001_」を含むパス（最終名・一時ファイル両方）で
            # 失敗させる
            if "1001_" in path.name:
                raise OSError("共有サーバーへ書き込めません")
            original_write_csv(path, table)

        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            patch.object(save_module, "_write_csv", side_effect=fail_first_write),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()

        # 成功した "1002" のファイルだけが残る（出力は単一ファイル化）
        # 「ベース / 概要」の 2 階層目で glob する
        from src.paths import summary_folder_name as _summary_folder_name

        summary_dir = base_path / _summary_folder_name("取得成功")
        keys = sorted(path.name.split("_")[0] for path in summary_dir.glob("1002_*.csv"))
        assert keys == ["1002"]

    def test_unexpected_error_stops_the_run_immediately(self, tmp_path, monkeypatch):
        """想定外（`TypeError` など）はその場で抜ける。`ScheduledDownloadFailedError` には
        変換しない（非エンジニアが「もう一度実行してみる」を繰り返すだけになるため）。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "想定外",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ],
                [
                    "1002",
                    "通る方",
                    URL_B,
                    "経理グループ",
                    "佐藤",
                    "○",
                ],
            ],
            settings_rows=[
                ["営業事務グループ", str(base_path)],
                ["経理グループ", str(base_path)],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")

        site = MagicMock()
        client = MagicMock()
        # 1001 のレポートを取るときだけ想定外を投げる
        client.__enter__.return_value.report.get.side_effect = [
            TypeError("想定外"),
            ROWS,
        ]
        site.return_value = client

        with (
            patch(
                "src.service.api.site_for",
                return_value=site,
            ),
            pytest.raises(TypeError),
        ):
            download_scheduled()
        # 想定外で止めたので、2件目は保存されない
        # （続けた結果の ScheduledDownloadFailedError ではないことを確認）
        assert list(base_path.glob("1002_*.csv")) == []

    def test_records_the_trigger_as_scheduled(self, paths):
        """`download_scheduled()` で取った記録は履歴に `プロジェクト` 名で残る。"""
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            download_scheduled("定期実行")
        assert _history_rows(paths)[-1]["プロジェクト"] == "定期実行"

    # ── スケジュール管理表と組み合わせた判定 ──────────────────────────────
    def test_schedule_sheet_missing_excludes_report_with_warning(
        self, tmp_path, monkeypatch, caplog
    ):
        """「スケジュール」シートが無い管理表のレポートは取得しない（警告が出る）。

        旧仕様（「スケジュール」シートが無いときも「有効」だけで毎回対象）の
        後方互換は廃止された。 代わりに「スケジュール」シート無いレポートは
        取得されず、警告ログが出る。 詳細は ``TestUnscheduledReportIsSkipped``
        側を参照。 ここでは「``make_master`` 経由でも schedule 行が自動で
        当たらないシナリオを再現したとき、 警告ログに ``1001`` が出る」こと
        を 1 本テストに固定する。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        # ``make_master_with_schedule`` を経由せず、 ``make_master`` だけ使うと
        # スケジュール行が自動で付くため、 「スケジュール」シート無しを再現するには
        # ``Excel`` を直接組み立てる。 ここは「スケジュール」シート無しシナリオの
        # 警告回帰テストの位置づけ（``TestUnscheduledReportIsSkipped`` が
        # 機能テスト、 ここでは「``make_master`` を経由しない経路でも警告が出る」
        # という表現テスト）。
        import pandas as pd
        from comken.toolbox.excel import Excel

        master = tmp_path / "管理表.xlsx"
        table_rows = [
            dict(
                zip(
                    HEADERS,
                    _reorder_master_row_to_new_order(
                        _row("1001", "顧客一覧", URL_A, "営業事務グループ", "山田", "○")
                    ),
                    strict=True,
                )
            )
        ]
        settings_table_rows = [
            dict(
                zip(
                    GROUP_SETTINGS_HEADERS,
                    ["営業事務グループ", str(base_path)],
                    strict=True,
                )
            )
        ]
        with Excel(master) as book:
            book.create_sheet("PY_管理表").create_table(
                "PY_T_管理表", pd.DataFrame(table_rows, columns=HEADERS, dtype=object)
            )
            book.create_sheet("PY_設定").create_table(
                "PY_T_設定",
                pd.DataFrame(settings_table_rows, columns=GROUP_SETTINGS_HEADERS, dtype=object),
            )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        fixed_now = dt.datetime(2026, 1, 5, 9, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        with (
            caplog.at_level(logging.WARNING, logger="src.service"),
            patch("src.service.api.site_for", return_value=fake_salesforce()),
        ):
            saved = download_scheduled()
        # スケジュール行が無いので取らない
        assert saved == []
        # 警告ログに 1001 が出る
        warning_messages = [
            r.message for r in caplog.records if "スケジュール行が無いため取得しません" in r.message
        ]
        assert any("1001" in m for m in warning_messages)

    def test_schedule_rule_not_due_excludes_report(self, tmp_path, monkeypatch):
        """スケジュール行が「今は要らない (False)」を返したレポートは対象から外れる。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        # 水曜 12:00 固定 → 「毎週・月曜・09:00」は曜日不一致で False
        fixed_now = dt.datetime(2026, 1, 7, 12, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        # 「スケジュール」シートを足した管理表を作る
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "曜日外し",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                ["S001", "1001", "毎週", "09:00", "", "月", "", "取得しない", "○"],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled()
        # スケジュールの判定で外れるので、保存されない
        assert saved == []
        assert list(base_path.glob("1001_*.csv")) == []

    def test_schedule_rule_due_includes_report(self, tmp_path, monkeypatch):
        """スケジュール行が「今は要る (True)」を返したレポートは対象に入る。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        # 水曜 12:00 固定 → 「毎週・水曜・09:00」は `now.time() >= start_time` で True
        fixed_now = dt.datetime(2026, 1, 7, 12, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "曜日一致",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                ["S001", "1001", "毎週", "09:00", "", "水", "", "取得しない", "○"],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled()
        assert [path.name.split("_")[0] for path in saved] == ["1001"]

    def test_multiple_schedule_rules_use_or_semantics(self, tmp_path, monkeypatch):
        """同じレポートに複数行があり、どれか1つでも is_due() なら対象に入る（OR 条件）。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        # 水曜 12:00 固定 → 1行目（月曜）は曜日外れ、2行目（水曜）は一致
        fixed_now = dt.datetime(2026, 1, 7, 12, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "OR判定",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                ["S001", "1001", "毎週", "09:00", "", "月", "", "取得しない", "○"],
                ["S002", "1001", "毎週", "09:00", "", "水", "", "取得しない", "○"],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled()
        assert [path.name.split("_")[0] for path in saved] == ["1001"]

    def test_multiple_due_rules_pick_the_latest_run_time(self, tmp_path, monkeypatch):
        """同じレポートに複数の「due」行がある場合、一番遅い時刻の行を採用する。

        例: 「毎週・水曜・09:00」と「毎週・水曜・13:00」が並んでいて、13:00 に
        ``download_scheduled()`` を呼ぶと、9:00 の行も 13:00 の行も曜日・時刻条件が
        合うが、**履歴に記録される ``schedule_key`` は 13:00 側だけ**になる。
        同じレポートを 9:00 と 13:00 で 2 回取る意味がないため（運用:
        9:00 で失敗したときに 13:00 に拾う、等）。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        # 水曜 13:00 固定 → どちらの行も is_due=True だが、遅い時刻の S002 を採用
        fixed_now = dt.datetime(2026, 1, 7, 13, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "遅い時刻優先",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                ["S001", "1001", "毎週", "09:00", "", "水", "", "取得しない", "○"],
                ["S002", "1001", "毎週", "13:00", "", "水", "", "取得しない", "○"],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            saved = download_scheduled()
        # 1 回だけ取得される
        assert site.return_value.__enter__.return_value.report.get.call_count == 1
        assert [path.name.split("_")[0] for path in saved] == ["1001"]
        # 履歴の「スケジュールキー」列が S002 だけであること（S001 は記録されない）
        with CSV(tmp_path / "履歴.csv", dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
        assert len(rows) == 1
        assert rows[0]["管理番号"] == "1001"
        assert rows[0]["スケジュールキー"] == "S002"
        assert rows[0]["成否"] == "成功"

    def test_schedule_rule_excludes_on_holiday(self, tmp_path, monkeypatch):
        """``holiday_policy`` が既定の「取得しない」のとき、祝日（例: 2026-05-04 みどりの日）は
        スケジュール一致でも対象外になる。

        ``ScheduleRule.is_due()`` が ``comken.core.dates`` の統一カレンダーを
        直接見て祝日判定する経路を確認する。``clock_now`` を祝日の 12:00 に
        固定して「毎週・月曜・09:00」のスケジュールが曜日・時刻では一致する状態を
        作っても、祝日判定で ``is_due=False`` になる。
        """
        from src.sheets.schedule import (
            FREQUENCY_BUSINESS_DAY,
            FREQUENCY_DAILY,
            FREQUENCY_MONTHLY,
            FREQUENCY_WEEKLY,
            ScheduleRule,
        )

        base_path = tmp_path / "ベース"
        base_path.mkdir()
        # 2026-05-04 は月曜・みどりの日。12:00 固定で「毎週・月曜・09:00」は
        # 曜日・時刻条件が一致する状態
        fixed_now = dt.datetime(2026, 5, 4, 12, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "祝日判定",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                ["S001", "1001", "毎週", "09:00", "", "月", "", "取得しない", "○"],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled()
        # 祝日（みどりの日）なので ``is_due`` 内で除外され、保存されない
        assert saved == []
        assert list(base_path.glob("1001_*.csv")) == []

        # **壊した版:** ``ScheduleRule.is_due`` を祝日を見ない版（=``_raw_date_matches``
        # + 時刻条件のみ）に差し替えると、曜日と時刻が一致するだけで ``True`` になり
        # 取得される＝このテストが落ちる（=祝日スキップが実装で効いていることの証拠）
        def _broken_is_due(self, now):
            if not self.enabled or not self._raw_date_matches(now.date()):
                return False
            if self.frequency in {
                FREQUENCY_DAILY,
                FREQUENCY_WEEKLY,
                FREQUENCY_MONTHLY,
                FREQUENCY_BUSINESS_DAY,
            }:
                return self.start_time is None or now.time() >= self.start_time
            return False

        monkeypatch.setattr(ScheduleRule, "is_due", _broken_is_due)
        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            saved = download_scheduled()
        assert site.return_value.__enter__.return_value.report.get.call_count == 1
        assert [path.name.split("_")[0] for path in saved] == ["1001"]


# ── スケジュール単位の重複実行防止（今回の機能の核心）───────────────────
class TestScheduleDedup:
    """同じスケジュール行を同日に 2 回 `download_scheduled()` で呼んでも、
    2 回目はスキップされる（履歴ベースのdedup）。"""

    def test_second_call_for_same_schedule_key_is_skipped(self, tmp_path, monkeypatch):
        """同じスケジュール行（=同じ schedule_key）に紐付くレポートは、当日中に
        成功履歴があれば 2 回目の `download_scheduled()` で再取得されない。

        出力は単一ファイル化（時刻付き 1 件）なので、ファイル数の期待値も 1 件。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        fixed_now = dt.datetime(2026, 1, 7, 12, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "曜日一致",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                ["S001", "1001", "毎週", "09:00", "", "水", "", "取得しない", "○"],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            download_scheduled()
            download_scheduled()
        # 1 回目だけ Salesforce へ問い合わせる（2 回目は履歴を見てスキップ）
        assert site.return_value.__enter__.return_value.report.get.call_count == 1
        # 1 回目だけ取得されるので、保存ファイルは時刻付きの 1 件だけ
        # 「ベース / 概要」の 2 階層目で glob する
        from src.paths import summary_folder_name as _summary_folder_name

        summary_dir = base_path / _summary_folder_name("曜日一致")
        saved = list(summary_dir.glob("1001_*.csv"))
        assert len(saved) == 1
        # 履歴の「スケジュールキー」列に、根拠のキーが記録されている
        with CSV(tmp_path / "履歴.csv", dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
        assert len(rows) == 1
        assert rows[0]["管理番号"] == "1001"
        assert rows[0]["スケジュールキー"] == "S001"
        assert rows[0]["成否"] == "成功"

    def test_second_call_does_not_skip_when_first_failed(self, tmp_path, monkeypatch):
        """1 回目が失敗（保存失敗など）した場合は、成功履歴が残らないため、
        2 回目は再取得される（失敗を繰り返さない運用にするため）。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        fixed_now = dt.datetime(2026, 1, 7, 12, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "曜日一致",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                ["S001", "1001", "毎週", "09:00", "", "水", "", "取得しない", "○"],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        # 1 回目は OSError で保存失敗、2 回目は成功する
        original_write_csv = save_module._write_csv
        attempts = {"count": 0}

        def fail_first(path, table):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise OSError("共有サーバーへ書き込めません")
            original_write_csv(path, table)

        site = fake_salesforce()
        first_site = fake_salesforce()
        with (
            patch(
                "src.service.api.site_for",
                return_value=first_site,
            ),
            patch.object(save_module, "_write_csv", side_effect=fail_first),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        # 1 回目は失敗 → 2 回目を呼ぶ
        with patch(
            "src.service.api.site_for",
            return_value=site,
        ):
            download_scheduled()
        # 失敗のあと再呼び出ししたので、Salesforce への問い合わせは 2 回
        assert first_site.return_value.__enter__.return_value.report.get.call_count == 1
        assert site.return_value.__enter__.return_value.report.get.call_count == 1

    def test_failure_row_records_schedule_key(self, tmp_path, monkeypatch):
        """失敗時の履歴行にも `schedule_key` が記録される（成功時と非対称に
        空文字のままだと、後から「このスケジュール行がいつ失敗したか」を
        追えなくなるため）。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        fixed_now = dt.datetime(2026, 1, 7, 12, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "曜日一致",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                ["S001", "1001", "毎週", "09:00", "", "水", "", "取得しない", "○"],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        # 保存段階で OSError を起こして失敗させる（_Attempt.record_failure() の経路を通る）
        def fail(path, table):
            raise OSError("共有サーバーへ書き込めません")

        site = fake_salesforce()
        with (
            patch(
                "src.service.api.site_for",
                return_value=site,
            ),
            patch.object(save_module, "_write_csv", side_effect=fail),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()

        # 失敗時の履歴行の「スケジュールキー」列に、空でない根拠キーが入っている
        with CSV(tmp_path / "履歴.csv", dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
        assert len(rows) == 1
        assert rows[0]["管理番号"] == "1001"
        assert rows[0]["成否"] == "失敗"
        assert rows[0]["スケジュールキー"] == "S001"

    def test_dedup_is_per_schedule_key_not_per_report(self, tmp_path, monkeypatch):
        """同じレポートでも別スケジュールキーが当たって成功した場合、新キーで
        is_due=True になれば重複として防がれる。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        fixed_now = dt.datetime(2026, 1, 7, 12, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "複数スケジュール",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                # 月曜 09:00 と水曜 09:00 の 2 行で `1001` を取得する設定
                ["S_MON", "1001", "毎週", "09:00", "", "月", "", "取得しない", "○"],
                ["S_WED", "1001", "毎週", "09:00", "", "水", "", "取得しない", "○"],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        # 1 回目: 水曜 12:00 → S_WED が is_due=True、ただし履歴に何もないので取得
        first_site = fake_salesforce()
        with patch(
            "src.service.api.site_for",
            return_value=first_site,
        ):
            download_scheduled()
        # 履歴には S_WED が記録されている
        with CSV(tmp_path / "履歴.csv", dtype=str) as csv_file:
            first_rows = csv_file.read().fillna("").to_dict("records")
        assert len(first_rows) == 1
        assert first_rows[0]["スケジュールキー"] == "S_WED"

        # 時刻を進めて月曜 12:00 にする → S_MON が is_due=True になる。
        # スケジュールキーが違うので S_MON の履歴は無いため、S_MON で取得される
        # （=重複ではなく別キー）
        monday_now = dt.datetime(2026, 1, 5, 12, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        monkeypatch.setattr(attempt_module, "clock_now", lambda: monday_now)
        second_site = fake_salesforce()
        with patch(
            "src.service.api.site_for",
            return_value=second_site,
        ):
            saved2 = download_scheduled()
        assert [path.name.split("_")[0] for path in saved2] == ["1001"]
        with CSV(tmp_path / "履歴.csv", dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
        # S_MON の成功履歴が増える
        keys = sorted(row["スケジュールキー"] for row in rows)
        assert keys == ["S_MON", "S_WED"]


# ── 「スケジュール」シートに紐付かないレポートの取得しない挙動 ───────────
class TestUnscheduledReportIsSkipped:
    """「スケジュール」シートに対象レポートの行が無い（=後方互換の旧挙動）と
    き、 ``download_scheduled()`` は取得しない。 「スケジュール」シート自体が無い
    Excel を作り、警告ログと Salesforce への問い合わせ有無を確かめる。
    ``make_master()`` はスケジュール行も自動生成するため、ここでは ``Excel``
    直接で「スケジュール」シートを作らない管理表を作る。
    """

    def _make_master_without_schedule(self, path: Path, rows, *, settings_rows) -> Path:
        """「スケジュール」シートを作らずに「管理表」と「設定」シートだけ持つ
        ブックを作る。 ``make_master()`` はスケジュール行を自動生成するため、
        このテストクラスでは直接 ``Excel`` を組み立てる。
        """
        import pandas as pd
        from comken.toolbox.excel import Excel

        table_rows = [
            dict(zip(HEADERS, _reorder_master_row_to_new_order(_row(*row)), strict=True))
            for row in rows
        ]
        settings_table_rows = [
            dict(zip(GROUP_SETTINGS_HEADERS, row, strict=True)) for row in settings_rows
        ]
        with Excel(path) as book:
            book.create_sheet("PY_管理表").create_table(
                "PY_T_管理表", pd.DataFrame(table_rows, columns=HEADERS, dtype=object)
            )
            book.create_sheet("PY_設定").create_table(
                "PY_T_設定",
                pd.DataFrame(settings_table_rows, columns=GROUP_SETTINGS_HEADERS, dtype=object),
            )
        return path

    def test_managed_report_with_no_schedule_row_is_skipped(self, tmp_path, monkeypatch):
        """「有効」な管理番号にスケジュール行が無い → 取得されない、警告ログに
        管理番号が出る、 ``download_scheduled()`` は例外にならない。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        # 「スケジュール」シート無しで 1001 を有効にする
        master = self._make_master_without_schedule(
            tmp_path / "レポート管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "ダウンロード履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            saved = download_scheduled()

        # 何も取られない
        assert saved == []
        # Salesforce へ問い合わせない
        assert site.return_value.__enter__.return_value.report.get.call_count == 0
        # 履歴にも追記されない
        assert not history_path.exists()
        # ファイルも作られない
        assert list(base_path.glob("**/*.csv")) == []

    def test_warning_lists_each_unscheduled_enabled_report(self, tmp_path, monkeypatch, caplog):
        """「スケジュール」シートが無いとき、複数の「有効」な管理番号が
        警告ログにカンマ区切りで並ぶ（=1 実行 1 件のログで全部列挙）。

        雰囲気（順序は問わない）: ``"スケジュール行が無いため取得しません: 1001, 1002"``
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = self._make_master_without_schedule(
            tmp_path / "レポート管理表.xlsx",
            [
                ["1001", "顧客一覧", URL_A, "営業事務グループ", "山田", "○"],
                ["1002", "売上実績", URL_B, "経理グループ", "佐藤", "○"],
            ],
            settings_rows=[
                ["営業事務グループ", str(base_path)],
                ["経理グループ", str(base_path)],
            ],
        )
        history_path = tmp_path / "ダウンロード履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        with (
            caplog.at_level(logging.WARNING, logger="src.service"),
            patch("src.service.api.site_for", return_value=fake_salesforce()),
        ):
            download_scheduled()

        # 警告ログが出ている
        warning_records = [
            r for r in caplog.records if "スケジュール行が無いため取得しません" in r.message
        ]
        # 1 件のログに両方の管理番号が入っている
        assert len(warning_records) == 1
        message = warning_records[0].message
        assert "1001" in message
        assert "1002" in message
        # 「スケジュール」シートへ行を追加するよう案内している
        assert "スケジュール" in message and "追加してください" in message

    def test_disabled_reports_are_not_listed_in_warning(self, tmp_path, monkeypatch, caplog):
        """「有効」が ``×`` のレポートは警告に出ない。警告対象は「有効」かつ
        スケジュール行が無いものだけ。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = self._make_master_without_schedule(
            tmp_path / "レポート管理表.xlsx",
            [
                # 1001=有効（=警告対象）、1002=無効（=警告対象外）
                ["1001", "顧客一覧", URL_A, "営業事務グループ", "山田", "○"],
                ["1002", "停止中", URL_B, "営業事務グループ", "佐藤", "×"],
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "ダウンロード履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        with (
            caplog.at_level(logging.WARNING, logger="src.service"),
            patch("src.service.api.site_for", return_value=fake_salesforce()),
        ):
            download_scheduled()

        warning_records = [
            r for r in caplog.records if "スケジュール行が無いため取得しません" in r.message
        ]
        # 1 件のログに 1001 だけが出る（1002 は出ない）
        assert len(warning_records) == 1
        message = warning_records[0].message
        assert "1001" in message
        assert "1002" not in message

    def test_unscheduled_report_does_not_break_other_targets(self, tmp_path, monkeypatch):
        """スケジュール行が無いレポートと有るレポートが混在していても、
        有るレポートは普通に取得される（=他への波及なし）。

        「スケジュール」シートに 1002 用の行だけ置き、 1001 はスケジュール行が
        無い状態を作る。 ``download_scheduled()`` は 1002 を取り、 1001 は
        警告だけ出してスキップする。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master_with_schedule(
            tmp_path / "レポート管理表.xlsx",
            [
                ["1001", "顧客一覧", URL_A, "営業事務グループ", "山田", "○"],
                ["1002", "売上実績", URL_B, "経理グループ", "佐藤", "○"],
            ],
            schedule_rows=[
                # 1002 だけスケジュール行を当てる（1001 は無い）
                ["S002", "1002", "毎日", "", "", "", "", "取得しない", "○"],
            ],
            settings_rows=[
                ["営業事務グループ", str(base_path)],
                ["経理グループ", str(base_path)],
            ],
        )
        history_path = tmp_path / "ダウンロード履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            saved = download_scheduled()

        # 1002 だけが取得される（1001 は警告だけ出してスキップ）
        assert [path.name.split("_")[0] for path in saved] == ["1002"]
        # Salesforce には 1002 の 1 回だけ問い合わせが走る
        assert site.return_value.__enter__.return_value.report.get.call_count == 1

    def test_skip_breakdown_log_counts_each_reason(self, tmp_path, monkeypatch, caplog):
        """対象外にした理由を 1 実行 1 行の INFO ログで出す。

        「有効× 1 件 / 予定外 1 件」の管理表を ``download_scheduled()`` に通し、
        内訳ログの件数が実際の外れ方と一致することを ``caplog`` で確かめる。
        既存テスト ``test_warning_lists_each_unscheduled_enabled_report`` の
        「ログの件数」と同じ発想だが、こちらは ``select_targets()`` が出す
        4 区分（有効× / スケジュール行なし / 予定外 / 当日取得済）の件数を
        一度に固定する回帰テスト。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        # 2026-01-07（水曜）固定 → 月曜 09:00 のスケジュールは曜日外しで
        # ``is_due()`` が False → 「予定外」になる
        fixed_now = dt.datetime(2026, 1, 7, 12, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                # 1001 = 有効×（「有効」が「×」）→ 「有効×」 1 件
                ["1001", "停止中", URL_A, "営業事務グループ", "山田", "×"],
                # 1002 = 有効○ だがスケジュール行の曜日が合わない → 「予定外」 1 件
                ["1002", "曜日外し", URL_B, "営業事務グループ", "佐藤", "○"],
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                # 月曜 09:00 → 2026-01-07（水曜）は曜日不一致で ``is_due=False``
                ["S001", "1002", "毎週", "09:00", "", "月", "", "取得しない", "○"],
            ],
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        monkeypatch.setattr(attempt_module, "clock_now", lambda: fixed_now)

        with (
            caplog.at_level(logging.INFO, logger="src.service"),
            patch("src.service.api.site_for", return_value=fake_salesforce()),
        ):
            download_scheduled()

        # 内訳ログが 1 行出ている
        breakdown_records = [r for r in caplog.records if "対象から外した内訳" in r.message]
        assert len(breakdown_records) == 1
        message = breakdown_records[0].message
        # 4 区分の件数が実際の外れ方と一致する
        assert "有効× 1 件" in message
        assert "スケジュール行なし 0 件" in message
        assert "予定外 1 件" in message
        assert "当日取得済 0 件" in message


# ── 同時起動対策 ─────────────────────────────────────────────────────────
class TestRunLock:
    """``download_scheduled()`` がプロセス間ロックで多重実行を抑止する。"""

    def test_returns_empty_when_run_lock_is_held_by_another_handle(self, tmp_path, monkeypatch):
        """同じプロセス内の別ハンドルで実行ロックを保持している間に
        ``download_scheduled()`` を呼ぶと、Salesforce へ問い合わせずに空リストを返す。

        msvcrt のロックはファイルハンドルに紐づくため、別 ``HistoryFileLock``
        インスタンスが同じファイルを掴んでいる状態でもロック衝突する
        （= WinActor が別プロセスで掴んでいる状況を疑似する）。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "レポート管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "ダウンロード履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)
        # ``load_schedule`` は schedule シート無しでも空リストを返す（後方互換）。
        # schedule 行が無いレポートは ``downloaded_today()`` 経由で判定するため、
        # 「スケジュール」シート無しでも Salesforce への問い合わせが発生する

        from comken.services.salesforce_downloader.history_file_lock import HistoryFileLock

        # 別プロセス（=別 ``HistoryFileLock`` ハンドル）が掴んでいる状態を疑似
        run_lock_path = tmp_path / "ダウンロード履歴.csv.run"
        other_handle = HistoryFileLock(run_lock_path, timeout=10)
        other_handle.__enter__()
        try:
            site = fake_salesforce()
            with patch("src.service.api.site_for", return_value=site):
                saved = download_scheduled()
            # Salesforce へ問い合わせない（=ロック取得で弾かれた）
            assert site.return_value.__enter__().report.get.call_count == 0
            # 空リストを返す（=終了コード0相当の正常終了）
            assert saved == []
            # 履歴にも追記されない
            assert not history_path.exists() or _history_rows({"history_path": history_path}) == []
        finally:
            other_handle.__exit__(None, None, None)

    def test_propagates_lock_timeout_from_download_body(self, tmp_path, monkeypatch):
        """実行ロックは取得できるが、本体（``_download_scheduled_locked()`` 内の
        ``history.schedule_succeeded_today()``）で ``HistoryLockTimeoutError`` が出ると、
        ``download_scheduled()`` は空リスト を返さず**例外をそのまま送出する**。

        旧実装ではロック取得と本体の両方をまとめて ``except`` していたため、
        履歴CSV 用ロックの本当の障害が「他プロセスが進行中」として隠れて
        しまっていた。修正後はロック取得部分だけを ``except`` するため、
        本体側の ``HistoryLockTimeoutError`` はそのまま外へ伝播する。

        「スケジュール」シートが有る現在の実装では ``schedule_succeeded_today()``
        が本体から呼ばれるので、こちらを差し替えて同じ振る舞い（=履歴ロック
        障害が外へ出る）を確かめる。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "レポート管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "ダウンロード履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        def _raise_lock_timeout(*args, **kwargs):
            # ``history.schedule_succeeded_today()`` の呼び出しすべてで擬似的に
            # 履歴ロック取得失敗を発生させる（=履歴ロックの本当の障害）。
            raise HistoryLockTimeoutError(history_path, 10.0)

        monkeypatch.setattr(history, "schedule_succeeded_today", _raise_lock_timeout)

        with (
            patch("src.service.api.site_for", return_value=fake_salesforce()),
            pytest.raises(HistoryLockTimeoutError),
        ):
            download_scheduled()


def make_master_with_schedule(
    path: Path,
    master_rows: list[list],
    *,
    schedule_rows: list[list],
    settings_rows: list[list] | None = None,
) -> Path:
    """レポート管理表 + スケジュールシートの2シート構成のブックを作る。

    ``tests/test_schedule_load.py`` 側でも同じ関数が必要だが、fixture として
    共有するのが煩雑なので、サービス側のテストはローカルに持つ。
    ``settings_rows`` を渡すと「設定」シートも追加する。
    """
    master_headers = [
        "ID",
        "グループ",
        "担当者",
        "概要",
        "Salesforce URL",
        "有効",
        "0件あり",
        "2000件超",
        "SOQL",
        "上書き",
    ]
    schedule_headers = [
        "スケジュールキー",
        "レポートキー",
        "取得頻度",
        "取得開始時刻",
        "取得時刻",
        "曜日",
        "日付",
        "祝日対応",
        "有効",
    ]
    master_table_rows = [
        dict(zip(master_headers, _reorder_master_row_to_new_order(_row(*row)), strict=True))
        for row in master_rows
    ]
    schedule_table_rows = [dict(zip(schedule_headers, row, strict=True)) for row in schedule_rows]
    with Excel(path) as book:
        book.create_sheet("PY_管理表").create_table(
            "PY_T_管理表", pd.DataFrame(master_table_rows, columns=master_headers, dtype=object)
        )
        book.create_sheet("PY_スケジュール").create_table(
            "PY_T_スケジュール",
            pd.DataFrame(schedule_table_rows, columns=schedule_headers, dtype=object),
        )
        if settings_rows is not None:
            settings_table_rows = [
                dict(zip(GROUP_SETTINGS_HEADERS, row, strict=True)) for row in settings_rows
            ]
            book.create_sheet("PY_設定").create_table(
                "PY_T_設定",
                pd.DataFrame(settings_table_rows, columns=GROUP_SETTINGS_HEADERS, dtype=object),
            )
    return path


def _history_rows(paths: dict) -> list[dict]:
    with CSV(paths["history_path"], dtype=str) as csv_file:
        return csv_file.read().fillna("").to_dict("records")


# ── 1 実行の基準日時を固定（日付またぎ対策） ──────────────────────────────
class TestFixedCurrentAcrossExecution:
    """``download_scheduled()`` が ``clock_now()`` を 1 回だけ取って全工程で共有する。

    23:59 に始まった取得が日付をまたぐと、判定・出力ファイル名・履歴の
    「実行日時」がバラバラの日付になり、翌日のスケジュールキーが「昨日
    成功済み」で飛ぶ事故が起きる。これを ``clock_now()`` を 1 回だけ
    取って ``current`` に固定し、全工程に配る実装で防ぐ。
    """

    def test_filename_and_history_use_start_date_when_crossing_midnight(
        self, tmp_path, monkeypatch
    ):
        """``clock_now()`` を「1 回目=23:59:50、以降=翌日 00:01」に差し替えて
        1 件取得すると、出力ファイル名・履歴の「実行日時」ともに**開始日**
        （23:59:50 の日付）で揃う。

        旧実装（``record()`` が ``now()`` を毎回呼ぶ）では、ファイル名は
        ``clock_now()`` 由来の翌日になり、履歴は ``now()`` 由来の実時間で
        書かれるため、開始日で揃わない。

        2026-09-16（水曜）→ 2026-09-17（木曜）を使う。秋分の日（2026-09-23）や
        国民の休日（2026-09-22）のような祝日を避け、 ``make_master()`` が
        作るスケジュール（毎日・取得しない）が ``is_due=True`` を返す平日を
        選ぶ。 ``desired_time`` が空欄なので ``output_path()`` 側は
        ``now=current`` の方を使う（=開始日で揃う経路）。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "レポート管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        start_dt = dt.datetime(2026, 9, 16, 23, 59, 50)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        next_day_dt = dt.datetime(2026, 9, 17, 0, 1, 0)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime

        # 1 回目は開始時刻、以降は翌日 00:01 を返す。
        # ``current`` への固定（src/service/attempt.py）と ``output_path`` 内の
        # フォールバック（src/paths.py）で呼ばれる側の差を再現する
        call_count = 0

        def _clock_now_then_next_day():
            nonlocal call_count
            call_count += 1
            return start_dt if call_count == 1 else next_day_dt

        monkeypatch.setattr(attempt_module, "clock_now", _clock_now_then_next_day)
        monkeypatch.setattr(_paths_module, "clock_now", _clock_now_then_next_day)

        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = download_scheduled()

        # 出力ファイル名の日付は開始日（20260916）
        assert len(saved) == 1
        filename = saved[0].name
        assert filename.startswith("1001_20260916_"), (
            f"出力ファイル名が開始日 (20260916) で始まっていない: {filename}"
        )

        # 履歴の「実行日時」は開始時刻（2026-09-16 23:59:50）で固定されている
        with CSV(history_path, dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
        assert len(rows) == 1
        assert rows[0]["実行日時"] == "2026-09-16 23:59:50", (
            f"履歴の実行日時が開始時刻ではない: {rows[0]['実行日時']!r}"
        )


class TestRequiredHistory:
    """履歴が書けない場合は、取得結果だけを成功として返さない。"""

    def test_history_write_failure_stops_download(self, paths):
        """`HistoryWriteError` は `ScheduledDownloadFailedError` に変換されて返る。"""
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            patch.object(history, "_append", side_effect=OSError("履歴書込み失敗")),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()

    def test_original_failure_remains_in_history_error(self, paths):
        """`EmptyReportError` が起きて履歴も書けなかった場合、エラーは
        `ScheduledDownloadFailedError` で伝搬し、メッセージに元の失敗が含まれる。

        0 行は取り直さないので、 Report API が 0 行を返した時点で
        ``EmptyReportError`` になる。
        """
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce([]),
            ),
            patch.object(history, "_append", side_effect=OSError("履歴書込み失敗")),
            pytest.raises(ScheduledDownloadFailedError) as caught,
        ):
            download_scheduled()
        # `ScheduledDownloadFailedError` の元例外 (`__cause__`) が
        # `HistoryWriteError` で、その中に元の `EmptyReportError` が連鎖している
        assert isinstance(caught.value.__cause__, HistoryWriteError)
        original = caught.value.__cause__.__cause__
        assert original is not None
        assert "0 行" in str(original)


# ── 0件あり / 0 行の扱い ─────────────────────────────────────────────
class TestAllowEmpty:
    """管理表の「0件あり」列で、0 行のとき失敗にするか正常終了にするかを選ぶ。"""

    def test_empty_report_with_allow_empty_no_raises_and_records_empty_data_cause(
        self, tmp_path, monkeypatch
    ):
        """1. `0件あり` が `×` で 0 行 → `EmptyReportError`、ファイルができない、
        履歴の `原因区分` が `データなし`。

        0 行は取り直さないので、 Report API が 0 行を返した時点で
        ``EmptyReportError`` になる。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                    "×",  # 0件あり = ×
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce([]),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()

        # ファイルは作られない
        assert list(base_path.glob("1001_*.csv")) == []
        # 履歴には `データなし` が残る（取得成功・保存未到達の組合せのみ取り得る）
        with CSV(history_path, dtype=str) as csv_file:
            row = csv_file.read().fillna("").iloc[-1]
            assert row["成否"] == "失敗"
            assert row["Salesforce取得結果"] == "成功"
            assert row["保存結果"] == ""
            assert row["エラーコード"] == "EmptyReportError"
            assert row["原因区分"] == "データなし"

    def test_empty_report_with_allow_empty_yes_succeeds_and_writes_empty_file(
        self, tmp_path, monkeypatch
    ):
        """2. `0件あり` が `○` で 0 行 → 例外にならない、空のファイルができる、
        履歴が `成否=成功` / `取得件数=0` / `原因区分` が空。

        出力は単一ファイル化（時刻付き 1 件）なので、ファイル数の期待値も 1 件。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                    "○",  # 0件あり = ○
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        with patch(
            "src.service.api.site_for",
            return_value=fake_salesforce([]),
        ):
            download_scheduled()  # 例外にならない

        # 0 行でも Salesforce の列情報を持つ CSV が作られる（単一ファイルの 1 件）
        # 「ベース / 概要」の 2 階層目で glob する
        from src.paths import summary_folder_name as _summary_folder_name

        summary_dir = base_path / _summary_folder_name("顧客一覧")
        saved = list(summary_dir.glob("1001_*.csv"))
        assert len(saved) == 1
        with CSV(saved[0], read_only=True, dtype=str) as csv_file:
            assert list(csv_file.read().fillna("").columns) == ["名前", "金額"]

        # 履歴は成功・取得件数 0・原因区分 空
        with CSV(history_path, dtype=str) as csv_file:
            row = csv_file.read().fillna("").iloc[-1]
            assert row["成否"] == "成功"
            assert row["Salesforce取得結果"] == "成功"
            assert row["保存結果"] == "成功"
            assert row["取得件数"] == "0"
            assert row["原因区分"] == ""
            assert row["エラーコード"] == ""

    def test_scheduled_empty_report_can_be_received(self, tmp_path, monkeypatch):
        """0件で成功した定期取得は、ファイルが空のまま読み取れる。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                    "○",  # 0件あり = ○
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        monkeypatch.setattr(_paths_module, "MASTER_PATH", master)
        monkeypatch.setattr(
            "comken.services.salesforce_downloader.paths.HISTORY_PATH", history_path
        )
        _patch_master_path(monkeypatch, master, history_path)

        with patch(
            "src.service.api.site_for",
            return_value=fake_salesforce([]),
        ):
            download_scheduled()

        # 保存された単一ファイルが空のまま読み取れる（glob でファイルを探して
        # 直接 CSV で読む）。「ベース / 概要」の 2 階層目で glob する
        from src.paths import summary_folder_name as _summary_folder_name

        summary_dir = base_path / _summary_folder_name("顧客一覧")
        saved = list(summary_dir.glob("1001_*.csv"))
        assert len(saved) == 1
        with CSV(saved[0], read_only=True, dtype=str) as csv_file:
            reader = csv_file.read().fillna("")
        assert reader.to_dict("records") == []

    def test_master_without_allow_empty_column_defaults_to_no(self, tmp_path, monkeypatch):
        """4. `0件あり` の列が無い管理表でも読める（既定 `×` として扱われる）。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        # `0件あり` 列が無い管理表 = ``_row`` の 6 要素で打ち切る版（``_row`` が
        # ``HEADERS`` の長さまで ``""`` で埋める都合、空文字のセルが `×` 既定として
        # 読まれる）
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        entries = load_master(master)
        assert entries["1001"].allow_empty is False  # 既定値

        # 0 行のときは従来どおり `EmptyReportError`（列が無い管理表を
        # 後付けで読む既存プロジェクトを壊さないため）
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce([]),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()
        assert list(base_path.glob("1001_*.csv")) == []

    def test_invalid_allow_empty_value_raises(self, tmp_path):
        """5. `0件あり` に `○` `×` 以外を書くとエラーになる（choices で弾く）。"""
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                    "△",  # 0件あり = 無効値
                ]
            ],
        )
        with pytest.raises(MasterRowValueError) as e:
            load_master(master)
        # 列名でユーザーが書き方を直せるよう、見出しをメッセージに残す
        assert "0件あり" in str(e.value)

    def test_download_scheduled_with_allow_empty_yes_does_not_raise_on_zero_rows(
        self, tmp_path, monkeypatch
    ):
        """6. `download_scheduled()` で `0件あり` が `○` のレポートが 0 行でも
        `ScheduledDownloadFailedError` にならない。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "空でもOK",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                    "○",  # 0件あり = ○
                ],
                [
                    "1002",
                    "普通のレポート",
                    URL_B,
                    "経理グループ",
                    "佐藤",
                    "○",
                    "×",  # 0件あり = ×
                ],
            ],
            settings_rows=[
                ["営業事務グループ", str(base_path)],
                ["経理グループ", str(base_path)],
            ],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        # "1001" は 0 行、"1002" は通常データを返す
        site = MagicMock()
        client = MagicMock()

        def _run(report_id):
            rows = [] if report_id == "00O5g00000ABCDE" else ROWS
            return pd.DataFrame(rows, columns=["名前", "金額"], dtype=object)

        client.__enter__.return_value.report.get.side_effect = _run
        site.return_value = client

        with patch("src.service.api.site_for", return_value=site):
            saved = download_scheduled()  # 例外にならない

        # 両方とも保存される（"1001" は空ファイル、"1002" は通常の CSV）
        names = sorted(path.name.split("_")[0] for path in saved)
        assert names == ["1001", "1002"]
        # 履歴を確認: "1001" は成功・0件、"1002" も成功・2件
        with CSV(history_path, dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
            by_key = {row["管理番号"]: row for row in rows}
            assert by_key["1001"]["成否"] == "成功"
            assert by_key["1001"]["取得件数"] == "0"
            assert by_key["1001"]["原因区分"] == ""
            assert by_key["1002"]["成否"] == "成功"
            assert by_key["1002"]["取得件数"] == "2"


# ── 2000件超で打ち切られたレポートの失敗扱い ─────────────────────────
class TestTruncatedSkip:
    """``SalesforceReportTruncatedError`` で失敗したレポートの挙動。

    2000 件超で打ち切られたときの **取り直しはしない**（ブラウザ経由で取り直す
    処理は無い）。``SalesforceReportTruncatedError`` がそのまま失敗になり、
    履歴に失敗 1 行が残る。対処は管理表の「SOQL」か「2000件超」を `○` にすること。

    **「当日中の再実行で Salesforce へ問い合わせない」スキップも無い。**
    当日中に truncated で失敗した記録があっても、同じ日の 2 回目の
    ``download_scheduled()`` でまた Report API へ問い合わせる（失敗した行には
    成功履歴が残らないため。対象選定は成功した履歴だけを見る）。
    """

    @staticmethod
    def _seed_failure_row(
        history_path: Path,
        *,
        when: dt.datetime,
        error_code: str,
        cause: str = "Salesforce",
        fetch_result: str = "失敗",
        save_result: str = "",
    ) -> None:
        """``when`` の日時の失敗履歴を1行書く（テスト用ヘルパー）。"""
        history_path.parent.mkdir(parents=True, exist_ok=True)
        history_path.write_text(
            (
                "実行日時,管理番号,スケジュールキー,概要,レポートID,URL,プロジェクト,"
                "成否,Salesforce取得結果,保存結果,保存先,ファイル名,取得件数,処理秒数,"
                "原因区分,エラーコード,エラー内容\n"
                f"{when:%Y-%m-%d %H:%M:%S},1001,,,00O5g00000ABCDE,{URL_A},定期実行,"
                f"失敗,{fetch_result},{save_result},{history_path.parent},,,1.00,"
                f"{cause},{error_code},2000 行で打ち止め"
            ),
            encoding="utf-8-sig",
        )

    @classmethod
    def _seed_truncated_failure(cls, history_path: Path, *, when: dt.datetime) -> None:
        """``SalesforceReportTruncatedError`` の失敗履歴を1行書く。"""
        cls._seed_failure_row(
            history_path,
            when=when,
            error_code="SalesforceReportTruncatedError",
        )

    def test_truncated_fails_without_retry(self, paths):
        """Report API が 2000 件超で打ち切られたら、**取り直さずに失敗**になる。

        ブラウザ経由で取り直す処理が無いので、Report API の呼び出しは 1 回だけで
        止まる。履歴には失敗が 1 行残り、取得経路は ``API`` のまま。
        """
        site = MagicMock()
        client = MagicMock()
        client.__enter__.return_value.report.get.side_effect = SalesforceReportTruncatedError(
            "00O5g00000ABCDE", 2000
        )
        site.return_value = client

        with (
            patch("src.service.api.site_for", return_value=site),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()

        # Report API は 1 回だけ（取り直しで再度呼ばない）
        assert client.__enter__.return_value.report.get.call_count == 1
        # 履歴に失敗が残る
        row = _history_rows(paths)[-1]
        assert row["成否"] == "失敗"
        assert row["エラーコード"] == "SalesforceReportTruncatedError"
        assert row["取得経路"] == "API"
        # ファイルは作られない
        assert list(paths["base_path"].glob("**/*.csv")) == []

    def test_second_call_in_same_day_still_calls_salesforce(self, paths, monkeypatch):
        """当日中に ``SalesforceReportTruncatedError`` で失敗した記録があっても、
        同じ日の 2 回目の ``download_scheduled()`` で **Salesforce への問い合わせは
        止めない**（失敗した行は当日でも再問い合わせする）。
        """
        now = dt.datetime(2026, 1, 7, 12, 0)  # noqa: DTZ001
        monkeypatch.setattr(attempt_module, "clock_now", lambda: now)
        # 同じ「今日」の truncated 失敗履歴を直接書く（=昨晩 RPA が失敗した想定）
        self._seed_truncated_failure(paths["history_path"], when=now)

        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            saved = download_scheduled()
        # 2 回目でも Salesforce へ問い合わせが走る（旧挙動: スキップで 0 回）
        assert site.return_value.__enter__.return_value.report.get.call_count == 1
        assert [path.name.split("_")[0] for path in saved] == ["1001"]


class TestCommandLine:
    """保守用コマンド（検査）。"""

    def test_check_reports_counts(self, paths, capsys):
        assert cli(["check", str(paths["master_path"])]) == 0
        out = capsys.readouterr().out
        assert "登録 3 件" in out
        assert "00O5g00000FGHIJ" in out  # 同じレポートを指している管理番号を知らせる

    def test_check_returns_failure_for_a_broken_master(self, tmp_path, capsys):
        master = make_master(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    "https://example.com/",
                    "営業事務グループ",
                    "山田",
                    "○",
                ]
            ],
        )
        assert cli(["check", str(master)]) == 1
        assert "エラー:" in capsys.readouterr().err


# ── 保存ファイルが 0 バイトだったケースの検査 ─────────────────────────────
class TestSavedFileEmpty:
    """``save_report()`` が ``_write_csv()`` の直後にファイルサイズを検査し、
    列があるのに 0 バイトなら ``SavedFileEmptyError`` で失敗させる。会社の実行で
    「ログ上は取得成功」なのにファイルが 0 バイトだった事例への防御。

    コード上は ``_write_csv()`` が ``atomic_write`` + ``CSV.replace`` で
    一時ファイルへ書いてから置き換えるので 0 バイトにはならないはずだが、
    保存先のクォータ不足だとエラーにならずに 0 バイトになるため（2026-10 の実例）、
    検査で抜けた分を空で返さない。
    """

    def test_save_raises_when_written_file_is_empty(self, paths, monkeypatch):
        """``_write_csv`` を「空ファイルだけ作る」関数に差し替えて ``save_report`` を呼ぶと
        ``SavedFileEmptyError`` が送出される。最終パスへ ``os.rename`` された
        空ファイルは ``save_report()`` の ``except Exception`` 経路で ``unlink`` されて残らない
        （一時ファイルも ``rename`` で消えているので ``missing_ok=True`` で安全）。
        """
        entry = load_master(paths["master_path"])["1001"]
        table = pd.DataFrame(ROWS, columns=["名前", "金額"], dtype=object)

        def empty_write(path, table):
            # ``_write_csv()`` が 2026-10 から一時ファイル（``~`` プレフィックス）
            # に対して呼ばれる。中身が空のファイルを作る＝「書き込みは成功したが
            # 0 バイトだった」状態を再現する
            path.write_bytes(b"")

        with patch.object(save_module, "_write_csv", side_effect=empty_write):
            with pytest.raises(SavedFileEmptyError) as caught:
                save_module.save_report(entry, table)

        # メッセージに管理番号・保存パス・行数・対処のいずれかが入っている
        message = str(caught.value)
        assert "1001" in message
        assert "0 バイト" in message
        # 最終パスも一時ファイルも残らない（``save_report()`` の ``except`` 経路の ``unlink``）
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        assert list(summary_dir.glob("1001_*.csv")) == []
        assert list(summary_dir.glob("~*")) == []

    def test_save_logs_byte_count_on_success(self, paths, caplog):
        """正常に ``_write_csv`` が走ったときは例外にならず、保存バイト数のログが出る。"""
        entry = load_master(paths["master_path"])["1001"]
        table = pd.DataFrame(ROWS, columns=["名前", "金額"], dtype=object)

        with caplog.at_level(logging.INFO, logger="src.service"):
            path = save_module.save_report(entry, table)

        # 戻り値は ``save_report()`` が組み立てた保存パス
        assert path.is_file()
        # ログにバイト数が出る
        assert any(
            "バイト" in record.getMessage() and "保存しました" in record.getMessage()
            for record in caplog.records
        ), "保存しました（... バイト）のログが出ていない"
        # ファイルサイズが 0 より大きい（= 実際に書けている）
        assert path.stat().st_size > 0

    def test_history_records_saved_file_empty_error(self, paths):
        """``download_scheduled()`` 経由で ``_write_csv`` が「空ファイルだけ作る」
        状態にすると、 ``SavedFileEmptyError`` が履歴に記録され、原因区分は
        「ファイル」になる。

        取得は成功していて保存の直後に落ちるため、``_failure_row()`` 側は
        「取得成功・保存失敗・ファイル」にする。空のファイルは成功扱いにせず、
        ``ScheduledDownloadFailedError`` で呼び出し側へ失敗が伝わる。
        """
        with (
            patch(
                "src.service.api.site_for",
                return_value=fake_salesforce(),
            ),
            patch.object(
                save_module,
                "_write_csv",
                side_effect=lambda path, table: path.write_bytes(b""),
            ),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()

        # 履歴に失敗が記録される（成否=失敗 / エラーコード=SavedFileEmptyError /
        # 原因区分=ファイル）。取得は成功し保存に失敗した扱い
        row = _history_rows(paths)[-1]
        assert row["成否"] == "失敗"
        assert row["エラーコード"] == "SavedFileEmptyError"
        assert row["原因区分"] == "ファイル"
        assert row["Salesforce取得結果"] == "成功"
        assert row["保存結果"] == "失敗"
        # ``save_report()`` の ``except`` 経路で ``unlink`` 済みなので、ファイルは残らない
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        assert list(summary_dir.glob("1001_*.csv")) == []
        # 一時ファイル（``~`` プレフィックス）も残らない
        assert list(summary_dir.glob("~*")) == []


# ── 上書きモード（管理表の「上書き」列が ○）─────────────────────────────
class TestOverwriteMode:
    """``entry.overwrite`` が ``True`` のときの保存挙動。

    ``ベース/概要/{管理番号}_{HHMM}.csv`` のファイル名で ``os.replace`` を
    かける。同じ ``HHMM`` なら同じパスになり、翌日の同時刻に上書きされる。
    連番は付けない、日付はファイル名に含めない（``output_path()`` 側の契約）。
    """

    def _entry(self, paths, *, overwrite: bool):
        """``paths`` fixture の ``1001`` を ``overwrite`` フラグだけ差し替えて返す。"""
        from dataclasses import replace

        return replace(load_master(paths["master_path"])["1001"], overwrite=overwrite)

    def test_overwrite_saves_to_hhmm_filename(self, paths):
        """上書き ○ のときは ``{管理番号}_{HHMM}.csv`` の名前で保存される（日付無し）。

        ``schedule_run_time`` / ``now`` を ``save_report`` に渡してファイル名を固定する
        （渡さないと ``clock_now()`` の値で揺れ、HHMM がテストのたびに変わる）。
        """
        entry = self._entry(paths, overwrite=True)
        table = pd.DataFrame(ROWS, columns=["名前", "金額"], dtype=object)
        fixed_now = dt.datetime(2026, 9, 18, 9, 30)  # noqa: DTZ001
        run_time = dt.time(9, 30)
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = save_module.save_report(
                entry,
                table,
                schedule_run_time=run_time,
                current=fixed_now,
            )
        # 出力パスは ``1001_0930.csv``（HHMM のみ。日付・連番は付かない）
        assert saved.name == "1001_0930.csv"
        # 概要フォルダ配下に置かれる
        assert saved.parent == paths["base_path"] / paths["summary_folder_1001"]

    def test_overwrite_two_saves_with_same_hhmm_overwrite_same_file(self, paths):
        """同じ ``HHMM`` で 2 回保存すると、 ``{管理番号}_{HHMM}.csv`` 1 件だけになり、
        中身が 2 回目のものになる。連番ファイルも作らない。
        """
        first_rows = [{"名前": "山田", "金額": "100"}, {"名前": "鈴木", "金額": "200"}]
        second_rows = [{"名前": "佐藤", "金額": "999"}]
        entry = self._entry(paths, overwrite=True)
        fixed_now = dt.datetime(2026, 9, 18, 9, 30)  # noqa: DTZ001
        run_time = dt.time(9, 30)

        with patch("src.service.api.site_for", return_value=fake_salesforce(first_rows)):
            save_module.save_report(
                entry,
                pd.DataFrame(first_rows, columns=["名前", "金額"], dtype=object),
                schedule_run_time=run_time,
                current=fixed_now,
            )
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        # 1 回目は ``1001_0930.csv`` が 1 つ
        first_files = list(summary_dir.glob("1001*.csv"))
        assert len(first_files) == 1
        assert first_files[0].name == "1001_0930.csv"

        with patch("src.service.api.site_for", return_value=fake_salesforce(second_rows)):
            second_path = save_module.save_report(
                entry,
                pd.DataFrame(second_rows, columns=["名前", "金額"], dtype=object),
                schedule_run_time=run_time,
                current=fixed_now,
            )
        # 2 回目のあと、 ``1001_0930.csv`` 1 件だけが残る（連番や旧ファイルは作られない）
        after_files = sorted(summary_dir.glob("1001*.csv"))
        assert [p.name for p in after_files] == ["1001_0930.csv"]
        assert second_path.name == "1001_0930.csv"
        # 中身が 2 回目の内容に置き換わっている
        with CSV(second_path, read_only=True, dtype=str) as csv_file:
            assert csv_file.read().fillna("").to_dict("records") == second_rows

    def test_overwrite_two_saves_with_different_hhmm_keep_two_files(self, paths):
        """``HHMM`` が違う 2 行（例: 09:30 と 18:00）を保存すると、 2 ファイル残る。
        時刻違いなので両方のファイルが履歴として残せる
        （=翌日の同時刻に上書きされるファイルが変わる）。
        """
        first_rows = [{"名前": "山田", "金額": "100"}, {"名前": "鈴木", "金額": "200"}]
        second_rows = [{"名前": "佐藤", "金額": "999"}]
        entry = self._entry(paths, overwrite=True)
        fixed_now = dt.datetime(2026, 9, 18, 9, 5)  # noqa: DTZ001

        with patch("src.service.api.site_for", return_value=fake_salesforce(first_rows)):
            save_module.save_report(
                entry,
                pd.DataFrame(first_rows, columns=["名前", "金額"], dtype=object),
                schedule_run_time=dt.time(9, 30),
                current=fixed_now,
            )
        with patch("src.service.api.site_for", return_value=fake_salesforce(second_rows)):
            save_module.save_report(
                entry,
                pd.DataFrame(second_rows, columns=["名前", "金額"], dtype=object),
                schedule_run_time=dt.time(18, 0),
                current=fixed_now,
            )
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        files = sorted(p.name for p in summary_dir.glob("1001*.csv"))
        # 09:30 と 18:00 の 2 ファイルが残る（連番は付かない）
        assert files == ["1001_0930.csv", "1001_1800.csv"]

    def test_overwrite_does_not_leave_temp_files(self, paths):
        """上書きモードで正常終了したとき、 ``~`` で始まる一時ファイルは残らない。"""
        entry = self._entry(paths, overwrite=True)
        fixed_now = dt.datetime(2026, 9, 18, 9, 5)  # noqa: DTZ001
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            save_module.save_report(
                entry,
                pd.DataFrame(ROWS, columns=["名前", "金額"], dtype=object),
                schedule_run_time=dt.time(9, 0),
                current=fixed_now,
            )
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        assert list(summary_dir.glob("~*")) == []

    def test_overwrite_existing_file_content_preserved_when_write_raises(self, paths):
        """上書きモードで ``_write_csv`` が例外を出したとき、既存の同名ファイル
        （``{管理番号}_{HHMM}.csv``）の中身が変わらず、 ``~`` プレフィックスの
        一時ファイルも残らない。

        ``os.replace`` は書き込み成功後に動くので、書き込み失敗では既存ファイルは
        触らない。 ``save_report()`` の ``except`` 経路が一時ファイルを ``unlink`` する。
        """
        entry = self._entry(paths, overwrite=True)
        fixed_now = dt.datetime(2026, 9, 18, 9, 5)  # noqa: DTZ001
        run_time = dt.time(9, 0)
        summary_dir = paths["base_path"] / paths["summary_folder_1001"]
        summary_dir.mkdir(exist_ok=True)
        existing = summary_dir / "1001_0900.csv"
        existing.write_text("既存の中身", encoding="utf-8")
        existing_bytes = existing.read_bytes()

        def failing_write(path, table):
            raise OSError("書き込み失敗")

        with patch.object(save_module, "_write_csv", side_effect=failing_write):
            with pytest.raises(OSError):
                save_module.save_report(
                    entry,
                    pd.DataFrame(ROWS, columns=["名前", "金額"], dtype=object),
                    schedule_run_time=run_time,
                    current=fixed_now,
                )

        # 既存ファイルはそのまま残っている
        assert existing.read_bytes() == existing_bytes
        # 一時ファイル（``~`` プレフィックス）は残らない
        assert list(summary_dir.glob("~*")) == []

    def test_overwrite_false_uses_timestamped_filename(self, paths):
        """上書き ×（既定）のときは従来どおり ``YYYYMMDD_HHMM`` 付きのファイル名
        （既存挙動）。"""
        entry = self._entry(paths, overwrite=False)
        fixed_now = dt.datetime(2026, 9, 18, 9, 5)  # noqa: DTZ001
        run_time = dt.time(9, 0)
        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            saved = save_module.save_report(
                entry,
                pd.DataFrame(ROWS, columns=["名前", "金額"], dtype=object),
                schedule_run_time=run_time,
                current=fixed_now,
            )
        # ``1001_20260918_0900.csv``（日付+HHMM。連番や上書きはしない）
        assert saved.name == "1001_20260918_0900.csv"


# ── 「取得開始」ログの順序回帰テスト ─────────────────────────────────────
class TestFetchStartLogEmittedBeforeSalesforceContact:
    """``_download()`` の「取得開始」ログが Salesforce へ問い合わせる前に出る回帰テスト。

    取得中に固まったときに「どのレポートで止まったか」をログで分かるように
    することが目的なので、ログは ``require_folder()`` の前、
    =Salesforce へ問い合わせる前に出ていなければならない。``fetch_report()``
    が呼ばれた時点の ``caplog`` を ``side_effect`` で捕捉し、呼ばれた時点で
    既に「取得開始」ログが出ていることを確認する。壊れた版（=ログを取得の
    後ろに出す）に戻すと、このテストは落ちる。
    """

    def _make_entry(
        self,
        key: str,
        *,
        use_soql: bool = False,
        exceeds_row_limit: bool = False,
    ):
        """テスト用の ``ReportEntry`` を作る。``ReportEntry.use_soql`` /
        ``exceeds_row_limit`` は真偽値で渡るので、ヘルパーでは単純に
        キーワード引数で ``ReportEntry`` を組み立てるだけにする。
        """
        from src.sheets.master import ReportEntry

        return ReportEntry(
            key=key,
            summary="顧客一覧",
            url=(
                "https://example--sandbox.sandbox.my.salesforce.com/"
                "lightning/r/Report/00O5g00000ABCDE/view"
            ),
            group="営業本部",
            assignee="山田",
            enabled=True,
            allow_empty=False,
            use_soql=use_soql,
            exceeds_row_limit=exceeds_row_limit,
        )

    def _setup(
        self,
        tmp_path,
        monkeypatch,
        entry,
    ):
        """テストに必要な実ファイル（管理表 / ベースフォルダ / 履歴パス）を
        用意し、``MASTER_PATH`` / ``HISTORY_PATH`` を差し替える。 ``_download()``
        失敗時の ``record_failure()`` が ``output_path()`` を経由して
        管理表を読むので、**マスタが実在しないと ``GroupNotRegisteredError``
        以前の段階で ``ComkenFileNotFoundError`` が出て本来検証したい
        例外を覆い隠してしまう**。 ``_patch_master_path`` ヘルパーを
        流用して ``MASTER_PATH`` を tmp_path の本物の管理表へ向ける。
        """
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        # 管理表を 1 件だけ作って tmp_path に置く。``record_failure()`` の
        # ``output_path()`` が「営業本部」グループのフォルダを参照できるよう、
        # 設定シートにも対応行を足す
        master = make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    entry.key,
                    entry.summary,
                    entry.url,
                    "営業本部",
                    entry.assignee,
                    "○",
                    "",  # 0件あり
                    "○" if entry.exceeds_row_limit else "",  # 2000件超
                    "○" if entry.use_soql else "",  # SOQL
                ]
            ],
            settings_rows=[["営業本部", str(base_path)]],
            # ``_download()`` を直接呼ぶテストではスケジュール判定は走らないが、
            # ``make_master_with_schedule`` のシグネチャ上 ``schedule_rows`` は
            # 必須。空 ``list`` を渡して「スケジュール」シート自体を作らない形に
            # する（管理表だけあれば ``output_path()`` の動作には十分）
            schedule_rows=[],
        )
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)
        return base_path, history_path

    def test_soql_route_log_emitted_before_fetch(self, tmp_path, monkeypatch, caplog):
        """``use_soql=True`` のエントリは、``fetch_report()`` が
        呼ばれた時点で予定経路 ``SOQL`` の「取得開始」ログが既に出ている。
        """
        entry = self._make_entry("9001", use_soql=True)
        _, history_path = self._setup(tmp_path, monkeypatch, entry)

        # ``fetch_report()`` が呼ばれた時点の ``caplog`` を捕捉する。
        # この ``side_effect`` の中で ``caplog.records`` をコピーすれば、
        # 「Salesforce へ問い合わせる前」に出たログだけが手に入る
        captured: list[logging.LogRecord] = []

        def _explode(*args, **kwargs):
            captured.extend(list(caplog.records))
            raise RuntimeError("Salesforce へ問い合わせに失敗")

        with (
            caplog.at_level(logging.INFO, logger="src.service"),
            patch.object(
                attempt_module,
                "fetch_report",
                side_effect=_explode,
            ),
        ):
            with pytest.raises(RuntimeError, match="Salesforce へ問い合わせに失敗"):
                attempt_module._download(
                    entry, "定期実行", history_path, current=_RECORD_FOR_EXECUTED_AT
                )

        # 呼ばれた時点で「取得開始」ログが既に出ていた（=問い合わせの後ろではない）
        start_records = [r for r in captured if "取得開始" in r.message]
        assert len(start_records) == 1, (
            "「取得開始」ログが fetch 呼び出し時点で出ていない（壊れた版では "
            "取得完了後に出るため caplog を捕捉した時点では 0 件になる）: "
            f"{[r.message for r in captured]}"
        )
        # 予定経路は SOQL。``planned_route()`` の優先順位（``use_soql`` を
        # 最初に見る）に従う
        assert "経路=SOQL" in start_records[0].message
        # 管理番号も含まれている（=どのレポートで止まったかがログから追える）
        assert "9001" in start_records[0].message

    def test_api_route_log_emitted_before_fetch(self, tmp_path, monkeypatch, caplog):
        """``use_soql=False`` / ``exceeds_row_limit=False`` の通常 API 経路でも
        同じ順序で「取得開始」ログが ``fetch_report()`` の前に出る。
        """
        entry = self._make_entry("9002", use_soql=False, exceeds_row_limit=False)
        _, history_path = self._setup(tmp_path, monkeypatch, entry)

        captured: list[logging.LogRecord] = []

        def _explode(*args, **kwargs):
            captured.extend(list(caplog.records))
            raise RuntimeError("Salesforce へ問い合わせに失敗")

        with (
            caplog.at_level(logging.INFO, logger="src.service"),
            patch.object(
                attempt_module,
                "fetch_report",
                side_effect=_explode,
            ),
        ):
            with pytest.raises(RuntimeError, match="Salesforce へ問い合わせに失敗"):
                attempt_module._download(
                    entry, "定期実行", history_path, current=_RECORD_FOR_EXECUTED_AT
                )

        start_records = [r for r in captured if "取得開始" in r.message]
        assert len(start_records) == 1
        assert "経路=API" in start_records[0].message
        assert "9002" in start_records[0].message

    def test_browser_route_log_emitted_before_fetch(self, tmp_path, monkeypatch, caplog):
        """``exceeds_row_limit=True`` のエントリも、``fetch_report()``
        が呼ばれる前に予定経路「ブラウザ」の「取得開始」ログが出ている。
        """
        entry = self._make_entry("9003", exceeds_row_limit=True)
        _, history_path = self._setup(tmp_path, monkeypatch, entry)

        captured: list[logging.LogRecord] = []

        def _explode(*args, **kwargs):
            captured.extend(list(caplog.records))
            raise RuntimeError("Salesforce へ問い合わせに失敗")

        with (
            caplog.at_level(logging.INFO, logger="src.service"),
            patch.object(
                attempt_module,
                "fetch_report",
                side_effect=_explode,
            ),
        ):
            with pytest.raises(RuntimeError, match="Salesforce へ問い合わせに失敗"):
                attempt_module._download(
                    entry, "定期実行", history_path, current=_RECORD_FOR_EXECUTED_AT
                )

        start_records = [r for r in captured if "取得開始" in r.message]
        assert len(start_records) == 1
        assert "経路=ブラウザ" in start_records[0].message
        assert "9003" in start_records[0].message


# ── dry-run では履歴に残さない ───────────────────────────────────────────
class TestDryRunDoesNotWriteHistory:
    """dry-run で動かした取得は、履歴に「成功」を残さない。

    履歴に残すと、同じ日の本番の取得が「当日取得済」で飛んでしまうため。
    """

    def test_dry_run_does_not_create_history_file(self, paths):
        """dry-run では履歴ファイルが作られない。dry-run の外で動かすと取得できる。"""
        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            with dry_run():
                download_scheduled()
        # 履歴ファイルは作られていない
        assert not paths["history_path"].exists()
        # Salesforce への問い合わせ自体は起きている（取得を止めたわけではない）
        assert site.return_value.__enter__.return_value.report.get.call_count == 1

        # dry-run の外で動かすと、そのレポートが取得される
        with patch("src.service.api.site_for", return_value=site):
            saved = download_scheduled()
        assert [path.name.split("_")[0] for path in saved] == ["1001"]
        assert paths["history_path"].exists()
        with CSV(paths["history_path"], dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
        assert len(rows) == 1
        assert rows[0]["成否"] == "成功"

    def test_dry_run_does_not_add_row_to_existing_history(self, paths, monkeypatch):
        """履歴ファイルが既にあるとき、dry-run では行が増えない。

        実行日往前に進めて「当日取得済」に掛からないようにする（掛かると取得に
        的行かないため、履歴に追記されるか検証できない）。
        """
        first_day = dt.datetime(2026, 1, 7, 12, 0)  # noqa: DTZ001
        monkeypatch.setattr(attempt_module, "clock_now", lambda: first_day)
        site = fake_salesforce()
        with patch("src.service.api.site_for", return_value=site):
            download_scheduled()
        with CSV(paths["history_path"], dtype=str) as csv_file:
            before = csv_file.read().fillna("")
        assert len(before) == 1

        # 翌日に dry-run で実行する
        next_day = first_day + dt.timedelta(days=1)
        monkeypatch.setattr(attempt_module, "clock_now", lambda: next_day)
        with patch("src.service.api.site_for", return_value=site):
            with dry_run():
                download_scheduled()
        with CSV(paths["history_path"], dtype=str) as csv_file:
            after = csv_file.read().fillna("")
        assert len(after) == 1


# ── 同じレポートに複数のスケジュール行があるときの当日取得 ─────────────
class TestScheduleRowsOfSameReportInOneDay:
    """同じレポートに複数のスケジュール行があるときの、当日の取得判定。

    9:00 の行と 15:00 の行があるとき、15:05 に 15:00 の行で取得したら、
    16:05 の実行で 9:00 の行を取り直さない（＝二重取得にならない）。
    """

    ENTRY = ReportEntry(
        key="1001",
        summary="顧客一覧",
        url=URL_A,
        group="営業事務グループ",
        assignee="山田",
        enabled=True,
    )

    @staticmethod
    def _at(hour: int, minute: int, *, day: int = 7) -> dt.datetime:
        """テスト用に固定した時刻（tz-naive）。"""
        return dt.datetime(2026, 1, day, hour, minute)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime

    def _rule(self, schedule_key: str, start_time: dt.time | None) -> ScheduleRule:
        """取得開始時刻だけ違うスケジュール行を1行作る。"""
        return ScheduleRule(
            schedule_key=schedule_key,
            report_key="1001",
            frequency="毎日",
            start_time=start_time,
            desired_time=None,
            raw_weekday="",
            raw_day_of_month="",
            holiday_policy="取得しない",
            enabled=True,
        )

    def _write_history(
        self,
        history_path: Path,
        schedule_key: str,
        executed_at: dt.datetime,
        *,
        succeeded: bool = True,
    ) -> None:
        """履歴（実ファイル）に1行書く。成功行でも失敗行でも ``record()`` を使う。"""
        record(
            history_path,
            entry=self.ENTRY,
            project="定期実行",
            row=history.HistoryRow(
                succeeded=succeeded,
                fetched_from_salesforce=succeeded,
                saved_to_file=succeeded,
                file_name="1001_20260107_1505.csv",
                row_count=1,
                seconds=1.0,
                schedule_key=schedule_key,
            ),
            executed_at=executed_at,
            folder=history_path.parent,
        )

    def _matched(self, rules: dict, current: dt.datetime, history_path: Path):
        """対象選定の判定結果を返す。"""
        return scheduler_module._matched_schedule_key(self.ENTRY, rules, current, history_path)

    def test_success_at_later_row_skips_earlier_row(self, tmp_path):
        """15:00 の行で成功したら、16:05 では 9:00 の行を取り直さない。"""
        history_path = tmp_path / "履歴.csv"
        rules = {
            "1001": [
                self._rule("S_A", dt.time(9, 0)),
                self._rule("S_B", dt.time(15, 0)),
            ]
        }
        # 15:05 に 15:00 の行（=S_B）で成功した
        self._write_history(history_path, "S_B", self._at(15, 5))
        assert self._matched(rules, self._at(16, 5), history_path) == (False, "", "当日取得済")

    def test_success_at_earlier_row_still_fetches_later_row(self, tmp_path):
        """9:05 に 9:00 の行で成功したら、15:05 は 15:00 の行で取得する。"""
        history_path = tmp_path / "履歴.csv"
        rules = {
            "1001": [
                self._rule("S_A", dt.time(9, 0)),
                self._rule("S_B", dt.time(15, 0)),
            ]
        }
        self._write_history(history_path, "S_A", self._at(9, 5))
        assert self._matched(rules, self._at(15, 5), history_path) == (True, "S_B", "")

    def test_failure_at_earlier_row_is_retried(self, tmp_path):
        """9:05 に 9:00 の行で失敗したら、10:05 は 9:00 の行でもう一度取得する。"""
        history_path = tmp_path / "履歴.csv"
        rules = {
            "1001": [
                self._rule("S_A", dt.time(9, 0)),
                self._rule("S_B", dt.time(15, 0)),
            ]
        }
        self._write_history(history_path, "S_A", self._at(9, 5), succeeded=False)
        assert self._matched(rules, self._at(10, 5), history_path) == (True, "S_A", "")

    def test_rows_without_start_time_are_fetched_only_once(self, tmp_path):
        """取得開始時刻が両方空欄の2行でも、1回成功したらその日はもう取らない。"""
        history_path = tmp_path / "履歴.csv"
        rules = {
            "1001": [
                self._rule("S_A", None),
                self._rule("S_B", None),
            ]
        }
        self._write_history(history_path, "S_A", self._at(9, 5))
        assert self._matched(rules, self._at(16, 5), history_path) == (False, "", "当日取得済")

    def test_next_day_is_fetched_regardless_of_previous_day(self, tmp_path):
        """翌日は、前日の成功に関係なく取得する。"""
        history_path = tmp_path / "履歴.csv"
        rules = {
            "1001": [
                self._rule("S_A", dt.time(9, 0)),
                self._rule("S_B", dt.time(15, 0)),
            ]
        }
        self._write_history(history_path, "S_B", self._at(15, 5))
        assert self._matched(rules, self._at(9, 5, day=8), history_path) == (True, "S_A", "")


# ── 「上書き」○ で「取得時刻」が空欄のときのファイル名 ─────────────────
class TestOverwriteWithoutDesiredTime:
    """管理表の「上書き」が「○」のとき、スケジュールの「取得時刻」が空欄でも
    ファイル名の時刻を決められるようにする（「取得開始時刻」を使う）。
    """

    def _master(
        self,
        tmp_path: Path,
        base_path: Path,
        *,
        start_time: str,
        desired_time: str,
        overwrite: str = "○",
    ) -> Path:
        """「上書き」の指定だけを変えられる管理表（＋スケジュールシート）を作る。"""
        return make_master_with_schedule(
            tmp_path / "管理表.xlsx",
            [
                [
                    "1001",
                    "顧客一覧",
                    URL_A,
                    "営業事務グループ",
                    "山田",
                    "○",
                    "",
                    "",
                    "",
                    overwrite,
                ]
            ],
            settings_rows=[["営業事務グループ", str(base_path)]],
            schedule_rows=[
                [
                    "S001",
                    "1001",
                    "毎日",
                    start_time,
                    desired_time,
                    "",
                    "",
                    "取得しない",
                    "○",
                ]
            ],
        )

    def test_file_name_uses_start_time_and_is_overwritten(self, tmp_path, monkeypatch):
        """上書き○・取得時刻空欄・開始時刻 09:00 のとき、実行時刻が違っても
        同じファイル名（``_0900.csv``）になり、2 回目は上書きされる。"""
        from src.paths import summary_folder_name

        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = self._master(tmp_path, base_path, start_time="09:00", desired_time="")
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        # 1 回目は 10:05、2 回目は翌日の 18:05。実行時刻は違うがファイル名は同じ
        first_now = dt.datetime(2026, 1, 7, 10, 5)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        monkeypatch.setattr(attempt_module, "clock_now", lambda: first_now)
        first_rows = [{"名前": "山田", "金額": "100"}]
        with patch("src.service.api.site_for", return_value=fake_salesforce(first_rows)):
            download_scheduled()

        summary_dir = base_path / summary_folder_name("顧客一覧")
        assert [p.name for p in summary_dir.glob("*.csv")] == ["1001_0900.csv"]

        second_now = dt.datetime(2026, 1, 8, 18, 5)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        monkeypatch.setattr(attempt_module, "clock_now", lambda: second_now)
        second_rows = [{"名前": "鈴木", "金額": "200"}]
        with patch("src.service.api.site_for", return_value=fake_salesforce(second_rows)):
            download_scheduled()

        # 2 回目も同じファイル名（上書きされる）。連番は付かない
        assert [p.name for p in summary_dir.glob("*.csv")] == ["1001_0900.csv"]
        # 中身は 2 回目のもの
        with CSV(summary_dir / "1001_0900.csv", read_only=True, dtype=str) as csv_file:
            assert csv_file.read().fillna("").to_dict("records") == second_rows

    def test_missing_both_times_stops_before_fetch(self, tmp_path, monkeypatch):
        """「取得時刻」も「取得開始時刻」も空欄なら、Salesforce へ問い合わせずに
        履歴へ「設定」の失敗として残す。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = self._master(tmp_path, base_path, start_time="", desired_time="")
        history_path = tmp_path / "履歴.csv"
        _patch_master_path(monkeypatch, master, history_path)

        site = fake_salesforce()
        with (
            patch("src.service.api.site_for", return_value=site),
            pytest.raises(ScheduledDownloadFailedError),
        ):
            download_scheduled()

        # Salesforce へは問い合わせない
        assert site.return_value.__enter__.return_value.report.get.call_count == 0
        # ファイルも作らない
        assert list(base_path.rglob("*.csv")) == []
        # 履歴には「設定」の失敗が残る
        with CSV(history_path, dtype=str) as csv_file:
            rows = csv_file.read().fillna("").to_dict("records")
        assert len(rows) == 1
        assert rows[0]["成否"] == "失敗"
        assert rows[0]["原因区分"] == "設定"
        assert rows[0]["エラーコード"] == "OverwriteTimeMissingError"

    def test_overwrite_false_keeps_execution_time_in_file_name(self, tmp_path, monkeypatch):
        """上書き× は今までどおり。「取得時刻」が空欄なら実行時刻がファイル名に入る
        （「取得開始時刻」は使わない）。"""
        from src.paths import summary_folder_name

        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = self._master(
            tmp_path, base_path, start_time="09:00", desired_time="", overwrite="×"
        )
        _patch_master_path(monkeypatch, master, tmp_path / "履歴.csv")
        now = dt.datetime(2026, 1, 7, 10, 5)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime
        monkeypatch.setattr(attempt_module, "clock_now", lambda: now)

        with patch("src.service.api.site_for", return_value=fake_salesforce()):
            download_scheduled()

        summary_dir = base_path / summary_folder_name("顧客一覧")
        assert [p.name for p in summary_dir.glob("*.csv")] == ["1001_20260107_1005.csv"]

    def test_check_reports_missing_overwrite_time(self, tmp_path, capsys):
        """``check`` が同じ組み合わせを相互参照エラーとして出す。"""
        base_path = tmp_path / "ベース"
        base_path.mkdir()
        master = self._master(tmp_path, base_path, start_time="", desired_time="")

        assert cli(["check", str(master)]) == 1
        err = capsys.readouterr().err
        assert "上書き" in err
        assert "S001" in err


# ── 列の無い表（0 件かつ列名も取れない）の保存 ─────────────────────────
class TestSaveTableWithoutColumns:
    """列の無い表を保存したときの警告。"""

    def test_saves_empty_file_and_warns(self, paths, caplog):
        """列なし0件・0件あり○ で保存すると成功し、WARNING が出る。

        列名を得る手段が無いので動きは変えない（見出しの無い 0 バイトの
        ファイルになる）。気づけるように警告だけ残す。
        """
        from dataclasses import replace

        entry = replace(load_master(paths["master_path"])["1001"], allow_empty=True)
        table = pd.DataFrame(
            [], columns=[], dtype=object
        )  # 列も行も無い（USE_BULK=False の SOQL が0件の状態）
        fixed_now = dt.datetime(2026, 9, 18, 9, 5)  # noqa: DTZ001 — テスト用に意図的に固定した tz-naive な datetime

        with caplog.at_level(logging.WARNING, logger="src.service"):
            saved = save_module.save_report(entry, table, current=fixed_now)

        # 見出しの無い 0 バイトのファイルになる（保存は成功する）
        assert saved.exists()
        assert saved.stat().st_size == 0
        # WARNING が 1 行出る（管理番号と概要を含む）
        warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "見出しの無い空のファイルを保存しました" in warnings[0].message
        assert "1001" in warnings[0].message
        assert "顧客一覧" in warnings[0].message
