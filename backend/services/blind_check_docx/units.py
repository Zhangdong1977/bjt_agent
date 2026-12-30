"""docx 各种量的单位换算（纯函数）。

WordprocessingML 与 DrawingML 各字段用的单位并不统一。模型字段一律保存**文件里的原始数值**、
在字段注释里写明单位，需要换算成磅 / 厘米时用这里的小函数；传 ``None`` 返回 ``None``，
方便直接套在可能缺省的字段上。

==========  ======  ============================  =========================================
单位        记法    定义                           典型字段
==========  ======  ============================  =========================================
twip（缇）  twip    1/20 磅 = 1/1440 英寸           页边距、缩进、段前段后、固定行距、制表位
半磅        hp      1/2 磅                         字号 w:sz / w:szCs、字符升降 w:position
八分之一磅  ept     1/8 磅                         边框线宽（w:bdr / w:pBdr / w:tblBorders 的 w:sz）
百分之一字符 %char   1/100 个字符宽度               缩进的 *Chars 属性
百分之一行  %line   1/100 行                       段前段后的 *Lines 属性
1/240 行             w:line 在 lineRule="auto" 时    行距倍数 = line / 240
EMU         EMU     914400 / 英寸 = 12700 / 磅      图片与图形的尺寸、轮廓线宽（wp:extent、a:ln/@w）
==========  ======  ============================  =========================================
"""

from __future__ import annotations

from typing import Optional, Union

Number = Union[int, float]

TWIPS_PER_INCH = 1440
TWIPS_PER_POINT = 20
TWIPS_PER_CM = TWIPS_PER_INCH / 2.54  # ≈ 566.93
POINT_PER_INCH = 72

EMU_PER_INCH = 914400
EMU_PER_CM = 360000
EMU_PER_POINT = 12700
EMU_PER_PIXEL = 9525  # 96 dpi

LINE_UNITS_PER_LINE = 240  # w:line（lineRule="auto"）

CENTIPOINTS_PER_POINT = 100
EIGHTH_POINTS_PER_POINT = 8


def twips_to_pt(twips: Optional[Number]) -> Optional[float]:
    """twip → 磅（20 缇 = 1 磅）。"""
    return None if twips is None else twips / TWIPS_PER_POINT


def twips_to_cm(twips: Optional[Number]) -> Optional[float]:
    """twip → 厘米（1440 缇 = 1 英寸 = 2.54 厘米）。"""
    return None if twips is None else twips / TWIPS_PER_CM


def pt_to_twips(points: Optional[Number]) -> Optional[int]:
    """磅 → twip（四舍五入到整数）。"""
    return None if points is None else int(round(points * TWIPS_PER_POINT))


def half_points_to_pt(half_points: Optional[Number]) -> Optional[float]:
    """半磅 → 磅（字号 w:sz 用半磅：24 = 12 磅 = 小四）。"""
    return None if half_points is None else half_points / 2


def eighth_points_to_pt(eighths: Optional[Number]) -> Optional[float]:
    """八分之一磅 → 磅（边框线宽）。"""
    return None if eighths is None else eighths / EIGHTH_POINTS_PER_POINT


def emu_to_cm(emu: Optional[Number]) -> Optional[float]:
    """EMU → 厘米。"""
    return None if emu is None else emu / EMU_PER_CM


def emu_to_pt(emu: Optional[Number]) -> Optional[float]:
    """EMU → 磅（图形轮廓线宽 a:ln/@w 用它换算成磅）。"""
    return None if emu is None else emu / EMU_PER_POINT


def emu_to_twips(emu: Optional[Number]) -> Optional[int]:
    """EMU → twip（四舍五入）。"""
    return None if emu is None else int(round(emu / EMU_PER_INCH * TWIPS_PER_INCH))


def line_multiple(line: Optional[Number]) -> Optional[float]:
    """``lineRule="auto"`` 时的行距倍数（w:line / 240）。"""
    return None if line is None else line / LINE_UNITS_PER_LINE


def points_to_emu(points: Optional[Number]) -> Optional[int]:
    """磅 → EMU（四舍五入）。"""
    return None if points is None else int(round(points * EMU_PER_POINT))


__all__ = [
    "CENTIPOINTS_PER_POINT",
    "EMU_PER_CM",
    "EMU_PER_INCH",
    "EMU_PER_PIXEL",
    "EMU_PER_POINT",
    "EIGHTH_POINTS_PER_POINT",
    "LINE_UNITS_PER_LINE",
    "Number",
    "POINT_PER_INCH",
    "TWIPS_PER_CM",
    "TWIPS_PER_INCH",
    "TWIPS_PER_POINT",
    "eighth_points_to_pt",
    "emu_to_cm",
    "emu_to_pt",
    "emu_to_twips",
    "half_points_to_pt",
    "line_multiple",
    "pt_to_twips",
    "points_to_emu",
    "twips_to_cm",
    "twips_to_pt",
]
