"""表格样式的条件格式按 OOXML 规范写在 ``w:tblStylePr`` 的 ``w:type`` 属性上（任务 17 发现文档模型读错属性名，PM 2026-12-18 修）。

以前文档模型只读 ``w:val``，真实文档里表格样式的首行底纹、隔行底纹、条件边框全被漏掉。纯单测。
"""

from __future__ import annotations

import pytest

from backend.services.blind_check_docx.loader import load_docx
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests.test_blind_check_docx_model import load

pytestmark = pytest.mark.unit

BAND = '<w:tblStylePr w:type="band1Horz"><w:tcPr><w:shd w:val="clear" w:color="auto" w:fill="BFBFBF"/></w:tcPr></w:tblStylePr>'
# 与夹具里的合成样式相同，只是条件格式改写成规范的 w:type，并加一条隔行底纹
SPEC_STYLES = (
    fx.SYNTHETIC_STYLES.replace('<w:tblStylePr w:val="firstCol">', BAND + '<w:tblStylePr w:val="firstCol">')
    .replace('<w:tblStylePr w:val="firstRow">', '<w:tblStylePr w:type="firstRow">')
    .replace('<w:tblStylePr w:val="firstCol">', '<w:tblStylePr w:type="firstCol">')
)


def _table_document(tmp_path, styles: str):
    rows = [
        fx.tr("".join(fx.tc(fx.text_run_p("格%d%d" % (row, col), "", '<w:pStyle w:val="TableCell"/>')) for col in range(3)))
        for row in range(3)
    ]
    builder = fx.PackageBuilder()
    builder.theme().styles(styles).document(fx.table(rows, '<w:tblStyle w:val="GridTable"/>', [2000, 2000, 2000]) + fx.SECT_A4)
    return load(builder, tmp_path).tables[0]


def test_conditional_formats_written_with_the_spec_attribute_are_applied(tmp_path):
    table = _table_document(tmp_path, SPEC_STYLES)

    assert table.cell_at(0, 0).paragraphs[0].runs[0].props.bold is True  # firstRow 的加粗
    assert table.cell_at(0, 0).shading.fill == "D9E2F3"  # firstCol 的底纹
    assert table.cell_at(1, 0).shading.fill == "BFBFBF"  # 隔行底纹：以前因为读 w:val 而漏掉
    assert table.cell_at(2, 2).shading is None


def test_the_old_attribute_name_is_still_accepted(tmp_path):
    """早先的夹具用 w:val 写条件类型：继续认，不破坏既有测试与数据。"""
    table = _table_document(tmp_path, fx.SYNTHETIC_STYLES)

    assert table.cell_at(0, 0).paragraphs[0].runs[0].props.bold is True
    assert table.cell_at(0, 0).shading.fill == "D9E2F3"
