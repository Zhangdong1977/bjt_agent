"""官方方案库的检查项表解析（doc/workspace/49-blind-check-web-scheme.md §三，任务 02 / 34）。

官方方案库 ``docs/blind_check_rules/rules_md/<省>.md`` 每个省一个文件，每条方案一个二级标题
（``## 08-1 河南省 关于……的通知``，开头是方案编号）；方案正文依次是元数据行（``- 核对：…``）、
「**录入说明**」、一张「分组 / 检测项 / 要求」表、``**招标原文**`` 与逐条引文（格式是硬约束，
见 ``sales/scripts/blind-rules/COLLECT_GUIDE.md`` §14）。检查项表不写「等级」列——官方方案的检查项不分等级，
一律按废标项计（装载口径见 ``blind_check_official_schemes``）；旧库的四列写法仍解析得出来，第四列原样给调用方判。
本模块只做**纯文本解析**（不 import 模型 / DB）：把每张表拆成一行行的检查项实例，供检测项目录的语料回归（tests/test_blind_check_value_normalizers.py）
与方案导入（``sales/scripts/blind-rules/validate_rules.py`` 等）使用。``**招标原文**`` 之后到下一个
二级标题之前的内容不解析。

「分组」是分组中文名；「检测项」是检测项目录里的中文名或别名，也可能是目录里没有的自拟名称——
都要再经 ``services/blind_check_catalog.build_label_index`` 对到 (group_key, item_key)，
对不上的由调用方处理（官方方案库登记在各省 ``sources/<省>.json`` 的 ``unmapped_items`` 里）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from pathlib import Path

# 表头：三列「分组 / 检测项 / 要求」是现行写法（不写等级）；带「等级」的四列是旧库的写法。
# 行按表头的列数解析——四列表里少一列的坏行不会被悄悄当成三列行
_HEADER3_RE = re.compile(r"^\|\s*分组\s*\|\s*检测项\s*\|\s*要求\s*\|\s*$")
# 一行三列；「要求」列允许为空
_ROW3_RE = re.compile(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]*?)\s*\|\s*$")
# 一行四列；「要求」列允许为空
_ROW4_RE = re.compile(r"^\|\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|\s*([^|]*?)\s*\|\s*([^|]+?)\s*\|\s*$")
_SEPARATOR_LINE = set("|- ")
# 二级标题开头的方案编号：<两位序号>-<子序号>，后面空格接标题
_SCHEME_ID_RE = re.compile(r"^([0-9]{2}-[0-9]+)\s+\S")


@dataclass(frozen=True)
class RuleItem:
    """检查项表里的一行：一个检测项在某个方案下的一次取值。"""

    group: str  # 「分组」列原文（页面设置 / 目录 / 标题 / 正文 / 段落 / 图表 / 内容检查 / 其他检查）
    label: str  # 「检测项」列原文（检测项目录里的中文名或别名；目录里没有的是自拟名称）
    value: str  # 「要求」列原文
    level: str  # 「等级」列原文；三列表里是空串（四列表的第四列只认「废标项」，由装载器与校验脚本判）


@dataclass(frozen=True)
class RuleTable:
    """一条方案的检查项表。"""

    province: str
    title: str  # 二级标题（``08-1 河南省 关于……的通知``）
    meta: str = ""  # 「- 核对：」那一行（来源类别、发布机关、文号、发布与施行日期、采集状态、原文出处…）
    note: str = ""  # 「**录入说明**」那一行
    items: tuple[RuleItem, ...] = ()
    # 表里没按表头的列数解析出来的行（三列表里出现四列、四列表里少一列……）；正常为空，不为空说明检查项表写坏了
    unparsed: tuple[str, ...] = ()

    @property
    def scheme_id(self) -> str:
        """二级标题开头的方案编号（``08-1``），与 ``sources/<省>.json`` 的 ``schemes[].id`` 对应；
        标题不是「编号 空格 标题」写法的返回空串。"""
        match = _SCHEME_ID_RE.match(self.title)
        return match.group(1) if match else ""


def parse_rules_markdown(text: str, province: str = "") -> list[RuleTable]:
    """把一个省的文件解析成若干条方案；第一个二级标题之前的内容（省名）不计。

    检查项表按表头定列数：``| 分组 | 检测项 | 要求 |`` 是三列（现行写法，不写等级），行按三列解析、``level`` 是空串；
    其余以 ``| 分组`` 开头的表头按旧库的四列写法解析，行必须四列齐全。
    """
    tables: list[RuleTable] = []
    in_table = False
    in_source = False
    row_re = _ROW4_RE
    for line in text.splitlines():
        if line.startswith("## "):
            tables.append(RuleTable(province=province, title=line[3:].strip()))
            in_table = in_source = False
            continue
        if not tables or in_source:
            continue
        if line.startswith("| 分组"):
            in_table = True
            row_re = _ROW3_RE if _HEADER3_RE.match(line) else _ROW4_RE
        elif in_table and line.startswith("|"):
            if set(line) <= _SEPARATOR_LINE:
                continue
            row = row_re.match(line)
            if row is None:
                tables[-1] = replace(tables[-1], unparsed=(*tables[-1].unparsed, line.strip()))
                continue
            cells = tuple(cell.strip() for cell in row.groups())
            group, label, value, level = (*cells, "") if len(cells) == 3 else cells
            tables[-1] = replace(tables[-1], items=(*tables[-1].items, RuleItem(group, label, value, level)))
        elif in_table or line.startswith("**招标原文**"):
            # 表后第一个非表格行就是表的结束；招标原文及其后的说明（到下一个二级标题为止）整段不再看
            in_table = False
            in_source = line.startswith("**招标原文**")
        elif line.startswith("- 核对"):
            tables[-1] = replace(tables[-1], meta=line)
        elif line.startswith("**录入说明**"):
            tables[-1] = replace(tables[-1], note=line)
    return tables


def load_rules_markdown(directory: Path) -> list[RuleTable]:
    """读一个目录下全部 ``*.md``（按文件名排序），省名取文件名。"""
    tables: list[RuleTable] = []
    for path in sorted(Path(directory).glob("*.md")):
        tables.extend(parse_rules_markdown(path.read_text(encoding="utf-8"), province=path.stem))
    return tables
