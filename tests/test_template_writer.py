"""``src/template_writer`` の雛形生成を検証する。

雛形と読み込みで列がズレないこと、`choices` 列にドロップダウンが付くこと、
フォントが Noto Sans JP に揃うこと、初期行は背景色なしで「Sheet」が残らないこと、
``create_combined_workbook`` で3シート＋記入方法シートが1ブックにまとまること、
``create_template`` / ``create_combined_workbook`` が既存シートを新列構成に
マイグレーションできることを確認する。
"""

from dataclasses import dataclass
from pathlib import Path

import pandas as pd
import pytest
from comken.exceptions import SheetNotFoundError
from comken.toolbox.excel import Excel
from openpyxl import load_workbook

import src.paths as _paths_module
from src.report_master import MasterRow, column
from src.sheets.group_settings import GroupSetting
from src.sheets.master import ReportEntry, load_master
from src.sheets.schedule import (
    SCHEDULE_SHEET_NAME,
    ScheduleRule,
    load_schedule,
)
from src.template_writer import (
    REPORT_ENTRY_GUIDE_INTRO,
    apply_schedule_dropdowns,
    create_combined_workbook,
    create_template,
)

SCHEDULE_HEADERS = [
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
SETTINGS_HEADERS = ["グループ", "ベースURL"]


# テストで使う「初期行」風データ。``ReportEntry`` / ``ScheduleRule`` / ``GroupSetting``
# を直接組み立てる。テンプレート生成は「空でもエラーにならない」ことが設計目的なので、
# ここで組み立てた値を `create_template` の ``rows`` に渡して検証する
def _sample_report_entries() -> list[ReportEntry]:
    return [
        ReportEntry(
            key="1001",
            group="営業本部",
            assignee="山田太郎",
            summary="顧客一覧",
            has_personal_info=True,
            url="https://example--sandbox.sandbox.my.salesforce.com/lightning/r/Report"
            "/00O5g00000ABCDE/view",
            enabled=False,
        ),
        ReportEntry(
            key="1002",
            group="営業本部",
            assignee="佐藤花子",
            summary="売上実績",
            has_personal_info=False,
            url="https://example--sandbox.sandbox.my.salesforce.com/lightning/r/Report"
            "/00O5g00000FGHIJ/view",
            enabled=False,
            allow_empty=True,
        ),
    ]


def _sample_schedule_rules() -> list[ScheduleRule]:
    return [
        ScheduleRule(
            schedule_key="S001",
            report_key="1001",
            frequency="毎日",
            holiday_policy="取得しない",
            enabled=True,
        ),
    ]


def _sample_group_settings() -> list[GroupSetting]:
    return [GroupSetting(group="営業本部", base_path=Path(r"\\server\share\営業本部"))]


# ── 1クラス分の雛形 ─────────────────────────────────────────────────────


class TestCreateTemplateReportEntry:
    """`ReportEntry` の雛形が読み込みと往復できるか。"""

    def test_generated_template_can_be_loaded(self, tmp_path):
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        entries = load_master(path)
        assert list(entries) == ["1001", "1002"]

    def test_headers_are_written_in_declaration_order(self, tmp_path):
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry)
        sheet = load_workbook(path)["PY_管理表"]
        headers = [cell.value for cell in sheet[1]]
        # ReportEntry の宣言順。「グループ」「担当者」は ID の直後に置く
        # （参照時にすぐ辿れるよう）。「担当者」「概要」は記録用で出力パスに
        # 使わないので宣言順はこのまま。「個人情報」は「概要」の直後に置く
        # （=人が見て分かりやすい位置）。「上書き」は「0件あり」「2000件超」
        # 「SOQL」と同じ書き方で最後尾に追加（既定 `×`、見出しごと無い既存管理表も
        # `×` として読める列）。「RPA使用」「集計形式」は「SOQL」の直後に置く
        # （=取得経路に関わる列の近く。記録用で、挙動は変わらない）
        assert headers == [
            "ID",
            "グループ",
            "担当者",
            "概要",
            "個人情報",
            "Salesforce URL",
            "有効",
            "0件あり",
            "2000件超",
            "SOQL",
            "RPA使用",
            "集計形式",
            "上書き",
        ]

    def test_initial_rows_point_at_different_reports(self, tmp_path):
        """雛形に入れた初期行が同じレポートを指していると、check が重複として報告してしまう。

        雛形を「そのまま使う」ことを想定しているので、テストデータ側でも
        別レポートを指すようにする。
        """
        from src.sheets.master import shared_report_ids

        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        entries = load_master(path)
        assert shared_report_ids(entries) == {}

    def test_guide_sheet_is_included_with_intro(self, tmp_path):
        """非エンジニアが1枚で分かるよう、記入方法のシートを付け、先頭に案内を置く。"""
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        wb = load_workbook(path)
        assert "記入方法" in wb.sheetnames
        guide_text = "\n".join(str(c.value) for row in wb["記入方法"].iter_rows() for c in row)
        assert REPORT_ENTRY_GUIDE_INTRO in guide_text

    def test_choice_columns_get_dropdown(self, tmp_path):
        """`choices` のある列には Excel のドロップダウン（入力規則）が付く。"""
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        ws = load_workbook(path)["PY_管理表"]
        ranges = sorted(str(v.sqref) for v in ws.data_validations.dataValidation)
        # ReportEntry の `choices` 列は「個人情報」「有効」「0件あり」「2000件超」
        # 「SOQL」「RPA使用」「集計形式」「上書き」の 8 つ。宣言順は ID/グループ/
        # 担当者/概要/個人情報/Salesforce URL/有効/0件あり/2000件超/SOQL/
        # RPA使用/集計形式/上書き の 13 列で、`choices` 付きは 5, 7〜13 列目なので
        # ドロップダウンは E, G〜M 列に付く（Salesforce URL=6 列目には付かない）。
        # 最下行は _FIRST_DATA_ROW(2) + 例(2) - 1 + _DATA_VALIDATION_ROWS(1000) = 1003
        assert "E2:E1003" in ranges  # 個人情報
        assert "G2:G1003" in ranges  # 有効
        assert "H2:H1003" in ranges  # 0件あり
        assert "I2:I1003" in ranges  # 2000件超
        assert "J2:J1003" in ranges  # SOQL
        assert "K2:K1003" in ranges  # RPA使用
        assert "L2:L1003" in ranges  # 集計形式
        assert "M2:M1003" in ranges  # 上書き

    def test_new_record_columns_get_dropdown(self, tmp_path):
        """「RPA使用」「集計形式」のドロップダウンの中身。

        「RPA使用」は「○」「×」、「集計形式」は「サマリー」「マトリックス」「無し」。
        """
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        ws = load_workbook(path)["PY_管理表"]
        formulas = {str(v.sqref): v.formula1 for v in ws.data_validations.dataValidation}
        assert formulas["K2:K1003"] == '"○,×"'  # RPA使用
        assert formulas["L2:L1003"] == '"サマリー,マトリックス,無し"'  # 集計形式

    def test_unknown_mark_is_in_dropdown_of_two_columns(self, tmp_path):
        """「0件あり」「2000件超」のドロップダウンに「不明」が入る。

        「×」と同じ扱い（False）で動くので、**選べるようにしておく**必要がある。
        """
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        ws = load_workbook(path)["PY_管理表"]
        formulas = {str(v.sqref): v.formula1 for v in ws.data_validations.dataValidation}
        assert formulas["H2:H1003"] == '"○,×,不明"'  # 0件あり
        assert formulas["I2:I1003"] == '"○,×,不明"'  # 2000件超
        # 他の bool 列は「○」「×」のまま（「不明」を許さない）
        assert formulas["G2:G1003"] == '"○,×"'  # 有効
        assert formulas["J2:J1003"] == '"○,×"'  # SOQL

    def test_guide_sheet_explains_unknown_mark(self, tmp_path):
        """「記入方法」シートに「不明」の意味（× と同じに動く）が出る。"""
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        wb = load_workbook(path)
        text = "\n".join(str(c.value) for row in wb["記入方法"].iter_rows() for c in row)
        assert "不明" in text
        assert "「×」と同じに動きます" in text

    def test_guide_sheet_explains_new_record_columns(self, tmp_path):
        """「記入方法」シートに「RPA使用」「集計形式」の書き方が載る。"""
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        wb = load_workbook(path)
        text = "\n".join(str(c.value) for row in wb["記入方法"].iter_rows() for c in row)
        assert "RPA使用" in text
        assert "RPA でも使っているなら「○」" in text
        assert "集計形式" in text
        assert "「サマリー」「マトリックス」「無し」のいずれか" in text

    def test_initial_rows_have_no_fill(self, tmp_path):
        """初期行は「本物の行」なので、記入例特有の薄い背景色は付かない。

        旧仕様では ``_EXAMPLE_FILL`` で塗りつぶしていたが、初期行は**そのまま
        業務データとして読まれる**ことが想定なので、白背景のままで出す。
        """
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        ws = load_workbook(path)["PY_管理表"]
        # 初期行（=2 行目, 3 行目）は白背景。``_is_example_fill`` が ``False``
        # を返すことを確認する
        for row_number in (2, 3):
            cell = ws.cell(row=row_number, column=1)
            assert not _is_example_fill(cell), f"行 {row_number} に背景色が残っている"

    def test_group_column_dropdown_skipped_when_settings_sheet_missing(self, tmp_path):
        """設定シートが無いブック（管理表の単独雛形）では「グループ」列のドロップダウンは
        付かず、処理も例外で止まらない。"""
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        ws = load_workbook(path)["PY_管理表"]
        ranges = {str(v.sqref) for v in ws.data_validations.dataValidation}
        # 「グループ」列は B 列。設定シートが無いので B 列向けのドロップダウンは付かない
        assert "B2:B1003" not in ranges
        # 既存の `choices` 列には引き続きドロップダウンが付く（回帰確認）
        assert "E2:E1003" in ranges

    def test_template_font_is_noto_sans_jp(self, tmp_path):
        """雛形（表シート・記入方法シートとも）のフォントが Noto Sans JP。"""
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        wb = load_workbook(path)
        assert wb["PY_管理表"]["A1"].font.name == "Noto Sans JP"
        for row in wb["記入方法"].iter_rows(min_row=1, max_row=10):
            for cell in row:
                assert cell.font.name == "Noto Sans JP"

    def test_create_template_does_not_leave_default_sheet(self, tmp_path):
        """openpyxl が自動で作る「Sheet」が雛形に残らないこと。"""
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry)
        assert "Sheet" not in load_workbook(path).sheetnames

    def test_table_is_created_in_template(self, tmp_path):
        """Excel のテーブルにしておくと、行を足すのが楽になる。"""
        path = create_template(tmp_path / "管理表.xlsx", ReportEntry, _sample_report_entries())
        assert "PY_T_ReportEntry" in load_workbook(path)["PY_管理表"].tables


class TestCreateTemplateGroupSetting:
    """`GroupSetting` の雛形がそのまま読み込めるか。"""

    def test_generated_template_can_be_loaded(self, tmp_path):
        path = create_template(tmp_path / "設定.xlsx", GroupSetting, _sample_group_settings())
        rows = GroupSetting.load(path)
        assert len(rows) == 1
        assert rows[0].group == "営業本部"
        assert rows[0].base_path == Path(r"\\server\share\営業本部")

    def test_unique_group_constraint_is_preserved(self, tmp_path):
        """`unique=True` の列が読み込み側の検証で生きている（同じ値の重複を弾ける）。"""
        from src.exceptions import MasterDuplicateValueError

        path = create_template(
            tmp_path / "設定.xlsx",
            GroupSetting,
            [
                GroupSetting(group="営業本部", base_path=Path(r"\\server\share\営業本部")),
                GroupSetting(group="営業本部", base_path=Path(r"\\server\share\営業本部B")),
            ],
        )
        with pytest.raises(MasterDuplicateValueError):
            GroupSetting.load(path)


class TestCreateTemplateScheduleRule:
    """`ScheduleRule` の雛形がそのまま読み込めるか。"""

    def test_generated_template_can_be_loaded(self, tmp_path):
        path = create_template(
            tmp_path / "スケジュール.xlsx", ScheduleRule, _sample_schedule_rules()
        )
        rules = ScheduleRule.load(path)
        assert [r.schedule_key for r in rules] == ["S001"]
        assert rules[0].report_key == "1001"
        assert rules[0].enabled is True

    def test_choice_columns_get_dropdown(self, tmp_path):
        """`choices` 列（「取得頻度」「曜日」「祝日対応」「有効」）だけにドロップダウンが付く。"""
        path = create_template(
            tmp_path / "スケジュール.xlsx", ScheduleRule, _sample_schedule_rules()
        )
        ws = load_workbook(path)[SCHEDULE_SHEET_NAME]
        ranges = sorted(str(v.sqref) for v in ws.data_validations.dataValidation)
        # 取得頻度=C列, 曜日=F列, 祝日対応=H列, 有効=I列
        assert "C2:C1002" in ranges
        assert "F2:F1002" in ranges  # 曜日（choices 宣言で自動付与）
        assert "H2:H1002" in ranges
        assert "I2:I1002" in ranges
        # 「取得開始時刻」「取得時刻」「日付」は自由記述のため対象外
        assert "D2:D1002" not in ranges
        assert "E2:E1002" not in ranges
        assert "G2:G1002" not in ranges


# ── スケジュール シートへのドロップダウン後付け ────────────────────────────────


def _make_schedule_book(path: Path, rows: list[list]) -> Path:
    """「スケジュール」シートだけ持つ既存ブックを作る。"""
    table_rows = [dict(zip(SCHEDULE_HEADERS, row, strict=True)) for row in rows]
    with Excel(path) as book:
        book.create_sheet(SCHEDULE_SHEET_NAME).create_table(
            "PY_T_スケジュール", pd.DataFrame(table_rows, columns=SCHEDULE_HEADERS, dtype=object)
        )
    return path


class TestApplyScheduleDropdowns:
    # `SCHEDULE_SHEET_NAME` は Excel 上の実名（`PY_` 付き）。comken は接頭辞を
    # 補わないので、そのまま load する
    _SCHEDULE = SCHEDULE_SHEET_NAME

    def test_adds_dropdown_to_choice_columns(self, tmp_path):
        path = _make_schedule_book(
            tmp_path / "スケジュール.xlsx",
            [["S001", "1001", "毎日", "10:00", "", "", "", "取得しない", "○"]],
        )
        apply_schedule_dropdowns(path)
        ws = load_workbook(path)[self._SCHEDULE]
        ranges = {str(v.sqref): v.formula1 for v in ws.data_validations.dataValidation}
        # choices は `ScheduleRule.column_specs()` の宣言順
        # （取得頻度 / 曜日 / 祝日対応 / 有効）
        assert ranges["C2:C1001"] == '"毎日,毎週,毎月,毎営業日"'
        assert ranges["F2:F1001"] == '"月,火,水,木,金,土,日"'
        assert ranges["H2:H1001"] == '"取得しない,取得する,1営業日前,1営業日後"'
        assert ranges["I2:I1001"] == '"○,×"'

    def test_does_not_overwrite_other_data(self, tmp_path):
        """ドロップダウンだけ後付けで、見出し・既存行はそのまま。"""
        path = _make_schedule_book(
            tmp_path / "スケジュール.xlsx",
            [
                ["S001", "1001", "毎日", "10:00", "", "", "", "取得しない", "○"],
                ["S002", "1002", "毎週", "09:00", "", "月", "", "取得しない", "○"],
            ],
        )
        apply_schedule_dropdowns(path)
        rules = ScheduleRule.load(path)
        assert [r.schedule_key for r in rules] == ["S001", "S002"]
        assert rules[1].weekday == 0

    def test_missing_schedule_sheet_raises(self, tmp_path):
        """「スケジュール」シートが無いブックでは SheetNotFoundError。"""
        with Excel(tmp_path / "no_sched.xlsx") as book:
            book.create_sheet("PY_別のシート").create_table(
                "PY_T_別のシート", pd.DataFrame([], columns=["列"], dtype=object)
            )
        with pytest.raises(SheetNotFoundError):
            apply_schedule_dropdowns(tmp_path / "no_sched.xlsx")

    def test_missing_file_raises(self, tmp_path):
        from comken.exceptions import ComkenFileNotFoundError

        with pytest.raises(ComkenFileNotFoundError):
            apply_schedule_dropdowns(tmp_path / "無い.xlsx")

    def test_conditional_formatting_highlights_contradicting_cells(self, tmp_path):
        """「取得頻度」と矛盾する「曜日」「日付」セルを赤く塗る条件付き書式が付く。

        列文字は ``ScheduleRule.column_specs()`` から動的に解決されている
        （固定文字列にしないことで列順変更に追従する）ことを、ルール本体に
        ``$C`` / ``$F`` / ``$G`` が現れるかで確認する。
        """
        path = _make_schedule_book(
            tmp_path / "スケジュール.xlsx",
            [["S001", "1001", "毎日", "10:00", "", "", "", "取得しない", "○"]],
        )
        apply_schedule_dropdowns(path)
        wb = load_workbook(path)
        ws = wb[self._SCHEDULE]

        # ``ConditionalFormattingList`` を ``{範囲文字列: [数式, ...]}`` に変換。
        # 公開イテレータで ``(cf, rules)`` を回せば、``_cf_rules``（非公開）に
        # 頼らず同じ検証ができる
        rules_by_range: dict[str, list[str]] = {}
        for cf in ws.conditional_formatting:
            rules_by_range[str(cf.sqref)] = [str(rule.formula[0]) for rule in cf.rules]

        # 「曜日」列 (F) と「日付」列 (G) に書式が付く
        assert "F2:F1001" in rules_by_range, rules_by_range
        assert "G2:G1001" in rules_by_range, rules_by_range

        # 曜日セルのルール: 「毎週」なのに空、または「毎週」以外で埋まっている
        weekday_formulas = rules_by_range["F2:F1001"]
        assert any('AND($C2="毎週",$F2="")' in formula for formula in weekday_formulas), (
            weekday_formulas
        )
        assert any('AND($C2<>"",$C2<>"毎週",$F2<>"")' in formula for formula in weekday_formulas), (
            weekday_formulas
        )

        # 日付セルのルール: 「毎月」なのに空、または「毎月」以外で埋まっている
        day_formulas = rules_by_range["G2:G1001"]
        assert any('AND($C2="毎月",$G2="")' in formula for formula in day_formulas), day_formulas
        assert any('AND($C2<>"",$C2<>"毎月",$G2<>"")' in formula for formula in day_formulas), (
            day_formulas
        )

        # 条件付き書式が「取得頻度」列 ($C) と自列を参照している（列文字がズレていない）
        for formula in weekday_formulas + day_formulas:
            assert "$C2" in formula, f"「取得頻度」列を参照していない: {formula}"
            assert "$F2" in formula or "$G2" in formula, f"自列を参照していない: {formula}"


# ── 3シートまとめて 1 ブック ──────────────────────────────────────────────────


@pytest.fixture
def paths(tmp_path, monkeypatch):
    """管理表・履歴の共有定数を tmp_path に差し替える（load_* 系を使うため）。

    履歴パスは comken 側 (``comken.services.salesforce_downloader.paths.HISTORY_PATH``)
    に集約されたので、文字列経由で patch する。
    """
    master = tmp_path / "レポート管理表.xlsx"
    history = tmp_path / "ダウンロード履歴.csv"
    monkeypatch.setattr(_paths_module, "MASTER_PATH", master)
    monkeypatch.setattr("comken.services.salesforce_downloader.paths.HISTORY_PATH", history)
    return master, history


def _with_initial_rows(
    monkeypatch,
    *,
    reports: list[ReportEntry] | None = None,
    schedules: list[ScheduleRule] | None = None,
    settings: list[GroupSetting] | None = None,
) -> None:
    """``src.initial_rows`` の3リストをテスト用に差し替える。

    初期行を空にしたいケースと、特定の値を入れたいケースを1か所で切り替える。
    """
    monkeypatch.setattr("src.initial_rows.REPORT_ENTRIES", list(reports or []))
    monkeypatch.setattr("src.initial_rows.SCHEDULE_RULES", list(schedules or []))
    monkeypatch.setattr("src.initial_rows.GROUP_SETTINGS", list(settings or []))


class TestCreateCombinedWorkbook:
    def test_creates_three_data_sheets(self, tmp_path, monkeypatch):
        _with_initial_rows(monkeypatch)
        path = create_combined_workbook(tmp_path / "レポート管理表.xlsx")
        wb = load_workbook(path)
        assert ReportEntry.SHEET_NAME in wb.sheetnames
        assert ScheduleRule.SHEET_NAME in wb.sheetnames
        assert GroupSetting.SHEET_NAME in wb.sheetnames

    def test_load_master_reads_report_entries(self, paths, monkeypatch):
        _with_initial_rows(monkeypatch, reports=_sample_report_entries())
        master_path, _ = paths
        create_combined_workbook(master_path)
        entries = load_master(master_path)
        assert list(entries) == ["1001", "1002"]

    def test_load_schedule_reads_schedule_rules(self, paths, monkeypatch):
        _with_initial_rows(monkeypatch, schedules=_sample_schedule_rules())
        master_path, _ = paths
        create_combined_workbook(master_path)
        rules = load_schedule(master_path)
        assert [r.schedule_key for r in rules] == ["S001"]

    def test_load_group_settings_reads_settings(self, paths, monkeypatch):
        _with_initial_rows(monkeypatch, settings=_sample_group_settings())
        from src.sheets.group_settings import load_group_settings

        master_path, _ = paths
        create_combined_workbook(master_path)
        # 「設定」シートは GroupSetting.load() 経由でも読める
        settings = {s.group: s.base_path for s in GroupSetting.load(master_path)}
        assert settings == {"営業本部": Path(r"\\server\share\営業本部")}
        # load_group_settings() は MASTER_PATH 経由でも同じ結果を返す
        assert load_group_settings(master_path) == settings

    def test_combined_guide_sheet_includes_all_classes(self, tmp_path, monkeypatch):
        """3クラスぶんの列説明が 1 つの「記入方法」シートに並ぶ。"""
        _with_initial_rows(monkeypatch)
        path = create_combined_workbook(tmp_path / "レポート管理表.xlsx")
        wb = load_workbook(path)
        assert "記入方法" in wb.sheetnames
        text = "\n".join(str(c.value) for row in wb["記入方法"].iter_rows() for c in row)
        # 先頭の案内（旧 ReportEntry.GUIDE_INTRO 相当）
        assert REPORT_ENTRY_GUIDE_INTRO in text
        # 3クラス全部の列名が出る
        for header in ReportEntry.headers() + ScheduleRule.headers() + GroupSetting.headers():
            assert header in text, f"「{header}」が記入方法シートに出ていない"

    def test_each_data_sheet_has_choices_dropdown(self, tmp_path, monkeypatch):
        _with_initial_rows(
            monkeypatch,
            reports=_sample_report_entries(),
            schedules=_sample_schedule_rules(),
        )
        path = create_combined_workbook(tmp_path / "レポート管理表.xlsx")
        wb = load_workbook(path)
        report_ws = wb[ReportEntry.SHEET_NAME]
        report_ranges = sorted(str(v.sqref) for v in report_ws.data_validations.dataValidation)
        # `choices` 列は「個人情報」「有効」「0件あり」「2000件超」「SOQL」「RPA使用」
        # 「集計形式」「上書き」の 8 つ。 列宣言順は ID/グループ/担当者/概要/個人情報/
        # Salesforce URL/有効/0件あり/2000件超/SOQL/RPA使用/集計形式/上書き なので
        # ドロップダウンは E, G〜M 列に付く（Salesforce URL=6 列目には付かない）。
        # 最終行は 2 + 2 - 1 + 1000 = 1003
        assert "E2:E1003" in report_ranges  # 個人情報
        assert "G2:G1003" in report_ranges  # 有効
        assert "H2:H1003" in report_ranges  # 0件あり
        assert "I2:I1003" in report_ranges  # 2000件超
        assert "J2:J1003" in report_ranges  # SOQL
        assert "K2:K1003" in report_ranges  # RPA使用
        assert "L2:L1003" in report_ranges  # 集計形式
        assert "M2:M1003" in report_ranges  # 上書き
        schedule_ws = wb[ScheduleRule.SHEET_NAME]
        schedule_ranges = sorted(str(v.sqref) for v in schedule_ws.data_validations.dataValidation)
        # スケジュール: 列宣言順は スケジュールキー/レポートキー/取得頻度/取得開始時刻/
        # 取得時刻/曜日/日付/祝日対応/有効。`choices` 列は 取得頻度(C) /
        # 曜日(F) / 祝日対応(H) / 有効(I) の 4 つ。最終行は 2 + 1 - 1 + 1000 = 1002
        assert "C2:C1002" in schedule_ranges  # 取得頻度
        assert "F2:F1002" in schedule_ranges  # 曜日
        assert "H2:H1002" in schedule_ranges  # 祝日対応
        assert "I2:I1002" in schedule_ranges  # 有効
        # GroupSetting には choices 列が無い
        settings_ws = wb[GroupSetting.SHEET_NAME]
        assert list(settings_ws.data_validations.dataValidation) == []

    def test_report_group_column_dropdown_references_settings(self, tmp_path, monkeypatch):
        """管理表シートの「グループ」列に、設定シートの「グループ」列を参照する
        リスト型入力規則が付く（formula1 が ``'PY_設定'!$A$2:$A$1002``）。

        初期行でレポートを入れると「グループ」列のドロップダウン最終行が伸びる
        （行追加に備えて 1000 行ぶんの余裕＝初期行 N 件のとき 2 + N - 1 + 1000 行目まで）。
        ここではレポートが 0 件なので最終行は 1001。
        """
        _with_initial_rows(monkeypatch, settings=_sample_group_settings())
        path = create_combined_workbook(tmp_path / "レポート管理表.xlsx")
        wb = load_workbook(path)
        ws = wb[ReportEntry.SHEET_NAME]
        validations = {str(v.sqref): v for v in ws.data_validations.dataValidation}
        # 「グループ」列は B 列（宣言順で ID の次）
        assert "B2:B1001" in validations, sorted(validations)
        v = validations["B2:B1001"]
        assert v.type == "list"
        # 設定シートの実シート名（`PY_設定`）+ 「グループ」列（A 列）のデータ範囲
        # 最終行は _FIRST_DATA_ROW(2) + _DATA_VALIDATION_ROWS(1000) = 1002（将来の
        # 行追加ぶんまで含める）
        assert v.formula1 == "'PY_設定'!$A$2:$A$1002"
        # 候補以外は入力できない（エラー表示=stop）
        assert v.errorTitle == "書き方が違います"
        assert v.showErrorMessage is True
        assert "設定シート" in (v.error or "")
        assert v.showInputMessage is True
        assert "設定シート" in (v.prompt or "")
        # スケジュール・設定シートにはグループ列ドロップダウンは付かない
        schedule_ws = wb[ScheduleRule.SHEET_NAME]
        assert all("B2" not in str(v.sqref) for v in schedule_ws.data_validations.dataValidation)
        settings_ws = wb[GroupSetting.SHEET_NAME]
        assert list(settings_ws.data_validations.dataValidation) == []

    def test_report_group_column_dropdown_extends_when_initial_rows_exist(
        self, tmp_path, monkeypatch
    ):
        """初期行が入ると「グループ」列のドロップダウン最終行も伸びる。"""
        _with_initial_rows(
            monkeypatch,
            reports=_sample_report_entries(),
            settings=_sample_group_settings(),
        )
        path = create_combined_workbook(tmp_path / "レポート管理表.xlsx")
        wb = load_workbook(path)
        ws = wb[ReportEntry.SHEET_NAME]
        validations = {str(v.sqref): v for v in ws.data_validations.dataValidation}
        # レポート 2 件 = 2 + 2 - 1 + 1000 = 1003
        assert "B2:B1003" in validations, sorted(validations)

    def test_report_group_column_dropdown_also_applied_via_create_template(self, tmp_path):
        """`create_combined_workbook` 以外の経路でも、設定シート付きブックの
        管理表なら「グループ」列に設定シート参照ドロップダウンが付く。"""
        # 設定シートだけ先に作ってあるブックに、続けて管理表の雛形を生成
        path = tmp_path / "管理表.xlsx"
        create_template(path, GroupSetting, _sample_group_settings())
        create_template(path, ReportEntry, _sample_report_entries())
        wb = load_workbook(path)
        ws = wb[ReportEntry.SHEET_NAME]
        validations = {str(v.sqref): v for v in ws.data_validations.dataValidation}
        assert "B2:B1003" in validations, sorted(validations)
        assert validations["B2:B1003"].formula1 == "'PY_設定'!$A$2:$A$1002"

    def test_does_not_leave_default_sheet(self, tmp_path, monkeypatch):
        _with_initial_rows(monkeypatch)
        path = create_combined_workbook(tmp_path / "レポート管理表.xlsx")
        assert "Sheet" not in load_workbook(path).sheetnames

    def test_font_is_noto_sans_jp_on_all_sheets(self, tmp_path, monkeypatch):
        _with_initial_rows(monkeypatch)
        path = create_combined_workbook(tmp_path / "レポート管理表.xlsx")
        wb = load_workbook(path)
        for sheet_name in (
            ReportEntry.SHEET_NAME,
            ScheduleRule.SHEET_NAME,
            GroupSetting.SHEET_NAME,
            "記入方法",
        ):
            sheet = wb[sheet_name]
            for row in sheet.iter_rows(min_row=1, max_row=5):
                for cell in row:
                    assert cell.font.name == "Noto Sans JP", (
                        f"{sheet_name} の {cell.coordinate} のフォントが Noto Sans JP ではない"
                    )

    def test_sheet_and_table_names_match_existing_workbooks(self, tmp_path, monkeypatch):
        """既存ブックとの互換のため実名を直書きする。

        シート名・テーブル名が違うと、公司にある既存の管理表ブックが読めなくなる。
        定数（``ReportEntry.SHEET_NAME`` など）で期待値を作ると定数の値を変えても
        テストが通ってしまうので、ここだけは文字列リテラルで実名を固定する。
        """
        _with_initial_rows(monkeypatch)
        path = create_combined_workbook(tmp_path / "レポート管理表.xlsx")
        wb = load_workbook(path)
        # テーブルを持つシートだけを集める（「記入方法」などテーブル無しは対象外）
        table_names = {
            sheet_name: list(wb[sheet_name].tables)
            for sheet_name in wb.sheetnames
            if wb[sheet_name].tables
        }
        # テーブルを持つシートはこの 3 つだけ（=余分なテーブルは無い）
        assert table_names == {
            "PY_管理表": ["PY_T_ReportEntry"],
            "PY_スケジュール": ["PY_T_ScheduleRule"],
            "PY_設定": ["PY_T_GroupSetting"],
        }


# ── 既存シートの自動マイグレーション ────────────────────────────────────────


def _is_example_fill(cell) -> bool:
    """薄い背景色（記入例マーク）が付いているか。

    旧仕様で使われていた背景色 (``D9D9D9``) を検出する。今は塗りつぶし無いのが
    正常なので、これが ``True`` になる行は想定外（残骸）。
    """
    fg = cell.fill.fgColor.value or cell.fill.fgColor.rgb
    return bool(fg and (fg.endswith("D9D9D9") or fg == "00D9D9D9" or fg == "FFD9D9D9"))


@dataclass(frozen=True, kw_only=True)
class _LegacyReportEntry(MasterRow):
    """列が6つしかない旧 ReportEntry。マイグレーションを誘発するテスト用。

    ``SHEET_NAME = "PY_管理表"`` で `ReportEntry` と同じシート名を共有させ、
    先にこのクラスで書いたブックを `ReportEntry` の `create_template()` に
    渡すことで「列が追加された」シナリオを再現する。
    """

    SHEET_NAME = "PY_管理表"
    TABLE_NAME = "PY_T__LegacyReportEntry"

    key: str = column("ID", unique=True, help="ID")
    group: str = column("グループ", help="group")
    assignee: str = column("担当者", help="assignee")
    summary: str = column("概要", help="summary")
    url: str = column("Salesforce URL", help="url")
    enabled: bool = column("有効", choices=("○", "×"), help="enabled")


class TestMigrateTemplate:
    """`create_template()` が既存シートを新列構成にマイグレーションできることを確認する。"""

    def test_creates_from_initial_rows_when_no_existing_file(self, tmp_path):
        """ファイル・シートが存在しない場合は ``rows`` で渡した初期行で新規作成される。"""
        path = tmp_path / "管理表.xlsx"
        create_template(
            path,
            ReportEntry,
            [
                ReportEntry(
                    key="1001",
                    group="営業本部",
                    assignee="山田",
                    summary="顧客一覧",
                    url="https://example/1001",
                    enabled=True,
                ),
            ],
        )
        wb = load_workbook(path)
        sheet = wb["PY_管理表"]
        assert sheet.cell(row=2, column=1).value == "1001"
        # 初期行は「データ」なので背景色は付かない（回帰確認）
        assert not _is_example_fill(sheet.cell(row=2, column=1))

    def test_migrates_existing_data_without_initial_rows(self, tmp_path):
        """既存シートにデータがある状態で create_template() を呼ぶと、
        SheetAlreadyExistsError にならず、データが保持された新列構成のシートになる。"""
        path = tmp_path / "管理表.xlsx"
        # 旧バージョン（6列）で先にブックを作る
        create_template(
            path,
            _LegacyReportEntry,
            [
                ReportEntry(
                    key="1001",
                    group="営業本部",
                    assignee="山田",
                    summary="顧客一覧",
                    url="https://example/1001",
                    enabled=True,
                ),
                ReportEntry(
                    key="1002",
                    group="営業本部",
                    assignee="佐藤",
                    summary="売上実績",
                    url="https://example/1002",
                    enabled=True,
                ),
            ],
        )
        # 新バージョン（9列）で同じパスに雛形生成。マイグレーションが走る
        create_template(path, ReportEntry)
        wb = load_workbook(path)
        sheet = wb["PY_管理表"]
        # ヘッダーは新しい宣言順
        headers = [cell.value for cell in sheet[1]]
        assert headers == ReportEntry.headers()
        # 既存データの実体は保持されている
        assert sheet.cell(row=2, column=1).value == "1001"
        assert sheet.cell(row=3, column=1).value == "1002"
        assert sheet.cell(row=2, column=2).value == "営業本部"
        assert sheet.cell(row=2, column=3).value == "山田"

    def test_unknown_mark_survives_migration(self, tmp_path):
        """既存管理表の「不明」は雛形再生成で消えない（False として読め続ける）。"""
        path = tmp_path / "管理表.xlsx"
        create_template(path, ReportEntry, _sample_report_entries())
        # 「0件あり」「2000件超」を「不明」に書き換える（手で直した状態）
        workbook = load_workbook(path)
        sheet = workbook["PY_管理表"]
        headers = [cell.value for cell in sheet[1]]
        for header in ("0件あり", "2000件超"):
            sheet.cell(row=2, column=headers.index(header) + 1, value="不明")
        workbook.save(path)
        workbook.close()

        create_template(path, ReportEntry)  # マイグレーション

        workbook = load_workbook(path)
        sheet = workbook["PY_管理表"]
        headers = [cell.value for cell in sheet[1]]
        for header in ("0件あり", "2000件超"):
            assert sheet.cell(row=2, column=headers.index(header) + 1).value == "不明"
        entry = load_master(path)["1001"]
        assert entry.allow_empty is False
        assert entry.exceeds_row_limit is False

    def test_added_columns_are_blank(self, tmp_path):
        """新列は空欄で追加される。"""
        path = tmp_path / "管理表.xlsx"
        create_template(
            path,
            _LegacyReportEntry,
            [
                ReportEntry(
                    key="1001",
                    group="営業本部",
                    assignee="山田",
                    summary="顧客一覧",
                    url="https://example/1001",
                    enabled=True,
                ),
            ],
        )
        create_template(path, ReportEntry)
        wb = load_workbook(path)
        sheet = wb["PY_管理表"]
        # 新列 (allow_empty, exceeds_row_limit, use_soql, uses_rpa, report_format) は
        # ヘッダーはあるが行は空欄
        headers = ReportEntry.headers()
        for header in ("0件あり", "2000件超", "SOQL", "RPA使用", "集計形式"):
            assert header in headers
        for header in ("0件あり", "2000件超", "SOQL", "RPA使用", "集計形式"):
            col_idx = headers.index(header) + 1
            assert sheet.cell(row=2, column=col_idx).value in (None, ""), (
                f"新列 {header} が空欄になっていない: {sheet.cell(row=2, column=col_idx).value!r}"
            )

    def test_removed_columns_are_dropped(self, tmp_path):
        """旧シートに余分な列がある場合は捨てられて、新シートには現れない。"""
        path = tmp_path / "管理表.xlsx"
        create_template(path, ReportEntry, _sample_report_entries())
        # 余分な列を追加して保存（手で列を足した想定）
        wb = load_workbook(path)
        sheet = wb["PY_管理表"]
        # 宣言された列（13 列）の後ろの 14 列目・15 列目にヘッダーと値を入れる
        sheet.cell(row=1, column=14, value="旧カラムA")
        sheet.cell(row=2, column=14, value="捨てられる値")
        sheet.cell(row=1, column=15, value="旧カラムB")
        sheet.cell(row=2, column=15, value="これも捨てる")
        wb.save(path)
        wb.close()

        create_template(path, ReportEntry)
        wb = load_workbook(path)
        sheet = wb["PY_管理表"]
        headers = [cell.value for cell in sheet[1]]
        # 余分な列は消えている
        assert "旧カラムA" not in headers
        assert "旧カラムB" not in headers
        assert len(headers) == len(ReportEntry.headers())
        # 既存行のキー列はそのまま
        assert sheet.cell(row=2, column=1).value == "1001"
        # 捨てられた列のセル位置は空欄
        assert sheet.cell(row=2, column=14).value in (None, "")
        assert sheet.cell(row=2, column=15).value in (None, "")

    def test_columns_in_declaration_order_after_migration(self, tmp_path):
        """マイグレーション後の列順は新しい宣言順になる（既存ファイルでの列順は問わない）。"""
        path = tmp_path / "管理表.xlsx"
        # わざと逆順で列を書いた古いシートを作る
        legacy_headers = ["有効", "Salesforce URL", "概要", "担当者", "グループ", "ID"]
        with Excel(path) as book:
            book.create_sheet("PY_管理表").create_table(
                "PY_T_管理表",
                pd.DataFrame(
                    [
                        dict(
                            zip(
                                legacy_headers,
                                ["○", "https://example/1001", "顧客", "山田", "営業", "1001"],
                                strict=True,
                            )
                        ),
                    ],
                    columns=legacy_headers,
                    dtype=object,
                ),
            )
        create_template(path, ReportEntry)
        wb = load_workbook(path)
        sheet = wb["PY_管理表"]
        headers = [cell.value for cell in sheet[1]]
        assert headers == ReportEntry.headers()
        # 値が列名と対応付け直されている（最初の列=ID に "1001"）
        assert sheet.cell(row=2, column=1).value == "1001"
        assert sheet.cell(row=2, column=2).value == "営業"
        # 新列構成で 7 列目が「有効」
        assert sheet.cell(row=2, column=6).value == "https://example/1001"
        assert sheet.cell(row=2, column=7).value == "○"

    def test_dropdowns_and_guide_sheet_applied_after_migration(self, tmp_path):
        """マイグレーション後もドロップダウン・「記入方法」シートが正しく適用される。"""
        path = tmp_path / "管理表.xlsx"
        create_template(
            path,
            _LegacyReportEntry,
            [
                ReportEntry(
                    key="1001",
                    group="営業本部",
                    assignee="山田",
                    summary="顧客一覧",
                    url="https://example/1001",
                    enabled=True,
                ),
                ReportEntry(
                    key="1002",
                    group="営業本部",
                    assignee="佐藤",
                    summary="売上",
                    url="https://example/1002",
                    enabled=True,
                ),
            ],
        )
        create_template(path, ReportEntry)
        wb = load_workbook(path)
        sheet = wb["PY_管理表"]
        ranges = sorted(str(v.sqref) for v in sheet.data_validations.dataValidation)
        # 新しい宣言順（E列=個人情報, G列=有効, H列=0件あり, I列=2000件超, J列=SOQL,
        # K列=RPA使用, L列=集計形式, M列=上書き）にドロップダウン。マイグレーション行=2 なので
        # 最終行は 2 + 2 - 1 + 1000 = 1003
        assert "E2:E1003" in ranges  # 個人情報
        assert "G2:G1003" in ranges  # 有効
        assert "H2:H1003" in ranges  # 0件あり
        assert "I2:I1003" in ranges  # 2000件超
        assert "J2:J1003" in ranges  # SOQL
        assert "K2:K1003" in ranges  # RPA使用
        assert "L2:L1003" in ranges  # 集計形式
        assert "M2:M1003" in ranges  # 上書き
        # 「記入方法」シートは新列構成で作り直されている
        assert "記入方法" in wb.sheetnames
        guide_text = "\n".join(str(c.value) for row in wb["記入方法"].iter_rows() for c in row)
        # 新列（allow_empty, exceeds_row_limit, use_soql, has_personal_info, overwrite,
        # uses_rpa, report_format の見出し）も記入方法シートに載る
        assert "0件あり" in guide_text
        assert "個人情報" in guide_text
        assert "2000件超" in guide_text
        assert "SOQL" in guide_text
        assert "RPA使用" in guide_text
        assert "集計形式" in guide_text
        assert "上書き" in guide_text

    def test_idempotent_when_columns_unchanged(self, tmp_path):
        """列構成が変わらない再呼び出しでは、データは保持されて背景色も付かない。"""
        path = tmp_path / "管理表.xlsx"
        create_template(path, _LegacyReportEntry, _sample_report_entries())
        # 同じクラスで 2 回目の create_template()。rows 渡しても既存データを上書きしないこと
        create_template(
            path,
            _LegacyReportEntry,
            [
                ReportEntry(
                    key="9999",
                    group="営業本部",
                    assignee="後発",
                    summary="上書きされない",
                    url="https://example/9999",
                    enabled=True,
                ),
            ],
        )
        wb = load_workbook(path)
        sheet = wb["PY_管理表"]
        # 既存（マイグレーション扱い）になった "1001" が残っている
        assert sheet.cell(row=2, column=1).value == "1001"
        # マイグレーション扱いで背景色は付かない
        assert not _is_example_fill(sheet.cell(row=2, column=1))

    def test_initial_rows_are_ignored_when_existing_file(self, tmp_path, monkeypatch):
        """既存ファイルがある場合は ``rows``（初期行）は無視され、マイグレーション優先。

        「記入例を動かすと既存データが壊れる」を防ぐため、新しい機能でも
        同じ方針を採る。
        """
        _with_initial_rows(
            monkeypatch,
            reports=[
                ReportEntry(
                    key="INITIAL",
                    group="営業本部",
                    assignee="初期",
                    summary="これは無視される",
                    url="https://example/initial",
                    enabled=False,
                ),
            ],
        )
        path = tmp_path / "管理表.xlsx"
        # 先にマイグレーション用の既存ファイルを作る
        legacy_headers = ["有効", "Salesforce URL", "概要", "担当者", "グループ", "ID"]
        with Excel(path) as book:
            book.create_sheet("PY_管理表").create_table(
                "PY_T_管理表",
                pd.DataFrame(
                    [
                        dict(
                            zip(
                                legacy_headers,
                                ["○", "https://example/9999", "既存", "誰か", "営業", "9999"],
                                strict=True,
                            )
                        ),
                    ],
                    columns=legacy_headers,
                    dtype=object,
                ),
            )
        create_combined_workbook(path)
        wb = load_workbook(path)
        sheet = wb["PY_管理表"]
        # 既存の "9999" が残っており、初期行の "INITIAL" は入っていない
        assert sheet.cell(row=2, column=1).value == "9999"
        assert sheet.cell(row=2, column=1).value != "INITIAL"


class TestMigrateCombinedWorkbook:
    """`create_combined_workbook()` でも 3シート単位でマイグレーションが効くことを確認する。"""

    def test_migrates_only_existing_sheets(self, tmp_path, monkeypatch):
        """3シートのうち一部だけ既存データがあるケースでも、混在して扱える。

        このテストではスケジュール・設定に**初期行**を入れ、管理表だけ
        既存ファイルで先に作る。「管理表はマイグレーション」「スケジュール・設定
        は初期行から作成」の混在を確認する。
        """
        path = tmp_path / "レポート管理表.xlsx"
        # 管理表シートだけ先に作っておく（実データ入り、初期行は渡さない）
        create_template(path, ReportEntry, _sample_report_entries())
        # スケジュール・設定に初期行を入れて、結合ブックを実行
        _with_initial_rows(
            monkeypatch,
            schedules=_sample_schedule_rules(),
            settings=_sample_group_settings(),
        )
        create_combined_workbook(path)
        wb = load_workbook(path)
        assert ReportEntry.SHEET_NAME in wb.sheetnames
        assert ScheduleRule.SHEET_NAME in wb.sheetnames
        assert GroupSetting.SHEET_NAME in wb.sheetnames
        # 管理表の実データは保持
        report_sheet = wb[ReportEntry.SHEET_NAME]
        assert report_sheet.cell(row=2, column=1).value == "1001"
        # スケジュール・設定は初期行から作られた
        schedule_sheet = wb[ScheduleRule.SHEET_NAME]
        assert schedule_sheet.cell(row=2, column=1).value == "S001"
        settings_sheet = wb[GroupSetting.SHEET_NAME]
        assert settings_sheet.cell(row=2, column=1).value == "営業本部"
        # どの行も背景色は付かない（初期行もマイグレーション行も「データ」）
        for sheet in (report_sheet, schedule_sheet, settings_sheet):
            assert not _is_example_fill(sheet.cell(row=2, column=1)), (
                f"{sheet.title} のデータ行に背景色が残っている"
            )

    def test_migrates_all_three_sheets_when_present(self, tmp_path):
        """3シート全てが既存の場合、すべてマイグレーションされる（背景色は付かない）。"""
        path = tmp_path / "レポート管理表.xlsx"
        # 3シート分の既存ブックを作る
        report_headers = ReportEntry.headers()
        schedule_headers = ScheduleRule.headers()
        settings_headers = GroupSetting.headers()
        with Excel(path) as book:
            book.create_sheet(ReportEntry.SHEET_NAME).create_table(
                ReportEntry.TABLE_NAME,
                pd.DataFrame(
                    [dict.fromkeys(report_headers, "") | {"ID": "1001"}],
                    columns=report_headers,
                    dtype=object,
                ),
            )
            book.create_sheet(ScheduleRule.SHEET_NAME).create_table(
                ScheduleRule.TABLE_NAME,
                pd.DataFrame(
                    [dict.fromkeys(schedule_headers, "") | {"スケジュールキー": "S001"}],
                    columns=schedule_headers,
                    dtype=object,
                ),
            )
            book.create_sheet(GroupSetting.SHEET_NAME).create_table(
                GroupSetting.TABLE_NAME,
                pd.DataFrame(
                    [dict.fromkeys(settings_headers, "") | {"グループ": "営業本部"}],
                    columns=settings_headers,
                    dtype=object,
                ),
            )
        create_combined_workbook(path)
        wb = load_workbook(path)
        # 3シートとも実データが残る
        assert wb[ReportEntry.SHEET_NAME].cell(row=2, column=1).value == "1001"
        assert wb[ScheduleRule.SHEET_NAME].cell(row=2, column=1).value == "S001"
        assert wb[GroupSetting.SHEET_NAME].cell(row=2, column=1).value == "営業本部"
        # 全てマイグレーション扱いで背景色は付かない
        for sheet_name in (
            ReportEntry.SHEET_NAME,
            ScheduleRule.SHEET_NAME,
            GroupSetting.SHEET_NAME,
        ):
            assert not _is_example_fill(wb[sheet_name].cell(row=2, column=1)), (
                f"{sheet_name} のデータ行に背景色が残っている"
            )
        # 3クラス分の「記入方法」シートは1つにまとめ直されている
        assert wb["記入方法"]["A1"].value == REPORT_ENTRY_GUIDE_INTRO

    def test_creates_combined_with_empty_initial_rows(self, tmp_path, monkeypatch):
        """初期行が空でも雛形生成はエラーにならない（既定挙動）。"""
        _with_initial_rows(monkeypatch)
        path = tmp_path / "レポート管理表.xlsx"
        create_combined_workbook(path)
        wb = load_workbook(path)
        # 3シートとも見出しだけで作成され、データ行は無い
        for sheet_name in (
            ReportEntry.SHEET_NAME,
            ScheduleRule.SHEET_NAME,
            GroupSetting.SHEET_NAME,
        ):
            sheet = wb[sheet_name]
            assert sheet.cell(row=2, column=1).value in (None, ""), (
                f"{sheet_name} に初期行なしなのに 2 行目に値がある"
            )
