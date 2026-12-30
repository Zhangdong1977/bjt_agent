"""任务 18 的单测：痕迹类 8 项（checks_traces）。纯内存拼 docx，不连库。"""
from __future__ import annotations

import pytest

from backend.tests import blind_check_docx_fixtures as fx
from backend.services.blind_check_engine import checks_traces as tr
from backend.services.blind_check_engine.types import FAILED, NOT_APPLICABLE, PASSED
from backend.tests import blind_check_engine_fixtures as ef

pytestmark = pytest.mark.unit


DEFAULT_BODY = ef.structured_body(ef.fx.text_p(ef.LONG))


def build(tmp_path, body: str | None = None, **kwargs):
    """默认：一个标题 + 一段正文（第 2 段）+ 收尾标题；``body=""`` 是真正的空文档。"""
    builder = ef.sample(DEFAULT_BODY if body is None else body, **kwargs)
    return ef.load(builder, tmp_path, "t18.docx")


def test_zero_width_clean(tmp_path):
    document, results = build(tmp_path)
    result = tr.check_no_zero_width(document, results, True)
    assert result.violations == () and result.not_applicable_note is None
    assert "，没有零宽 / 隐形字符" in result.actual_summary


def test_zero_width_violations_per_paragraph(tmp_path):
    """零宽字符逐处定位：一段一条，actual_value 列出每处的偏移与码点；隐藏文字按有效格式判；页眉里的另算。"""
    body = (
        ef.fx.text_p("第一章 总则", '<w:pStyle w:val="Heading1"/>')
        + ef.fx.text_p("投标人\u200b名称：某某公司")
        + ef.fx.p([ef.fx.r("正常文字"), ef.fx.r("隐藏的字", "<w:vanish/>"), ef.fx.r("结尾")])
        + ef.fx.text_p("干净的段落")
        + ef.fx.text_p("第二章 附则", '<w:pStyle w:val="Heading2"/>')
    )
    sect = ef.fx.sect_pr(margins=(1417, 1417, 1417, 1417, 851, 992, 0), headers={"default": "rIdH1"})
    document, results = build(
        tmp_path, body, sect=sect, headers={"header1.xml": ("rIdH1", ef.fx.text_p("\ufeff页眉\u200d文字"))}
    )
    assert [p.text for p in document.paragraphs if p.index in (2, 3, 4)] == [
        "投标人\u200b名称：某某公司", "正常文字隐藏的字结尾", "干净的段落"]
    result = tr.check_no_zero_width(document, results, True)

    paras = [v for v in result.violations if v.story == "main"]
    assert [v.paragraph_index for v in paras] == [2, 3]  # 标题是第 1 段
    first = paras[0]
    assert (first.char_start, first.char_end, first.section_index) == (3, 4, 0)
    assert first.actual_value == [{"offset": 3, "char": "U+200B", "name": "零宽空格"}]
    assert first.detail == "要求不允许零宽 / 隐形字符；本段有 零宽空格×1" and first.location_label == "第 2 段"
    assert first.excerpt == "投标人〔U+200B〕名称：某某公司"  # 摘录里把零宽字符标出来
    second = paras[1]
    assert (second.char_start, second.char_end) == (None, None)  # 只有隐藏文字
    assert second.actual_value == [{"name": "隐藏文字", "chars": 4}]
    assert second.actual_display == "隐藏文字×4"
    header = [v for v in result.violations if v.story == "header-1"]
    assert len(result.violations) == 3
    head = header[0]
    assert (head.paragraph_index, head.char_start, head.char_end, head.section_index) == (None, 0, 4, 0)
    assert head.location_label == "页眉 · 第 1 段（第 1 节）"
    assert head.actual_value == [
        {"offset": 0, "char": "U+FEFF", "name": "零宽不换行空格（BOM）"},
        {"offset": 3, "char": "U+200D", "name": "零宽连接符"},
    ]
    assert "全文 44 个字符里有 隐藏文字×4、零宽空格×1、零宽不换行空格（BOM）×1、零宽连接符×1" == result.actual_summary


def test_zero_width_empty_document(tmp_path):
    document, results = build(tmp_path, "")
    result = tr.check_no_zero_width(document, results, True)
    assert result.not_applicable_note is not None and result.violations == ()


def test_switch_and_unsupported(tmp_path):
    document, results = build(tmp_path)
    for check in tr.ALL_CHECKS:
        assert check(document, results, "是").unsupported is not None
        assert check(document, results, True).unsupported is None


def heading(text: str, level: int = 1) -> str:
    return ef.fx.text_p(text, '<w:pStyle w:val="Heading%d"/>' % level)


def test_revisions_clean_and_switch_note(tmp_path):
    document, results = build(tmp_path)
    result = tr.check_no_revisions(document, results, True)
    assert result.violations == () and result.actual_summary == "没有修订痕迹" and result.notes == ()


def test_revisions_violations(tmp_path):
    """修订：正文里的按段落归并并带字符范围；表格级的不指向段落；页眉里的按位置标签。"""
    p1 = ef.fx.p([
        fx.r("保留"),
        '<w:ins w:id="1" w:author="张三">' + fx.r("插入文字") + "</w:ins>",
        '<w:del w:id="2" w:author="李四">' + fx.run("<w:delText>删除文字</w:delText>") + "</w:del>",
        fx.r("尾"),
    ])
    p2 = fx.p(fx.r("干净的段落"))
    table = fx.table(
        ['<w:tr><w:tc>' + fx.text_p("表内文字") + "</w:tc></w:tr>"],
        '<w:tblPrChange w:id="13" w:author="李四"/>',
        [4000],
    )
    header = fx.p([fx.r("页眉"), '<w:ins w:id="20" w:author="王五">' + fx.r("新页眉文字") + "</w:ins>"])
    sect = fx.sect_pr(margins=(1417, 1417, 1417, 1417, 851, 992, 0), headers={"default": "rIdH1"})
    break_p = fx.p(
        fx.r("分节"), '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/></w:sectPr>'
        '<w:sectPrChange w:id="30" w:author="赵六"><w:sectPr/></w:sectPrChange>')
    document, results = build(
        tmp_path, heading("第一章 总则") + p1 + p2 + break_p + table, sect=sect, headers={"header1.xml": ("rIdH1", header)}
    )
    assert sorted(document.revisions.counts) == ["del", "ins", "sectPrChange", "tblPrChange"]
    result = tr.check_no_revisions(document, results, True)

    main = [v for v in result.violations if v.story == "main"]
    assert [(v.paragraph_index, v.char_start, v.char_end) for v in main] == [(2, 2, 6), (4, None, None), (5, None, None)]
    assert main[0].location_label == "第 2 段"
    assert main[0].actual_value["kinds"] == {"ins": 1, "del": 1}
    assert main[0].actual_value["authors"] == ["张三", "李四"]
    assert main[0].excerpt == "保留插入文字尾（被删除的文字：删除文字）"
    assert main[0].detail == "要求不允许有修订痕迹；本段有 2 处修订（插入×1、删除×1），修订人：张三、李四"
    # 节属性的修订记在带分节符的那一段上（第 4 段），没有字符范围
    section_level = main[1]
    assert (section_level.location_label, section_level.char_start, section_level.section_index) == ("第 4 段", None, 0)
    assert section_level.actual_value["kinds"] == {"sectPrChange": 1}
    assert section_level.detail == "要求不允许有修订痕迹；本段有 1 处修订（节属性变更×1），修订人：赵六"
    # 表格属性的修订：文档模型把它记在表格的首段上 → 按段落定位，没有字符范围
    table_level = main[2]
    assert (table_level.location_label, table_level.char_start, table_level.char_end) == ("第 5 段", None, None)
    assert table_level.actual_value["kinds"] == {"tblPrChange": 1}
    assert "本段有 1 处修订（表格属性变更×1）" in table_level.detail
    # 页眉里的修订：不指向段落
    # 页眉里的修订：不指向段落；这个页眉被第 2 节（节序号 1）引用——分节符那一节没有引用页眉
    head = [v for v in result.violations if v.story == "header-1"]
    assert len(head) == 1
    assert (head[0].paragraph_index, head[0].section_index, head[0].location_label) == (None, 1, "页眉 · 文字上的修订")
    assert head[0].excerpt == "新页眉文字"
    assert result.actual_summary == "5 处修订（插入×2、删除×1、节属性变更×1、表格属性变更×1）"


def test_revisions_track_switch_is_only_a_note(tmp_path):
    """开着「修订」开关但没有修订痕迹：通过，覆盖说明里提醒。"""
    builder = ef.sample(DEFAULT_BODY)
    builder.settings("<w:trackRevisions/>")
    document, results = ef.load(builder, tmp_path, "t18.docx")
    result = tr.check_no_revisions(document, results, True)
    assert result.violations == () and result.notes == (
        "文档的「修订」开关是开着的：之后编辑的内容会继续留下修订痕迹",)


def test_comments_clean(tmp_path):
    document, results = build(tmp_path)
    result = tr.check_no_comments(document, results, True)
    assert result.violations == () and result.actual_summary == "没有批注"


def test_comments_violations(tmp_path):
    """批注：锚在正文段落的按段落定位并带被批注的文字范围；没有锚点的记在「全文」；残留的批注标记也算。"""
    comments = (
        '<w:comment w:id="0" w:author="王五" w:date="2026-12-02T00:00:00Z"><w:p>' + fx.r("这里要改") + "</w:p></w:comment>"
        '<w:comment w:id="3" w:author="马七"><w:p>' + fx.r("没有锚点的批注") + "</w:p></w:comment>"
    )
    p1 = fx.p(['<w:commentRangeStart w:id="0"/>', fx.r("被批注的文字"), '<w:commentRangeEnd w:id="0"/>',
               fx.run('<w:commentReference w:id="0"/>'), fx.r("后")])
    p2 = fx.p([fx.r("残留标记"), '<w:commentRangeStart w:id="9"/>'])
    builder = ef.sample(heading("第一章 总则") + p1 + p2 + heading("第二章 附则", 2))
    builder.comments(comments)
    document, results = ef.load(builder, tmp_path, "t18.docx")
    assert document.comments.count == 2
    result = tr.check_no_comments(document, results, True)

    anchored = [v for v in result.violations if v.paragraph_index == 2]
    assert len(anchored) == 1
    first = anchored[0]
    assert (first.char_start, first.char_end, first.story, first.location_label) == (0, 6, "main", "第 2 段")
    assert first.actual_value == {
        "comment_id": 0, "author": "王五", "initials": None, "date": "2026-12-02T00:00:00Z", "text": "这里要改",
        "anchor": {"story": "main", "part": None, "char_start": 0, "char_end": 6},
    }
    assert first.detail == "要求不得出现批注；这里有 1 条批注，批注人：王五，内容：「这里要改」"
    orphan = [v for v in result.violations if v.paragraph_index == 3]
    assert len(orphan) == 1 and orphan[0].actual_value == {"comment_ids": [9], "author": None, "text": None}
    assert orphan[0].detail == "要求不得出现批注；本段有批注标记（批注 id 9），但批注部件里没有对应内容"
    floating = [v for v in result.violations if v.story == "document"]
    assert len(floating) == 1
    assert (floating[0].paragraph_index, floating[0].char_start, floating[0].char_end) == (None, None, None)
    assert floating[0].location_label == "全文 · 批注 id 3"
    assert floating[0].actual_display == "批注「没有锚点的批注」（马七）"
    assert result.actual_summary == "3 条批注记录，批注人：王五、马七"


# ---------------------------------------------------------------------------
# 水印 / 图片 / 电子签章
# ---------------------------------------------------------------------------

OLE_EXCEL = (
    "<w:object><v:shape id=\"_x0000_i1025\" type=\"#_x0000_t75\" style=\"width:100pt;height:20pt\" o:ole=\"\">"
    '<v:imagedata r:id="rIdImg1" o:title=""/></v:shape>'
    '<o:OLEObject Type="Embed" ProgID="Excel.Sheet.12" ShapeID="_x0000_i1025" DrawAspect="Content" '
    'ObjectID="_123456789" r:id="rIdOle"/></w:object>'
)


def ole_without_progid() -> str:
    return (
        "<w:object><v:shape id=\"_x0000_i1026\" type=\"#_x0000_t75\" style=\"width:100pt;height:20pt\" o:ole=\"\">"
        '<v:imagedata r:id="rIdImg1" o:title=""/></v:shape></w:object>'
    )


def ole_signature_line() -> str:
    return OLE_EXCEL.replace("Excel.Sheet.12", "Office.SignatureLine").replace("_x0000_i1025", "_x0000_i1027")


def with_media(builder):
    builder.part("word/media/seal.png", fx.tiny_png(), fx.CT_PNG)
    builder.relate("rIdImg1", "image", "media/seal.png")
    return builder


def object_par(xml: str) -> str:
    return fx.p([fx.run(xml)])


def graphics_document(tmp_path):
    """正文：行内图片、浮动图片、形状、文本框、Excel 对象、没有 ProgID 的 OLE 对象。"""
    body = (
        heading("第一章 总则")
        + object_par(fx.inline_picture("rIdImg1", name="流程图", docpr_id=1))
        + object_par(fx.anchored_picture("rIdImg1", name="正文里的浮动图", docpr_id=2))
        + object_par(fx.anchored_shape(name="矩形", docpr_id=3))
        + object_par(fx.anchored_text_box(fx.text_p("框内文字"), docpr_id=4))
        + object_par(OLE_EXCEL)
        + object_par(ole_without_progid())
        + heading("第二章 附则", 2)
    )
    builder = with_media(ef.sample(body))
    return ef.load(builder, tmp_path, "t18.docx")


def test_no_image_violations(tmp_path):
    document, results = graphics_document(tmp_path)
    assert [obj.kind for obj in document.objects] == [
        "inline_picture", "anchored_picture", "shape", "text_box", "ole_object", "ole_object"]
    result = tr.check_no_image(document, results, True)
    assert [(v.paragraph_index, v.story, v.char_start, v.char_end) for v in result.violations] == [
        (2, "main", 0, 1), (3, "main", None, None), (7, "main", 0, 1)]
    first = result.violations[0]
    assert first.location_label == "第 2 段" and first.actual_display == "行内图片「流程图」"
    assert first.actual_value["kind"] == "inline_picture" and first.actual_value["image_part"] == "word/media/seal.png"
    assert first.detail == "要求不允许插入图片；这里有一个行内图片「流程图」"
    assert result.violations[1].actual_display == "浮动图片「正文里的浮动图」"
    assert result.violations[2].actual_display == "OLE 对象（图像预览）（未命名）"
    assert result.notes == ("另有 1 个嵌入的 OLE 对象（Excel.Sheet.12×1），按不是图片处理，未计违规",)
    assert result.actual_summary == "3 处图片类对象（行内图片×1、浮动图片×1、OLE 嵌入对象×1）"


def test_no_image_clean(tmp_path):
    document, results = build(tmp_path)
    result = tr.check_no_image(document, results, True)
    assert result.violations == () and result.notes == () and result.actual_summary == "没有图片"


def test_no_watermark_violations(tmp_path):
    word_art = fx.vml_shape(
        "WordArt", style="width:400pt;height:100pt;rotation:315;position:absolute", attrs='type="#_x0000_t136" o:allowincell="f"',
        inner='<v:path textpathok="T"/><v:textpath on="t" fitshape="t" string="绝密文件"/>',
    )
    header = (
        fx.p([fx.run(fx.anchored_picture("rIdImg1", name="PowerPlusWaterMarkObject357476642", descr="水印"))])
        + fx.p([fx.run(word_art)])
        + fx.p([fx.run(fx.anchored_picture("rIdImg1", name="页眉底图", docpr_id=20))])
    )
    body = heading("第一章 总则") + object_par(fx.anchored_picture("rIdImg1", name="正文里的浮动图", docpr_id=21))
    sect = fx.sect_pr(margins=(1417, 1417, 1417, 1417, 851, 992, 0), headers={"default": "rIdH1"})
    builder = with_media(ef.sample(body, sect=sect, headers={"header1.xml": ("rIdH1", header)}))
    builder.rels_for("word/header1.xml", ("rIdImg1", "image", "media/seal.png", False))
    document, results = ef.load(builder, tmp_path, "t18.docx")
    assert [obj.watermark_like for obj in document.objects] == [False, True, True, False]
    result = tr.check_no_watermark(document, results, True)

    assert [(v.story, v.paragraph_index, v.section_index) for v in result.violations] == [("header-1", None, 0), ("header-1", None, 0)]
    picture, art = result.violations
    assert picture.location_label == "页眉里的浮动图片「PowerPlusWaterMarkObject357476642」"
    assert picture.actual_display == "图片水印「PowerPlusWaterMarkObject357476642」"
    assert picture.detail == "要求不允许添加水印；页眉里有一个图片水印（PowerPlusWaterMarkObject357476642）"
    assert art.actual_display == "文字水印「绝密文件」" and art.excerpt == "绝密文件"
    assert art.detail == "要求不允许添加水印；页眉里有一个文字水印（WordArt）"
    # 正文里的同名浮动图不是水印；页眉底图贴着页面放、衬在文字下面 → 判不准
    assert result.undetermined == 1 and result.undetermined_what.startswith("个页眉页脚里的图形")
    assert result.notes == ("页眉页脚里有 1 个图形贴着页面放、衬在文字下面，判不出是不是水印",)
    assert result.actual_summary == "2 个水印（图片水印×1、文字水印×1）"


def test_no_watermark_clean(tmp_path):
    document, results = build(tmp_path)
    result = tr.check_no_watermark(document, results, True)
    assert result.violations == () and result.undetermined == 0 and result.actual_summary == "没有水印"


def test_no_e_signature_violations_and_unknowns(tmp_path):
    seal = object_par(fx.inline_picture("rIdImg1", name="电子公章", descr="公司公章扫描件", docpr_id=1))
    body = heading("第一章 总则") + object_par(ole_signature_line()) + seal + object_par(OLE_EXCEL) + object_par(
        ole_without_progid()) + heading("第二章 附则", 2)
    builder = with_media(ef.sample(body))
    document, results = ef.load(builder, tmp_path, "t18.docx")
    result = tr.check_no_e_signature(document, results, True)
    assert [(v.paragraph_index, v.actual_display) for v in result.violations] == [
        (2, "疑似电子签章：签名行 / 签章对象（ProgID：Office.SignatureLine）（未命名）"),
        (3, "疑似电子签章：名称或替代文字带签章字样的行内图片「电子公章」"),
    ]
    assert result.violations[0].actual_value["prog_id"] == "Office.SignatureLine"
    assert result.violations[1].detail == "要求不允许电子签章；正文里有一个名称或替代文字带签章字样的行内图片「电子公章」"
    # Excel 对象有 ProgID、不是签章 → 不计；没有 ProgID 的 OLE 对象判不准；这张图片已判为签章，不再算判不准
    assert result.undetermined == 1 and result.actual_summary == "2 处疑似电子签章"
    assert result.notes == (tr.PACKAGE_SIGNATURE_NOTE,)


def test_no_e_signature_unknown_picture_needs_confirmation(tmp_path):
    body = heading("第一章 总则") + object_par(fx.inline_picture("rIdImg1", name="流程图", docpr_id=1)) + heading("第二章 附则", 2)
    builder = with_media(ef.sample(body))
    document, results = ef.load(builder, tmp_path, "t18.docx")
    result = tr.check_no_e_signature(document, results, True)
    assert result.violations == () and result.undetermined == 1
    assert "但有 1 张图片 判不出" in result.actual_summary


def test_no_e_signature_clean(tmp_path):
    document, results = build(tmp_path)
    result = tr.check_no_e_signature(document, results, True)
    assert result.violations == () and result.undetermined == 0 and result.actual_summary == "没有发现签名行或签章对象"


# ---------------------------------------------------------------------------
# 文档属性 / 编制软件
# ---------------------------------------------------------------------------

def test_metadata_violations_are_document_level(tmp_path):
    builder = ef.sample(DEFAULT_BODY)
    builder.core("<dc:creator>张三</dc:creator><cp:lastModifiedBy>李四</cp:lastModifiedBy><dc:title>投标文件</dc:title>")
    builder.app("<Company>某某科技有限公司</Company><Manager>王经理</Manager><Template>Normal.dotm</Template>")
    builder.custom('<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" name="项目编号"><vt:lpwstr>ABC-123</vt:lpwstr></property>')
    document, results = ef.load(builder, tmp_path, "t18.docx")
    result = tr.check_metadata(document, results, True)
    assert [(v.location_label, v.excerpt, v.actual_display) for v in result.violations] == [
        ("文档属性 · 作者", "张三", "作者：张三"),
        ("文档属性 · 最后修改者", "李四", "最后修改者：李四"),
        ("文档属性 · 单位", "某某科技有限公司", "单位：某某科技有限公司"),
        ("文档属性 · 负责人", "王经理", "负责人：王经理"),
    ]
    first = result.violations[0]
    # 文档级记录：不指向任何段落
    assert (first.paragraph_index, first.char_start, first.char_end, first.section_index, first.story) == (
        None, None, None, None, "document")
    assert first.actual_value == {"part": "docProps/core.xml", "property": "creator", "label": "作者", "value": "张三"}
    assert first.detail == "要求检查文档作者 / 单位；文档属性「作者」是「张三」"
    assert result.violations[2].actual_value["part"] == "docProps/app.xml"
    # 标题、没有路径的模板名不算身份信息；自定义属性只提醒
    assert result.notes == ("文档有 1 个自定义属性（项目编号），未逐个判断是否带身份信息",)
    assert result.actual_summary == "文档属性里有：作者、最后修改者、单位、负责人"


def test_metadata_clean_and_reminders(tmp_path):
    builder = ef.sample(DEFAULT_BODY)
    builder.app("<Template>Normal.dotm</Template><Application>Microsoft Office Word</Application>")
    document, results = ef.load(builder, tmp_path, "t18.docx")
    result = tr.check_metadata(document, results, True)
    assert result.violations == () and result.notes == ()
    assert result.actual_summary == "文档属性里没有作者、最后修改者、单位、负责人"
    # 带路径的模板名：不算违规，提醒人工看
    builder = ef.sample(DEFAULT_BODY)
    builder.settings(
        '<w:attachedTemplate r:id="rIdTmpl" w:val="C:\\Users\\zhangsan\\Normal.dotm"/><w:removePersonalInformation/>')
    document, results = ef.load(builder, tmp_path, "t18.docx")
    result = tr.check_metadata(document, results, True)
    assert result.violations == ()
    assert result.notes == (
        "文档属性「挂接模板」是「C:\\Users\\zhangsan\\Normal.dotm」，路径里可能带本机用户名，请人工看一眼",
        "文档开着「保存时从文件属性中删除个人信息」",
    )


@pytest.mark.parametrize("application, expected", [
    ("Microsoft Office Word", True), ("Microsoft Word", True), ("Microsoft Macintosh Word", True),
    ("WPS Office", False), ("WPS 文字", False), ("LibreOffice/7.6", False), ("Kingsoft Word", False),
])
def test_is_word_application(application, expected):
    assert tr.is_word_application(application) is expected


def test_check_editor_word_passes(tmp_path):
    builder = ef.sample(DEFAULT_BODY)
    builder.app("<Application>Microsoft Office Word</Application><AppVersion>16.0000</AppVersion>")
    document, results = ef.load(builder, tmp_path, "t18.docx")
    result = tr.check_editor(document, results, True)
    assert result.violations == () and result.undetermined == 0
    assert result.actual_summary == "编制软件：Microsoft Office Word（版本 16.0000）"
    assert result.notes == ("应用程序名由编写软件自行写入文档属性，只能作参考",)


def test_check_editor_wps_is_violation(tmp_path):
    builder = ef.sample(DEFAULT_BODY)
    builder.app("<Application>WPS Office</Application><AppVersion>12.1.0.15336</AppVersion>")
    document, results = ef.load(builder, tmp_path, "t18.docx")
    result = tr.check_editor(document, results, True)
    assert len(result.violations) == 1
    violation = result.violations[0]
    assert (violation.story, violation.paragraph_index, violation.location_label) == ("document", None, "文档属性 · 应用程序")
    assert violation.excerpt == "WPS Office"
    assert violation.actual_value == {
        "part": "docProps/app.xml", "property": "Application", "application": "WPS Office", "app_version": "12.1.0.15336"}
    assert violation.detail == "要求须用 Word 编写；文档属性记录的编制软件是「WPS Office（版本 12.1.0.15336）」"
    assert result.actual_summary == "编制软件：WPS Office（版本 12.1.0.15336）"


def test_check_editor_missing_application_needs_confirmation(tmp_path):
    document, results = build(tmp_path)
    assert document.app_properties.application is None
    result = tr.check_editor(document, results, True)
    assert result.violations == () and result.undetermined == 1
    assert result.actual_summary == "文档属性里没有应用程序名"


# ---------------------------------------------------------------------------
# 降级：无样式文档、空文档；经 runner 的状态
# ---------------------------------------------------------------------------


def test_styleless_document_does_not_change_trace_results(tmp_path):
    """没有样式部件的文档：痕迹类不依赖样式，结论不变（字体这类项会转需人工确认，这里不该跟着降级）。"""
    body = heading("第一章 总则") + fx.text_p("投标人\u200b名称")
    builder = ef.sample(body)
    builder.drop("word/styles.xml")
    document, results = ef.load(builder, tmp_path, "t18.docx")
    assert document.styles is None or any("样式" in message or "styles.xml" in message for message in document.warnings)
    zero = tr.check_no_zero_width(document, results, True)
    assert [v.paragraph_index for v in zero.violations] == [2]
    for check in (tr.check_no_revisions, tr.check_no_comments, tr.check_no_watermark, tr.check_no_image, tr.check_metadata):
        result = check(document, results, True)
        assert result.violations == () and result.undetermined == 0 and result.not_applicable_note is None


def test_runner_statuses(tmp_path):
    """经引擎正式口径：干净文档 → 通过；有违规 → 不通过；文档属性 → 不通过且记录是文档级；开关为否 → 未检查。"""
    document, results = build(tmp_path)
    for key in ("no_zero_width", "no_revisions", "no_watermark", "no_image", "check_metadata"):
        outcome = ef.judge(document, results, ef.item("content", key, True)).outcome
        assert outcome.status == PASSED, key
    outcome = ef.judge(document, results, ef.item("other", "check_editor", True)).outcome
    assert outcome.status == "needs_confirmation"  # 样本没有 docProps/app.xml
    body = heading("第一章 总则") + fx.text_p("正文\u200b文字")
    document, results = build(tmp_path, body)
    judged = ef.judge(document, results, ef.item("content", "no_zero_width", True))
    assert judged.outcome.status == FAILED and judged.outcome.violation_count == 1
    assert judged.outcome.violations[0].paragraph_index == 2
    builder = ef.sample(DEFAULT_BODY)
    builder.app("<Application>WPS Office</Application>")
    document, results = ef.load(builder, tmp_path, "t18.docx")
    judged = ef.judge(document, results, ef.item("other", "check_editor", True))
    assert judged.outcome.status == FAILED
    assert (judged.outcome.violations[0].story, judged.outcome.violations[0].paragraph_index) == ("document", None)
    assert ef.judge(document, results, ef.item("content", "no_zero_width", False)).outcome.status == "skipped"
