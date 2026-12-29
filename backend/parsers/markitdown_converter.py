"""Markitdown converter module for DOCX/DOC/PDF/XLSX to Markdown conversion."""

import base64
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

# markdownify treats images inside table cells / headings as inline decorations
# and by default (keep_inline_images_in=[]) drops them, keeping only the alt
# text.  Bid documents routinely wrap certificate scans and verification
# screenshots in (borderless) tables; losing those refs made the review agent
# see empty sections and report missing evidence.  Whitelist the tags mammoth
# uses around cell images so `![alt](path)` refs survive inside tables.
#
# markdownify checks only the <img>'s DIRECT parent tag.  mammoth wraps an
# image in <strong>/<em> when its DOCX run is bold/italic — certificate scans
# in bold section rows therefore lost their refs and the review agent reported
# "扫描件缺失，仅文件名占位文字" for documents that actually contained the
# scans (2026-10-19 false-positive incident, review task 110fa702).  Whitelist
# every inline wrapper mammoth emits; _repair_dropped_image_refs below is the
# safety net for any wrapper still missing from this list.
_KEEP_INLINE_IMAGES_IN = [
    "p", "td", "th", "h1", "h2", "h3", "h4", "h5", "h6",
    "strong", "em", "b", "i", "u", "a", "span", "li", "blockquote",
]

# 1x1 transparent PNG substituted for DOCX images whose part is missing or
# unreadable inside the archive (e.g. bid-authoring tools emitting image
# relationships with Target="../NULL").
_PLACEHOLDER_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)

# XLSX 输出上限：标书里的报价清单表动辄上千行，而审查流程对解析产物无
# 分段截断（全文进 LLM），全量转换会使 token 失控并易触发解析软超时。
# 超出部分在 Markdown 中以省略提示标注，保留可追溯性。可通过
# MarkitdownConverter 构造参数（来自 Settings，环境变量可覆盖）调整。
XLSX_MAX_ROWS_PER_SHEET = 300
XLSX_MAX_COLS_PER_SHEET = 64


def _xlsx_is_empty_row(row_values) -> bool:
    """A row with only None/blank cells: skipped entirely in sheet output."""
    return all(
        value is None or (isinstance(value, str) and not value.strip())
        for value in row_values
    )


def _xlsx_cell_text(value) -> str:
    """Render one cell value as Markdown-table-safe text.

    ``data_only=True`` makes formula cells carry their Excel-cached result;
    uncached formulas and merged-cell non-anchor cells read back as None.
    """
    import datetime as dt
    import math

    if value is None:
        return ""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, dt.datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, float):
        # 金额/数量列以整数为主：1.0 显示为 1 更贴近 Excel 展示，也省 token
        if math.isfinite(value) and value == int(value) and abs(value) < 1e15:
            return str(int(value))
        return str(value)
    text = str(value)
    # 竖线会破坏 Markdown 表格结构；单元格内换行替换为 <br> 保留多行语义
    text = text.replace("|", "\\|")
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "<br>")
    return text


class MarkitdownConversionError(Exception):
    """Raised when markitdown conversion fails."""
    pass


@dataclass
class ImageInfo:
    """Image information extracted from document."""
    filename: str
    data: bytes


@dataclass
class ConversionResult:
    """Result of document conversion."""
    markdown_content: str
    images: list[ImageInfo]
    page_count: Optional[int] = None
    # 解析质量信号（DOCX 路径填充）：mammoth warning 条数、盲区结构统计。
    # 由 document_parser 持久化到 documents.source_metadata 供巡检/运营查询；
    # 不进 markdown，对审查 agent 不可见。
    parse_quality: Optional[dict] = None
    # 扫描件判定（PDF 路径填充，backend.parsers.scan_detection.ScanDetection.to_dict()）。
    # 同样由 document_parser 持久化到 source_metadata 供前端提示与巡检；不进 markdown。
    scan_detection: Optional[dict] = None
    # PDF 注释外观（电子签章 / 签名域 / 图章）的逐条记录与汇总（backend.parsers.pdf_annot_appearances）。
    # 落图的引用进 markdown；本字段由 document_parser 写成旁路 JSON 与图片预识别表的摘要行。
    pdf_annots: Optional[dict] = None


class DirectFileImageHandler:
    """Writes DOCX images directly to disk, bypassing base64 encoding.

    Instead of letting mammoth base64-encode images into data URIs, this handler
    reads image bytes from the DOCX and writes them directly to the target directory,
    returning lightweight file-path references for the HTML/Markdown output.
    """

    def __init__(self, images_dir: Path, images_dir_name: str):
        self._images_dir = images_dir
        self._images_dir_name = images_dir_name
        self._counter = 0
        self.images: list[ImageInfo] = []
        self.failed_images = 0
        # mammoth exposes the DOCX alt text (wp:docPr/@descr) as image.alt_text;
        # kept per output filename so _repair_dropped_image_refs can splice
        # refs back into the position where markdownify dropped them.
        self.alt_by_filename: dict[str, str] = {}

    def __call__(self, image):
        self._counter += 1
        try:
            alt_text = str(getattr(image, "alt_text", "") or "")
        except Exception:
            alt_text = ""
        content_type = str(image.content_type or "").lower()
        ext = {
            "image/jpeg": "jpeg",
            "image/jpg": "jpg",
            "image/png": "png",
            "image/gif": "gif",
            "image/webp": "webp",
            "image/bmp": "bmp",
            "image/tiff": "tiff",
            "image/svg+xml": "svg",
            "image/jp2": "jp2",
            "image/jpx": "jpx",
        }.get(content_type, content_type.partition("/")[2] or "png")
        ext = ext.split("+", 1)[0]
        filename = f"image_{self._counter}.{ext}"

        self._images_dir.mkdir(parents=True, exist_ok=True)
        try:
            with image.open() as image_bytes:
                data = image_bytes.read()
        except Exception as e:
            # Some authoring tools emit image relationships pointing at parts
            # that don't exist in the archive (Target="../NULL"); mammoth
            # surfaces that as KeyError from zipfile.  One broken image must
            # not fail the whole conversion: substitute a 1x1 placeholder so
            # markdown refs, files on disk and the images list stay consistent.
            logger.warning(
                "DOCX image %s could not be read (%s); substituting 1x1 placeholder",
                filename,
                e,
            )
            self.failed_images += 1
            filename = f"image_{self._counter}.png"
            data = _PLACEHOLDER_PNG

        dest = self._images_dir / filename
        dest.write_bytes(data)

        self.images.append(ImageInfo(filename=filename, data=data))
        self.alt_by_filename[filename] = alt_text
        # mammoth's img_element lets handler attrs override its own alt, and
        # markdownify copies the attribute verbatim — emitting the escaped alt
        # here covers every whitelisted-parent ref in one place (see
        # _escape_alt_text).
        return {
            "src": f"{self._images_dir_name}/{filename}",
            "alt": _escape_alt_text(alt_text),
        }


def _escaped_pattern(text: str) -> str:
    """Regex matching ``text`` whether or not markdownify escaped its specials."""
    return "".join(r"\\?" + re.escape(ch) for ch in text)


def _escape_alt_text(alt: str) -> str:
    """Escape alt text so the emitted ``![alt](src)`` ref stays one ref.

    markdownify passes the HTML alt attribute through **verbatim** (convert_img
    does no markdown escaping), so a raw ``[``/``]`` from the document author's
    ``wp:docPr/@descr`` lands unescaped inside the alt — IMAGE_REF_RE then
    truncates at the first ``]`` and every consumer (evidence hashing, agent
    image lookup, frontend preview rewrite) mis-parses the ref (2026-10-21
    finding; 2.2% of production stock affected).  Backslash-escape brackets
    per CommonMark; newlines would break the single-line ref and collapse to
    spaces.
    """
    alt = alt.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    return re.sub(r"[\r\n]+", " ", alt)


def _repair_dropped_image_refs(
    markdown: str, handler: DirectFileImageHandler, images_dir_name: str
) -> str:
    """Return markdown in which every materialized image is referenced.

    markdownify's ``keep_inline_images_in`` check looks only at the <img>'s
    direct parent tag, so an image inside any non-whitelisted wrapper loses
    its ``![alt](path)`` ref while the file stays on disk (see
    _KEEP_INLINE_IMAGES_IN).  That silently removed review evidence once
    (2026-10-19 incident); never let it happen silently again:

    * collect materialized images the markdown no longer references;
    * when the surviving alt text matches exactly one position, splice the
      ref back in place, restoring positional context for the review agent;
    * otherwise append a trailing repair section so the image stays visible;
    * always log a warning so the drop is observable in parse logs.
    """
    unreferenced = [
        img.filename
        for img in handler.images
        if f"{images_dir_name}/{img.filename}" not in markdown
    ]
    if not unreferenced:
        return markdown

    unrepaired: list[str] = []
    for filename in unreferenced:
        alt = handler.alt_by_filename.get(filename, "")
        ref = f"![{_escape_alt_text(alt)}]({images_dir_name}/{filename})"
        repaired = False
        if alt:
            pattern = _escaped_pattern(alt)
            matches = list(re.finditer(pattern, markdown))
            # exactly one hit, and it is not the alt of an already-present ref
            if len(matches) == 1 and markdown[matches[0].start() - 2 : matches[0].start()] != "![":
                markdown = re.sub(pattern, lambda _m, _ref=ref: _ref, markdown, count=1)
                repaired = True
        if not repaired:
            unrepaired.append(filename)

    logger.warning(
        "DOCX conversion dropped %s inline image ref(s) (non-whitelisted parent "
        "tag); %s spliced back in place, %s appended in repair section: %s",
        len(unreferenced),
        len(unreferenced) - len(unrepaired),
        len(unrepaired),
        ", ".join(unreferenced),
    )

    if unrepaired:
        lines = [
            "",
            "> ⚠️ 解析兜底：以下 "
            f"{len(unrepaired)} 张嵌入图片位于特殊格式段落，正文原位引用在转换中丢失，"
            "现补录于此（图片文件均已正常提取，内容真实存在于原文档，审查时须一并进行核验）：",
            ">",
        ]
        for filename in unrepaired:
            alt = handler.alt_by_filename.get(filename, "")
            lines.append(f"> ![{_escape_alt_text(alt)}]({images_dir_name}/{filename})")
        markdown += "\n" + "\n".join(lines)
    return markdown


# ---- DOCX 盲区结构探测与廉价恢复（2026-10-21 评估，见 doc/workspace/21 号 §八）----
#
# mammoth 只读 document.xml 正文：SmartArt/chart 的 graphicData 分支不产生
# "unrecognised element" warning（零可观测丢弃）、mc:Choice-only 形状整块消失、
# 页眉/页脚 part 完全不读、m:oMath 丢弃仅留日志 warning。这些结构里的审查
# 材料会"无声消失"，agent 只能误判「未提供」。生产存量实测频率（1915 份）：
# SmartArt 22、页眉图 291、公式 15、Choice-only 2、chart 0。
# 对策：字节级探测 + md 文末标注（agent 据此改判「待确认」而非「未提供」），
# 并对 SmartArt/公式文字、页眉图片做有上限的廉价恢复。

_BLIND_SPOT_MAX_ITEMS = 120
_BLIND_SPOT_MAX_CHARS = 2000
_BLIND_SPOT_MAX_MATH = 60
_BLIND_SPOT_MAX_HEADER_IMAGES = 20

# graphicData 的 uri 属性值要整串锚定：只匹配子串会把根元素上的
# xmlns 命名空间声明（如 xmlns:c=".../chart"）也计入，造成误报。
_DIAGRAM_URI_RE = re.compile(
    rb'uri="http://schemas\.openxmlformats\.org/drawingml/2006/diagram"'
)
_CHART_URI_RE = re.compile(
    rb'uri="http://schemas\.openxmlformats\.org/drawingml/2006/chart"'
)

_NOTE_HEADER = (
    "> ⚠️ 解析覆盖提示：原文档含有以下当前解析器不能完整提取的结构。"
    "审查时若涉及对应材料，请标记「待确认（需人工核验原文档）」，"
    "不得仅因解析产物中缺失而判定「未提供」："
)


def _xml_unescape(text: str) -> str:
    for entity, char in (
        ("&lt;", "<"),
        ("&gt;", ">"),
        ("&quot;", '"'),
        ("&apos;", "'"),
        ("&amp;", "&"),
    ):
        text = text.replace(entity, char)
    return text


def _collect_xml_texts(
    xml_bytes: bytes, tag: str, limit_items: int, limit_chars: int
) -> tuple[list[str], int]:
    """Extract the texts of ``tag`` elements (a:t of SmartArt, m:t of formulas)."""
    pattern = re.compile(
        rf"<{re.escape(tag)}(?:\s[^>]*)?>(.*?)</{re.escape(tag)}\s*>".encode(), re.S
    )
    texts: list[str] = []
    total_chars = 0
    omitted = 0
    for match in pattern.finditer(xml_bytes):
        text = _xml_unescape(match.group(1).decode("utf-8", "replace")).strip()
        if not text:
            continue
        if len(texts) >= limit_items or total_chars + len(text) > limit_chars:
            omitted += 1
            continue
        texts.append(text)
        total_chars += len(text)
    return texts, omitted


def _format_recovered_texts(texts: list[str], omitted: int) -> str:
    joined = "、".join(texts)
    if omitted:
        joined += f"…（其余 {omitted} 条省略）"
    return joined


def _recover_part_images(
    zf,
    part_name: str,
    images_dir: Path,
    images_dir_name: str,
    images: list[ImageInfo],
    used_targets: set[str],
) -> tuple[list[str], int]:
    """Materialize images referenced by a header/footer part.

    mammoth never reads those parts, so their images (company letterheads and,
    in some templates, seal scans) vanish without any trace.  Resolve the
    part's image relationships directly and write the media bytes out.
    """
    import posixpath

    rels_name = "word/_rels/" + part_name.split("/", 1)[1] + ".rels"
    try:
        rels_xml = zf.read(rels_name)
    except KeyError:
        return [], 0

    image_targets: dict[str, str] = {}
    for element in re.finditer(rb"<Relationship\b[^>]*>", rels_xml):
        element_xml = element.group(0)
        rid = re.search(rb'Id="([^"]+)"', element_xml)
        rel_type = re.search(rb'Type="([^"]+)"', element_xml)
        target = re.search(rb'Target="([^"]+)"', element_xml)
        if rid and rel_type and target and rel_type.group(1).endswith(b"/image"):
            image_targets[rid.group(1).decode()] = target.group(1).decode()

    try:
        content = zf.read(part_name)
    except KeyError:
        return [], 0
    referenced_rids = set()
    for attr in (b"r:embed", b"r:link", b"r:id"):
        for match in re.finditer(attr + rb'="([^"]+)"', content):
            referenced_rids.add(match.group(1).decode())

    refs: list[str] = []
    skipped = 0
    for rid in referenced_rids:
        target = image_targets.get(rid)
        if not target:
            continue
        part_target = posixpath.normpath(posixpath.join("word", target))
        if part_target in used_targets:
            continue
        if len(used_targets) >= _BLIND_SPOT_MAX_HEADER_IMAGES:
            skipped += 1
            continue
        try:
            data = zf.read(part_target)
        except KeyError:
            continue
        ext = target.rsplit(".", 1)[-1].lower() if "." in target.rsplit("/", 1)[-1] else "png"
        filename = f"headerimg_{len(used_targets) + 1}.{ext}"
        images_dir.mkdir(parents=True, exist_ok=True)
        (images_dir / filename).write_bytes(data)
        used_targets.add(part_target)
        images.append(ImageInfo(filename=filename, data=data))
        refs.append(f"![页眉/页脚图片 {filename}]({images_dir_name}/{filename})")
    return refs, skipped


def _scan_docx_blind_spots(
    zf, images_dir: Path, images_dir_name: str, images: list[ImageInfo]
) -> tuple[str, dict]:
    """Detect mammoth-unreadable structures; recover text/images where cheap.

    Returns ``(markdown_notes, quality_summary)`` — byte-level scans only, no
    XML parse (deterministic on real-world files; validated against the
    production stock scan of 2026-10-21).
    """
    try:
        document_xml = zf.read("word/document.xml")
    except KeyError:
        return "", {}

    lines: list[str] = []
    summary: dict[str, int] = {}

    smartart = len(_DIAGRAM_URI_RE.findall(document_xml))
    chart = len(_CHART_URI_RE.findall(document_xml))
    choice_only = document_xml.count(b"<mc:AlternateContent") - document_xml.count(
        b"<mc:Fallback"
    )
    math_count = document_xml.count(b"<m:oMath")

    if smartart:
        texts: list[str] = []
        omitted = 0
        for name in zf.namelist():
            if name.startswith("word/diagrams/") and name.rsplit("/", 1)[-1].startswith("data"):
                part_texts, part_omitted = _collect_xml_texts(
                    zf.read(name), "a:t", _BLIND_SPOT_MAX_ITEMS, _BLIND_SPOT_MAX_CHARS
                )
                texts.extend(part_texts)
                omitted += part_omitted
        seen: set[str] = set()
        texts = [t for t in texts if not (t in seen or seen.add(t))]
        entry = f"SmartArt 图示 {smartart} 处"
        if texts:
            entry += f"（图内文字已补录、结构丢失：{_format_recovered_texts(texts, omitted)}）"
        else:
            entry += "（内容未能提取）"
        lines.append(entry)
        summary["smartart"] = smartart

    if chart:
        lines.append(f"图表对象 {chart} 处（图表数据未能提取，如涉及报价/业绩数据请人工核验原文档）")
        summary["chart"] = chart

    if choice_only > 0:
        lines.append(
            f"仅现代格式(Choice)的形状/文本框 {choice_only} 处"
            "（该部分文字或图片未能提取）"
        )
        summary["choice_only_shapes"] = choice_only

    if math_count:
        texts, omitted = _collect_xml_texts(
            document_xml, "m:t", _BLIND_SPOT_MAX_MATH, _BLIND_SPOT_MAX_CHARS
        )
        entry = f"数学公式 {math_count} 处"
        if texts:
            entry += f"（公式文字已补录、排版丢失：{_format_recovered_texts(texts, omitted)}）"
        else:
            entry += "（内容未能提取）"
        lines.append(entry)
        summary["math"] = math_count

    recovered_refs: list[str] = []
    part_names = [
        name
        for name in zf.namelist()
        if re.match(r"word/(?:header|footer)\d*\.xml$", name)
    ]
    if part_names:
        used_targets: set[str] = set()
        skipped = 0
        for part_name in part_names:
            refs, part_skipped = _recover_part_images(
                zf, part_name, images_dir, images_dir_name, images, used_targets
            )
            recovered_refs.extend(refs)
            skipped += part_skipped
        if recovered_refs or skipped:
            entry = f"页眉/页脚图片 {len(recovered_refs)} 张（已提取，引用见文末）"
            if skipped:
                entry += f"，另有 {skipped} 张超出提取上限未提取"
            lines.append(entry)
            summary["header_footer_images"] = len(recovered_refs) + skipped

    if not lines:
        return "", summary

    note_lines = ["", _NOTE_HEADER, ">"]
    note_lines.extend(f"> - {line}" for line in lines)
    markdown_notes = "\n".join(note_lines)
    if recovered_refs:
        markdown_notes += "\n\n" + "\n\n".join(recovered_refs)
    logger.warning("DOCX blind spots detected: %s", "; ".join(lines))
    return markdown_notes, summary


class MarkitdownConverter:
    """Markitdown converter for DOCX/DOC/PDF/XLSX files to Markdown format.

    Uses the markitdown library to extract text and images from documents.
    For DOCX/DOC, images are written directly to disk via a custom mammoth image handler.
    For PDF, uses markitdown's built-in PdfConverter for text/tables and PyMuPDF for images.
    For XLSX, converts each visible worksheet to a Markdown table via openpyxl
    (cached formula values; row/column caps; embedded images materialized like DOCX).
    """

    def __init__(
        self,
        timeout: int = 300,
        xlsx_max_rows: Optional[int] = None,
        xlsx_max_cols: Optional[int] = None,
    ):
        self.timeout = timeout
        self.xlsx_max_rows = xlsx_max_rows if xlsx_max_rows is not None else XLSX_MAX_ROWS_PER_SHEET
        self.xlsx_max_cols = xlsx_max_cols if xlsx_max_cols is not None else XLSX_MAX_COLS_PER_SHEET

    def convert(self, file_path: Path, progress_callback=None, images_dir: Path = None) -> ConversionResult:
        if not file_path.exists():
            raise FileNotFoundError(f"文件不存在，请重新上传：{file_path}")

        suffix = file_path.suffix.lower()
        if suffix not in [".docx", ".doc", ".pdf", ".xlsx"]:
            raise ValueError(f"暂不支持 {suffix or '未知'} 格式，请上传 DOCX、DOC、PDF 或 XLSX 文件")

        file_size = file_path.stat().st_size
        logger.info(f"Markitdown conversion: {file_path} ({file_size / (1024 * 1024):.2f}MB)")

        if images_dir is None:
            images_dir = file_path.parent / f"{file_path.stem}_images"

        try:
            if suffix in [".docx", ".doc"]:
                return self._convert_docx(file_path, images_dir, progress_callback)
            elif suffix == ".xlsx":
                return self._convert_xlsx(file_path, images_dir, progress_callback)
            else:
                return self._convert_pdf(file_path, images_dir, progress_callback)

        except MarkitdownConversionError:
            raise
        except Exception as e:
            logger.error(f"Markitdown conversion failed: {e}")
            raise MarkitdownConversionError(f"文档转换失败：{e}")

    def _convert_docx(self, file_path: Path, images_dir: Path, progress_callback) -> ConversionResult:
        """Convert DOCX/DOC while materializing every embedded image.

        MarkItDown's DOCX converter accepts arbitrary keyword arguments but its
        current implementation does not forward ``convert_image`` to Mammoth.
        Calling it therefore produces ``data:image/...;base64`` Markdown and
        leaves the image directory empty.  Invoke Mammoth directly, then apply
        the same HTML-to-Markdown stage so image references remain lightweight
        paths backed by real files.
        """
        import mammoth
        from markdownify import markdownify

        images_dir_name = images_dir.name
        handler = DirectFileImageHandler(images_dir, images_dir_name)
        with file_path.open("rb") as source:
            html_result = mammoth.convert_to_html(
                source,
                convert_image=mammoth.images.img_element(handler),
            )
        for message in html_result.messages:
            logger.warning("Mammoth DOCX conversion warning: %s", message.message)
        markdown_content = markdownify(
            html_result.value,
            heading_style="ATX",
            bullets="-",
            keep_inline_images_in=_KEEP_INLINE_IMAGES_IN,
        ).strip()
        dropped_before_repair = sum(
            1
            for img in handler.images
            if f"{images_dir_name}/{img.filename}" not in markdown_content
        )
        markdown_content = _repair_dropped_image_refs(
            markdown_content, handler, images_dir_name
        )

        # 盲区结构探测与廉价恢复；非 zip（老 .doc 在 mammoth 阶段会响亮失败）
        # 或无盲区时返回空串/空 dict，零影响。
        blind_spot_notes, blind_spot_summary = "", {}
        try:
            import zipfile

            with zipfile.ZipFile(file_path) as zf:
                blind_spot_notes, blind_spot_summary = _scan_docx_blind_spots(
                    zf, images_dir, images_dir_name, handler.images
                )
        except zipfile.BadZipFile:
            pass
        if blind_spot_notes:
            markdown_content += "\n" + blind_spot_notes

        if progress_callback:
            progress_callback(1, 1)

        logger.info(
            "DOCX conversion successful: %s chars, %s materialized images",
            len(markdown_content),
            len(handler.images),
        )
        if handler.failed_images:
            logger.warning(
                "DOCX contained %s unreadable image(s); substituted 1x1 placeholder(s)",
                handler.failed_images,
            )

        return ConversionResult(
            markdown_content=markdown_content,
            images=handler.images,
            page_count=None,
            parse_quality={
                "mammoth_warnings": len(html_result.messages),
                "images_total": len(handler.images),
                "images_failed_placeholder": handler.failed_images,
                "dropped_refs_repaired": dropped_before_repair,
                "blind_spots": blind_spot_summary,
            },
        )

    def _convert_xlsx(self, file_path: Path, images_dir: Path, progress_callback) -> ConversionResult:
        """Convert XLSX to Markdown: one section per visible worksheet.

        - data_only=True reads cached formula results; a formula whose value was
          never cached by Excel reads back as an empty cell.
        - Output per sheet is capped at xlsx_max_rows data rows / xlsx_max_cols
          columns; omitted ranges are flagged inline so the review agent knows
          coverage is partial (review consumes the full markdown, unchunked).
        - Embedded images are materialized to images_dir under the same contract
          as DOCX — certificate screenshots inside spreadsheets are review
          evidence (see the 2026-08-18 missing-table-images incident).  Chart
          objects cannot be rendered without Excel and are only flagged.
        """
        import zipfile

        from openpyxl import load_workbook

        try:
            workbook = load_workbook(filename=str(file_path), data_only=True)
        except zipfile.BadZipFile as exc:
            # 密码保护的 xlsx 是 OLE2 加密容器而非 zip，openpyxl 同样报 BadZipFile
            raise MarkitdownConversionError(
                "Excel 文件无法读取（文件已损坏或为加密文件），请解除密码后另存为 .xlsx 重新上传"
            ) from exc

        images: list[ImageInfo] = []
        sections: list[str] = []
        hidden_sheets: list[str] = []
        sheet_names = list(workbook.sheetnames)

        for sheet_index, sheet_name in enumerate(sheet_names, start=1):
            worksheet = workbook[sheet_name]
            if worksheet.sheet_state != "visible":
                hidden_sheets.append(str(sheet_name))
                continue
            if progress_callback:
                progress_callback(sheet_index, len(sheet_names))
            sections.append(
                self._xlsx_sheet_to_markdown(worksheet, sheet_index, images_dir, images)
            )

        workbook.close()

        markdown_parts = sections or ["（Excel 文件中没有可见工作表）"]
        if hidden_sheets:
            markdown_parts.append(
                f"> 注：已跳过 {len(hidden_sheets)} 个隐藏工作表（{'、'.join(hidden_sheets)}）"
            )
        markdown_content = "\n\n".join(markdown_parts)

        if progress_callback:
            progress_callback(len(sheet_names), len(sheet_names))

        logger.info(
            "XLSX conversion successful: %s chars, %s materialized images, %s visible sheets",
            len(markdown_content),
            len(images),
            len(sections),
        )

        return ConversionResult(
            markdown_content=markdown_content,
            images=images,
            page_count=None,
        )

    def _xlsx_sheet_to_markdown(
        self,
        worksheet,
        sheet_index: int,
        images_dir: Path,
        images: list[ImageInfo],
    ) -> str:
        from openpyxl.utils import get_column_letter

        max_row = worksheet.max_row or 0
        max_col = worksheet.max_column or 0
        effective_cols = min(max_col, self.xlsx_max_cols)
        col_truncated = max_col > self.xlsx_max_cols

        table_lines: list[str] = []
        if effective_cols > 0:
            table_lines.append(
                "| 行号 | "
                + " | ".join(
                    get_column_letter(col) for col in range(1, effective_cols + 1)
                )
                + " |"
            )
            table_lines.append(
                "| " + " | ".join(["---"] * (effective_cols + 1)) + " |"
            )

        kept_rows = 0
        rows_truncated = False
        if effective_cols > 0:
            row_iterator = worksheet.iter_rows(
                min_row=1,
                max_row=max_row,
                max_col=effective_cols,
                values_only=True,
            )
            for row_index, row_values in enumerate(row_iterator, start=1):
                if _xlsx_is_empty_row(row_values):
                    # 空行不占用行数上限也不输出：格式化撑大的已用区域里空行居多
                    continue
                if kept_rows >= self.xlsx_max_rows:
                    rows_truncated = True
                    break
                kept_rows += 1
                table_lines.append(
                    "| "
                    + " | ".join([str(row_index)] + [_xlsx_cell_text(v) for v in row_values])
                    + " |"
                )

        notes: list[str] = []
        if col_truncated:
            notes.append(
                f"> ⚠️ 该工作表共 {max_col} 列，超过列数上限 {self.xlsx_max_cols}，右侧列已省略"
            )
        if rows_truncated:
            notes.append(
                f"> ⚠️ 该工作表数据行数超过行数上限 {self.xlsx_max_rows}，"
                f"仅保留前 {kept_rows} 个非空数据行，其余已省略"
            )
        chart_count = len(getattr(worksheet, "_charts", []) or [])
        if chart_count:
            notes.append(
                f"> ⚠️ 该工作表含 {chart_count} 个图表对象，当前版本未提取图表图像"
            )

        image_refs = self._extract_xlsx_images(worksheet, sheet_index, images_dir, images)

        parts = [f"## {worksheet.title}"]
        if kept_rows:
            # 表格行必须连续（空行会终止 GFM 表格），整表作为一个块参与分节 join
            parts.append("\n".join(table_lines))
        else:
            parts.append("（空工作表）")
        parts.extend(notes)
        parts.extend(image_refs)
        return "\n\n".join(parts)

    @staticmethod
    def _extract_xlsx_images(
        worksheet,
        sheet_index: int,
        images_dir: Path,
        images: list[ImageInfo],
    ) -> list[str]:
        """Materialize embedded worksheet images to disk (DOCX-equivalent contract).

        openpyxl only populates ws._images when Pillow is available; exotic
        formats are re-encoded by Image._data().  One broken image must not
        fail the sheet conversion.
        """
        image_refs: list[str] = []
        for image_index, drawing_image in enumerate(
            getattr(worksheet, "_images", []) or [], start=1
        ):
            try:
                data = drawing_image._data()
                image_format = str(getattr(drawing_image, "format", None) or "png").lower()
                ext = {"jpeg": "jpg", "jpg": "jpg"}.get(image_format, image_format)
                filename = f"sheet{sheet_index}_img{image_index}.{ext}"
                images_dir.mkdir(parents=True, exist_ok=True)
                (images_dir / filename).write_bytes(data)
                images.append(ImageInfo(filename=filename, data=data))
                row_hint = ""
                anchor_from = getattr(getattr(drawing_image, "anchor", None), "_from", None)
                if anchor_from is not None and getattr(anchor_from, "row", None) is not None:
                    row_hint = f"（约第 {anchor_from.row + 1} 行）"
                image_refs.append(
                    f"![工作表内嵌图片 sheet{sheet_index}_img{image_index} {row_hint}]"
                    f"({images_dir.name}/{filename})"
                )
            except Exception as exc:
                logger.warning(
                    "XLSX image %s of sheet %s could not be read: %s",
                    image_index,
                    sheet_index,
                    exc,
                )
        return image_refs

    def _convert_pdf(self, file_path: Path, images_dir: Path, progress_callback=None) -> ConversionResult:
        """Convert PDF file to Markdown using PyMuPDF page-by-page extraction.

        Extracts text and images per page, inserting image references inline
        after each page's text content.

        电子签章 / 签名域 / 图章是注释外观，不在页面资源里，``get_text()`` +
        ``get_images()`` 抽不到；逐页另走 ``PdfAnnotExtractor`` 渲染落图，引用紧跟在
        章压住的那一行正文后面（2026-12-11，doc 46 号 §四）。
        """
        import fitz

        from backend.parsers.pdf_annot_appearances import (
            STATE_SAVED,
            PdfAnnotExtractor,
            annot_records,
            annot_rows,
            coverage_note,
            insert_annot_lines,
        )

        images_dir.mkdir(parents=True, exist_ok=True)
        images_dir_name = images_dir.name

        page_parts: list[str] = []
        all_images: list[ImageInfo] = []
        # 扫描件检测（2026-11-28 复盘 §6.3）：逐页记 (文本字符数, 图片数)，零额外 I/O
        per_page_text_lengths: list[int] = []
        per_page_image_counts: list[int] = []
        # 方向被纠正的页 / 实例、切片被合并的页：每份文档汇总打一行 info，便于复盘时检索
        flipped_pages: set[int] = set()
        flipped_instances = 0
        merged_pages = 0
        # 整页渲染的页（MRC 合成扫描页 / 旋转扫描页），按原因计数
        rendered_pages: dict[str, int] = {}
        annot_extractor = PdfAnnotExtractor()

        doc = fitz.open(str(file_path))
        if doc.is_encrypted:
            doc.close()
            raise MarkitdownConversionError("PDF 文件已加密，请解除密码后重新上传")

        total_pages = len(doc)
        logger.info(f"PDF fitz conversion: {file_path.name}, {total_pages} pages")

        for page_num in range(total_pages):
            page = doc[page_num]
            page_text = page.get_text().strip()
            page_image_refs: list[str] = []
            per_page_text_lengths.append(len(page_text))
            per_page_image_counts.append(0)

            try:
                # 抽图按显示方向落盘（2026-12-21 复盘 50 号 §五）：普通页走原路径、输出逐字节不变，
                # 只有含翻转 / 旋转实例或"整页切横条"的页才纠正方向或合并——见 _display_oriented_page_images
                page_items, image_stats = _display_oriented_page_images(page, doc, page_num + 1)
                # 该页位图数（与是否成功落盘、是否合并无关）：扫描件判定的"有页图"证据，按显示实例数记
                per_page_image_counts[page_num] = image_stats.instance_count
                for filename, image_bytes in page_items:
                    (images_dir / filename).write_bytes(image_bytes)
                    all_images.append(ImageInfo(filename=filename, data=image_bytes))
                    page_image_refs.append(f"![{filename}]({images_dir_name}/{filename})")
                if image_stats.flipped:
                    flipped_pages.add(page_num + 1)
                    flipped_instances += image_stats.flipped
                if image_stats.merged:
                    merged_pages += 1
                if image_stats.composite:
                    rendered_pages[image_stats.composite_reason or "composite"] = (
                        rendered_pages.get(image_stats.composite_reason or "composite", 0) + 1
                    )
            except Exception as e:
                logger.warning(f"Failed to get images from page {page_num + 1}: {e}")

            # 注释外观放在正文、图片都取完之后：提取过程会重新加载页面，之后要改用返回的页面对象
            try:
                page, annot_items = annot_extractor.extract_page(doc, page, page_num + 1)
                for annot in annot_items:
                    if annot.state == STATE_SAVED and annot.data is not None:
                        (images_dir / annot.filename).write_bytes(annot.data)
                        all_images.append(ImageInfo(filename=annot.filename, data=annot.data))
                # 签章引用紧跟在章压住的那一行后面（对不上锚点的退到页末），正文行不动
                page_text = insert_annot_lines(page_text, annot_items, images_dir_name)
            except Exception as e:
                logger.warning(f"Failed to extract annotation appearances on page {page_num + 1}: {e}")

            if page_text:
                page_parts.append(page_text)
            page_parts.extend(page_image_refs)

            if progress_callback:
                progress_callback(page_num + 1, total_pages)

        doc.close()

        if flipped_pages or merged_pages:
            logger.info(
                f"PDF image orientation corrected: {file_path.name}, "
                f"{len(flipped_pages)} pages, {flipped_instances} flipped instances"
                + (f", tiled slices merged on {merged_pages} pages" if merged_pages else "")
            )
        composite_summary: Optional[dict] = None
        if rendered_pages:
            composite_summary = {"rendered_pages": sum(rendered_pages.values()), **rendered_pages}
            logger.info(
                f"PDF composite pages rendered: {file_path.name}, "
                + ", ".join(f"{count} {reason}" for reason, count in sorted(rendered_pages.items()))
                + f" of {total_pages} pages"
            )

        markdown_content = "\n\n".join(page_parts)
        logger.info(f"PDF fitz conversion result: {len(markdown_content)} chars, {len(all_images)} images, {total_pages} pages")

        # 扫描件检测：判定失败不能影响解析结果本身（检测是提示性的）
        scan_detection: Optional[dict] = None
        try:
            from backend.parsers.scan_detection import (
                detect_scanned_pdf,
                page_flags_from_lengths,
            )

            detection = detect_scanned_pdf(
                page_flags_from_lengths(per_page_text_lengths, per_page_image_counts)
            )
            scan_detection = detection.to_dict()
            if detection.is_scanned:
                logger.info(
                    f"PDF scanned-copy detected: {file_path.name}, "
                    f"{detection.no_text_pages}/{detection.total_pages} pages without text layer"
                )
        except Exception as e:
            logger.warning(f"Scanned-copy detection skipped for {file_path.name}: {e}")

        # 注释外观的汇总：有没抽出来的（渲染失败 / 超出上限）在文末标注、进 parse_quality，
        # 调用方据此写 coverage 警告——不能再报 complete
        annot_summary = annot_extractor.summary()
        if annot_summary["total"]:
            logger.info(
                f"PDF annotation appearances: {file_path.name}, {annot_summary}"
            )
            note = coverage_note(annot_summary)
            if note:
                markdown_content += "\n" + note

        return ConversionResult(
            markdown_content=markdown_content,
            images=all_images,
            page_count=total_pages,
            scan_detection=scan_detection,
            parse_quality={
                "pdf_annots": annot_summary,
                **({"pdf_composite": composite_summary} if composite_summary else {}),
            },
            pdf_annots={
                "summary": annot_summary,
                "items": annot_records(annot_extractor.items),
                # 图片预识别表的行：有了它们预识别不再对这些小图发 OCR
                "rows": annot_rows(annot_extractor),
            },
        )


def convert_to_markdown(file_path: Path) -> ConversionResult:
    converter = MarkitdownConverter()
    return converter.convert(file_path)


def _extract_pdf_text_with_fitz(file_path: Path) -> str:
    """Extract text from PDF using PyMuPDF as a fallback when markitdown fails."""
    import fitz

    text_parts = []
    try:
        doc = fitz.open(str(file_path))
        if doc.is_encrypted:
            doc.close()
            raise ValueError("PDF 文件已加密，请解除密码后重新上传")

        max_pages = 500
        for page_num in range(min(len(doc), max_pages)):
            page = doc[page_num]
            try:
                text = page.get_text()
                if text and text.strip():
                    text_parts.append(text.strip())
            except Exception as e:
                logger.warning(f"Failed to extract text from page {page_num + 1}: {e}")
        doc.close()
    except Exception as e:
        logger.error(f"PyMuPDF text extraction failed for {file_path}: {e}")
        raise

    return "\n\n".join(text_parts)


# ---------------------------------------------------------------------------
# PDF 抽图按「显示方向」落盘（2026-12-21 复盘 50 号 §五）
#
# ``page.get_images()`` + ``doc.extract_image(xref)`` 落的是内嵌的原始位图，不管页面上是怎么画的。
# 部分投标文件制作软件（山东港口）把每页切成横条、原图上下翻转存储、再用负行列式矩阵绘制
# （``page.get_image_info()`` 的 transform 满足 a*d - b*c < 0）：落盘的全是倒置横条，OCR / 图片
# 预识别 / 模型看到的都是倒图，生产成批误报「证书镜像不可识别」。
#
# 口径：
# - 普通页（所有实例都是「轴对齐且正行列式」）必须走原来的 ``get_images`` + ``extract_image``
#   路径，文件名、顺序、字节都不变——绝大多数 PDF 完全不受影响；
# - 只有含翻转 / 旋转实例的页、或符合「整页切横条」条件的页才纠正方向或合并；
# - 任何异常都退回原行为，解析不能因此失败。
#
# 注意坐标：``get_image_info`` 的 transform / bbox 在**未旋转**的页面坐标系里，而 ``page.rect``
# 随 /Rotate 变化——比较页宽页高要用未旋转矩形，渲染裁剪要乘 ``rotation_matrix`` 换回去。
# ---------------------------------------------------------------------------

# 单图落盘上限：沿用改动前的「>10MB 跳过」语义
_PDF_IMAGE_MAX_BYTES = 10 * 1024 * 1024
# 合并渲染的长边上限：超大页不至于渲染出几百 MB 的位图
_PDF_MERGE_RENDER_MAX_LONG_SIDE = 4000
_PDF_MERGE_MIN_SLICES = 3
_PDF_MERGE_MIN_WIDTH_RATIO = 0.6
_PDF_MERGE_MAX_X_SPREAD_PT = 2.0
_PDF_MERGE_MAX_GAP_PT = 6.0
_PDF_MERGE_MIN_HEIGHT_RATIO = 0.6
# 条数到了这个数、又满足其余切片条件的，并集不足页高 60% 也合并（生产样本第 5 页：
# 12 条首尾相接、占页高 41%）
_PDF_MERGE_DENSE_SLICES = 6
# 合并图按切片原始分辨率渲染（扫描件小字能否认出来取决于它），上限防超大位图
_PDF_MERGE_MAX_ZOOM = 8.0
_PDF_MERGE_JPEG_QUALITY = 90
# 普通实例的 c 常常是 -0.0，判定轴对齐必须用容差而不是看符号
_PDF_AXIS_TOLERANCE = 1e-6

# 合成扫描页整页渲染（2026-12-29 生产反馈：615 页扫描标书被判「缺目录 / 缺响应书」等 10 条 critical）。
# HP 一体机扫描 + Acrobat「优化扫描页面」产出的 MRC 压缩 PDF：每页两层——背景层 JPEG（只剩红章、
# 文字几乎不可见）+ 前景层 JPEG 挂 JBIG2 ImageMask 模板（黑底白字，靠 /Mask 只画文字像素），页面再
# /Rotate 270。两层的绘制矩阵都是「轴对齐、正行列式」，上面的方向纠正不管；extract_image 原样落盘后，
# 预识别 OCR 对背景层只出碎片、对前景层一个字都出不来——整本标书对审查全盲。
# 口径：只有「原始位图不能代表页面显示」的页才整页按显示方向渲染成一张图，其余页一律走原路径：
# - 合成页：≥2 个实例各覆盖页面 ≥ _PDF_COMPOSITE_MIN_COVER、彼此叠放 ≥ _PDF_COMPOSITE_MIN_OVERLAP、
#   其中至少一个挂 Mask / SMask / ImageMask；
# - 旋转扫描页：/Rotate 非 0、页面没有文字层、有覆盖页面 ≥ _PDF_ROTATED_SCAN_MIN_COVER 的图
#   （原样抽出来是横躺 / 倒置的，OCR 同样认不出）。
_PDF_COMPOSITE_MIN_COVER = 0.5
_PDF_COMPOSITE_MIN_OVERLAP = 0.5
_PDF_ROTATED_SCAN_MIN_COVER = 0.8
_PDF_STENCIL_MASK_KEYS = ("Mask", "SMask", "ImageMask")


def _pdf_merge_tiled_slices_enabled() -> bool:
    """应急开关：``PDF_MERGE_TILED_SLICES`` 取 0/false/no/off 时只纠正方向、不合并切片（默认开）。"""
    return os.environ.get("PDF_MERGE_TILED_SLICES", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _pdf_render_composite_enabled() -> bool:
    """应急开关：``PDF_RENDER_COMPOSITE_PAGES`` 取 0/false/no/off 时合成页 / 旋转扫描页仍原样抽图层（默认开）。"""
    return os.environ.get("PDF_RENDER_COMPOSITE_PAGES", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


@dataclass
class _PdfPageImageStats:
    """一页图片抽取的统计：显示实例数（合并也不变）、被纠正方向的实例数、是否合并、是否整页渲染。"""

    instance_count: int = 0
    flipped: int = 0
    merged: bool = False
    composite: bool = False
    composite_reason: str = ""     # composite（MRC 合成扫描页）/ rotated_scan（旋转扫描页）


def _pdf_instance_kind(transform) -> str:
    """按绘制矩阵给显示实例分类：``plain``（轴对齐、正行列式）/ ``flip``（轴对齐、有翻转）/ ``skew``（其余）。"""
    a, b, c, d = transform[0], transform[1], transform[2], transform[3]
    if abs(b) <= _PDF_AXIS_TOLERANCE and abs(c) <= _PDF_AXIS_TOLERANCE:
        if a >= 0 and d >= 0:
            return "plain"
        return "flip"
    return "skew"


def _pdf_page_unrotated_rect(page):
    """``get_image_info`` 所在的未旋转页面矩形（``page.rect`` 在 /Rotate 非 0 时已经转过了）。"""
    rect = page.rect
    if page.rotation:
        rect = rect * page.derotation_matrix
    return rect


def _pdf_tiled_slice_union(infos: list, page_rect):
    """判定「整页被切成上下相邻的横条」，满足全部条件时返回各条 bbox 的并集，否则 None。

    实例数 ≥ 3；每条宽度 ≥ 页宽 60% 且 x0 / x1 一致（≤2pt）；按 y 排序后相邻间隙 ≤ 6pt；
    并集高度 ≥ 页高 60%（或条数 ≥ 6）。条件刻意收紧：页面上并排的小图、带页眉页脚 logo 的
    扫描页都不该被合并；且只有本就要纠正方向的页才会走到这里（见 _display_oriented_page_images）。
    """
    if len(infos) < _PDF_MERGE_MIN_SLICES:
        return None
    bboxes = [tuple(float(v) for v in info["bbox"]) for info in infos]
    if any(bbox[2] - bbox[0] < _PDF_MERGE_MIN_WIDTH_RATIO * page_rect.width for bbox in bboxes):
        return None
    if max(b[0] for b in bboxes) - min(b[0] for b in bboxes) > _PDF_MERGE_MAX_X_SPREAD_PT:
        return None
    if max(b[2] for b in bboxes) - min(b[2] for b in bboxes) > _PDF_MERGE_MAX_X_SPREAD_PT:
        return None
    rows = sorted(bboxes, key=lambda b: b[1])
    for upper, lower in zip(rows, rows[1:]):
        if lower[1] - upper[3] > _PDF_MERGE_MAX_GAP_PT:
            return None
    union = (
        min(b[0] for b in bboxes),
        min(b[1] for b in bboxes),
        max(b[2] for b in bboxes),
        max(b[3] for b in bboxes),
    )
    union_height = union[3] - union[1]
    if (
        union_height < _PDF_MERGE_MIN_HEIGHT_RATIO * page_rect.height
        and len(bboxes) < _PDF_MERGE_DENSE_SLICES
    ):
        return None
    return union


def _pdf_clamp_zoom(raw_zoom: float, low: float, high: float) -> float:
    if not raw_zoom or raw_zoom <= 0:
        return low
    return min(max(raw_zoom, low), high)


def _pdf_render_page_region(page, bbox, zoom: float, image_format: str = "png") -> bytes:
    """按显示方向渲染页面的一块区域（PNG，或 JPG）。``bbox`` 是未旋转坐标系里的矩形。"""
    import fitz

    clip = fitz.Rect(bbox) & _pdf_page_unrotated_rect(page)
    if clip.is_empty:
        raise ValueError(f"image bbox {bbox} does not intersect the page")
    if page.rotation:
        clip = clip * page.rotation_matrix
    clip = clip & page.rect
    pixmap = page.get_pixmap(clip=clip, matrix=fitz.Matrix(zoom, zoom), alpha=False)
    if image_format == "jpg":
        return pixmap.tobytes("jpg", jpg_quality=_PDF_MERGE_JPEG_QUALITY)
    return pixmap.tobytes("png")


def _pdf_reorient_image(raw: bytes, ext: str, flip_horizontal: bool, flip_vertical: bool) -> tuple[str, bytes]:
    """把原始位图翻转回显示方向。源是 JPEG 的仍存 JPEG（quality=92），否则存 PNG。"""
    import io

    from PIL import Image

    image = Image.open(io.BytesIO(raw))
    image.load()
    if flip_horizontal:
        image = image.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    if flip_vertical:
        image = image.transpose(Image.Transpose.FLIP_TOP_BOTTOM)
    buffer = io.BytesIO()
    if ext in ("jpeg", "jpg"):
        if image.mode not in ("RGB", "L", "CMYK"):
            image = image.convert("RGB")
        image.save(buffer, format="JPEG", quality=92)
        return ext, buffer.getvalue()
    image.save(buffer, format="PNG")
    return "png", buffer.getvalue()


def _pdf_sources_are_jpeg(doc, infos) -> bool:
    """各切片的内嵌位图是否都是 JPEG（只看 XObject 的 Filter，不解码位图）；拿不准按不是处理。"""
    try:
        for info in infos:
            xref = info.get("xref") or 0
            if not xref or "DCTDecode" not in str(doc.xref_get_key(xref, "Filter")[1]):
                return False
        return True
    except Exception:  # noqa: BLE001 — 只是选存储格式，失败就存 PNG
        return False


def _pdf_legacy_page_images(page, doc, page_number: int) -> tuple[list[tuple[str, bytes]], _PdfPageImageStats]:
    """改动前的抽图方式：``get_images`` + ``extract_image``，原样落盘（普通页与异常兜底都用它）。"""
    page_images = page.get_images()
    items: list[tuple[str, bytes]] = []
    for img_index, img in enumerate(page_images):
        try:
            xref = img[0]
            base_image = doc.extract_image(xref)
            image_bytes = base_image["image"]
            image_ext = base_image["ext"]
            if len(image_bytes) > _PDF_IMAGE_MAX_BYTES:
                continue
            filename = f"page_{page_number}_img_{img_index + 1}.{image_ext}"
            items.append((filename, image_bytes))
        except Exception as e:
            logger.warning(f"Failed to extract image {img_index} from page {page_number}: {e}")
    return items, _PdfPageImageStats(instance_count=len(page_images))


def _pdf_image_has_stencil_mask(doc, xref) -> bool:
    """该内嵌位图是否带模板 / 遮罩（Mask、SMask、ImageMask）——挂着这些键的图是叠在别的图上画的图层。"""
    try:
        keys = doc.xref_get_keys(xref)
    except Exception:  # noqa: BLE001 — 读不到键按没有处理
        return False
    return any(key in keys for key in _PDF_STENCIL_MASK_KEYS)


def _pdf_covered_layers(infos: list, page_rect, min_cover: float) -> list:
    """覆盖页面面积 ≥ ``min_cover`` 的实例，返回 ``[(info, 与页面的交叠矩形 fitz.Rect), …]``。"""
    import fitz

    area = abs(page_rect.width * page_rect.height)
    layers = []
    for info in infos:
        box = fitz.Rect(info["bbox"]) & page_rect
        if area > 0 and not box.is_empty and (box.width * box.height) / area >= min_cover:
            layers.append((info, box))
    return layers


def _pdf_boxes_stacked(boxes: list) -> bool:
    """任意两块矩形的交叠面积 ≥ 较小者的 ``_PDF_COMPOSITE_MIN_OVERLAP``：图层是叠着画的，不是并排的。"""
    for i, first in enumerate(boxes):
        for second in boxes[i + 1:]:
            smaller = min(first.width * first.height, second.width * second.height)
            overlap = (first & second).width * (first & second).height
            if smaller > 0 and overlap >= _PDF_COMPOSITE_MIN_OVERLAP * smaller:
                return True
    return False


def _pdf_composite_render_reason(infos: list, doc, page) -> Optional[str]:
    """这一页的原始位图能不能代表页面的显示；不能时返回原因（``composite`` / ``rotated_scan``），否则 None。

    只看版式与 XObject 的键，不解码位图。判定出任何异常都按「能代表」处理（走原路径）。
    """
    if not infos:
        return None
    page_rect = _pdf_page_unrotated_rect(page)
    layers = _pdf_covered_layers(infos, page_rect, _PDF_COMPOSITE_MIN_COVER)
    if len(layers) >= 2:
        masked = any(_pdf_image_has_stencil_mask(doc, info.get("xref") or 0) for info, _box in layers)
        if masked and _pdf_boxes_stacked([box for _info, box in layers]):
            return "composite"
    if page.rotation and not page.get_text().strip():
        if _pdf_covered_layers(infos, page_rect, _PDF_ROTATED_SCAN_MIN_COVER):
            return "rotated_scan"
    return None


def _pdf_render_composite_page(page, doc, infos: list, page_number: int):
    """整页按显示方向渲染成一张图（含 /Rotate 与图层合成），分辨率不低于最高那层的原始分辨率。"""
    stats = _PdfPageImageStats(instance_count=len(infos), composite=True)
    widths = [info["bbox"][2] - info["bbox"][0] for info in infos]
    zoom = _pdf_clamp_zoom(
        max(info["width"] / width for info, width in zip(infos, widths) if width > 0),
        1.0,
        _PDF_MERGE_MAX_ZOOM,
    )
    rect = _pdf_page_unrotated_rect(page)
    long_side = max(rect.width, rect.height) * zoom
    if long_side > _PDF_MERGE_RENDER_MAX_LONG_SIDE:
        zoom *= _PDF_MERGE_RENDER_MAX_LONG_SIDE / long_side
    # 各层都是 JPEG 时也存 JPEG：扫描页存 PNG 体积翻好几倍、动辄超 10MB 上限
    image_format = "jpg" if _pdf_sources_are_jpeg(doc, infos) else "png"
    data = _pdf_render_page_region(page, rect, zoom, image_format)
    if len(data) > _PDF_IMAGE_MAX_BYTES and image_format == "png":
        image_format, data = "jpg", _pdf_render_page_region(page, rect, zoom, "jpg")
    if len(data) > _PDF_IMAGE_MAX_BYTES:
        raise ValueError(f"rendered page is too large ({len(data)} bytes)")
    return [(f"page_{page_number}_img_1.{image_format}", data)], stats


def _pdf_display_oriented_items(page, doc, infos: list, union, page_number: int):
    """新路径：按显示实例逐个落盘；``union`` 非 None 时整页切片合并渲染成一张。"""
    items: list[tuple[str, bytes]] = []
    stats = _PdfPageImageStats(instance_count=len(infos))

    if union is not None:
        try:
            widths = [info["bbox"][2] - info["bbox"][0] for info in infos]
            # 取各切片「原始像素宽 / 显示宽」的最大值：合并图不比原始切片更糊（上限见常量）
            zoom = _pdf_clamp_zoom(
                max(info["width"] / width for info, width in zip(infos, widths) if width > 0),
                1.0,
                _PDF_MERGE_MAX_ZOOM,
            )
            long_side = max(union[2] - union[0], union[3] - union[1]) * zoom
            if long_side > _PDF_MERGE_RENDER_MAX_LONG_SIDE:
                zoom *= _PDF_MERGE_RENDER_MAX_LONG_SIDE / long_side
            # 源切片都是 JPEG 时合并图也存 JPEG：扫描件存 PNG 体积翻好几倍，动辄超 10MB 上限
            image_format = "jpg" if _pdf_sources_are_jpeg(doc, infos) else "png"
            data = _pdf_render_page_region(page, union, zoom, image_format)
            if len(data) > _PDF_IMAGE_MAX_BYTES:
                raise ValueError(f"merged image is too large ({len(data)} bytes)")
            items.append((f"page_{page_number}_img_1.{image_format}", data))
            stats.merged = True
            # 合并图是按显示方向渲染的：其中倒置存储的切片同样是「方向被纠正的实例」，汇总日志里要计入
            # （预发布实测：整页切片的文档会记成 0 页 0 个实例，复盘按这行日志找受影响文档就找不到）
            stats.flipped = sum(1 for info in infos if _pdf_instance_kind(info["transform"]) == "flip")
            return items, stats
        except Exception as e:
            logger.warning(
                f"Failed to merge tiled slices on page {page_number}, extracting slices one by one: {e}"
            )

    for index, info in enumerate(infos, start=1):
        kind = _pdf_instance_kind(info["transform"])
        bbox = tuple(info["bbox"])
        raw: Optional[tuple[str, bytes]] = None
        try:
            xref = info.get("xref") or 0
            if not xref:
                raise ValueError("inline image has no xref")
            base_image = doc.extract_image(xref)
            raw = (base_image["ext"], base_image["image"])
        except Exception as e:
            logger.warning(f"Failed to extract image {index} from page {page_number}: {e}")

        if kind == "plain" and raw is not None:
            # 同一页上轴对齐、正行列式的实例：原始位图本来就是显示方向，原样落盘——与改动前逐字节一致、
            # 不降分辨率。此前它落到下面的渲染分支，最多按 4 倍出图（生产只读冒烟：翻转的整页扫描图
            # 旁边一枚 994×994 的印章图被渲染成 452×452）
            if len(raw[1]) > _PDF_IMAGE_MAX_BYTES:
                logger.warning(f"Skipped image {index} on page {page_number}: larger than 10MB")
                continue
            items.append((f"page_{page_number}_img_{index}.{raw[0]}", raw[1]))
            continue

        if kind == "flip" and raw is not None:
            try:
                ext, data = _pdf_reorient_image(
                    raw[1], raw[0], info["transform"][0] < 0, info["transform"][3] < 0
                )
                if len(data) > _PDF_IMAGE_MAX_BYTES:
                    logger.warning(f"Skipped flipped image {index} on page {page_number}: larger than 10MB")
                    continue
                items.append((f"page_{page_number}_img_{index}.{ext}", data))
                stats.flipped += 1
                continue
            except Exception as e:
                logger.warning(
                    f"Failed to flip image {index} on page {page_number}, rendering it instead: {e}"
                )

        # 非轴对齐 / Pillow 处理失败 / 取不到原始位图：按显示方向渲染
        try:
            bbox_width = bbox[2] - bbox[0]
            zoom = _pdf_clamp_zoom(info["width"] / bbox_width if bbox_width > 0 else 0, 1.0, 4.0)
            data = _pdf_render_page_region(page, bbox, zoom)
            if len(data) > _PDF_IMAGE_MAX_BYTES:
                logger.warning(f"Skipped rendered image {index} on page {page_number}: larger than 10MB")
                continue
            items.append((f"page_{page_number}_img_{index}.png", data))
        except Exception as e:
            logger.warning(f"Failed to render image {index} on page {page_number}: {e}")
            if raw is not None and len(raw[1]) <= _PDF_IMAGE_MAX_BYTES:
                items.append((f"page_{page_number}_img_{index}.{raw[0]}", raw[1]))
    return items, stats


def _display_oriented_page_images(page, doc, page_number: int) -> tuple[list[tuple[str, bytes]], _PdfPageImageStats]:
    """抽出一页的图片，按显示方向返回 ``[(filename, bytes), ...]`` 与统计。

    普通页（全部实例轴对齐、正行列式）走 ``_pdf_legacy_page_images``，输出与改动前逐字节一致；
    原始位图不能代表页面显示的页（MRC 合成扫描页、旋转扫描页）整页渲染成一张；
    含翻转 / 旋转实例的页走 ``_pdf_display_oriented_items``，其中版式是「整页切横条」的把切片
    合并成一张。判定或新路径出任何异常都退回原行为并告警，解析本身不能失败。
    """
    infos = None
    try:
        infos = page.get_image_info(xrefs=True)
    except Exception as e:
        logger.warning(f"Failed to inspect image placement on page {page_number}: {e}")

    if infos is not None:
        # 原始位图不能代表页面显示的页（MRC 合成扫描页 / 旋转扫描页）：整页渲染，不抽图层
        if _pdf_render_composite_enabled():
            try:
                reason = _pdf_composite_render_reason(infos, doc, page)
            except Exception as e:
                reason = None
                logger.warning(f"Failed to check composite layers on page {page_number}: {e}")
            if reason:
                try:
                    items, stats = _pdf_render_composite_page(page, doc, infos, page_number)
                    stats.composite_reason = reason
                    return items, stats
                except Exception as e:
                    logger.warning(
                        f"Failed to render composite page {page_number} ({reason}), "
                        f"falling back to raw extraction: {e}"
                    )

        needs_display_path = any(_pdf_instance_kind(info["transform"]) != "plain" for info in infos)
        union = None
        # 只在本就要纠正方向的页上合并：没有翻转 / 旋转实例的普通页即使版式像切片也走原路径，
        # 输出与改动前逐字节一致
        if needs_display_path and _pdf_merge_tiled_slices_enabled():
            try:
                union = _pdf_tiled_slice_union(infos, _pdf_page_unrotated_rect(page))
            except Exception as e:
                logger.warning(f"Failed to check tiled slices on page {page_number}: {e}")
        if needs_display_path:
            try:
                return _pdf_display_oriented_items(page, doc, infos, union, page_number)
            except Exception as e:
                logger.warning(
                    f"Display-oriented image extraction failed on page {page_number}, "
                    f"falling back to raw extraction: {e}"
                )

    return _pdf_legacy_page_images(page, doc, page_number)


def _extract_pdf_images(file_path: Path, images_dir: Path) -> list[ImageInfo]:
    """Extract embedded images from PDF using PyMuPDF.

    与 ``_convert_pdf`` 共用 ``_display_oriented_page_images``：翻转 / 切片页同样按显示方向落盘，
    不留第二份只做 ``extract_image`` 的实现。
    """
    import fitz

    images: list[ImageInfo] = []

    try:
        doc = fitz.open(str(file_path))
        if doc.is_encrypted:
            logger.warning(f"PDF is encrypted, skipping image extraction: {file_path}")
            doc.close()
            return images

        max_pages = 500
        for page_num in range(min(len(doc), max_pages)):
            page = doc[page_num]
            try:
                page_items, _stats = _display_oriented_page_images(page, doc, page_num + 1)
                for filename, image_bytes in page_items:
                    images_dir.mkdir(parents=True, exist_ok=True)
                    (images_dir / filename).write_bytes(image_bytes)
                    images.append(ImageInfo(filename=filename, data=image_bytes))
            except Exception as e:
                logger.warning(f"Failed to get images from page {page_num + 1}: {e}")

        doc.close()
    except Exception as e:
        logger.warning(f"PDF image extraction failed for {file_path}: {e}")

    return images


def _get_pdf_page_count(file_path: Path) -> Optional[int]:
    """Get PDF page count using PyMuPDF."""
    import fitz

    try:
        doc = fitz.open(str(file_path))
        count = len(doc)
        doc.close()
        return count
    except Exception as e:
        logger.warning(f"Failed to get PDF page count: {e}")
        return None
