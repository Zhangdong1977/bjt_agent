"""任务 19 的单测：身份线索类 3 项（checks_identity）——投标人名称、汉字间夹带字母 / 符号暗号、额外敏感关键词。

模型用桩（换掉 ``call_identity_model``：按块里的位置标签给出应答，可以指定第几次调用失败或返回坏数据），不连库、不联网、
不调真实模型。文档用任务 03 / 07 的夹具纯内存拼 docx。
"""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from backend.services.blind_check_engine import checks_identity as ci
from backend.services.blind_check_engine import runner
from backend.services.blind_check_engine.types import (
    FAILED,
    NEEDS_CONFIRMATION,
    NOT_APPLICABLE,
    NOT_SUPPORTED,
    PASSED,
    finalize,
)
from backend.tests import blind_check_docx_fixtures as fx
from backend.tests import blind_check_engine_fixtures as sx

pytestmark = pytest.mark.unit

SECT = fx.sect_pr(margins=(1417, 1417, 1417, 1417, 851, 992, 0), headers={"default": "rIdH1"}, footers={"default": "rIdF1"})


class FakeModel:
    """假的模型调用：``clues`` / ``marks`` 按位置标签给（只回这一块里出现的标签）；``outcomes[第几次调用]`` 是异常或原始字符串。"""

    def __init__(self) -> None:
        self.calls: list[list[dict[str, str]]] = []
        self.clues: dict[str, list[dict]] = {}
        self.marks: dict[str, list[dict]] = {}
        self.raw_clues: list[dict] = []  # 不管标签在不在这一块都原样给出的线索（测标签抄错）
        self.outcomes: dict[int, object] = {}
        self.gate: asyncio.Event | None = None  # 设了就等到它置位才返回（测调用期间取消）

    async def __call__(self, messages: list[dict[str, str]]) -> str:
        number = len(self.calls) + 1
        self.calls.append(messages)
        if number in self.outcomes:
            outcome = self.outcomes[number]
            if isinstance(outcome, BaseException):
                raise outcome
            return str(outcome)
        if self.gate is not None:
            await self.gate.wait()
        user = messages[-1]["content"]
        found = [entry for label, entries in self.clues.items() if "[%s]" % label in user or "[%s#" % label in user for entry in entries]
        found += list(self.raw_clues)
        marks = [entry for label, entries in self.marks.items() if "[%s]" % label in user for entry in entries]
        return json.dumps({"clues": found, "marks": marks}, ensure_ascii=False)

    @property
    def system(self) -> str:
        return self.calls[0][0]["content"]

    @property
    def users(self) -> list[str]:
        return [messages[-1]["content"] for messages in self.calls]


@pytest.fixture
def model(monkeypatch) -> FakeModel:
    fake = FakeModel()
    monkeypatch.setattr(ci, "call_identity_model", fake)
    return fake


def build(tmp_path, body: str = "", *, core: str = "", app: str = "", custom: str = "", headers=None, footers=None, **kwargs):
    """拼一份文档并读出文档模型。页眉页脚默认是「页眉：某某建设集团」「第 1 页」；``headers={}`` 表示不要。"""
    builder = sx.sample(body, sect=SECT, **kwargs)
    headers = {"header1.xml": ("rIdH1", fx.text_p("页眉：某某建设集团"))} if headers is None else headers
    footers = {"footer1.xml": ("rIdF1", fx.text_p("第 1 页"))} if footers is None else footers
    for name, (rel_id, content) in {**headers, **footers}.items():
        (builder.header if name.startswith("header") else builder.footer)(name, content, rel_id)
    if core:
        builder.core(core)
    if app:
        builder.app(app)
    if custom:
        builder.custom(custom)
    return sx.load(builder, tmp_path, "t19.docx")


def context_of(cancel_event=None, publish=None, items=()):
    return runner.ModelContext(cancel_event=cancel_event, items=tuple(items), task_id="task-19", publish=publish)


def text_p(text: str) -> str:
    return fx.text_p(text)


def table_p(text: str) -> str:
    return fx.table(['<w:tr><w:tc>' + fx.text_p(text) + "</w:tc></w:tr>"], "", [4000])


def textbox_p(text: str) -> str:
    return fx.p(fx.run(fx.anchored_text_box(fx.text_p(text))))


CORE = "<dc:creator>张三</dc:creator><cp:lastModifiedBy>李四</cp:lastModifiedBy><dc:title>某某建设集团投标文件</dc:title>"
APP = "<Company>某某建设集团有限公司</Company><Manager>王经理</Manager><Application>Microsoft Office Word</Application>"
CUSTOM = '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" name="项目编号"><vt:lpwstr>ABC-123</vt:lpwstr></property>'
WPS_CUSTOM = (
    '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" name="KSOProductBuildVer"><vt:lpwstr>2052-12.1.0.23539</vt:lpwstr></property>'
    '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="3" name="ICV"><vt:lpwstr>C8AA6906F06F42A8B0117511C501A992_11</vt:lpwstr></property>'
    '<property fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="4" name="SourceFile"><vt:lpwstr>C:\\Users\\zhangsan\\某某科技\\投标文件.doc</vt:lpwstr></property>'
)


def test_software_internal_properties_are_not_sent_but_user_properties_are(tmp_path):
    """WPS 自己写的内部属性（KSO…、ICV）不交给模型；作者留下的自定义属性（如带本机路径的 SourceFile）照常要研判。"""
    _document, results = build(tmp_path, "", custom=WPS_CUSTOM, headers={}, footers={})

    assert [unit.prop[1] for unit in ci.collect_units(_document)] == ["SourceFile"]
    assert results is not None


# ---------------------------------------------------------------------------
# 不允许出现投标人名称
# ---------------------------------------------------------------------------


BODY = (
    text_p("本项目位于西安市高新区，招标人为西安市高新建设开发有限公司，招标代理机构为陕西某某工程咨询有限公司。")
    + text_p("我公司承诺按招标文件要求组织施工，工期十二个月。")
    + table_p("编制单位：某某建设集团有限公司")
    + textbox_p("文本框：某某建设集团")
)


async def test_identity_clean_document_passes_with_the_method_note(tmp_path, model):
    """模型没有给出线索、规则也没有命中：通过；覆盖说明写明是怎么查的。没有文字的段落不交给模型。"""
    document, results = build(tmp_path, sx.structured_body(text_p("本项目位于西安市高新区。"), text_p("我公司承诺按期完工。")))

    result = await ci.check_no_bidder_name(document, results, True, context_of())

    outcome = finalize(result)
    assert outcome.status == PASSED and outcome.violations == ()
    assert outcome.actual_summary == "没有发现投标人名称、人员、联系方式等身份线索"
    assert outcome.coverage_note == "身份线索由模型分 1 块逐块研判；手机号、邮箱另按规则识别"
    assert len(model.calls) == 1
    user = model.users[0]
    assert "[P2] 本项目位于西安市高新区。" in user and "[H1-1] 页眉：某某建设集团" in user and "[F1-1] 第 1 页" in user
    assert "[P1] 第一章 总则" in user and "第 1/1 块" in user  # 标题、页眉页脚都在取材范围里


async def test_identity_clues_are_verified_and_recorded_per_location(tmp_path, model):
    """模型给的线索按位置回到原文核对：正文段落按段序号、文本框按位置标签、文档属性是文档级记录；每处一条。"""
    document, results = build(tmp_path, sx.structured_body(BODY), core=CORE, app=APP, custom=CUSTOM)
    model.clues = {
        "A-creator": [{"loc": "A-creator", "excerpt": "张三", "type": "property", "reason": "文档作者是具体人名"}],
        "A-company": [{"loc": "A-company", "excerpt": "某某建设集团有限公司", "type": "company", "reason": "文档属性带着单位名"}],
        "B1-1": [{"loc": "B1-1", "excerpt": "某某建设集团", "type": "company", "reason": "文本框里写着投标人名称"}],
        "P4": [
            {"loc": "P4", "excerpt": "某某建设集团有限公司", "type": "company", "reason": "编制单位是投标人"},
            {"loc": "P4", "excerpt": "张三", "type": "person", "reason": "找不到的线索要丢弃"},
        ],
    }

    result = await ci.check_no_bidder_name(document, results, True, context_of())
    outcome = finalize(result)

    assert outcome.status == FAILED and outcome.violation_count == 4
    # 发给模型的材料：文档属性在前，其后文本框、页眉页脚，正文在后（应用程序名不在属性清单里；只有图形占位的段落不送）
    assert [line[1:].split("]")[0] for line in model.users[0].splitlines() if line.startswith("[")] == [
        "A-creator", "A-last_modified_by", "A-company", "A-manager", "A-title", "A-custom-1",
        "B1-1", "H1-1", "F1-1", "P1", "P2", "P3", "P4", "P6",
    ]
    body, box, author, company = outcome.violations
    assert (body.paragraph_index, body.story, body.section_index, body.location_label) == (4, "main", 0, "第 4 段")
    assert (body.char_start, body.char_end, body.excerpt) == (5, 15, "编制单位：某某建设集团有限公司")
    assert body.actual_value == [{
        "type": "company", "type_label": "单位名称", "excerpt": "某某建设集团有限公司", "char_start": 5, "char_end": 15,
        "reason": "编制单位是投标人", "source": "model",
    }]
    assert body.actual_display == "单位名称×1"
    assert body.detail == "要求不允许出现投标人名称；本段有 1 处身份线索：「某某建设集团有限公司」（单位名称：编制单位是投标人）"
    assert (box.story, box.paragraph_index, box.location_label, box.section_index) == ("textbox-1", None, "第 1 个文本框 · 第 1 段", None)
    assert (box.char_start, box.char_end, box.excerpt) == (4, 10, "文本框：某某建设集团")
    for record, label, value in ((author, "文档属性 · 作者", "张三"), (company, "文档属性 · 单位", "某某建设集团有限公司")):
        assert (record.story, record.paragraph_index, record.section_index, record.char_start) == ("document", None, None, None)
        assert (record.location_label, record.excerpt) == (label, value)
    assert author.actual_value[0]["type_label"] == "文档属性" and company.detail.endswith("（单位名称：文档属性带着单位名）")
    assert outcome.actual_summary == "发现 4 处身份线索：单位名称×3、文档属性×1"
    assert "模型给出的 1 处线索在原文里找不到对应文字，已丢弃" in outcome.coverage_note


async def test_identity_rule_contacts_count_even_when_the_model_misses_them(tmp_path, model):
    """手机号、邮箱按规则直接算联系方式线索；模型已报了同一处的、落在引用要求句子里的不重复计。"""
    document, results = build(
        tmp_path,
        sx.structured_body(
            text_p("我公司承诺按期完工。"),
            text_p("联系电话：13912345678，邮箱：zhangsan@example.com，传真：010-88886666。"),
            text_p("投标文件中不得出现13912345678这类联系方式。"),
        ),
        headers={},
    )
    model.clues = {"P3": [{"loc": "P3", "excerpt": "13912345678", "type": "contact", "reason": "留了手机号"}]}

    result = await ci.check_no_bidder_name(document, results, True, context_of())
    outcome = finalize(result)

    assert outcome.status == FAILED and outcome.violation_count == 1
    record = outcome.violations[0]
    assert [(item["excerpt"], item["source"], item["type_label"]) for item in record.actual_value] == [
        ("13912345678", "model", "联系方式"), ("zhangsan@example.com", "rule", "邮箱"),
    ]
    assert (record.char_start, record.char_end) == (5, 40)
    assert "「zhangsan@example.com」（邮箱：文档里出现了邮箱，可联系到具体的人或单位）" in record.detail
    assert "另有 1 处手机号 / 邮箱落在引用要求的句子里，未计" in outcome.coverage_note
    assert "传真" not in record.detail  # 传真号规则不认，模型也没报


async def test_identity_prompt_rules_out_quoted_requirements_and_names_the_parties(tmp_path, model):
    """提示词里写明：引用招标要求的句子、招标人 / 代理机构等参与方、泛指的自称都不算身份线索；输出是带位置标签的 JSON。"""
    document, results = build(tmp_path, sx.structured_body(text_p(sx.LONG)), headers={})

    await ci.check_no_bidder_name(document, results, True, context_of())

    system = model.system
    for required in ("不得出现投标人名称", "招标人、招标代理机构", "「我公司」「本公司」「本单位」", '"clues"', '"loc"', '"excerpt"', '"type"', '"reason"'):
        assert required in system
    assert model.calls[0][0]["role"] == "system" and model.calls[0][1]["role"] == "user"


async def test_identity_header_and_footer_clues_point_to_the_story(tmp_path, model):
    """页眉页脚里的线索按故事名 + 位置标签定位（页眉带引用它的节序号），不占用正文段序号。"""
    document, results = build(tmp_path, sx.structured_body(text_p(sx.LONG)))
    model.clues = {
        "H1-1": [{"loc": "H1-1", "excerpt": "某某建设集团", "type": "company", "reason": "页眉里写着公司名"}],
        "F1-1": [{"loc": "F1-1", "excerpt": "第 1 页", "type": "other", "reason": "页脚只有页码"}],
    }

    outcome = finalize(await ci.check_no_bidder_name(document, results, True, context_of()))

    header, footer = outcome.violations
    assert (header.story, header.section_index, header.location_label) == ("header-1", 0, "页眉 · 第 1 段（第 1 节）")
    assert (header.paragraph_index, header.char_start, header.char_end, header.excerpt) == (None, 3, 9, "页眉：某某建设集团")
    assert (footer.story, footer.section_index, footer.location_label, footer.char_start) == ("footer-1", 0, "页脚 · 第 1 段（第 1 节）", 0)


async def test_identity_excerpt_must_be_found_verbatim(tmp_path, model):
    """摘录在原文里逐字找得到才采信：位置标签对不上、摘录抄错、摘录为空的丢弃并计数；汉字之间抄丢空格的仍算找到；
    只有三个字的摘录太短、核对不了，同样丢弃。"""
    document, results = build(
        tmp_path, sx.structured_body(fx.p([fx.r("联 系 人："), fx.r("张三丰")]), text_p("干净段落")), headers={}, footers={}
    )
    model.clues = {
        "P2": [
            {"loc": "P2", "excerpt": "张三丰", "type": "person", "reason": "只抄了名字，太短"},
            {"loc": "P2", "excerpt": "联系人：张三丰", "type": "person", "reason": "汉字之间的空格抄丢了也算"},
            {"loc": "P2", "excerpt": "", "type": "person", "reason": "空摘录"},
            {"loc": "P9", "excerpt": "张三丰", "type": "person", "reason": "标签对不上"},
        ],
        "P3": [{"loc": "P3", "excerpt": "不存在的文字", "type": "company", "reason": "抄错了"}],
    }

    outcome = finalize(await ci.check_no_bidder_name(document, results, True, context_of()))

    assert outcome.violation_count == 1
    record = outcome.violations[0]
    assert (record.paragraph_index, record.char_start, record.char_end, record.excerpt) == (2, 0, 9, "联 系 人：张三丰")
    assert [(item["excerpt"], item["reason"]) for item in record.actual_value] == [("联 系 人：张三丰", "汉字之间的空格抄丢了也算")]
    assert "模型给出的 4 处线索在原文里找不到对应文字，已丢弃" in outcome.coverage_note


def labels_of(message: dict[str, str]) -> list[str]:
    return [line[1:].split("]")[0] for line in message["content"].splitlines() if line.startswith("[")]


async def test_identity_over_the_chunk_limit_reports_what_was_not_seen(tmp_path, model, monkeypatch):
    """块数超过上限：只研判前几块，其余位置计入判不准 → 需人工确认，覆盖说明写明从哪一段起没有看。"""
    monkeypatch.setattr(ci, "CHUNK_CHARS", 120)
    monkeypatch.setattr(ci, "MAX_CHUNKS", 2)
    paragraphs = [text_p("第 %d 段：本项目按招标文件要求组织施工，工期十二个月。" % number) for number in range(1, 13)]
    document, results = build(tmp_path, sx.structured_body(*paragraphs), headers={}, footers={})

    result = await ci.check_no_bidder_name(document, results, True, context_of())
    outcome = finalize(result)

    judged = {label for messages in model.calls for label in labels_of(messages[-1])}
    unseen = [unit for unit in ci.collect_units(document) if unit.label not in judged]
    assert len(model.calls) == 2 and judged
    assert unseen and result.undetermined == len(unseen)
    assert outcome.status == NEEDS_CONFIRMATION
    assert "超过单次研判上限（2 块）；从正文第 %d 段起的 %d 个位置没有交给模型，需人工确认" % (
        unseen[0].paragraph.index, len(unseen)) in outcome.coverage_note


async def test_identity_stops_judging_when_the_time_budget_runs_out(tmp_path, model, monkeypatch):
    """模型研判总用时超过预算：后面的块不再交给模型，计入判不准并写明从哪一段起没看；已经查出的线索照常保留。"""
    monkeypatch.setattr(ci, "CHUNK_CHARS", 120)
    monkeypatch.setattr(ci, "MODEL_ITEM_TIME_BUDGET_SECONDS", 0)
    paragraphs = [text_p("第 %d 段：本项目按招标文件要求组织施工，工期十二个月。" % number) for number in range(1, 9)]
    document, results = build(tmp_path, sx.structured_body(*paragraphs), headers={}, footers={})
    model.clues = {"P2": [{"loc": "P2", "excerpt": "第 1 段：本项目按招标文件要求组织施工", "type": "other", "reason": "示例"}]}
    original = model.__call__

    async def slow(messages):
        await asyncio.sleep(0.02)  # 每次调用都要花一点时间，预算（0 秒）从第二块起就算用完
        return await original(messages)

    monkeypatch.setattr(ci, "call_identity_model", slow)

    result = await ci.check_no_bidder_name(document, results, True, context_of())
    outcome = finalize(result)

    judged = {label for messages in model.calls for label in labels_of(messages[-1])}
    unjudged = [unit for unit in ci.collect_units(document) if unit.label not in judged]
    assert len(model.calls) == 1 and unjudged and result.undetermined == len(unjudged)
    assert outcome.status == FAILED and outcome.violation_count == 1
    assert "模型研判用时超过 0 秒的预算；从正文第 %d 段起的 %d 个位置没有交给模型，需人工确认" % (
        unjudged[0].paragraph.index, len(unjudged)) in outcome.coverage_note


async def test_identity_cancelled_between_chunks_stops_at_once(tmp_path, model, monkeypatch):
    """块与块之间看取消信号：被取消就抛 SchemeCheckCancelled，后面的块不再调模型。"""
    monkeypatch.setattr(ci, "CHUNK_CHARS", 120)
    paragraphs = [text_p("第 %d 段：本项目按招标文件要求组织施工，工期十二个月。" % number) for number in range(1, 9)]
    document, results = build(tmp_path, sx.structured_body(*paragraphs), headers={})
    cancel = asyncio.Event()

    original = model.__call__

    async def _cancel_after_first(messages):
        answer = await original(messages)
        cancel.set()
        return answer

    monkeypatch.setattr(ci, "call_identity_model", _cancel_after_first)

    with pytest.raises(runner.SchemeCheckCancelled):
        await ci.check_no_bidder_name(document, results, True, context_of(cancel_event=cancel))

    assert len(model.calls) == 1


async def test_identity_cancelled_while_a_call_is_in_flight(tmp_path, model, monkeypatch):
    """单次调用进行中被取消：不等它返回，撤回这次调用并抛 SchemeCheckCancelled。"""
    document, results = build(tmp_path, sx.structured_body(text_p(sx.LONG)), headers={})
    model.gate = asyncio.Event()
    cancel = asyncio.Event()
    loop = asyncio.get_running_loop()
    loop.call_later(0.05, cancel.set)

    with pytest.raises(runner.SchemeCheckCancelled):
        await asyncio.wait_for(ci.check_no_bidder_name(document, results, True, context_of(cancel_event=cancel)), timeout=2)


async def test_identity_model_failure_never_passes(tmp_path, model):
    """模型调用失败 / 返回无法解析：这一项落需人工确认并写明「模型研判未完成」；失败原因里长的密钥样字符串被打码。"""
    document, results = build(
        tmp_path, sx.structured_body(text_p(sx.LONG), text_p("我公司承诺按期完工。")), headers={}, footers={}
    )

    model.outcomes[1] = RuntimeError("Error code: 402 - key sk-abcdefghijklmnopqrstuvwxyz0123456789 rejected")
    result = await ci.check_no_bidder_name(document, results, True, context_of())
    outcome = finalize(result)
    assert outcome.status == NEEDS_CONFIRMATION and result.undetermined == 4
    assert "第 1 块（共 1 块）模型研判未完成（RuntimeError：Error code: 402 - key … rejected），涉及 4 个位置，需人工确认" in outcome.coverage_note
    assert "sk-abcdef" not in outcome.coverage_note
    assert "另有一部分位置模型研判未完成" in outcome.actual_summary

    model.calls.clear()
    model.outcomes[1] = "抱歉，我无法完成这个任务。"
    outcome = finalize(await ci.check_no_bidder_name(document, results, True, context_of()))
    assert outcome.status == NEEDS_CONFIRMATION and "模型返回的内容无法解析" in outcome.coverage_note

    model.calls.clear()
    model.outcomes[1] = asyncio.TimeoutError()
    outcome = finalize(await ci.check_no_bidder_name(document, results, True, context_of()))
    assert "调用超时（%d 秒内没有返回）" % ci.MODEL_CALL_TIMEOUT_SECONDS in outcome.coverage_note


async def test_identity_failure_keeps_real_violations_and_still_fails(tmp_path, model):
    """一部分块失败：已查出的线索照常不通过，同时把没研判的部分写进覆盖说明。"""
    document, results = build(tmp_path, sx.structured_body(text_p("联系电话：13912345678。")), headers={}, footers={})
    model.outcomes[1] = ConnectionError("连接被重置")

    result = await ci.check_no_bidder_name(document, results, True, context_of())
    outcome = finalize(result)

    assert outcome.status == FAILED and outcome.violation_count == 1 and result.undetermined == 2
    assert "另有 2 个位置（模型研判未完成）（判不准），未计入" in outcome.coverage_note
    assert "模型研判未完成（ConnectionError：连接被重置），涉及 3 个位置" in outcome.coverage_note


async def test_identity_switch_empty_document_and_progress(tmp_path, model):
    """机器值不是开关 → 暂不支持；空文档 → 不适用；只有文档属性也要研判；进度事件带已处理 / 总块数。"""
    document, results = build(tmp_path, "", headers={}, footers={})
    assert (await ci.check_no_bidder_name(document, results, True, context_of())).not_applicable_note is not None
    assert (await ci.check_no_bidder_name(document, results, "是", context_of())).unsupported is not None
    assert model.calls == []

    events: list = []
    document, results = build(tmp_path, "", core=CORE, headers={}, footers={})
    model.clues = {"A-creator": [{"loc": "A-creator", "excerpt": "张三", "type": "property", "reason": "作者是人名"}]}
    outcome = finalize(await ci.check_no_bidder_name(document, results, True, context_of(publish=lambda kind, data: events.append((kind, data)))))

    assert outcome.status == FAILED and outcome.violations[0].story == "document"
    assert [(kind, data["phase"], data["checked_chunks"]) for kind, data in events] == [
        ("status", "model_checking", 0), ("status", "model_checking", 1),
    ]
    assert events[0][1]["total_chunks"] == 1 and events[0][1]["item_key"] == "no_bidder_name" and events[0][1]["status"] == "running"


# ---------------------------------------------------------------------------
# 不允许汉字间夹带字母 / 符号暗号
# ---------------------------------------------------------------------------


def test_cipher_candidate_rules():
    """候选 = 汉字之间（可隔空格）夹带的英文字母串或图形符号；字母加数字的组合、常用标点、编号符号不算。"""
    assert ci.cipher_candidates("交ABB接质量☆保证工程按GB50300标准施工。") == [(1, 4, "ABB"), (7, 8, "☆")]
    assert ci.cipher_candidates("本工程按 GB 50300 标准施工，工期 12 个月。") == []
    assert ci.cipher_candidates("太行★区，第一章、第二节——第三节…完") == [(2, 3, "★")]
    assert ci.cipher_candidates("采用 PLC 控制；室温26℃；步骤①完成；噪声dB(A)") == [(3, 6, "PLC")]
    assert ci.cipher_candidates("使用WindowsXP系统") == [(2, 11, "WindowsXP")]


async def test_cipher_only_paragraphs_with_candidates_go_to_the_model(tmp_path, model):
    """含候选的段落才交模型，行末列出候选；模型判为暗号的必须是该段候选之一，每段一条记录。"""
    document, results = build(
        tmp_path,
        sx.structured_body(
            text_p("交ABB接质量☆保证工程按GB50300标准施工。"),
            text_p("本工程采用BIM技术进行深化设计，主要设备采用PLC控制。"),
            text_p("项目组织机构框图见图1-1。"),
        ),
    )
    model.marks = {
        "P2": [
            {"loc": "P2", "text": "ABB", "reason": "汉字之间夹着无意义的字母串"},
            {"loc": "P2", "text": "☆", "reason": "质量与保证之间插了一个星号"},
            {"loc": "P2", "text": "×", "reason": "不是候选的符号"},
        ],
    }

    result = await ci.check_no_cipher_mark(document, results, True, context_of())
    outcome = finalize(result)

    assert [labels_of(messages[-1]) for messages in model.calls] == [["P2", "P3"]]
    assert "｜候选：ABB、☆" in model.users[0] and "｜候选：BIM、PLC" in model.users[0]
    assert "不得出现投标人名称" not in model.system and "暗号" in model.system
    assert outcome.status == FAILED and outcome.violation_count == 1
    record = outcome.violations[0]
    assert (record.paragraph_index, record.char_start, record.char_end, record.location_label) == (2, 1, 8, "第 2 段")
    assert record.actual_value == [
        {"text": "ABB", "count": 1, "reason": "汉字之间夹着无意义的字母串", "source": "model", "spans": [[1, 4]]},
        {"text": "☆", "count": 1, "reason": "质量与保证之间插了一个星号", "source": "model", "spans": [[7, 8]]},
    ]
    assert record.actual_display == "ABB、☆"
    assert record.detail == (
        "要求不允许汉字间夹带字母 / 符号暗号；本段有 2 处疑似暗号：「ABB」（汉字之间夹着无意义的字母串）、"
        "「☆」（质量与保证之间插了一个星号）"
    )
    assert outcome.actual_summary == "发现 2 处疑似暗号（ABB、☆），涉及 1 个段落"
    assert "（4 处候选，分 1 块交模型研判）" in outcome.coverage_note
    assert "模型给出的 1 处暗号在原文里找不到对应文字，已丢弃" in outcome.coverage_note


async def test_cipher_without_candidates_or_with_terms_passes(tmp_path, model):
    """没有候选就不调模型；候选都是术语时通过，并写明看了多少处候选。"""
    document, results = build(
        tmp_path,
        sx.structured_body(text_p("交ABB接质量☆保证工程。"), text_p("本工程采用BIM技术进行深化设计。")),
        headers={}, footers={},
    )
    outcome = finalize(await ci.check_no_cipher_mark(document, results, True, context_of()))
    assert outcome.status == PASSED and outcome.violations == ()
    assert outcome.actual_summary == "汉字之间夹带英文字母或图形符号的位置共 3 处，经模型研判没有暗号"
    assert len(model.calls) == 1

    document, results = build(tmp_path, sx.structured_body(text_p("本工程按 GB 50300 标准施工，工期 12 个月。")), headers={}, footers={})
    outcome = finalize(await ci.check_no_cipher_mark(document, results, True, context_of()))
    assert outcome.status == PASSED and len(model.calls) == 1  # 没有候选：不调模型，调用次数还是 1
    assert outcome.actual_summary == "汉字之间没有夹带英文字母或图形符号的位置"


async def test_cipher_model_failure_needs_confirmation(tmp_path, model):
    document, results = build(tmp_path, sx.structured_body(text_p("交ABB接质量保证工程。")), headers={}, footers={})
    model.outcomes[1] = RuntimeError("模型服务暂不可用")

    result = await ci.check_no_cipher_mark(document, results, True, context_of())
    outcome = finalize(result)

    assert outcome.status == NEEDS_CONFIRMATION and result.undetermined == 1
    assert "第 1 块（共 1 块）模型研判未完成（RuntimeError：模型服务暂不可用），涉及 1 个位置，需人工确认" in outcome.coverage_note
    assert (await ci.check_no_cipher_mark(document, results, "是", context_of())).unsupported is not None


# ---------------------------------------------------------------------------
# 额外敏感关键词（确定性匹配）
# ---------------------------------------------------------------------------


async def test_extra_keywords_hits_need_no_model_and_skip_quoted_requirements(tmp_path, model):
    """关键词逐个在文字和文档属性里找，命中即违规，不调模型；落在引用要求句子里的不计。"""
    document, results = build(
        tmp_path,
        sx.structured_body(
            text_p("本项目由某某科技集团有限公司承建。"),
            table_p("联系人：张三"),
            text_p("投标文件中不得出现「某某科技」字样。"),
            text_p("张三承诺按期完工。"),
        ),
        core="<dc:creator>张三</dc:creator>",
        headers={"header1.xml": ("rIdH1", fx.text_p("页眉：某某科技"))},
    )

    outcome = finalize(ci.check_extra_keywords(document, results, ["某某科技", "张三"]))

    assert model.calls == []
    assert outcome.status == FAILED and outcome.violation_count == 5
    keyword, contact, promise, header, author = outcome.violations
    assert (keyword.paragraph_index, keyword.char_start, keyword.char_end) == (2, 4, 8)
    assert keyword.actual_value == [{"keyword": "某某科技", "char_start": 4, "char_end": 8}]
    assert keyword.actual_display == "「某某科技」×1"
    assert keyword.detail == "要求不得出现额外敏感关键词；本段命中 1 处：「某某科技」×1"
    assert (contact.paragraph_index, contact.char_start, contact.char_end, contact.excerpt) == (3, 4, 6, "联系人：张三")
    assert (promise.paragraph_index, promise.char_start, promise.excerpt) == (5, 0, "张三承诺按期完工。")
    assert (header.story, header.location_label, header.char_start, header.char_end) == ("header-1", "页眉 · 第 1 段（第 1 节）", 3, 7)
    assert (author.story, author.location_label, author.excerpt) == ("document", "文档属性 · 作者", "张三")
    assert outcome.actual_summary == "命中 5 处：「张三」×3、「某某科技」×2"
    assert outcome.coverage_note == (
        "关键词按文字逐个匹配，不区分英文字母的大小写；另有 1 处命中落在「不得出现……」这类引用要求的句子里，未计"
    )


def test_extra_keywords_value_shapes_and_empty_documents(tmp_path):
    """取值为空 → 不适用；写法不支持 → 暂不支持；没有文字的文档 → 不适用；英文字母不分大小写。"""
    document, results = build(tmp_path, sx.structured_body(text_p("设备由 ACME Corp 供货。")), headers={}, footers={})

    assert finalize(ci.check_extra_keywords(document, results, [])).status == NOT_APPLICABLE
    assert finalize(ci.check_extra_keywords(document, results, "")).status == NOT_APPLICABLE
    assert ci.check_extra_keywords(document, results, {"a": 1}).unsupported is not None
    outcome = finalize(ci.check_extra_keywords(document, results, "acme、供货"))
    assert outcome.status == FAILED and outcome.violations[0].actual_display == "「ACME」×1、「供货」×1"

    empty, results = build(tmp_path, "", headers={}, footers={})
    assert finalize(ci.check_extra_keywords(empty, results, ["a"])).status == NOT_APPLICABLE
    assert ci.extra_keywords_of("a、b;b，c\nd") == ["a", "b", "c", "d"]


# ---------------------------------------------------------------------------
# 在引擎里的走法（登记之后）
# ---------------------------------------------------------------------------


def test_the_three_items_are_registered():
    from backend.services.blind_check_engine.registry import CHECKS, implemented_keys

    for key in (("content", "no_bidder_name"), ("content", "no_cipher_mark"), ("content", "extra_keywords")):
        assert key in implemented_keys() and CHECKS[key].category is None
    assert CHECKS[("content", "no_bidder_name")].model_func is ci.check_no_bidder_name
    assert CHECKS[("content", "no_cipher_mark")].model_func is ci.check_no_cipher_mark
    assert CHECKS[("content", "extra_keywords")].model_func is None  # 关键词是确定性匹配，不调模型


async def test_engine_runs_the_model_path_and_the_sync_path_never_passes(tmp_path, model):
    """同步调用对模型检查项只得到「暂不支持」（不调模型、不判通过）；协程路径调模型并记到任务名下的上下文。"""
    document, results = build(tmp_path, sx.structured_body(text_p("联系电话：13912345678。")), headers={}, footers={})
    item = sx.item("content", "no_bidder_name", True, raw="是")

    judged = runner.evaluate_item(document, results, item, items=(item,), warnings=document.warnings)
    assert judged.outcome.status == NOT_SUPPORTED and "本项需要模型研判，未执行" in judged.outcome.coverage_note
    assert model.calls == []

    judged = await runner.evaluate_model_item(document, results, item, items=(item,), task_id="task-19")
    assert judged.outcome.status == FAILED and judged.outcome.violation_count == 1 and len(model.calls) == 1


async def test_unread_content_turns_a_clean_result_into_needs_confirmation(tmp_path, model):
    """文档里有没读进来的内容块：模型没查出线索也不判通过，转需人工确认。"""
    document, results = build(tmp_path, sx.structured_body(text_p(sx.LONG)), headers={}, footers={})
    document.warnings.append("未读取的外部引入内容块：altChunk")
    item = sx.item("content", "no_cipher_mark", True, raw="是")

    judged = await runner.evaluate_model_item(document, results, item, items=(item,), warnings=document.warnings)

    assert judged.outcome.status == NEEDS_CONFIRMATION and model.calls == []
    assert "文档模型有不完整之处（未读取的外部引入内容块：altChunk）" in judged.outcome.coverage_note


async def test_run_scheme_check_runs_all_three_items(tmp_path, model, monkeypatch):
    """方案快照里三项都有：两个模型项走协程路径并发进度，关键词项走同步路径；违规合计进任务汇总。"""
    document, results = build(
        tmp_path, sx.structured_body(text_p("交ABB接，本项目由某某科技集团承建。")), headers={}, footers={}
    )
    model.clues = {"P2": [{"loc": "P2", "excerpt": "某某科技集团", "type": "company", "reason": "写着承建单位的名称"}]}
    model.marks = {"P2": [{"loc": "P2", "text": "ABB", "reason": "汉字之间夹着无意义字母"}]}
    monkeypatch.setattr(runner, "task_document_path", _async(tmp_path / "doc.docx"))
    monkeypatch.setattr(runner, "load_docx", lambda _path: document)
    monkeypatch.setattr(runner, "classify_document", lambda _document: results)
    persisted: list = []

    async def _persist(_db, _task, evaluated):
        persisted.append(list(evaluated))
        return True

    monkeypatch.setattr(runner, "persist_outcomes", _persist)
    items = [
        sx.item("content", "no_bidder_name", True, raw="是"),
        sx.item("content", "no_cipher_mark", True, raw="是"),
        sx.item("content", "extra_keywords", ["某某科技"], raw="某某科技"),
    ]
    task = SimpleNamespace(
        id="task-19",
        scheme_snapshot={
            "name": "示例", "source_kind": "paste", "official_scheme_id": None, "requirement_text": "不得出现投标人名称",
            "billing": {"mode": "paid"},
            "items": [{**vars(item), "source": {"kind": "paste"}} for item in items],
        },
    )
    events: list = []

    outcome = await runner.run_scheme_check(
        task, SimpleNamespace(), cancel_event=asyncio.Event(), publish=lambda kind, data: events.append((kind, data))
    )

    assert outcome["status"] == "completed" and outcome["violation_count"] == 3
    assert [one.outcome.status for one in persisted[0]] == [FAILED, FAILED, FAILED]
    assert [data["item_key"] for kind, data in events if data.get("phase") == "model_checking"] == [
        "no_bidder_name", "no_bidder_name", "no_cipher_mark", "no_cipher_mark",
    ]
    checked = [data for kind, data in events if data.get("phase") == "item_checked"]
    assert [(data["item_key"], data["item_status"], data["violation_count"]) for data in checked] == [
        ("no_bidder_name", FAILED, 1), ("no_cipher_mark", FAILED, 1), ("extra_keywords", FAILED, 1),
    ]


def _async(value):
    async def _get(*_args, **_kwargs):
        return value

    return _get


async def test_model_call_disables_thinking_reuses_the_client_and_records_usage(monkeypatch):
    """模型调用（客户端换成桩，不联网）：关闭思考、超时取模块常量；同一事件循环复用客户端；成功 / 出错各记一笔用量，
    冒烟脚本关掉记用量时一笔不记。限流要连 Redis，这里不走（rate_limit=False）。"""
    import weakref

    import backend.services.llm_factory as factory
    import backend.services.usage_recorder as recorder

    seen: dict = {}

    class _Client:
        async def generate(self, messages):
            seen["calls"] = seen.get("calls", 0) + 1
            seen["messages"] = messages
            if seen.get("fail"):
                raise RuntimeError("模型服务暂不可用")
            return SimpleNamespace(
                content='{"clues": []}',
                usage=SimpleNamespace(
                    prompt_tokens=120, completion_tokens=7, total_tokens=127,
                    prompt_tokens_details=SimpleNamespace(cached_tokens=100),
                ),
            )

    def _create(timeout=None, *, thinking=True):
        seen["timeout"], seen["thinking"] = timeout, thinking
        return _Client()

    recorded: list = []
    monkeypatch.setattr(factory, "create_llm_client", _create)
    monkeypatch.setattr(ci, "_model_clients", weakref.WeakKeyDictionary())
    monkeypatch.setattr(recorder, "record_llm_usage", lambda **kwargs: recorded.append(kwargs))
    messages = [{"role": "user", "content": "你好"}]

    reply = await ci.call_model_once(messages, rate_limit=False)

    assert (reply.content, reply.prompt_tokens, reply.completion_tokens, reply.total_tokens) == ('{"clues": []}', 120, 7, 127)
    assert reply.cached_tokens == 100 and reply.latency_ms >= 0
    assert seen["thinking"] is False and seen["timeout"] == ci.MODEL_CALL_TIMEOUT_SECONDS
    assert [(message.role, message.content) for message in seen["messages"]] == [("user", "你好")]
    assert recorded[0]["status"] == "success" and recorded[0]["extra_raw_usage"] == {"_scene": ci.USAGE_SCENE}

    await ci.call_model_once(messages, rate_limit=False, record_usage=False)
    assert seen["calls"] == 2 and len(recorded) == 1  # 复用客户端；不记用量

    seen["fail"] = True
    with pytest.raises(RuntimeError):
        await ci.call_model_once(messages, rate_limit=False)
    assert recorded[-1]["status"] == "error" and recorded[-1]["error_message"] == "模型服务暂不可用"
    # ci.call_identity_model 是检查函数用的入口（限流与记用量都开着）：限流要连 Redis，不在单测里走


def test_model_output_is_normalised_before_it_is_verified():
    """模型抄写时的常见走样都能对回原文：定位标签带方括号 / 写成「第 N 段」、摘录两侧带引号或用省略号连接两处、
    汉字之间抄丢空格、类型写成中文。"""
    assert ci._normalize_label("[P5]") == "P5" and ci._normalize_label("第 5 段") == "P5"
    assert ci._normalize_label("B1-2#1") == "B1-2" and ci._normalize_label("【A-creator】") == "A-creator"
    assert ci._normalize_label("A-Custom-2") == "A-custom-2" and ci._normalize_label("不知道") == ""
    assert ci.clue_type_of("单位名称") == "company" and ci.clue_type_of("Person") == "person" and ci.clue_type_of("随便") == "other"

    unit = ci.Unit("P5", "投标人：某某科技集团 联系人：张三", "投标人：某某科技集团\t联系人：张三", tuple(range(17)))
    assert ci.locate_excerpt(unit, "「联系人：张三」") == (11, 17, 11, 17)
    assert ci.locate_excerpt(unit, "某某……联系人：张三") == (11, 17, 11, 17)  # 省略号连接两处：取找得到的、够长的那一段
    assert ci.locate_excerpt(unit, "某某科技集团联系人") == (4, 14, 4, 14)
    assert ci.locate_excerpt(unit, "某某……") is None and ci.locate_excerpt(unit, "张三") is None  # 太短，核对不了
    assert ci.locate_excerpt(unit, None) is None


async def test_a_clue_labelled_on_the_wrong_row_is_moved_to_where_the_text_is(tmp_path, model):
    """表格里模型把行号抄错一行：摘录在同一块的相邻行里逐字找得到，就记到那一行并在覆盖说明里写明；哪都没有的丢弃。"""
    document, results = build(
        tmp_path,
        sx.structured_body(
            table_p("开户银行"),
            table_p("中国建设银行西安高新区支行"),
            table_p("银行账号"),
            text_p("交ABB接质量保证工程。"),
            text_p("本工程采用BIM技术。"),
        ),
        headers={}, footers={},
    )
    model.clues = {
        "P2": [{"loc": "P2", "excerpt": "中国建设银行西安高新区支行", "type": "contact", "reason": "抄错了行号"}],
    }
    model.raw_clues = [
        {"loc": "P9", "excerpt": "银行账号", "type": "code", "reason": "标签认不出，但文字在块里"},
        {"loc": "P2x", "excerpt": "哪一行都没有的文字", "type": "other", "reason": "找不到"},
    ]
    model.marks = {"P6": [{"loc": "P6", "text": "ABB", "reason": "抄错了行号"}]}

    result = await ci.check_no_bidder_name(document, results, True, context_of())
    outcome = finalize(result)

    assert outcome.violation_count == 2
    assert [(v.paragraph_index, v.char_start, v.char_end) for v in outcome.violations] == [(3, 0, 13), (4, 0, 4)]
    assert "模型给出的 2 处线索标错了行，已按原文改到同一块里找得到的位置" in outcome.coverage_note
    assert "模型给出的 1 处线索在原文里找不到对应文字，已丢弃" in outcome.coverage_note

    result = await ci.check_no_cipher_mark(document, results, True, context_of())
    outcome = finalize(result)
    assert outcome.violation_count == 1 and outcome.violations[0].paragraph_index == 5
    assert "模型给出的 1 处暗号标错了行" in outcome.coverage_note


