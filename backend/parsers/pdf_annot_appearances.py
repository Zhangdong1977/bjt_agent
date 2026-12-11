"""PDF 注释外观提取（电子签章 / 签名域 / 图章）。

电子投标平台加的章和手写签名不在页面资源里，而是 PDF **注释的外观流**（``/AP``）：
政采云 ``/Subtype /GoldGrid:AddSeal``（自定义子类型）、国网 ``Widget /FT /Sig``（签名域）、
扫描件的 ``Stamp``。``page.get_text()`` + ``page.get_images()`` 一张都抽不到，
``page.annots()`` 对未知子类型又返回 0 条——解析产物里章就「不存在」，E001 成批误报
「未加盖公章」（2026-12-11 生产任务 ``a4b00d57``：17 条 critical 全是假的，见
doc/workspace/46 号 §四）。

做法：逐页读原始 ``/Annots``（不走 annots()/widgets() 的子类型过滤），对带外观流且
显示标志正常的注释，把当前页 ``/Contents`` 临时置空后整页渲染一次（白底 + 全部注释
外观），再按注释矩形切图。只渲染注释外观，同一枚章逐页出现时图像完全相同，可以按内容
去重（生产实测：412 页 417 个签名域只有 14 张不同的图）。渲染完原样恢复 ``/Contents``；
改动只发生在内存里，文件不落盘。

四处坑都由真实样本或对照实验定下来，改之前先看这里：

- ``/Rect`` 是 PDF 用户空间（原点左下、y 向上），渲染用的是页面坐标（原点左上、y 向下）。
  直接拿 ``/Rect`` 当裁剪框会裁到上下镜像的位置——36 个真实签章里只有 3 个因为章在
  页面中部、镜像后仍与真实位置重叠才「裁到」。
- 翻转要用**原始** ``/CropBox``（含 ``/Parent`` 继承）再乘旋转矩阵；拿 PyMuPDF 的
  ``page.cropbox`` 翻转在裁剪框有偏移的页面上会错位（对照实验 15 种组合里只对 4 种，
  本换算 15 种全对）。``page.get_text()`` 的行坐标是未旋转坐标系，求「章压在哪行字上」
  要用未旋转的矩形去比。
- 不要把整页复制到临时文档里再渲染：``insert_pdf`` 每次调用的开销跟整份文档大小相关，
  生产上一个注释 0.6 秒、417 个花了 257 秒；置空 ``/Contents`` 整页只渲染一次是毫秒级。
  复制还会让签名域的外观渲染成空白。
- 外观流是空白的不代表有可见签章：国网的逐页表单域多数是空白外观（生产实测
  1,019 页 3,057 个全是空白），不落图也不计警告；真正没抽出来的（渲染失败 / 超出上限）
  记进 summary，由调用方写 coverage 警告。
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# 解析口径版本：写进 parse_quality.pdf_annots.v，审查侧据此区分「新解析（已提取注释外观）」
# 与「旧解析（提取功能上线前解析的，看不到电子章）」。
MARKER_VERSION = 1

# 注释标志位（/F）：Invisible / Hidden / NoView，任一置位即不在页面上显示
_HIDDEN_FLAGS = 1 | 2 | 32
# 不承载页面内容的注释类型
_SKIP_SUBTYPES = frozenset({"Link", "Popup"})
# 子类型名里带这些字样的按「签章注释」归类（政采云 GoldGrid:AddSeal、各家的 Seal/Stamp）
_SEAL_SUBTYPE_RE = re.compile(r"seal|stamp|sign|签名|签章|盖章|印章", re.IGNORECASE)

KIND_SEAL = "签章注释"
KIND_SIGNATURE_FIELD = "签名域"

# 注释外观的落图状态
STATE_PENDING = "pending"        # 可渲染，等渲染结果
STATE_SAVED = "saved"            # 可见，已落图
STATE_BLANK = "blank"            # 外观流渲染为空白（不可见的数字签名 / 空表单域）
STATE_HIDDEN = "hidden"          # 隐藏 / NoView / 矩形在页面之外
STATE_NO_AP = "no_ap"            # 没有外观流
STATE_FAILED = "failed"          # 矩形非法 / 渲染出错
STATE_TRUNCATED = "truncated"    # 超出单页或单文档上限，没处理
_UNRESOLVED_STATES = (STATE_FAILED, STATE_TRUNCATED)

MAX_CROPS_PER_DOC = 2000         # 单文档最多落多少个注释外观
MAX_ANNOTS_PER_PAGE = 60         # 单页最多处理多少个（表单密集的页面不拖慢解析）
TIME_BUDGET_SECONDS = 120.0      # 单文档注释渲染的总时限
TARGET_LONG_SIDE_PX = 300        # 落图长边目标像素
MIN_ZOOM = 2.0
MAX_ZOOM = 6.0
MAX_PAGE_PIXELS = 25_000_000     # 整页渲染的像素上限（大图纸页面降放大倍数）

ANNOT_LABEL = "PDF签章注释"
ANNOT_LABEL_GENERIC = "PDF注释外观"
# 落图文件名：page_<页码>_annot_<序号>.png（同一张图逐页出现时共用第一次落图的名字）
ANNOT_IMAGE_RE = re.compile(r"^page_\d+_annot_\d+\.png$")

_REF_RE = re.compile(r"(\d+)\s+0\s+R")
_NUM_RE = re.compile(r"-?\d*\.?\d+")
_NEAR_LINE_MAX_CHARS = 30
_NEAR_LINE_COUNT = 2
# 落款类字样：章压在这些行上时优先作为落点说明
_SEAL_LINE_HINT_RE = re.compile(r"盖章|签字|签章|公章|印章|签署|投标人|供应商|落款|日期")
# 同行相邻的落款行在排序里的固定分：压住的行覆盖率通常远高于它，水印行的覆盖率通常远低于它
_ROW_NEIGHBOR_SCORE = 0.3


@dataclass
class AnnotAppearance:
    """一个注释外观的提取结果。``state == STATE_SAVED`` 时才有 ``filename``。"""

    page: int                        # 所在页（从 1 起）
    xref: int
    subtype: str
    field_type: str | None = None
    kind: str = ""                   # 签章注释 / 签名域 / 注释外观(<子类型>)
    certified: bool = False          # 带签名值或签章证书信息
    mod_time: str | None = None      # /M，规范成 YYYY-MM-DD HH:MM:SS
    rect_unrotated: Any = None       # 未旋转页面坐标（与 get_text 行坐标同系）
    rect: Any = None                 # 页面坐标（旋转后，渲染用）
    near_lines: list[str] = field(default_factory=list)   # 章压住的文字行
    row_lines: list[str] = field(default_factory=list)    # 与章同行相邻的落款行（签名写在标签右边）
    anchor_line: str | None = None  # 章压住的位置最靠下的那一行原文（签章引用插在它后面）
    position: str = ""               # 页面「下部右侧」之类的粗略位置
    state: str = STATE_FAILED
    filename: str | None = None
    same_as_page: int | None = None  # 与此前哪一页的外观图完全相同（去重复用）
    data: bytes | None = None        # 需要落盘的 PNG；复用已有文件时为 None

    @property
    def seal_like(self) -> bool:
        return self.kind in (KIND_SEAL, KIND_SIGNATURE_FIELD)


def page_annotation_xrefs(doc, page_xref: int) -> list[int]:
    """页面原始 ``/Annots`` 里的注释 xref（不过滤子类型）。

    兼容三种写法：数组直接写在页字典里、经 xref 间接引用、数组元素再间接引用。
    不用 ``page.annots()``（未知子类型返回 0 条）、``page.widgets()``（只有表单域）、
    ``page.annot_xrefs()``（对未知子类型同样返回空，各版本返回形态也不同）。
    """
    try:
        kind, value = doc.xref_get_key(page_xref, "Annots")
    except Exception:  # noqa: BLE001 — 读不到就当没有注释
        return []
    refs: list[int] = []
    seen: set[int] = set()

    def walk(kind_: str, value_: str) -> None:
        if kind_ == "xref":
            xref = int(value_.split()[0])
            if xref <= 0 or xref in seen:
                return
            seen.add(xref)
            try:
                body = doc.xref_object(xref)
            except Exception:  # noqa: BLE001
                return
            if body.startswith("["):
                walk("array", doc.xref_object(xref, compressed=False))
            else:
                refs.append(xref)
        elif kind_ == "array":
            for match in _REF_RE.finditer(value_):
                walk("xref", match.group(1))

    if kind in ("xref", "array"):
        walk(kind, value)
    return refs


def _key(doc, xref: int, name: str) -> tuple[str, str] | None:
    try:
        kind, value = doc.xref_get_key(xref, name)
    except Exception:  # noqa: BLE001
        return None
    return None if kind == "null" else (kind, value)


def _inherited(doc, xref: int, name: str) -> tuple[str, str] | None:
    """字典里取不到就沿 ``/Parent`` 找（表单域的 /FT、/F 和页面的 /CropBox 都可以继承）。"""
    got = _key(doc, xref, name)
    depth = 0
    parent = _key(doc, xref, "Parent")
    while got is None and depth < 8 and parent is not None and parent[0] == "xref":
        xref = int(parent[1].split()[0])
        got = _key(doc, xref, name)
        parent = _key(doc, xref, "Parent")
        depth += 1
    return got


def _user_box(doc, page_xref: int, name: str) -> list[float] | None:
    """页面 ``/CropBox`` / ``/MediaBox`` 的用户空间数值（含 ``/Parent`` 继承）。"""
    box = _inherited(doc, page_xref, name)
    if box is None:
        return None
    if box[0] == "xref":
        try:
            box = ("array", doc.xref_object(int(box[1].split()[0]), compressed=False))
        except Exception:  # noqa: BLE001
            return None
    nums = [float(v) for v in _NUM_RE.findall(box[1])]
    return nums[:4] if len(nums) == 4 else None


def cropbox_in_user_space(doc, page_xref: int) -> list[float] | None:
    """页面的 /CropBox（没有就是 /MediaBox），PDF 用户空间坐标。"""
    return _user_box(doc, page_xref, "CropBox") or _user_box(doc, page_xref, "MediaBox")


def user_rect_to_unrotated(raw_rect: str, cropbox: list[float] | None):
    """PDF 用户空间的 /Rect → 未旋转页面坐标（原点在 CropBox 左上、y 向下）。

    ``cropbox`` 是用户空间的 CropBox 四元组：x 减去左边界，y 用上边界去减。
    取不到合法数值返回 ``None``。
    """
    import fitz

    nums = [float(v) for v in _NUM_RE.findall(raw_rect or "")]
    if len(nums) < 4 or not cropbox:
        return None
    x0, y0 = min(nums[0], nums[2]), min(nums[1], nums[3])
    x1, y1 = max(nums[0], nums[2]), max(nums[1], nums[3])
    return fitz.Rect(x0 - cropbox[0], cropbox[3] - y1, x1 - cropbox[0], cropbox[3] - y0)


def _pdf_date(raw: str | None) -> str | None:
    """``D:20261210172444+08'00'`` → ``2026-12-10 17:24:44``；解析不出返回 None。"""
    if not raw:
        return None
    digits = re.sub(r"\D", "", raw)
    if len(digits) < 8:
        return None
    day = f"{digits[0:4]}-{digits[4:6]}-{digits[6:8]}"
    if len(digits) >= 14:
        return f"{day} {digits[8:10]}:{digits[10:12]}:{digits[12:14]}"
    return day


def annot_kind(subtype: str, field_type: str | None) -> str:
    """签章注释 / 签名域 / 注释外观(<子类型>)。"""
    if field_type == "Sig":
        return KIND_SIGNATURE_FIELD
    if _SEAL_SUBTYPE_RE.search(subtype or ""):
        return KIND_SEAL
    return f"注释外观({subtype or '?'})"


def _position(rect_unrotated, width: float, height: float) -> str:
    """按页面三分给出的粗略位置，如「下部右侧」「中部」（``width/height`` 是未旋转的页面尺寸）。"""
    def third(value: float, size: float, low: str, high: str) -> str:
        if size <= 0:
            return "中部"
        ratio = value / size
        return low if ratio < 1 / 3 else high if ratio > 2 / 3 else "中部"

    vertical = third((rect_unrotated.y0 + rect_unrotated.y1) / 2, height, "上部", "下部")
    horizontal = third((rect_unrotated.x0 + rect_unrotated.x1) / 2, width, "左侧", "右侧")
    return vertical if horizontal == "中部" else f"{vertical}{horizontal}"


def _same_row(bbox, rect) -> bool:
    """文字行与注释在同一行、水平相邻（中间的空隙不超过 24pt）且不重叠。

    「法定代表人（签字）：＿＿＿」的签名条写在标签右边，和标签的字并不重叠，
    只看交集会把它判给横穿整页的平台水印行。
    """
    try:
        x0, y0, x1, y1 = (float(v) for v in bbox)
    except Exception:  # noqa: BLE001
        return False
    overlap_y = min(y1, rect.y1) - max(y0, rect.y0)
    if overlap_y < 0.5 * max(y1 - y0, 1.0):
        return False
    gap = max(rect.x0 - x1, x0 - rect.x1, 0.0)
    return gap <= 24.0


def _near_lines(page, rect_unrotated) -> tuple[list[str], list[str], str | None]:
    """章相对文字行的位置。

    返回 ``(压住的文字行, 同行相邻的落款行, 锚点行原文)``。排序先看「这行字有多少被章盖住」
    再看交集面积——电子投标平台的斜向水印横穿整页，按面积排它总在第一，对判断
    「章盖在哪」没有用；含落款类字样的行（盖章 / 签字 / 日期 …）再优先。锚点行是其中
    位置最靠下的那一行的原文，解析器把签章引用紧跟在它后面插入；取不到文字返回空。

    行坐标来自 ``page.get_text("dict")``，是未旋转页面坐标，与 ``rect_unrotated`` 同系。
    """
    try:
        blocks = page.get_text("dict").get("blocks", [])
    except Exception:  # noqa: BLE001 — 取不到文字就只给粗略位置
        return [], [], None
    hits: list[tuple[float, float, float, bool, str]] = []
    for block in blocks:
        for line in block.get("lines", []):
            bbox = line.get("bbox")
            if not bbox or len(bbox) < 4:
                continue
            text = "".join(span.get("text", "") for span in line.get("spans", []))
            if not text.strip():
                continue
            hint = bool(_SEAL_LINE_HINT_RE.search(text))
            inter = _intersection_area(bbox, rect_unrotated)
            if inter > 0:
                width = max(float(bbox[2]) - float(bbox[0]), 1.0)
                height = max(float(bbox[3]) - float(bbox[1]), 1.0)
                # 行框比章大好几倍又被盖住一小角的，是横穿页面的平台水印，不算落点
                if not hint and width * height > 4 * max(abs(rect_unrotated), 1.0):
                    continue
                covered = inter / (width * height)
                if hint:
                    covered *= 2
                hits.append((covered, inter, float(bbox[3]), True, text))
            elif hint and _same_row(bbox, rect_unrotated):
                # 同行相邻：比不上真正压住的行，但排在低覆盖度的水印前面
                hits.append((_ROW_NEIGHBOR_SCORE, 0.0, float(bbox[3]), False, text))
    if not hits:
        return [], [], None
    hits.sort(key=lambda hit: (-hit[0], -hit[1]))
    top = hits[:_NEAR_LINE_COUNT]
    anchor = max(top, key=lambda hit: hit[2])[4]
    covered = [_plain_line(hit[4]) for hit in top if hit[3]]
    row = [_plain_line(hit[4]) for hit in top if not hit[3]]
    return covered, row, anchor


def _intersection_area(bbox, rect) -> float:
    try:
        x0 = max(float(bbox[0]), rect.x0)
        y0 = max(float(bbox[1]), rect.y0)
        x1 = min(float(bbox[2]), rect.x1)
        y1 = min(float(bbox[3]), rect.y1)
    except Exception:  # noqa: BLE001
        return 0.0
    return max(0.0, x1 - x0) * max(0.0, y1 - y0)


def _plain_line(text: str) -> str:
    """写进 Markdown 的文字行：方括号换成全角，免得拼出图片引用或链接。"""
    text = re.sub(r"\s+", " ", text).replace("[", "［").replace("]", "］").strip()
    return text[:_NEAR_LINE_MAX_CHARS]


def _flag_value(doc, xref: int) -> int:
    flags = _inherited(doc, xref, "F")
    if flags is None or not re.fullmatch(r"-?\d+", flags[1].strip()):
        return 0
    return int(flags[1])


def _is_certified(doc, xref: int) -> bool:
    """带签名值（/V → /Type /Sig 或 /ByteRange）或厂商的签章证书信息。"""
    for name in ("certSignMsg", "certContext", "Sig"):
        if _key(doc, xref, name) is not None:
            return True
    value = _inherited(doc, xref, "V")
    if value is None or value[0] != "xref":
        return False
    try:
        body = doc.xref_object(int(value[1].split()[0]))
    except Exception:  # noqa: BLE001
        return False
    return "/Sig" in body or "/ByteRange" in body or "/Cert" in body


def _zoom_for(page, candidates: list[AnnotAppearance]) -> float:
    import math

    longest = max(max(item.rect.width, item.rect.height) for item in candidates)
    zoom = min(max(TARGET_LONG_SIDE_PX / max(longest, 1.0), MIN_ZOOM), MAX_ZOOM)
    # 大图纸页面控制整页像素量
    page_pixels = max(page.rect.width * page.rect.height, 1.0)
    return max(min(zoom, math.sqrt(MAX_PAGE_PIXELS / page_pixels)), 0.5)


def _cut_from_page(pix, candidates: list[AnnotAppearance], zoom: float) -> list[bytes | None]:
    """从整页渲染里切出各注释的矩形；空白图返回空串（调用方记 blank）。"""
    import fitz
    from PIL import Image, ImageChops

    page_image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    white = Image.new("RGB", page_image.size, (255, 255, 255))
    matrix = fitz.Matrix(zoom, zoom)
    cuts: list[bytes | None] = []
    for item in candidates:
        irect = (item.rect * matrix).irect & pix.irect
        if irect.is_empty or irect.width < 2 or irect.height < 2:
            cuts.append(None)
            continue
        crop = page_image.crop((irect.x0, irect.y0, irect.x1, irect.y1))
        if ImageChops.difference(crop, white).getbbox() is None:
            cuts.append(b"")
            continue
        buffer = io.BytesIO()
        crop.save(buffer, format="PNG")
        cuts.append(buffer.getvalue())
    return cuts


def _pix_is_blank(pix) -> bool:
    samples = pix.samples
    return all(samples[i:i + 3] == b"\xff\xff\xff" for i in range(0, len(samples), pix.n))


def _cut_by_direct_render(page, candidates: list[AnnotAppearance], zoom: float) -> list[bytes | None]:
    """没有 PIL 时的退路：逐个按裁剪框渲染（调用方保证此时正文是置空的）。"""
    import fitz

    cuts: list[bytes | None] = []
    for item in candidates:
        try:
            pix = page.get_pixmap(clip=item.rect, matrix=fitz.Matrix(zoom, zoom), annots=True, alpha=False)
        except Exception:  # noqa: BLE001
            cuts.append(None)
            continue
        cuts.append(b"" if _pix_is_blank(pix) else pix.tobytes("png"))
    return cuts


def _fresh_page(doc, page_number: int, fallback):
    """按页码重新取页面对象（重新加载过的旧句柄不能再用）；取不到就原样返回。"""
    try:
        return doc[page_number - 1]
    except Exception:  # noqa: BLE001
        return fallback


class PdfAnnotExtractor:
    """一份 PDF 一个实例，逐页调用 ``extract_page()``。

    调用方负责把 ``STATE_SAVED`` 且 ``data`` 非空的外观写到图片目录；``items`` 是全部
    注释的提取记录，``summary()`` 汇总给 parse_quality / coverage。
    """

    def __init__(
        self,
        *,
        max_crops: int = MAX_CROPS_PER_DOC,
        max_per_page: int = MAX_ANNOTS_PER_PAGE,
        time_budget: float = TIME_BUDGET_SECONDS,
        monotonic=time.monotonic,
    ):
        self.max_crops = max_crops
        self.max_per_page = max_per_page
        self.time_budget = time_budget
        self._monotonic = monotonic
        self.items: list[AnnotAppearance] = []
        self._hash_to_file: dict[str, str] = {}
        self._file_pages: dict[str, list[int]] = {}
        self._started = monotonic()
        self._saved = 0
        self._budget_logged = False
        self.render_ms = 0

    @property
    def saved_count(self) -> int:
        return self._saved

    def file_pages(self) -> dict[str, list[int]]:
        """{落图文件名: 出现的页码（升序）}。"""
        return {name: sorted(pages) for name, pages in self._file_pages.items()}

    def first_item_of_file(self) -> dict[str, AnnotAppearance]:
        """{落图文件名: 第一次出现时的记录}（给图片预识别表写摘要用）。"""
        first: dict[str, AnnotAppearance] = {}
        for item in self.items:
            if item.state == STATE_SAVED and item.filename and item.filename not in first:
                first[item.filename] = item
        return first

    def summary(self) -> dict[str, Any]:
        counts: dict[str, int] = {}
        by_subtype: dict[str, int] = {}
        for item in self.items:
            counts[item.state] = counts.get(item.state, 0) + 1
            by_subtype[item.subtype] = by_subtype.get(item.subtype, 0) + 1
        unresolved_pages = sorted(
            {item.page for item in self.items if item.state in _UNRESOLVED_STATES}
        )
        return {
            "v": MARKER_VERSION,
            "total": len(self.items),
            "saved": counts.get(STATE_SAVED, 0),
            "files": len(self._hash_to_file),
            "seal_like": sum(1 for item in self.items if item.state == STATE_SAVED and item.seal_like),
            "blank": counts.get(STATE_BLANK, 0),
            "hidden": counts.get(STATE_HIDDEN, 0),
            "no_ap": counts.get(STATE_NO_AP, 0),
            "failed": counts.get(STATE_FAILED, 0),
            "truncated": counts.get(STATE_TRUNCATED, 0),
            "unresolved_pages": unresolved_pages[:50],
            "by_subtype": by_subtype,
            "render_ms": self.render_ms,
        }

    def _budget_exhausted(self) -> bool:
        return (
            self._saved >= self.max_crops
            or self._monotonic() - self._started > self.time_budget
        )

    def extract_page(self, doc, page, page_number: int):
        """提取一页的注释外观。

        返回 ``(page, items)``：``page`` 要换成返回的那个（渲染期间重新加载过页面对象，
        旧句柄不能再用）；``items`` 是本页全部注释的记录，含不可见的。
        """
        import fitz

        # 页面对象没有 xref（或不是真正的 PDF 文档）就没有注释可读：直接走人，不当成失败
        page_xref = getattr(page, "xref", None)
        if page_xref is None or not hasattr(doc, "xref_get_key"):
            return page, []
        try:
            xrefs = page_annotation_xrefs(doc, page_xref)
            cropbox = cropbox_in_user_space(doc, page_xref)
        except Exception as exc:  # noqa: BLE001 — 注释提取失败不影响正文 / 图片解析
            logger.warning("PDF 注释读取失败 page=%s: %s", page_number, exc)
            return page, []
        if not xrefs or cropbox is None:
            return page, []

        page_items: list[AnnotAppearance] = []
        for xref in xrefs:
            try:
                item = self._describe(doc, xref, page, page_number, cropbox)
            except Exception as exc:  # noqa: BLE001 — 单个注释坏了不拖累同页其它注释
                logger.warning("PDF 注释描述失败 page=%s xref=%s: %s", page_number, xref, exc)
                item = AnnotAppearance(
                    page=page_number, xref=xref, subtype="?", state=STATE_FAILED
                )
            if item is not None:
                page_items.append(item)
        self.items.extend(page_items)
        candidates = [item for item in page_items if item.state == STATE_PENDING]
        if not candidates:
            return page, page_items

        # 上限：超出的记截断，只渲染留得下的
        if len(candidates) > self.max_per_page:
            for item in candidates[self.max_per_page:]:
                item.state = STATE_TRUNCATED
            candidates = candidates[:self.max_per_page]
        if self._budget_exhausted():
            for item in candidates:
                item.state = STATE_TRUNCATED
            if not self._budget_logged:
                self._budget_logged = True
                logger.info(
                    "PDF 注释外观：超出单文档上限（已落 %d 个 / 用时 %.0fs），第 %d 页起不再提取",
                    self._saved, self._monotonic() - self._started, page_number,
                )
            return page, page_items

        started = self._monotonic()
        # 外观流引用了缺失资源时 MuPDF 每页都往 stderr 告警（国网的签名域），会把解析日志刷屏
        fitz.TOOLS.mupdf_display_errors(False)
        try:
            page, cuts = self._render(doc, page, candidates)
        except Exception as exc:  # noqa: BLE001
            logger.warning("PDF 注释外观渲染失败 page=%s: %s", page_number, exc)
            for item in candidates:
                item.state = STATE_FAILED
            page = _fresh_page(doc, page_number, page)
        finally:
            fitz.TOOLS.mupdf_display_errors(True)
        self.render_ms += int((self._monotonic() - started) * 1000)
        self._assign(candidates, cuts, page_number)
        return page, page_items

    def _describe(self, doc, xref: int, page, page_number: int, cropbox) -> AnnotAppearance | None:
        subtype = _key(doc, xref, "Subtype")
        subtype = subtype[1].lstrip("/").strip() if subtype else "?"
        if subtype in _SKIP_SUBTYPES:
            return None
        field_type = _inherited(doc, xref, "FT")
        field_type = field_type[1].lstrip("/").strip() if field_type else None
        item = AnnotAppearance(
            page=page_number,
            xref=xref,
            subtype=subtype,
            field_type=field_type,
            kind=annot_kind(subtype, field_type),
        )
        if _key(doc, xref, "AP/N") is None:
            item.state = STATE_NO_AP
            return item
        if _flag_value(doc, xref) & _HIDDEN_FLAGS:
            item.state = STATE_HIDDEN
            return item
        raw_rect = _key(doc, xref, "Rect")
        rect_unrotated = user_rect_to_unrotated(raw_rect[1] if raw_rect else "", cropbox)
        if rect_unrotated is None or rect_unrotated.is_empty:
            return item  # 矩形非法：failed
        rect = (rect_unrotated * page.rotation_matrix) & page.rect
        if rect.is_empty or rect.width < 1 or rect.height < 1:
            item.state = STATE_HIDDEN  # 整个矩形都在页面之外
            return item
        item.rect_unrotated = rect_unrotated
        item.rect = rect
        mod_time = _key(doc, xref, "M")
        item.mod_time = _pdf_date(mod_time[1] if mod_time else None)
        try:
            item.certified = _is_certified(doc, xref)
            item.near_lines, item.row_lines, item.anchor_line = _near_lines(page, rect_unrotated)
            item.position = _position(rect_unrotated, cropbox[2] - cropbox[0], cropbox[3] - cropbox[1])
        except Exception:  # noqa: BLE001 — 落点描述只是辅助信息
            logger.debug("PDF 注释落点描述失败 xref=%s", xref, exc_info=True)
        item.state = STATE_PENDING
        return item

    def _render(self, doc, page, candidates: list[AnnotAppearance]):
        """返回 (重新加载后的页面, 各注释的 PNG；空串 = 空白外观, None = 这一个没切出来)。"""
        zoom = _zoom_for(page, candidates)
        if hasattr(doc, "reload_page"):
            try:
                return self._render_blanked(doc, page, candidates, zoom)
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "PDF 注释外观：置空正文渲染失败，改为连正文一起裁剪 page=%s: %s",
                    candidates[0].page, exc,
                )
                # 上面可能已经重新加载过页面，手里的句柄不能再用了
                page = _fresh_page(doc, candidates[0].page, page)
        return page, self._cut_with_content(page, candidates, zoom)

    def _render_blanked(self, doc, page, candidates: list[AnnotAppearance], zoom: float):
        """正文置空 → 整页渲染 → 切图 → 恢复正文。改动只在内存里，不落盘。

        返回的页面是恢复正文之后重新加载的那一个；调用方必须改用它，旧句柄作废。
        """
        import fitz

        contents = doc.xref_get_key(page.xref, "Contents")
        blanked = False
        cuts: list[bytes | None] | None = None
        try:
            if contents[0] != "null":
                doc.xref_set_key(page.xref, "Contents", "null")
                blanked = True
            page = doc.reload_page(page)
            pix = page.get_pixmap(matrix=fitz.Matrix(zoom, zoom), annots=True, alpha=False)
            try:
                cuts = _cut_from_page(pix, candidates, zoom)
            except ImportError:
                cuts = _cut_by_direct_render(page, candidates, zoom)
        finally:
            if blanked:
                try:
                    doc.xref_set_key(page.xref, "Contents", contents[1])
                except Exception:  # noqa: BLE001
                    logger.exception("PDF 注释外观：恢复页面正文失败（只在内存里，文件未改动）")
                page = doc.reload_page(page)
        return page, cuts

    def _cut_with_content(self, page, candidates: list[AnnotAppearance], zoom: float) -> list[bytes]:
        """退路：不置空正文，连正文一起裁剪——图大一些、带底纹，但章还在。"""
        import fitz

        cuts: list[bytes] = []
        for item in candidates:
            try:
                pix = page.get_pixmap(clip=item.rect, matrix=fitz.Matrix(zoom, zoom), annots=True, alpha=False)
                cuts.append(pix.tobytes("png"))
            except Exception:  # noqa: BLE001
                cuts.append(b"")
        return cuts

    def _assign(self, candidates: list[AnnotAppearance], cuts, page_number: int) -> None:
        serial = 0
        for item, png in zip(candidates, cuts):
            if not png:
                item.state = STATE_FAILED if png is None else STATE_BLANK
                continue
            serial += 1
            digest = hashlib.sha256(png).hexdigest()
            existing = self._hash_to_file.get(digest)
            if existing is None:
                item.filename = f"page_{page_number}_annot_{serial}.png"
                item.data = png
                self._hash_to_file[digest] = item.filename
            else:
                item.filename = existing
                item.same_as_page = self._file_pages[existing][0]
            self._file_pages.setdefault(item.filename, []).append(page_number)
            item.state = STATE_SAVED
            self._saved += 1


# ---- 写进解析产物的文字 ----


def _where(item: AnnotAppearance) -> str:
    parts = []
    if item.near_lines:
        quoted = "".join(f"「{line}」" for line in item.near_lines)
        parts.append(f"压在{quoted}{len(item.near_lines)}行文字上")
    if item.row_lines:
        quoted = "".join(f"「{line}」" for line in item.row_lines)
        parts.append(f"与{quoted}同行")
    if parts:
        return "，".join(parts)
    return f"位于页面{item.position}" if item.position else ""


def format_annot_line(items: list[AnnotAppearance], images_dir_name: str) -> str:
    """一组注释外观在 Markdown 里的那一行：每个落图的引用后面紧跟它自己的说明。

    逐页重复的章（落图与前面某页是同一个文件）也要写清这一处压在哪行——只写「同第 N 页
    同一枚」的话，模型会把这枚章只算在第 N 页的落点上，落款处反倒成了「公章落点对不上」
    （2026-12-11 预发布实测）。
    """
    saved = [item for item in items if item.state == STATE_SAVED and item.filename]
    segments = []
    for item in saved:
        parts = []
        if item.same_as_page is not None and item.same_as_page != item.page:
            parts.append(f"同第 {item.same_as_page} 页同一枚")
        parts.extend([item.kind, item.subtype])
        if item.certified:
            parts.append("带数字签名")
        if item.mod_time:
            parts.append(item.mod_time)
        where = _where(item)
        if where:
            parts.append(where)
        label = ANNOT_LABEL if item.seal_like else ANNOT_LABEL_GENERIC
        ref = f"![{item.filename}]({images_dir_name}/{item.filename})"
        segments.append(f"{ref} 【{label}】" + "｜".join(parts))
    return "；".join(segments)


def insert_annot_lines(page_text: str, items: list[AnnotAppearance], images_dir_name: str) -> str:
    """把一页的签章引用插进该页正文。

    每个注释外观紧跟在它压住的位置最靠下的那一行后面——``doc_search`` 命中行自己没有
    图片引用时只往上下各找 3 行，章必须贴着落款那一行才带得上来；等整页正文都取完再
    统一追加，落款后面隔着签字栏 / 扫描件标题 / 平台水印几行的就关联不上。锚点行在
    正文里对不上的（扫描页、文字层行结构不同）退到页末。正文行一字不动，只新增行。
    """
    saved = [item for item in items if item.state == STATE_SAVED and item.filename]
    if not saved:
        return page_text
    lines = page_text.split("\n") if page_text else []
    line_index: dict[str, int] = {}
    for number, line in enumerate(lines):
        line_index.setdefault(line.rstrip(), number)
    groups: dict[int, list[AnnotAppearance]] = {}
    tail: list[AnnotAppearance] = []
    for item in saved:
        anchor = (item.anchor_line or "").rstrip()
        index = line_index.get(anchor) if anchor else None
        if index is None:
            tail.append(item)
        else:
            groups.setdefault(index, []).append(item)
    out: list[str] = []
    for number, line in enumerate(lines):
        out.append(line)
        if number in groups:
            out.append(format_annot_line(groups[number], images_dir_name))
    if tail:
        out.append(format_annot_line(tail, images_dir_name))
    return "\n".join(out)


def compress_pages(pages: list[int]) -> str:
    """[1,2,3,7] → "1–3、7"。"""
    if not pages:
        return ""
    ordered = sorted(set(int(p) for p in pages))
    ranges: list[str] = []
    start = previous = ordered[0]
    for page in ordered[1:]:
        if page == previous + 1:
            previous = page
            continue
        ranges.append(f"{start}–{previous}" if previous > start else str(start))
        start = previous = page
    ranges.append(f"{start}–{previous}" if previous > start else str(start))
    return "、".join(ranges)


def annot_row_summary(item: AnnotAppearance, pages: list[int]) -> str:
    """图片预识别表里的摘要（图片清单 / 搜索结果里跟在文件名后面，不花 OCR）。

    不写进 ``label``：汇总层的图片取证门禁把「有标签」的图当作已经看过，章面内容
    其实还没核对，要让 E001 真的去调识图工具。
    """
    parts = [ANNOT_LABEL, f"{item.kind}({item.subtype}{('/' + item.field_type) if item.field_type else ''})"]
    if item.certified:
        parts.append("带数字签名")
    if item.mod_time:
        parts.append(item.mod_time)
    parts.append(f"位于第 {compress_pages(pages)} 页")
    return "｜".join(parts)[:200]


def coverage_note(summary: dict[str, Any]) -> str:
    """Markdown 文末的解析覆盖提示（同 DOCX 盲区提示的写法）。"""
    if not summary or not summary.get("total"):
        return ""
    unresolved = int(summary.get("failed", 0)) + int(summary.get("truncated", 0))
    invisible = int(summary.get("blank", 0)) + int(summary.get("hidden", 0)) + int(summary.get("no_ap", 0))
    note = (
        "> ⚠️ 解析覆盖提示：本 PDF 含 "
        f"{summary['total']} 个注释外观（电子签章 / 签名域 / 图章等）：可见的 {summary['saved']} 个"
        "已按外观落图为 page_N_annot_K.png（N 为所在页码；同一枚章逐页出现时共用一个文件）；"
        f"其余 {invisible} 个为空白、隐藏或没有外观流，不构成可见签章。"
    )
    if unresolved:
        pages = summary.get("unresolved_pages") or []
        shown = compress_pages(pages[:20]) + ("…" if len(pages) > 20 else "")
        note += (
            f"\n> **另有 {unresolved} 个注释外观未能提取"
            f"（第 {shown} 页）——这些页面的签章只能判「待确认（需人工核验原文档）」，"
            "不得判「未盖章 / 未签字」。**"
        )
    return note


def coverage_warnings(summary: dict[str, Any]) -> list[str]:
    """有注释外观没抽出来时的 coverage_summary.warnings——不能报 complete。"""
    if not summary:
        return []
    unresolved = int(summary.get("failed", 0)) + int(summary.get("truncated", 0))
    return [f"pdf_annotation_appearances_not_extracted:{unresolved}"] if unresolved else []


def annot_records(items: list[AnnotAppearance]) -> list[dict[str, Any]]:
    """旁路 JSON（<stem>_pdf_annots.json）里的逐条记录，供巡检与排查。"""
    return [
        {
            "page": item.page,
            "xref": item.xref,
            "subtype": item.subtype,
            "field_type": item.field_type,
            "kind": item.kind,
            "certified": item.certified,
            "mod_time": item.mod_time,
            "state": item.state,
            "file": item.filename,
            "near_lines": item.near_lines,
            "row_lines": item.row_lines,
            "anchor_line": item.anchor_line,
            "position": item.position,
        }
        for item in items
    ]


def annot_rows(extractor: PdfAnnotExtractor) -> list[dict[str, str]]:
    """图片预识别表要写的行：{image_name, summary}，一张落图一行。"""
    pages_by_file = extractor.file_pages()
    return [
        {"image_name": name, "summary": annot_row_summary(item, pages_by_file[name])}
        for name, item in extractor.first_item_of_file().items()
    ]


# ---- 审查侧读取解析口径（不依赖 PyMuPDF）----

_SIDECAR_SUFFIX = "_pdf_annots.json"


def pdf_annot_summary_path(parsed_md_path):
    """解析产物 ``<stem>_parsed.md`` 对应的旁路 JSON 路径。"""
    from pathlib import Path

    md = Path(str(parsed_md_path))
    stem = md.name[: -len("_parsed.md")] if md.name.endswith("_parsed.md") else md.stem
    return md.with_name(stem + _SIDECAR_SUFFIX)


def load_pdf_annot_sidecar(parsed_md_path) -> dict[str, Any] | None:
    """读正文旁的旁路 JSON 整体（summary / items / rows）。

    没有（旧解析、非 PDF、写失败）、版本不对或读不出都返回 ``None``。
    """
    import json

    try:
        data = json.loads(pdf_annot_summary_path(parsed_md_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    summary = data.get("summary") if isinstance(data, dict) else None
    if isinstance(summary, dict) and summary.get("v") == MARKER_VERSION:
        return data
    return None


def load_pdf_annot_summary(parsed_md_path) -> dict[str, Any] | None:
    """读旁路 JSON 里的汇总；没有（旧解析 / 非 PDF / 读不出）返回 ``None``。"""
    data = load_pdf_annot_sidecar(parsed_md_path)
    return data["summary"] if data else None


STALE_PARSE_NOTE = (
    "（PDF·解析结果早于电子签章提取功能，未提取注释外观：看不到签章图片时只能判「无法确认」，"
    "不得判「未加盖 / 未签字」）"
)


def describe_for_inventory(original_filename: str, parsed_md_path) -> str:
    """文档清单里跟在文件名后面的签章说明（写进子 agent 的系统提示词）。

    只对 PDF 返回非空串——旧解析的 PDF 必须让 agent 知道「看不到章」是解析缺口，
    不是文件没盖章；DOCX 的手贴章是普通图片，照常抽得到。
    """
    if not str(original_filename or "").lower().endswith(".pdf"):
        return ""
    summary = load_pdf_annot_summary(parsed_md_path)
    if summary is None:
        return STALE_PARSE_NOTE
    saved = int(summary.get("saved", 0))
    unresolved = int(summary.get("failed", 0)) + int(summary.get("truncated", 0))
    if saved:
        note = f"（PDF·电子签章 / 签名 {saved} 处，已提取为图片 page_N_annot_K.png）"
    else:
        note = "（PDF·已检查注释外观：没有可见的签章注释）"
    if unresolved:
        pages = compress_pages((summary.get("unresolved_pages") or [])[:20])
        note = note[:-1] + f"；另有 {unresolved} 个注释外观未能提取，第 {pages} 页的签章只能判「待确认」）"
    return note
