"""Unit tests for AI编标（bid-wizard）primitives.

风格照 test_bid_generation.py：纯函数 + 注册表断言（HTTP 层由 E2E 覆盖；
文末 TestWizardLifecycleApi 为 2026-09-09 联调缺陷的 API 层回归，用 conftest 的 client/auth_headers）。
"""

import pytest
from decimal import Decimal
from sqlalchemy import select
from types import SimpleNamespace

from backend.agent.bid_wizard_agent import (
    _bound_suggested_materials,
    build_chart_plan_text,
    build_material_index_text,
    build_requirements_text,
    estimate_index_points,
    estimate_tokens,
    merge_questionnaire_answers,
    normalize_questionnaire,
    normalize_spec,
    parse_chunk_ref_mapping,
    parse_chunk_refs,
    render_chunk_file,
    render_index_markdown,
    split_material_chunks,
)
from backend.models import (
    TASK_MODEL_BY_KIND,
    BidWizardSection,
    BidWritingTask,
    BidWizardIndexTask,
    BidWizardQaTask,
)
from backend.services.sales import multiplier_for_task
from backend.services.task_lifecycle import _TASK_NAMES, _TASK_QUEUES


# ------------------------------------------------------------------ 分段索引


def test_split_material_chunks_by_headings_and_size():
    markdown = (
        "# 公司简介\n\n我司成立于2010年，专注于智慧城市领域。\n\n"
        "## 业绩\n\n" + "某项目交付内容。" * 200 + "\n\n"
        "## 资质\n\nISO9001 认证。"
    )
    chunks = split_material_chunks(markdown, max_chars=500)
    assert len(chunks) >= 3
    assert chunks[0]["heading"] == "公司简介"
    assert chunks[0]["no"] == 1
    # 超长段落被硬切，每段不超过上限（允许切点回退）
    assert all(len(chunk["text"]) <= 500 for chunk in chunks)
    headings = [chunk["heading"] for chunk in chunks]
    assert "业绩" in headings and "资质" in headings
    # location = 标题路径（§5.3 frontmatter「原文定位」），子标题带父级链
    assert chunks[0]["location"] == "公司简介"
    performance = next(chunk for chunk in chunks if chunk["heading"] == "业绩")
    assert performance["location"] == "公司简介 > 业绩"


def test_split_material_chunks_empty_and_numbering():
    assert split_material_chunks("") == []
    # 小段合并且无标题边界：两个短段打包进同一 chunk
    chunks = split_material_chunks("第一段。\n\n第二段。")
    assert [chunk["no"] for chunk in chunks] == [1]
    assert "第一段" in chunks[0]["text"] and "第二段" in chunks[0]["text"]
    # 无标题的段落回退为「第 N 段」定位
    assert chunks[0]["location"] == "第1段"


def test_render_index_and_chunk_files():
    chunks = [
        {"no": 1, "heading": "业绩", "location": "公司简介 > 业绩", "text": "某智慧园区项目，合同额 1200 万。"}
    ]
    metas = {1: {"summary": "智慧园区业绩", "keywords": ["智慧园区", "1200万"]}}
    index_md = render_index_markdown(chunks, metas)
    assert "智慧园区业绩" in index_md and "1200万" in index_md
    chunk_file = render_chunk_file(chunks[0], metas[1])
    assert chunk_file.startswith("<!--")
    assert "location: 公司简介 > 业绩" in chunk_file
    assert "某智慧园区项目" in chunk_file


def test_estimate_tokens_magnitude():
    assert estimate_tokens(10_000) == 7_000
    assert estimate_tokens(0) == 1


def test_estimate_index_points_positive_and_monotonic():
    small = estimate_index_points(1_000, Decimal("1"))
    large = estimate_index_points(100_000, Decimal("1"))
    # 价目缺失的环境允许 None；有值则必须为正且随 token 量级不减
    if small is not None:
        assert small >= 1
    if small is not None and large is not None:
        assert large >= small
    # 倍率放大点数（同口径线性）
    if small is not None:
        doubled = estimate_index_points(1_000, Decimal("2"))
        assert doubled is not None and doubled >= small


def test_bound_suggested_materials_shape_and_bounds():
    items = _bound_suggested_materials(
        [
            {"name": "项目班子人员职称证书清单", "reason": "评分办法要求提供拟投入人员资格证书"},
            {"name": "", "reason": "空名丢弃"},
            "not-a-dict",
            *[
                {"name": f"素材{i}", "reason": "x" * 500}
                for i in range(10)  # 超出 8 项截断
            ],
        ]
    )
    assert len(items) == 8
    assert items[0] == {"name": "项目班子人员职称证书清单", "reason": "评分办法要求提供拟投入人员资格证书"}
    assert all(len(item["reason"]) <= 200 for item in items)
    assert _bound_suggested_materials(None) == []
    assert _bound_suggested_materials(["x"]) == []


def test_bound_suggested_materials_filters_business_entries():
    """2026-10-23 商务屏蔽：素材建议只面向技术标，商务证明类材料名称硬过滤丢弃。"""
    items = _bound_suggested_materials(
        [
            {"name": "检测报告", "reason": "技术参数要求"},
            {"name": "类似业绩合同", "reason": "资格要求近三年类似业绩不少于 2 项"},
            {"name": "营业执照副本", "reason": "资格审验"},
            {"name": "近三年财务审计报告", "reason": "资格审查"},
            {"name": "纳税及社保证明", "reason": "资格审查"},
            {"name": "报价一览表", "reason": "商务评分"},
            {"name": "商务条款响应/偏离表", "reason": "商务响应"},
            {"name": "厂家技术授权书", "reason": "技术响应"},  # 技术类，保留
        ]
    )
    assert [item["name"] for item in items] == ["检测报告", "厂家技术授权书"]


def test_wizard_response_strips_stored_business_questions():
    """2026-10-23 商务屏蔽：存量问卷里已落库的商务问题在出参时一并过滤（历史数据兜底）。"""
    from datetime import datetime

    from backend.schemas.bid_wizard import WizardResponse

    now = datetime(2026, 10, 23, 12, 0, 0)
    payload = dict(
        id="w1",
        project_id="p1",
        stage="requirement",
        status="idle",
        analysis=None,
        questionnaire={
            "questions": [
                {"id": "q1", "topic": "商务", "question": "报价策略？"},
                {"id": "q2", "topic": "业绩", "question": "近年类似项目业绩清单？"},
                {"id": "q3", "topic": "交付", "question": "交付周期多长？"},
                {"id": "q4", "topic": "资质", "question": "ISO9001 证书编号与有效期？"},
            ]
        },
        requirements=None,
        spec=None,
        spec_previous=None,
        spec_confirmed_at=None,
        requirements_stale=False,
        spec_stale=False,
        error_message=None,
        created_at=now,
        updated_at=now,
    )
    body = WizardResponse(**payload)
    assert [q["id"] for q in body.questionnaire["questions"]] == ["q3", "q4"]


# ------------------------------------------------------------------ 问卷与需求


def test_normalize_questionnaire_ids_and_bounds():
    payload = {
        "questions": [
            {"question": "交付周期多长？", "topic": "交付", "why": "招标要求 60 天内交付",
             "suggested_answer": "45 天（来源：素材#3）", "source": "素材#3", "inferred": False},
            {"question": "", "topic": "商务"},  # 空问题被丢弃
            {"question": "项目经理是谁？", "suggested_answer": "建议张三（常见做法）", "inferred": True},
        ]
    }
    questionnaire = normalize_questionnaire(payload)
    assert [q["id"] for q in questionnaire["questions"]] == ["q1", "q2"]
    assert questionnaire["questions"][0]["action"] is None
    assert questionnaire["questions"][1]["inferred"] is True
    assert normalize_questionnaire({"questions": []}) == {"questions": []}


def test_normalize_questionnaire_filters_business_questions():
    # 2026-10-23 商务屏蔽：prompt 之外的第二道防线——商务问题在 normalize 即被丢弃，
    # 带「技术/人员/体系」语境的资质/业绩提问（技术标信息）不误杀。
    questionnaire = normalize_questionnaire(
        {"questions": [
            {"question": "请提供营业执照与财务审计报告", "topic": "资质"},
            {"question": "近年类似项目业绩清单？", "topic": "业绩"},
            {"question": "报价与商务条款响应怎么写？", "topic": "商务"},
            {"question": "公司资质证书等级？", "topic": "资质"},
            {"question": "项目班子人员的技术职称与业绩？", "topic": "人员"},
            {"question": "技术偏离表如何响应？", "topic": "技术"},
            {"question": "ISO9001 证书编号与有效期？", "topic": "资质"},
            {"question": "交付周期多长？", "topic": "交付"},
        ]}
    )
    assert [q["question"] for q in questionnaire["questions"]] == [
        "项目班子人员的技术职称与业绩？",
        "技术偏离表如何响应？",
        "ISO9001 证书编号与有效期？",
        "交付周期多长？",
    ]


def test_merge_questionnaire_answers_actions():
    questionnaire = normalize_questionnaire(
        {"questions": [
            {"question": "交付周期？", "suggested_answer": "45 天", "inferred": False},
            {"question": "培训计划？", "suggested_answer": "上线后集中培训两天", "inferred": True},
            {"question": "项目经理？", "suggested_answer": "张三", "inferred": True},
        ]}
    )
    merged = merge_questionnaire_answers(
        questionnaire["questions"] and {"questions": questionnaire["questions"]},
        [
            {"question_id": "q1", "action": "answered", "answer": "50 天"},
            {"question_id": "q2", "action": "adopted", "answer": None},
            {"question_id": "q3", "action": "skipped", "answer": None},
            {"question_id": "q404", "action": "answered", "answer": "无效 id 忽略"},
        ],
    )
    questions = merged["questions"]
    assert questions[0]["effective_answer"] == "50 天"
    assert questions[1]["effective_answer"] == "上线后集中培训两天"
    assert questions[2]["effective_answer"] is None


def test_build_requirements_text_skips_unanswered_and_flags_inferred():
    requirements = {
        "questions": [
            {"topic": "交付", "question": "交付周期？", "effective_answer": "50 天", "inferred": False, "action": "answered"},
            {"topic": "培训", "question": "培训计划？", "effective_answer": "上线后集中培训两天", "inferred": True, "action": "adopted"},
            # 2026-10-23 商务屏蔽：存量 requirements 里已答的商务问答不再进入下游 prompt
            {"topic": "商务", "question": "报价策略？", "effective_answer": "按成本加成 8%", "inferred": True, "action": "adopted"},
            {"topic": "人员", "question": "项目经理？", "effective_answer": None, "action": "skipped"},
        ]
    }
    text = build_requirements_text(requirements)
    assert "50 天" in text
    assert "AI 推断，请确认" in text  # adopted + inferred 标记
    assert "按成本加成" not in text  # 商务问答被过滤
    assert "项目经理" not in text  # skipped 不进下游
    assert build_requirements_text(None) == "无"


# ------------------------------------------------------------------ Spec


def test_normalize_spec_keeps_summary_and_charts():
    spec = normalize_spec(
        [
            {"title": "1.1 公司简介", "level": 2, "summary": "引用业绩素材",
             "article_count": 3, "text_count": 500,
             "charts": [{"type": "mermaid", "title": "组织架构图", "points": "三层架构"},
                        {"type": "bogus", "title": "异常类型归一为表格"},
                        {"type": "table", "title": ""}]},
            {"title": "施工组织设计", "level": 1},
            {"title": "深层跳级", "level": 6},
        ]
    )
    # 首节点 level=2 被平滑为 1（防 "0.1"）；跳级被夹到 prev+1
    assert [node["node_id"] for node in spec] == ["1", "2", "2.1"]
    assert spec[0]["title"] == "公司简介"  # 数字前缀剥离 + summary/charts 双键匹配
    assert spec[0]["summary"] == "引用业绩素材"
    charts = spec[0]["charts"]
    assert charts is not None and len(charts) == 2  # 空标题图表被丢弃
    assert charts[0]["type"] == "mermaid" and charts[0]["points"] == "三层架构"
    assert charts[1]["type"] == "table"  # 非法类型归一
    assert spec[2]["level"] == 2
    assert normalize_spec([]) == []


def test_build_chart_plan_text():
    assert "无" in build_chart_plan_text({"charts": None})
    text = build_chart_plan_text(
        {"charts": [{"type": "table", "title": "开标一览表", "points": "报价构成"},
                    {"type": "mermaid", "title": "进度横道图", "points": None}]}
    )
    assert "[表格] 开标一览表：报价构成" in text
    assert "[mermaid 图（存量）] 进度横道图" in text


def test_build_chart_plan_text_bidfig_vocab():
    """2026-10-24 图表词汇与 bidfig 原语对齐：pie/bar/arch/flow/seq/gantt 各得标签。"""
    text = build_chart_plan_text({"charts": [
        {"type": "pie", "title": "人员结构"},
        {"type": "bar", "title": "指标对比"},
        {"type": "arch", "title": "架构"},
        {"type": "flow", "title": "流程"},
        {"type": "seq", "title": "时序"},
        {"type": "gantt", "title": "进度"},
        {"type": "unknown-kind", "title": "未知"},
    ]})
    assert "[占比图（bidfig pie）]" in text
    assert "[柱状对比图（bidfig bar）]" in text
    assert "[架构图（bidfig arch）]" in text
    assert "[流程图（bidfig flow）]" in text
    assert "[时序图（bidfig seq）]" in text
    assert "[横道图（bidfig gantt）]" in text
    assert "[图] 未知" in text  # 未知类型回落通用图标签


def test_bound_charts_accepts_bidfig_types():
    """spec 规范化不再把新图型钳成 table（2026-10-24 前的唯一词表是 table|mermaid）。"""
    from backend.agent.bid_wizard_agent import _bound_charts
    charts = _bound_charts([
        {"type": "pie", "title": "a"}, {"type": "bar", "title": "b"},
        {"type": "gantt", "title": "c"}, {"type": "seq", "title": "d"},
        {"type": "谁都不认识", "title": "e"},
    ])
    assert [c["type"] for c in charts] == ["pie", "bar", "gantt", "seq", "table"]


def test_spec_prompt_chart_vocab_matches_primitives():
    from backend.agent.bid_wizard_agent import SPEC_USER_TEMPLATE
    assert "table|pie|bar|arch|flow|seq|gantt" in SPEC_USER_TEMPLATE


# ------------------------------------------------------------------ 素材检索 refs


def test_parse_chunk_refs_validation():
    valid = {"doc-1", "doc-2"}
    refs = parse_chunk_refs(
        {"chunks": ["doc-1#3", "doc-2#01", "doc-1#x", "doc-404#1", "doc-1#3", "bad"]},
        valid,
    )
    assert refs == ["doc-1#3", "doc-2#1"]
    assert len(parse_chunk_refs({"chunks": [f"doc-1#{i}" for i in range(100)]}, valid)) == 60


def test_parse_chunk_ref_mapping_only_known_nodes():
    mapping = parse_chunk_ref_mapping(
        {"mapping": {"1": ["doc-1#2"], "404": ["doc-1#1"], "2": "bad"}},
        {"doc-1"},
        ["1", "2"],
    )
    assert mapping == {"1": ["doc-1#2"], "2": []}


def test_build_material_index_text_prefixes_docs():
    text = build_material_index_text([("doc-1", "业绩.docx", "| 1 | 业绩 | 摘要 | 关键词 |")])
    assert text.startswith("【素材 doc-1｜业绩.docx】")


# ------------------------------------------------------------------ 注册表


def test_dispatch_registry_wizard_kinds():
    assert _TASK_NAMES["bid_wizard_index"] == "backend.tasks.bid_wizard_tasks.run_bid_wizard_index"
    assert _TASK_NAMES["bid_wizard_write"] == "backend.tasks.bid_wizard_tasks.run_bid_wizard_write"
    assert _TASK_QUEUES["bid_wizard_index"] == "generation"
    assert _TASK_QUEUES["bid_wizard_write"] == "generation"
    # 同步问答微任务不走 outbox（不应出现在派发注册表里）
    assert "bid_wizard_qa" not in _TASK_NAMES


def test_task_models_expose_reconcile_timestamps():
    """reconcile 结算兜底对 TASK_MODEL_BY_KIND 全部模型统一引用 started_at/completed_at。

    缺列会让兜底任务每轮 AttributeError 崩溃（2026-09-10 反馈⑭：BidWizardQaTask 缺列，
    预发布 reconcile 自 M2 部署起每 2 分钟崩一次，异常悬挂任务无人回收）。
    """
    from backend.models import TASK_MODEL_BY_KIND

    for kind, model in TASK_MODEL_BY_KIND.items():
        assert hasattr(model, "started_at"), f"{kind}/{model.__name__} 缺 started_at"
        assert hasattr(model, "completed_at"), f"{kind}/{model.__name__} 缺 completed_at"


def test_task_model_registry_wizard_kinds():
    assert TASK_MODEL_BY_KIND["bid_wizard_qa"] is BidWizardQaTask
    assert TASK_MODEL_BY_KIND["bid_wizard_index"] is BidWizardIndexTask
    assert TASK_MODEL_BY_KIND["bid_wizard_write"] is BidWritingTask


def test_multiplier_fallback_wizard_kinds():
    config = SimpleNamespace(
        sales_multiplier=Decimal("4"),
        review_multiplier=None,
        duplicate_multiplier=None,
        blind_check_multiplier=None,
        bid_draft_multiplier=None,
        polish_multiplier=None,
        bid_wizard_qa_multiplier=None,
        bid_wizard_index_multiplier=None,
        bid_wizard_write_multiplier=Decimal("2"),
    )
    assert multiplier_for_task(config, "bid_wizard_qa") == Decimal("4")
    assert multiplier_for_task(config, "bid_wizard_write") == Decimal("2")


def test_celery_routes_wizard_tasks():
    from backend.celery_app import celery_app

    routes = celery_app.conf.task_routes
    assert routes["backend.tasks.bid_wizard_tasks.run_bid_wizard_index"] == {"queue": "generation"}
    assert routes["backend.tasks.bid_wizard_tasks.run_bid_wizard_write"] == {"queue": "generation"}
    annotations = celery_app.conf.task_annotations
    # worker 侧 asyncio 时限随章数伸缩，最多按 500 章取 85800s；Celery 的 soft/hard 只是兜底，须留出梯度
    write_limits = annotations["backend.tasks.bid_wizard_tasks.run_bid_wizard_write"]
    assert write_limits["time_limit"] == 86400 and write_limits["soft_time_limit"] == 86100


# ------------------------------------------------------------------ API 层：向导生命周期回归
# 2026-09-09 真机联调反馈缺陷的回归：
# 1) 招标文件集变化（增/删/换）后旧解读（wizard.analysis）必须清空——问卷生成会
#    静默复用它，不清会导致文件集变化后问卷仍基于旧招标要素生成；
#    （2026-09-09 二轮联调改多文件口径：正文 + 补遗/澄清并存，上传为追加语义）
# 2) 需要「新建项目」闭环：归档当前向导后 /wizards/active 不再恢复老向导。


class TestWizardLifecycleApi:
    @pytest.fixture(autouse=True)
    def _stub_parse_dispatch(self, monkeypatch):
        from backend.tasks.document_parser import parse_document

        monkeypatch.setattr(parse_document, "delay", lambda *args, **kwargs: None)

    @pytest.fixture(autouse=True)
    def _enable_access(self, monkeypatch):
        from backend.config import get_settings

        monkeypatch.setattr(get_settings(), "bid_wizard_access_mode", "enabled")

    @staticmethod
    async def _create_wizard(client, auth_headers) -> dict:
        response = await client.post("/api/bid-wizard/wizards", json={}, headers=auth_headers)
        assert response.status_code == 201
        return response.json()

    async def _set_analysis(self, wizard_id: str, payload: dict) -> None:
        from backend.models import BidWizard, async_session_factory, engine

        async with async_session_factory() as session:
            wizard = (
                await session.execute(select(BidWizard).where(BidWizard.id == wizard_id))
            ).scalar_one()
            wizard.analysis = payload
            await session.commit()
        await engine.dispose()

    @staticmethod
    def _pdf_files(name: str) -> dict:
        return {"file": (name, b"%PDF-1.4\n% regression test tender\n", "application/pdf")}

    async def test_upload_second_tender_appends_and_clears_analysis(self, client, auth_headers):
        wizard = await self._create_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"

        first = await client.post(f"{base}/tender", files=self._pdf_files("tender_a.pdf"), headers=auth_headers)
        assert first.status_code == 201
        await self._set_analysis(wizard["id"], {"basic": {"project_name": "旧标书"}})

        # 多文件口径（2026-09-09 联调改）：追加第二份（补遗/澄清）不再替换，两份并存
        second = await client.post(f"{base}/tender", files=self._pdf_files("tender_b.pdf"), headers=auth_headers)
        assert second.status_code == 201
        assert second.json()["document_id"] != first.json()["document_id"]

        detail = (await client.get(base, headers=auth_headers)).json()
        assert detail["analysis"] is None  # 文件集变化 → 旧解读清空，解读卡回到初始态

        docs = (
            await client.get(f"/api/projects/{wizard['project_id']}/documents", headers=auth_headers)
        ).json()["documents"]
        tenders = [item for item in docs if item["doc_type"] == "tender"]
        assert sorted(item["original_filename"] for item in tenders) == [
            "tender_a.pdf",
            "tender_b.pdf",
        ]

    async def test_delete_single_tender_document(self, client, auth_headers):
        wizard = await self._create_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"

        first = await client.post(f"{base}/tender", files=self._pdf_files("tender_a.pdf"), headers=auth_headers)
        second = await client.post(f"{base}/tender", files=self._pdf_files("tender_b.pdf"), headers=auth_headers)
        await self._set_analysis(wizard["id"], {"basic": {"project_name": "旧标书"}})

        removed = await client.delete(
            f"{base}/tender/{first.json()['document_id']}", headers=auth_headers
        )
        assert removed.status_code == 200
        assert removed.json()["analysis"] is None

        docs = (
            await client.get(f"/api/projects/{wizard['project_id']}/documents", headers=auth_headers)
        ).json()["documents"]
        tenders = [item for item in docs if item["doc_type"] == "tender"]
        assert [item["original_filename"] for item in tenders] == ["tender_b.pdf"]

        # 已删除的文件再删 → 404
        missing = await client.delete(
            f"{base}/tender/{first.json()['document_id']}", headers=auth_headers
        )
        assert missing.status_code == 404

    async def test_delete_tender_clears_analysis(self, client, auth_headers):
        wizard = await self._create_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"

        upload = await client.post(f"{base}/tender", files=self._pdf_files("tender_a.pdf"), headers=auth_headers)
        assert upload.status_code == 201
        await self._set_analysis(wizard["id"], {"basic": {"project_name": "旧标书"}})

        removed = await client.delete(f"{base}/tender", headers=auth_headers)
        assert removed.status_code == 200
        assert removed.json()["analysis"] is None

    @pytest.fixture(autouse=True)
    def _stub_billing_gates(self, monkeypatch):
        """素材上传走计费闸门（authorize_billable_task_start/dispatch_task_outbox）；
        本类只验证白名单与落库，闸门短路为通过。"""
        from decimal import Decimal

        from backend.services import sales as sales_svc
        from backend.services import task_lifecycle as task_lifecycle_svc

        async def _fake_authorize(*args, **kwargs):
            return None

        async def _fake_dispatch(*args, **kwargs):
            return None

        monkeypatch.setattr(sales_svc, "multiplier_for_task", lambda config, kind: Decimal("1"))
        monkeypatch.setattr(task_lifecycle_svc, "authorize_billable_task_start", _fake_authorize)
        monkeypatch.setattr(task_lifecycle_svc, "dispatch_task_outbox", _fake_dispatch)

    async def test_upload_material_accepts_markdown_rejects_txt(self, client, auth_headers):
        """2026-10-23 需求②：素材上传支持 md（.md/.markdown）；txt 等仍拒；招标文件不放开 md。"""
        wizard = await self._create_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"

        md = await client.post(
            f"{base}/materials",
            files={"file": ("技术方案要点.md", "# 技术方案\n\n微服务架构。".encode("utf-8"), "text/markdown")},
            headers=auth_headers,
        )
        assert md.status_code == 201, md.text
        assert md.json()["index_status"] == "pending"

        markdown_long = await client.post(
            f"{base}/materials",
            files={"file": ("notes.markdown", b"# notes\n\nbody", "text/markdown")},
            headers=auth_headers,
        )
        assert markdown_long.status_code == 201, markdown_long.text

        txt = await client.post(
            f"{base}/materials",
            files={"file": ("notes.txt", b"plain", "text/plain")},
            headers=auth_headers,
        )
        assert txt.status_code == 400
        assert "MD" in txt.json()["detail"]

        # 招标文件上传不放开 md：仍走 SUPPORTED_EXTENSIONS（pdf/docx/xlsx）
        tender_md = await client.post(
            f"{base}/tender",
            files={"file": ("tender.md", b"# tender", "text/markdown")},
            headers=auth_headers,
        )
        assert tender_md.status_code == 400

    async def test_upload_rejects_legacy_doc_and_xls(self, client, auth_headers):
        """2026-11-03：doc/xls 从上传白名单移除（mammoth/openpyxl 只认 OOXML，落盘解析必败
        且素材索引已计费）；tender 与 material 双端点上传即 400 并提示另存为。"""
        wizard = await self._create_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"

        for name, mime in (
            ("旧版招标文件.doc", "application/msword"),
            ("清单.xls", "application/vnd.ms-excel"),
        ):
            tender = await client.post(
                f"{base}/tender",
                files={"file": (name, b"ole2-binary-bytes", mime)},
                headers=auth_headers,
            )
            assert tender.status_code == 400, tender.text
            assert "另存为" in tender.json()["detail"]

            material = await client.post(
                f"{base}/materials",
                files={"file": (name, b"ole2-binary-bytes", mime)},
                headers=auth_headers,
            )
            assert material.status_code == 400, material.text
            assert "另存为" in material.json()["detail"]

    async def test_stored_analysis_business_suggestions_filtered_on_read(self, client, auth_headers):
        """2026-10-23 商务屏蔽：存量解读里已落库的商务素材建议出参时过滤，技术类保留。"""
        wizard = await self._create_wizard(client, auth_headers)
        await self._set_analysis(
            wizard["id"],
            {
                "basic": {"project_name": "回归测试"},
                "suggested_materials": [
                    {"name": "检测报告", "reason": "技术参数"},
                    {"name": "类似业绩合同", "reason": "资格要求"},
                ],
            },
        )
        detail = (
            await client.get(f"/api/bid-wizard/wizards/{wizard['id']}", headers=auth_headers)
        ).json()
        names = [item["name"] for item in detail["analysis"]["suggested_materials"]]
        assert names == ["检测报告"]

    async def test_archive_then_active_returns_new_wizard(self, client, auth_headers):
        wizard_a = await self._create_wizard(client, auth_headers)

        archived = await client.post(
            f"/api/bid-wizard/wizards/{wizard_a['id']}/archive", headers=auth_headers
        )
        assert archived.status_code == 200
        assert archived.json()["status"] == "archived"

        # 归档后入口不再恢复老向导（无活动向导 → 404）
        active = await client.get("/api/bid-wizard/wizards/active", headers=auth_headers)
        assert active.status_code == 404

        # 新建后入口恢复到新向导
        wizard_b = await self._create_wizard(client, auth_headers)
        assert wizard_b["id"] != wizard_a["id"]
        active_new = await client.get("/api/bid-wizard/wizards/active", headers=auth_headers)
        assert active_new.status_code == 200
        assert active_new.json()["id"] == wizard_b["id"]

    async def test_archive_blocked_while_writing(self, client, auth_headers):
        from backend.models import BidWizard, BidWritingTask, async_session_factory, engine

        wizard = await self._create_wizard(client, auth_headers)
        async with async_session_factory() as session:
            row = (
                await session.execute(select(BidWizard).where(BidWizard.id == wizard["id"]))
            ).scalar_one()
            session.add(
                BidWritingTask(
                    wizard_id=row.id,
                    project_id=row.project_id,
                    user_id=row.user_id,
                    selected_nodes=["1"],
                    status="running",
                    billing_multiplier=Decimal("1"),
                    billing_status="pending",
                )
            )
            await session.commit()
        await engine.dispose()

        blocked = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/archive", headers=auth_headers
        )
        assert blocked.status_code == 409


# ------------------------------------------------------------------ API 层：项目管理（2026-09-09 第二轮 grilling 决策 25-29）


class TestProjectManagementApi:
    @pytest.fixture(autouse=True)
    def _stub_parse_dispatch(self, monkeypatch):
        from backend.tasks.document_parser import parse_document

        monkeypatch.setattr(parse_document, "delay", lambda *args, **kwargs: None)

    @pytest.fixture(autouse=True)
    def _enable_access(self, monkeypatch):
        from backend.config import get_settings

        monkeypatch.setattr(get_settings(), "bid_wizard_access_mode", "enabled")

    @pytest.fixture(autouse=True)
    def _stub_cleanup_dispatch(self, monkeypatch):
        from backend.tasks.bid_wizard_tasks import cleanup_wizard_workspace

        calls: list[tuple] = []
        monkeypatch.setattr(cleanup_wizard_workspace, "delay", lambda *a: calls.append(a))
        self.cleanup_calls = calls

    @staticmethod
    async def _create_wizard(client, auth_headers, name: str | None = None) -> dict:
        response = await client.post(
            "/api/bid-wizard/wizards", json={"project_name": name}, headers=auth_headers
        )
        assert response.status_code == 201
        return response.json()

    @staticmethod
    def _pdf_files(name: str) -> dict:
        return {"file": (name, b"%PDF-1.4\n% project list test\n", "application/pdf")}

    async def test_list_wizards_groups_and_orders(self, client, auth_headers):
        wizard_a = await self._create_wizard(client, auth_headers, name="园区项目")
        wizard_b = await self._create_wizard(client, auth_headers, name="医院项目")
        upload = await client.post(
            f"/api/bid-wizard/wizards/{wizard_b['id']}/tender",
            files=self._pdf_files("医院弱电招标.pdf"),
            headers=auth_headers,
        )
        assert upload.status_code == 201

        listed = (await client.get("/api/bid-wizard/wizards", headers=auth_headers)).json()
        assert [item["project_name"] for item in listed["active"]] == ["医院项目", "园区项目"]
        by_name = {item["project_name"]: item for item in listed["active"]}
        assert by_name["医院项目"]["tender_filename"] == "医院弱电招标.pdf"
        assert by_name["园区项目"]["tender_filename"] is None
        assert listed["archived"] == []

        archived = await client.post(
            f"/api/bid-wizard/wizards/{wizard_b['id']}/archive", headers=auth_headers
        )
        assert archived.status_code == 200
        listed2 = (await client.get("/api/bid-wizard/wizards", headers=auth_headers)).json()
        assert [item["project_name"] for item in listed2["active"]] == ["园区项目"]
        assert [item["project_name"] for item in listed2["archived"]] == ["医院项目"]

    async def test_restore_archived_wizard_keeps_stage(self, client, auth_headers):
        wizard = await self._create_wizard(client, auth_headers, name="待恢复")
        await client.post(f"/api/bid-wizard/wizards/{wizard['id']}/stage", json={"stage": "requirement"}, headers=auth_headers)
        await client.post(f"/api/bid-wizard/wizards/{wizard['id']}/archive", headers=auth_headers)

        restored = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/restore", headers=auth_headers
        )
        assert restored.status_code == 200
        assert restored.json()["status"] == "active"
        assert restored.json()["stage"] == "requirement"  # 回归档前断点

        double = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/restore", headers=auth_headers
        )
        assert double.status_code == 400  # 未归档无需恢复

    async def test_delete_requires_archive_first(self, client, auth_headers):
        wizard = await self._create_wizard(client, auth_headers)
        blocked = await client.delete(f"/api/bid-wizard/wizards/{wizard['id']}", headers=auth_headers)
        assert blocked.status_code == 400

    async def test_delete_soft_deletes_and_hides_everywhere(self, client, auth_headers):
        from backend.models import Project, async_session_factory, engine

        wizard = await self._create_wizard(client, auth_headers, name="要删除")
        wizard_id = wizard["id"]
        project_id = wizard["project_id"]
        await client.post(f"/api/bid-wizard/wizards/{wizard_id}/archive", headers=auth_headers)

        removed = await client.delete(f"/api/bid-wizard/wizards/{wizard_id}", headers=auth_headers)
        assert removed.status_code == 200

        listed = (await client.get("/api/bid-wizard/wizards", headers=auth_headers)).json()
        assert listed["active"] == [] and listed["archived"] == []
        assert (await client.get(f"/api/bid-wizard/wizards/{wizard_id}", headers=auth_headers)).status_code == 404
        assert (await client.get("/api/bid-wizard/wizards/active", headers=auth_headers)).status_code == 404

        # 软删审计保留：project 行还在且带删除标记；清理任务被派发
        async with async_session_factory() as session:
            project = (await session.execute(select(Project).where(Project.id == project_id))).scalar_one()
            assert project.is_deleted is True
            assert project.deleted_by_user_id is not None
        await engine.dispose()
        assert self.cleanup_calls and self.cleanup_calls[0][0] == wizard_id

    async def test_tender_upload_renames_default_project_name_only(self, client, auth_headers):
        default = await self._create_wizard(client, auth_headers)  # 默认名 标书生成 日期
        custom = await self._create_wizard(client, auth_headers, name="我起的名字")

        for wizard, expect in ((default, "智慧园区招标文件"), (custom, "我起的名字")):
            upload = await client.post(
                f"/api/bid-wizard/wizards/{wizard['id']}/tender",
                files=self._pdf_files("智慧园区招标文件.pdf"),
                headers=auth_headers,
            )
            assert upload.status_code == 201

        listed = (await client.get("/api/bid-wizard/wizards", headers=auth_headers)).json()
        names = {item["project_name"] for item in listed["active"]}
        assert names == {"智慧园区招标文件", "我起的名字"}


# ------------------------------------------------------------------ API 层：移除全部 AI 内容配套端点（决策 31）


class TestSectionsResetAndLatestApi:
    @pytest.fixture(autouse=True)
    def _enable_access(self, monkeypatch):
        from backend.config import get_settings

        monkeypatch.setattr(get_settings(), "bid_wizard_access_mode", "enabled")

    @staticmethod
    async def _seed_task(
        wizard: dict, status: str, sections: list[dict], summary: dict | None = None
    ) -> dict:
        from backend.models import BidWritingTask, async_session_factory, engine

        async with async_session_factory() as session:
            task = BidWritingTask(
                wizard_id=wizard["id"],
                project_id=wizard["project_id"],
                user_id=wizard["user_id"] if "user_id" in wizard else None,
                selected_nodes=[s["node_id"] for s in sections],
                status=status,
                billing_multiplier=Decimal("1"),
                billing_status="pending",
            )
            if summary is not None:
                task.summary = summary
            if task.user_id is None:
                from backend.models import BidWizard

                row = (
                    await session.execute(select(BidWizard).where(BidWizard.id == wizard["id"]))
                ).scalar_one()
                task.user_id = row.user_id
            session.add(task)
            await session.flush()
            for item in sections:
                session.add(
                    BidWizardSection(
                        task_id=task.id,
                        node_id=item["node_id"],
                        title=item.get("title", item["node_id"]),
                        status=item["status"],
                        written_at=item.get("written_at"),
                    )
                )
            await session.commit()
            task_id = str(task.id)
        await engine.dispose()
        return {"id": task_id}

    async def test_reset_written_and_latest(self, client, auth_headers):
        from backend.utils.time_utils import utc_now

        wizard = (
            await client.post(
                "/api/bid-wizard/wizards", json={"project_name": "移除测试"}, headers=auth_headers
            )
        ).json()
        await self._seed_task(
            wizard,
            status="completed",
            sections=[
                {"node_id": "1", "status": "written", "written_at": utc_now()},
                {"node_id": "2", "status": "generated"},
            ],
        )

        latest = (
            await client.get(
                f"/api/bid-wizard/wizards/{wizard['id']}/sections/latest", headers=auth_headers
            )
        ).json()
        assert [row["node_id"] for row in latest] == ["1", "2"]

        reset = (
            await client.post(
                f"/api/bid-wizard/wizards/{wizard['id']}/sections/reset-written",
                headers=auth_headers,
            )
        ).json()
        assert reset["reset_count"] == 1
        latest2 = (
            await client.get(
                f"/api/bid-wizard/wizards/{wizard['id']}/sections/latest", headers=auth_headers
            )
        ).json()
        assert all(row["status"] == "generated" for row in latest2)

    async def test_reset_blocked_while_writing(self, client, auth_headers):
        wizard = (
            await client.post("/api/bid-wizard/wizards", json={}, headers=auth_headers)
        ).json()
        await self._seed_task(
            wizard, status="running", sections=[{"node_id": "1", "status": "written", "written_at": None}]
        )
        blocked = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/sections/reset-written", headers=auth_headers
        )
        assert blocked.status_code == 409


# ------------------------------------------------------------------ 多轮追问（决策 32）


def test_build_requirements_text_includes_supplementals():
    text = build_requirements_text(
        {
            "questions": [
                {
                    "topic": "质量",
                    "question": "质量保障体系？",
                    "effective_answer": "ISO9001",
                    "action": "adopted",
                    "inferred": False,
                },
                # 2026-10-23 商务屏蔽：商务问答不进下游 prompt（素材名口径的硬关键词）
                {
                    "topic": "资质",
                    "question": "公司资质？",
                    "effective_answer": "建筑工程施工总承包一级",
                    "action": "adopted",
                    "inferred": False,
                },
            ],
            "supplementals": [
                {"question": "业绩怎么突出", "answer": "引用两个千万级合同"},
                {"question": "", "answer": "无效条目应被忽略"},
            ],
        }
    )
    assert "ISO9001" in text
    assert "总承包一级" not in text  # 商务问答被过滤
    assert "[补充说明] 业绩怎么突出：引用两个千万级合同" in text
    assert "无效条目" not in text


# ------------------------------------------------------------------ 开关 DB 化（决策 36）


class TestAccessModeDbPriority:
    @pytest.fixture(autouse=True)
    def _enable_env(self, monkeypatch):
        from backend.config import get_settings

        monkeypatch.setattr(get_settings(), "bid_wizard_access_mode", "enabled")

    @staticmethod
    async def _set_mode(mode: str | None) -> None:
        from backend.models import BidWizardSetting, async_session_factory, engine

        async with async_session_factory() as session:
            if mode is None:
                await session.execute(
                    __import__("sqlalchemy").delete(BidWizardSetting).where(True)
                )
            else:
                row = (
                    await session.execute(
                        select(BidWizardSetting).where(BidWizardSetting.id == "default")
                    )
                ).scalar_one_or_none()
                if row is None:
                    session.add(BidWizardSetting(id="default", mode=mode))
                else:
                    row.mode = mode
            await session.commit()
        await engine.dispose()

    @staticmethod
    async def _snapshot_rows() -> list[dict]:
        from backend.models import BidWizardSetting, async_session_factory, engine

        async with async_session_factory() as session:
            rows = (await session.execute(select(BidWizardSetting))).scalars().all()
            result = [{"id": r.id, "mode": r.mode} for r in rows]
        await engine.dispose()
        return result

    @staticmethod
    async def _restore_rows(before: list[dict]) -> None:
        """还原到测试前状态——测试库可能是共享的预发布库，无条件清表会把线上开关行删掉
        （2026-09-10 反馈⑭事故：全站 403 两次，均为测试套件收尾 _set_mode(None) 自伤）。"""
        from backend.models import BidWizardSetting, async_session_factory, engine

        keep_ids = {item["id"] for item in before}
        async with async_session_factory() as session:
            for row in (await session.execute(select(BidWizardSetting))).scalars().all():
                if row.id not in keep_ids:
                    await session.delete(row)
            for item in before:
                row = (
                    await session.execute(
                        select(BidWizardSetting).where(BidWizardSetting.id == item["id"])
                    )
                ).scalar_one_or_none()
                if row is None:
                    session.add(BidWizardSetting(id=item["id"], mode=item["mode"]))
                else:
                    row.mode = item["mode"]
            await session.commit()
        await engine.dispose()

    async def test_db_row_overrides_env(self, client, auth_headers):
        before = await self._snapshot_rows()
        try:
            await self._set_mode("disabled")
            access = (
                await client.get("/api/bid-wizard/access", headers=auth_headers)
            ).json()
            assert access["enabled"] is False and access["mode"] == "disabled"

            await self._set_mode("enabled")
            access2 = (
                await client.get("/api/bid-wizard/access", headers=auth_headers)
            ).json()
            assert access2["enabled"] is True and access2["mode"] == "enabled"
        finally:
            # 还原到测试前快照（此前若为空表则删测试行；此前若有值则写回）
            await self._restore_rows(before)


# ------------------------------------------------------------------ 补充素材 + 再次检查（反馈⑭）


def test_merge_questionnaire_answers_supplemented_action():
    questionnaire = normalize_questionnaire(
        {"questions": [
            {"question": "证书编号？", "suggested_answer": "素材未提供", "inferred": False},
        ]}
    )
    merged = merge_questionnaire_answers(
        {"questions": questionnaire["questions"]},
        [{"question_id": "q1", "action": "supplemented", "answer": None}],
    )
    question = merged["questions"][0]
    assert question["action"] == "supplemented"
    assert question["effective_answer"] is None  # 答案待下一轮检查给出


def test_build_requirements_text_marks_supplemented():
    requirements = {
        "questions": [
            {"topic": "资质", "question": "ISO9001 证书编号与有效期？",
             "effective_answer": None, "action": "supplemented"},
            {"topic": "交付", "question": "交付周期？",
             "effective_answer": "50 天", "action": "answered"},
        ]
    }
    text = build_requirements_text(requirements)
    assert "[已补充素材] ISO9001 证书编号与有效期？" in text
    assert "答案待下一轮检查确认" in text
    assert "50 天" in text


def test_render_existing_questions_text_labels_actions():
    from backend.agent.bid_wizard_agent import render_existing_questions_text

    text = render_existing_questions_text(
        {"questions": [
            {"topic": "资质", "question": "证书编号？", "action": "supplemented"},
            {"topic": "交付", "question": "交付周期？", "action": "adopted"},
            {"topic": "人员", "question": "项目经理？"},  # 未回答
        ]}
    )
    assert "（已补充素材）" in text and "证书编号" in text
    assert "（已采纳建议）" in text and "交付周期" in text
    assert "（未回答）" in text and "项目经理" in text
    assert render_existing_questions_text(None) == ""


def test_generate_questionnaire_round_context_and_normalization():
    import asyncio

    from backend.agent.bid_wizard_agent import generate_questionnaire_round

    captured = {}

    class FakeLLM:
        async def generate_json(self, system_prompt, user_prompt):
            captured["system"] = system_prompt
            captured["user"] = user_prompt
            return {
                "questions": [
                    {"question": "证书编号是否为 ISO-2026-001？", "topic": "资质",
                     "why": "★必备资格", "suggested_answer": "ISO-2026-001（证书扫描件提取）",
                     "source": "证书扫描件#1", "inferred": False},
                    {"question": ""},  # 空问题被丢弃
                ]
            }

    questionnaire = asyncio.run(
        generate_questionnaire_round(
            FakeLLM(),
            analysis={"project_name": "智慧园区"},
            requirements_text="- [已补充素材] 证书编号？：用户已为该问题补充新素材，答案待下一轮检查确认",
            material_index_text="【素材 d1｜证书扫描件】| 1 | 证书 | ISO-2026-001 |",
            existing_questions_text="- [资质] 证书编号？（已补充素材）",
        )
    )
    assert [q["id"] for q in questionnaire["questions"]] == ["q1"]
    assert questionnaire["questions"][0]["source"] == "证书扫描件#1"
    user = captured["user"]
    assert "已补充素材" in user  # 需求文本中的补充标记进了 prompt
    assert "智慧园区" in user  # 招标要素
    assert "ISO-2026-001" in user  # 新素材索引事实进了上下文
    assert "已问过的问题" in user

    class EmptyLLM:
        async def generate_json(self, system_prompt, user_prompt):
            return {"questions": []}

    # 反馈⑱：空轮=AI 判定需求已充分，是合法返回（不再报错）
    empty = asyncio.run(
        generate_questionnaire_round(
            EmptyLLM(), analysis={}, requirements_text="",
            material_index_text="", existing_questions_text="",
        )
    )
    assert empty["questions"] == []


class TestQuestionnaireRoundApi:
    """再次检查端点（反馈⑭）：追加不覆盖、索引未完成 409。"""

    @pytest.fixture(autouse=True)
    def _stub_env(self, monkeypatch):
        from backend.config import get_settings
        from backend.tasks.document_parser import parse_document

        monkeypatch.setattr(parse_document, "delay", lambda *args, **kwargs: None)
        monkeypatch.setattr(get_settings(), "bid_wizard_access_mode", "enabled")

        import backend.services.sales as sales_service
        import backend.services.task_lifecycle as lifecycle

        async def _fake_async(*args, **kwargs):
            return None

        monkeypatch.setattr(lifecycle, "authorize_billable_task_start", _fake_async)
        monkeypatch.setattr(lifecycle, "finalize_task_usage", _fake_async)

        def _fake_multiplier(config, task_kind):
            from decimal import Decimal

            return Decimal("1")

        monkeypatch.setattr(sales_service, "multiplier_for_task", _fake_multiplier)

    async def _prepare_wizard(self, client, auth_headers) -> dict:
        """向导 + 已解析招标文件 + 第一轮问卷 + 已保存需求（q1 supplemented）。"""
        created = (
            await client.post("/api/bid-wizard/wizards", json={}, headers=auth_headers)
        ).json()
        await client.post(
            f"/api/bid-wizard/wizards/{created['id']}/tender",
            files={"file": ("tender.pdf", b"%PDF-1.4\n regression tender\n", "application/pdf")},
            headers=auth_headers,
        )
        from backend.models import BidWizard, Document, async_session_factory, engine
        from backend.agent.bid_wizard_agent import normalize_questionnaire

        questionnaire = normalize_questionnaire(
            {"questions": [
                {"question": "ISO9001 证书编号？", "suggested_answer": "", "topic": "资质"},
                {"question": "交付周期？", "suggested_answer": "45 天", "topic": "交付"},
            ]}
        )
        async with async_session_factory() as session:
            wizard = (
                await session.execute(select(BidWizard).where(BidWizard.id == created["id"]))
            ).scalar_one()
            wizard.analysis = {"project_name": "回归测试"}
            wizard.questionnaire = questionnaire
            tender_documents = (
                await session.execute(
                    select(Document).where(
                        Document.project_id == wizard.project_id,
                        Document.doc_type == "tender",
                    )
                )
            ).scalars().all()
            for document in tender_documents:
                document.status = "parsed"
            await session.commit()
        await engine.dispose()
        saved = await client.put(
            f"/api/bid-wizard/wizards/{created['id']}/requirements",
            json={"answers": [
                {"question_id": "q1", "action": "supplemented", "answer": None},
                {"question_id": "q2", "action": "adopted", "answer": None},
            ]},
            headers=auth_headers,
        )
        assert saved.status_code == 200
        assert saved.json()["requirements"]["questions"][0]["action"] == "supplemented"
        return created

    async def _add_material(self, wizard: dict, index_status: str) -> None:
        from backend.models import (
            BidWizard,
            BidWizardMaterial,
            Document,
            async_session_factory,
            engine,
        )

        async with async_session_factory() as session:
            owner_id = (
                await session.execute(select(BidWizard.user_id).where(BidWizard.id == wizard["id"]))
            ).scalar_one()
            document = Document(
                project_id=wizard["project_id"],
                doc_type="material",
                original_filename="证书扫描件.pdf",
                file_path="/tmp/cert.pdf",
                status="parsed",
            )
            session.add(document)
            await session.flush()
            session.add(
                BidWizardMaterial(
                    wizard_id=wizard["id"],
                    user_id=owner_id,
                    document_id=document.id,
                    index_status=index_status,
                )
            )
            await session.commit()
        await engine.dispose()

    async def test_round_rejected_while_material_indexing(self, client, auth_headers):
        wizard = await self._prepare_wizard(client, auth_headers)
        # 两份在途素材：存在性检查必须容忍多行（2026-09-11 反馈㉒：scalar_one_or_none 撞多行 500）
        await self._add_material(wizard, "indexing")
        await self._add_material(wizard, "pending")
        response = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/questionnaire/round",
            headers=auth_headers,
        )
        assert response.status_code == 409
        assert "索引" in response.json()["detail"]

    async def test_round_appends_and_preserves(self, client, auth_headers, monkeypatch):
        from backend.agent import bid_wizard_agent

        class FakeLLM:
            def __init__(self, timeout=None):
                pass

            async def generate_json(self, system_prompt, user_prompt):
                assert "[已补充素材]" in user_prompt  # 补充标记进入新一轮 prompt
                return {
                    "questions": [
                        {"question": "证书编号是否为 ISO-2026-001？", "topic": "资质",
                         "why": "★必备", "suggested_answer": "ISO-2026-001",
                         "source": "证书扫描件#1", "inferred": False},
                    ]
                }

        monkeypatch.setattr(bid_wizard_agent, "WizardLLM", FakeLLM)
        wizard = await self._prepare_wizard(client, auth_headers)
        await self._add_material(wizard, "indexed")
        response = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/questionnaire/round",
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        ids = [item["id"] for item in body["questionnaire"]["questions"]]
        assert ids == ["q1", "q2", "q3"]  # 追加续号、旧问题原样保留
        assert body["requirements"]["questions"][0]["action"] == "supplemented"
        assert body["requirements"]["questions"][1]["effective_answer"] == "45 天"
        assert body["requirements_stale"] is False

    async def _set_questionnaire(self, wizard_id: str, count: int) -> None:
        """直接把向导问卷覆盖为 count 道题（q1..qN，不带作答状态）。

        不走 normalize_questionnaire——它按单轮上限截断到 15 条，造不出 20 题。
        """
        from backend.models import BidWizard, async_session_factory, engine

        questionnaire = {
            "questions": [
                {
                    "id": f"q{index}",
                    "question": f"回归问题 {index}？",
                    "suggested_answer": f"建议 {index}",
                    "topic": "资质",
                    "why": "",
                    "source": "",
                    "inferred": False,
                }
                for index in range(1, count + 1)
            ]
        }
        async with async_session_factory() as session:
            row = (
                await session.execute(select(BidWizard).where(BidWizard.id == wizard_id))
            ).scalar_one()
            row.questionnaire = questionnaire
            row.requirements = None
            await session.commit()
        await engine.dispose()

    async def test_round_open_cap_blocks_only_unanswered(self, client, auth_headers):
        """20 道全未作答 → 拒绝（待答上限）；这是闸门本意：逼用户先处理存量问题。"""
        wizard = await self._prepare_wizard(client, auth_headers)
        await self._set_questionnaire(wizard["id"], 20)
        response = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/questionnaire/round",
            headers=auth_headers,
        )
        assert response.status_code == 400
        assert "待答" in response.json()["detail"]

    async def test_round_allowed_when_all_answered(self, client, auth_headers, monkeypatch):
        """反馈⑯场景：20 道全部已作答（采纳/补充）→ 再次检查必须放行（总数不再是闸门）。"""
        from backend.agent import bid_wizard_agent

        class FakeLLM:
            def __init__(self, timeout=None):
                pass

            async def generate_json(self, system_prompt, user_prompt):
                assert "已采纳建议" in user_prompt  # 作答状态标签来自 requirements 视图
                return {
                    "questions": [
                        {"question": "证书编号是否为 ISO-2026-009？", "topic": "资质",
                         "why": "★必备", "suggested_answer": "ISO-2026-009",
                         "source": "证书扫描件#2", "inferred": False},
                    ]
                }

        monkeypatch.setattr(bid_wizard_agent, "WizardLLM", FakeLLM)
        wizard = await self._prepare_wizard(client, auth_headers)
        await self._set_questionnaire(wizard["id"], 20)
        saved = await client.put(
            f"/api/bid-wizard/wizards/{wizard['id']}/requirements",
            json={"answers": [
                {"question_id": f"q{index}", "action": "adopted", "answer": None}
                for index in range(1, 20)
            ] + [{"question_id": "q20", "action": "supplemented", "answer": None}]},
            headers=auth_headers,
        )
        assert saved.status_code == 200  # 20 条作答载荷在新总上限内
        await self._add_material(wizard, "indexed")
        response = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/questionnaire/round",
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        ids = [item["id"] for item in body["questionnaire"]["questions"]]
        assert len(ids) == 21 and ids[-1] == "q21"  # 20 全终态 + 追加 1 题续号

    async def test_round_auto_marks_done_on_empty(self, client, auth_headers, monkeypatch):
        """AI 判定需求已充分（空轮）：trigger=auto 返回 200 并标记 done，不追加问题。"""
        from backend.agent import bid_wizard_agent

        class FakeLLM:
            def __init__(self, timeout=None):
                pass

            async def generate_json(self, system_prompt, user_prompt):
                assert "无需追问" in user_prompt  # prompt 明确允许空列表
                return {"questions": []}

        monkeypatch.setattr(bid_wizard_agent, "WizardLLM", FakeLLM)
        wizard = await self._prepare_wizard(client, auth_headers)
        response = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/questionnaire/round?trigger=auto",
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        assert len(body["questionnaire"]["questions"]) == 2  # 原样保留
        assert body["questionnaire"]["followup"] == {"auto_rounds": 0, "status": "done"}

    async def test_round_auto_rejected_when_done_or_capped(self, client, auth_headers):
        """done 状态或自动轮数达上限时，trigger=auto 直接拒绝（不再白跑计费评估）。"""
        from backend.models import BidWizard, async_session_factory, engine

        wizard = await self._prepare_wizard(client, auth_headers)
        for followup in ({"auto_rounds": 0, "status": "done"}, {"auto_rounds": 5, "status": "active"}):
            async with async_session_factory() as session:
                row = (
                    await session.execute(select(BidWizard).where(BidWizard.id == wizard["id"]))
                ).scalar_one()
                row.questionnaire = {**row.questionnaire, "followup": followup}
                await session.commit()
            await engine.dispose()
            response = await client.post(
                f"/api/bid-wizard/wizards/{wizard['id']}/questionnaire/round?trigger=auto",
                headers=auth_headers,
            )
            assert response.status_code == 400

    async def test_round_auto_appends_and_counts_round(self, client, auth_headers, monkeypatch):
        """trigger=auto 追加问题：轮次标记 round=2、auto_rounds 计数 +1；manual 不占配额。"""
        from backend.agent import bid_wizard_agent

        class FakeLLM:
            def __init__(self, timeout=None):
                pass

            async def generate_json(self, system_prompt, user_prompt):
                return {
                    "questions": [
                        {"question": "自动追问：项目经理是谁？", "topic": "人员",
                         "why": "★必备", "suggested_answer": "", "inferred": False},
                    ]
                }

        monkeypatch.setattr(bid_wizard_agent, "WizardLLM", FakeLLM)
        wizard = await self._prepare_wizard(client, auth_headers)
        response = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/questionnaire/round?trigger=auto",
            headers=auth_headers,
        )
        assert response.status_code == 200
        body = response.json()
        questions = body["questionnaire"]["questions"]
        assert questions[-1]["id"] == "q3" and questions[-1]["round"] == 2
        assert questions[0].get("round") in (None, 1)  # 首轮无 round 字段
        assert body["questionnaire"]["followup"] == {"auto_rounds": 1, "status": "active"}
        manual = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/questionnaire/round",
            headers=auth_headers,
        )
        assert manual.status_code == 200
        assert manual.json()["questionnaire"]["followup"]["auto_rounds"] == 1  # manual 不占配额


class TestUsageLedgerFixes:
    """2026-09-11 全流程复盘修复回归：用量汇总维度补齐 + 短素材索引短路。"""

    async def test_task_summary_merges_wizard_dimensions(self, client, auth_headers):
        created = (
            await client.post("/api/bid-wizard/wizards", json={}, headers=auth_headers)
        ).json()
        from sqlalchemy import text as sa_text
        import uuid as _uuid

        from backend.models import BidWizard, BidWizardQaTask, async_session_factory, engine
        from backend.models.ai_usage_record import AiUsageRecord
        from backend.services.usage_summary import refresh_task_summary

        qa_id = str(_uuid.uuid4())
        from datetime import datetime, timezone

        async with async_session_factory() as session:
            wizard = (
                await session.execute(select(BidWizard).where(BidWizard.id == created["id"]))
            ).scalar_one()
            session.add(
                BidWizardQaTask(
                    id=qa_id,
                    wizard_id=wizard.id,
                    user_id=wizard.user_id,
                    action="questionnaire",
                    status="completed",
                    billing_multiplier=Decimal("1"),
                    billing_status="settled",
                    started_at=wizard.created_at,
                    completed_at=wizard.updated_at,
                )
            )
            session.add(
                AiUsageRecord(
                    usage_type="llm",
                    provider="tencent",
                    model="test-model",
                    prompt_tokens=10,
                    completion_tokens=5,
                    total_tokens=15,
                    latency_ms=1,
                    status="success",
                    cost_cny=Decimal("0.001"),
                    local_user_id=wizard.user_id,
                    user_name="regression",
                    project_id=wizard.project_id,
                    task_id=qa_id,
                    usage_date=datetime.now(timezone.utc).date(),
                )
            )
            await session.commit()
        try:
            await refresh_task_summary(qa_id, strict=True)
            async with async_session_factory() as session:
                row = (
                    await session.execute(
                        sa_text(
                            "SELECT task_type, task_status, project_id, duration_seconds "
                            "FROM ai_usage_task_summary WHERE id = :tid"
                        ),
                        {"tid": qa_id},
                    )
                ).fetchone()
            assert row is not None
            assert row.task_type == "bid_wizard_qa"
            assert row.task_status == "completed"
            assert str(row.project_id) == created["project_id"]
            assert row.duration_seconds is not None
        finally:
            await engine.dispose()

    async def test_task_summary_keeps_duplicate_task_type(self, client, auth_headers):
        """2026-09-18 回归：查重任务也住在 review_tasks（task_type='duplicate'），
        用量汇总合并不得写死 'review'（生产 5/5 查重任务曾被误标成标书检查）。"""
        import uuid as _uuid
        from datetime import datetime, timezone

        from sqlalchemy import text as sa_text

        from backend.models import ReviewTask, async_session_factory, engine
        from backend.models.ai_usage_record import AiUsageRecord
        from backend.services.usage_summary import refresh_task_summary

        project = (
            await client.post(
                "/api/projects",
                json={"name": "dup-summary-regression"},
                headers=auth_headers,
            )
        ).json()
        async with async_session_factory() as session:
            task = ReviewTask(
                project_id=project["id"],
                task_type="duplicate",
                duplicate_mode="pair",
                status="completed",
            )
            session.add(task)
            await session.flush()
            session.add(
                AiUsageRecord(
                    usage_type="llm",
                    provider="tencent",
                    model="test-model",
                    prompt_tokens=10,
                    completion_tokens=5,
                    total_tokens=15,
                    latency_ms=1,
                    status="success",
                    cost_cny=Decimal("0.001"),
                    user_name="regression",
                    project_id=project["id"],
                    task_id=task.id,
                    usage_date=datetime.now(timezone.utc).date(),
                )
            )
            await session.commit()
            task_id = task.id
        try:
            await refresh_task_summary(task_id, strict=True)
            async with async_session_factory() as session:
                row = (
                    await session.execute(
                        sa_text("SELECT task_type FROM ai_usage_task_summary WHERE id = :tid"),
                        {"tid": task_id},
                    )
                ).fetchone()
            assert row is not None
            assert row.task_type == "duplicate"
        finally:
            await engine.dispose()

    def test_index_meta_short_circuit(self):
        from backend.tasks.bid_wizard_tasks import index_meta_llm_needed

        assert index_meta_llm_needed("ISO9001 质量管理体系认证证书，有效期至 2027-08。") is False
        assert index_meta_llm_needed("字" * 400) is True
        assert index_meta_llm_needed("   \n\t ") is False

    def test_finalize_survives_poisoned_pool_across_loops(self):
        """2026-09-11 409 事故回归：celery prefork 每任务 asyncio.run 换 loop，
        finalize 第 3 步曾用池化工厂——池里残留上一 loop 的连接时 checkout 的
        pre_ping 在已关 loop 上必抛 RuntimeError: Event loop is closed，结算卡
        pending 占住并发闸门。先用 loop A 毒化池，再在全新 loop B/C 里 finalize，
        必须全部成功（NullPool 工厂不依赖池状态）。"""
        import asyncio
        import uuid as _uuid

        from sqlalchemy import select, text as sa_text2

        from backend.models import BidWizard, BidWizardQaTask
        from backend.models.base import engine, usage_session_factory, async_session_factory
        from backend.services.task_lifecycle import finalize_task_usage

        qa_id = str(_uuid.uuid4())

        async def _setup() -> None:
            async with usage_session_factory() as session:
                wizard = (
                    await session.execute(
                        select(BidWizard).order_by(BidWizard.created_at.desc()).limit(1)
                    )
                ).scalar_one()
                session.add(
                    BidWizardQaTask(
                        id=qa_id,
                        wizard_id=wizard.id,
                        user_id=wizard.user_id,
                        action="questionnaire",
                        status="completed",
                        billing_multiplier=Decimal("1"),
                        billing_status="pending",
                        started_at=wizard.created_at,
                        completed_at=wizard.updated_at,
                    )
                )
                await session.commit()

        async def _poison() -> None:
            # 池化工厂在当前 loop 留一条连接；loop 关闭后它成为"跨 loop 残留"。
            # 二次毒化时 checkout 自身可能先吃到上一次的残留而报错——那一次失败
            # 恰好把毒化连接逐出池，重试一次即完成注入（与 worker 实况一致）。
            try:
                async with async_session_factory() as session:
                    await session.execute(sa_text2("select 1"))
            except RuntimeError:
                async with async_session_factory() as session:
                    await session.execute(sa_text2("select 1"))

        try:
            asyncio.run(_setup())
            asyncio.run(_poison())
            assert asyncio.run(finalize_task_usage("bid_wizard_qa", qa_id)) is True
            asyncio.run(_poison())
            assert asyncio.run(finalize_task_usage("bid_wizard_qa", qa_id)) is True
        finally:
            async def _cleanup() -> None:
                async with usage_session_factory() as session:
                    await session.execute(
                        sa_text2("DELETE FROM bid_wizard_qa_tasks WHERE id = :tid"),
                        {"tid": qa_id},
                    )
                    await session.commit()

            asyncio.run(_cleanup())
            asyncio.run(engine.dispose())


# ------------------------------------------------------------------ 生成要求 / 问答历史（2026-09-14 第三轮 grilling 决策 37-44）


def test_normalize_generation_options_bounds_and_defaults():
    from backend.agent.bid_wizard_agent import normalize_generation_options

    assert normalize_generation_options(None) is None
    assert normalize_generation_options("x") is None
    # 2026-10-23 商务屏蔽：parts 一律收敛为 ["technical"]（含存量 business 数据）
    options = normalize_generation_options(
        {"parts": ["technical", "technical", "bogus", "business"], "word_count": "50000", "charts": False}
    )
    assert options == {
        "parts": ["technical"],
        "word_count": 50000,
        "charts": False,
        "fig_mode": "bidfig",
        "outline_depth": 4,
    }
    assert normalize_generation_options({"parts": ["business"]})["parts"] == ["technical"]
    # 空 parts → 默认仅技术；字数越界 → None（草稿态）；charts 缺省 True
    assert normalize_generation_options({"parts": [], "word_count": 500}) == {
        "parts": ["technical"],
        "word_count": None,
        "charts": True,
        "fig_mode": "bidfig",
        "outline_depth": 4,
    }
    # 2026-12-09 字数上限自 100 万放到 500 万：300 万字照常收下，超过 500 万才算越界
    assert normalize_generation_options({"word_count": 3_000_000})["word_count"] == 3_000_000
    assert normalize_generation_options({"word_count": 6_000_000})["word_count"] is None
    assert normalize_generation_options({"word_count": True})["word_count"] is None
    # fig_mode（23 号 O8）：2026-10-24 废弃 mermaid——合法值透传，非法值/存量 mermaid 一律归一 bidfig
    assert normalize_generation_options({"fig_mode": "bidfig"})["fig_mode"] == "bidfig"
    assert normalize_generation_options({"fig_mode": "svg"})["fig_mode"] == "bidfig"
    assert normalize_generation_options({"fig_mode": "mermaid"})["fig_mode"] == "bidfig"
    # 目录层数（2026-11-19）：合法值透传；缺省/非法/越界一律回默认 4（存量行为不变）
    assert normalize_generation_options({"outline_depth": 2})["outline_depth"] == 2
    assert normalize_generation_options({"outline_depth": 6})["outline_depth"] == 6
    assert normalize_generation_options({})["outline_depth"] == 4
    assert normalize_generation_options({"outline_depth": 1})["outline_depth"] == 4
    assert normalize_generation_options({"outline_depth": 9})["outline_depth"] == 4
    assert normalize_generation_options({"outline_depth": "三"})["outline_depth"] == 4
    assert normalize_generation_options({"outline_depth": True})["outline_depth"] == 4


def test_outline_depth_constraints_and_apply():
    """目录层数（2026-11-19）：constraints 注入目标层级指令（用户实测"上限语义"导致选 5 出 2，改为目标语义）；apply 把超深节点夹回设定深度。"""
    from backend.agent.bid_wizard_agent import (
        apply_generation_options_to_spec,
        build_generation_constraints_text,
    )

    text = build_generation_constraints_text({"parts": ["technical"], "outline_depth": 3})
    assert "目录层数：3 级（一级大章 → 二级小节 → 三级条款，level 1-3）" in text
    assert "目标深度而非上限" in text and "逐级细分到第 3 级" in text and "不得超过 3" in text
    # 缺省 → 默认 4；选项未设置（存量）时整块保持"无约束"文案不变
    assert "目录层数：4 级" in build_generation_constraints_text({"parts": ["technical"]})
    assert build_generation_constraints_text(None) == "无（按招标要素与编写需求自行规划）"

    spec = [
        {"title": "大章", "level": 1, "charts": []},
        {"title": "小节", "level": 2, "charts": []},
        {"title": "超深", "level": 5, "charts": []},
        {"title": "更超深", "level": 7, "charts": []},
    ]
    clamped = apply_generation_options_to_spec(spec, {"charts": True, "outline_depth": 3})
    assert [node["level"] for node in clamped] == [1, 2, 3, 3]
    # 配图=否仍与层级收口叠加生效（决策 41 不回归）
    no_charts = apply_generation_options_to_spec(spec, {"charts": False, "outline_depth": 4})
    assert all(node["charts"] is None for node in no_charts)
    assert [node["level"] for node in no_charts] == [1, 2, 4, 4]
    # 无选项 → 原样返回
    assert apply_generation_options_to_spec(spec, None) == spec


def test_generation_options_schema_collapses_business():
    """商务屏蔽（2026-10-23）：schema 入参校验层即收敛，老客户端传 business 只剩 technical。"""
    from backend.schemas.bid_wizard import GenerationOptions

    collapsed = GenerationOptions(parts=["business", "technical"], word_count=50_000)
    assert collapsed.model_dump()["parts"] == ["technical"]
    assert GenerationOptions(parts=["business"]).model_dump()["parts"] == ["technical"]
    assert collapsed.model_dump()["fig_mode"] == "bidfig"
    assert GenerationOptions(fig_mode="bidfig").model_dump()["fig_mode"] == "bidfig"
    # 2026-10-24 废弃 mermaid：老客户端载荷在 schema 层即收敛
    assert GenerationOptions(fig_mode="mermaid").model_dump()["fig_mode"] == "bidfig"
    # 目录层数（2026-11-19）：默认 4；越界在 schema 层拒绝
    assert GenerationOptions().model_dump()["outline_depth"] == 4
    assert GenerationOptions(outline_depth=5).model_dump()["outline_depth"] == 5


def test_spec_update_schema_accepts_bidfig_chart_types():
    """2026-10-24 422 事故：规划词汇扩类后保存大纲 422——保存接口 schema 必须放行全部 bidfig 类型。"""
    from pydantic import ValidationError

    from backend.schemas.bid_wizard import SpecChartPlan, SpecUpdate

    for chart_type in ("table", "mermaid", "pie", "bar", "arch", "flow", "seq", "gantt"):
        SpecUpdate(spec=[{
            "title": "项目实施方案", "level": 1,
            "charts": [{"type": chart_type, "title": "人员结构"}],
        }])
    with pytest.raises(ValidationError):
        SpecChartPlan(type="topo", title="网络拓扑")


def test_review_revise_prompt_preserves_caption_numbers():
    """2026-10-25 复盘：修订随手重排题注编号导致跨章撞号/跳号——prompt 层先封口。"""
    from backend.agent.bid_wizard_agent import REVIEW_REVISE_SYSTEM_PROMPT

    assert "不得自行改排" in REVIEW_REVISE_SYSTEM_PROMPT
    assert "编号由系统统一编排" in REVIEW_REVISE_SYSTEM_PROMPT


def test_build_generation_constraints_text_variants():
    from backend.agent.bid_wizard_agent import build_generation_constraints_text

    assert "无" in build_generation_constraints_text(None)
    technical = build_generation_constraints_text(
        {"parts": ["technical"], "word_count": 50_000, "charts": False}
    )
    assert "仅技术部分" in technical and "不得出现商务部分" in technical
    assert "40,000–60,000" in technical  # ±20% 软约束区间
    assert "charts 必须为空数组" in technical
    both = build_generation_constraints_text(
        {"parts": ["business", "technical"], "word_count": None, "charts": True}
    )
    assert "商务部分+技术部分" in both and "目标总字数" not in both and "需要配图" in both


def test_build_questionnaire_scope_text_variants():
    """2026-10-07 需求①：未要求生成商务资料时，检查材料不检查商务材料。

    2026-10-23 商务屏蔽后收紧：未保存生成选项（options=None）同样按仅技术标检查，
    否则首轮问卷仍会问商务问题、建议商务素材。
    """
    from backend.agent.bid_wizard_agent import build_questionnaire_scope_text

    # 未设置：按默认仅技术部分检查（不再"全面检查"）
    assert "仅技术部分" in build_questionnaire_scope_text(None)
    assert "严禁提出或追问商务部分相关内容" in build_questionnaire_scope_text(None)
    technical = build_questionnaire_scope_text({"parts": ["technical"], "charts": True})
    assert "仅技术部分" in technical and "严禁提出或追问商务部分相关内容" in technical
    assert "不要建议用户补充该类素材" in technical
    business = build_questionnaire_scope_text({"parts": ["business"], "charts": True})
    assert "仅商务部分" in business and "技术部分相关内容" in business
    both = build_questionnaire_scope_text({"parts": ["technical", "business"], "charts": True})
    assert "技术部分+商务部分" in both and "严禁" not in both
    # parts 空（异常载荷）按默认仅技术处理，与 normalize_generation_options 口径一致
    assert "仅技术部分" in build_questionnaire_scope_text({"parts": [], "charts": True})


def test_questionnaire_templates_carry_scope_placeholder():
    from backend.agent.bid_wizard_agent import QUESTIONNAIRE_USER_TEMPLATE, ROUND_USER_TEMPLATE

    assert "__SCOPE_CONSTRAINTS__" in QUESTIONNAIRE_USER_TEMPLATE
    assert "检查范围" in QUESTIONNAIRE_USER_TEMPLATE and "「检查范围」内" in QUESTIONNAIRE_USER_TEMPLATE
    assert "__SCOPE_CONSTRAINTS__" in ROUND_USER_TEMPLATE
    assert "超出「检查范围」" in ROUND_USER_TEMPLATE


def test_apply_generation_options_clears_charts_only_when_disabled():
    from backend.agent.bid_wizard_agent import apply_generation_options_to_spec

    spec = [{"node_id": "1", "title": "a", "charts": [{"type": "table", "title": "t", "points": None}]}]
    assert apply_generation_options_to_spec(spec, None) is spec
    assert apply_generation_options_to_spec(spec, {"charts": True})[0]["charts"]
    cleared = apply_generation_options_to_spec(spec, {"charts": False})
    assert cleared[0]["charts"] is None and spec[0]["charts"]  # 不改原对象


def test_build_requirements_text_leads_with_generation_options():
    text = build_requirements_text(
        {
            "generation_options": {"parts": ["technical"], "word_count": 80_000, "charts": False},
            "questions": [
                {"question": "q", "effective_answer": "a", "topic": "技术", "action": "answered"}
            ],
        }
    )
    lines = text.splitlines()
    assert lines[0] == "- [生成要求] 生成内容：技术部分；目标总字数：80,000 字；配图：否"
    assert lines[1].startswith("- [技术] q")
    # 未设置生成要求的存量需求文本不变
    assert "[生成要求]" not in build_requirements_text({"questions": []})


def test_section_prompts_switch_to_no_chart_mode():
    from backend.agent.bid_wizard_agent import (
        _WIZARD_SECTION_CHART_RULES,
        _WIZARD_SECTION_SYSTEM_PROMPT_BASE,
        _WIZARD_WORDING_RULES,
        section_system_prompt,
    )

    node = {"charts": [{"type": "mermaid", "title": "流程图", "points": "步骤"}]}
    assert "mermaid 图" in build_chart_plan_text(node)
    assert "不配图" in build_chart_plan_text(node, charts_enabled=False)
    # 措辞铁律（2026-10-24）在两种图表模式上都注入
    assert (
        section_system_prompt(charts_enabled=True)
        == _WIZARD_SECTION_SYSTEM_PROMPT_BASE + _WIZARD_WORDING_RULES + _WIZARD_SECTION_CHART_RULES
    )
    no_chart = section_system_prompt(charts_enabled=False)
    assert "不得输出任何 Markdown 表格" in no_chart and "优先用 Markdown 表格" not in no_chart
    assert "措辞铁律" in no_chart


def test_spec_prompts_demand_multilevel_outline():
    """2026-09-15 回归：字数约束下模型把 56 章全标 level=1——层级要求必须是显式规则而非括号说明。"""
    from backend.agent.bid_wizard_agent import (
        REVISE_USER_TEMPLATE,
        SPEC_SYSTEM_PROMPT,
        SPEC_USER_TEMPLATE,
        build_generation_constraints_text,
    )

    assert "多级目录" in SPEC_SYSTEM_PROMPT
    assert "必须是多级目录" in SPEC_USER_TEMPLATE and "严禁把全部章节都标成 level=1" in SPEC_USER_TEMPLATE
    assert '"level": 2' in SPEC_USER_TEMPLATE and '"level": 3' in SPEC_USER_TEMPLATE  # 示例给出下级节点
    assert "不得为凑字数" in SPEC_USER_TEMPLATE  # 字数规则自带层级保底
    assert "保持多级目录结构" in REVISE_USER_TEMPLATE
    constraints = build_generation_constraints_text({"parts": ["technical"], "word_count": 20_000, "charts": True})
    assert "16,000–24,000" in constraints and "不得为凑字数" in constraints


def test_is_flat_degraded_spec_threshold():
    from backend.agent.bid_wizard_agent import SPEC_FLAT_DEGRADATION_MIN_NODES, is_flat_degraded_spec

    flat = [{"level": 1} for _ in range(SPEC_FLAT_DEGRADATION_MIN_NODES + 1)]
    assert is_flat_degraded_spec(flat)
    assert not is_flat_degraded_spec(flat[:SPEC_FLAT_DEGRADATION_MIN_NODES])  # 小纲要少量一级章节属正常
    assert not is_flat_degraded_spec(flat[:-1] + [{"level": 2}])  # 只要有下级节点就不算劣化
    assert not is_flat_degraded_spec([])


def _flat_spec_payload(count: int) -> list[dict]:
    return [{"title": f"章节{index}", "level": 1, "article_count": 1, "text_count": 400} for index in range(count)]


# 注意：2026-11-19 起生成链路会脱「独生章节」（merge_single_child_spec），测试夹具
# 必须是每个父级下 ≥2 个子级（或无子级）的合规树，链式夹具会被折叠。
_TREE_SPEC_PAYLOAD = [
    {"title": "技术方案", "level": 1, "article_count": 1, "text_count": 400},
    {"title": "总体架构", "level": 2, "article_count": 2, "text_count": 400},
    {"title": "网络架构", "level": 2, "article_count": 1, "text_count": 400},
    {"title": "实施方案", "level": 1, "article_count": 1, "text_count": 400},
]


class _ScriptedLLM:
    """按顺序回放输出；元素为异常时抛出（模拟重试轮 JSON 解析失败）。"""

    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.prompts: list[str] = []

    async def generate_json(self, system_prompt, user_prompt):
        self.prompts.append(user_prompt)
        output = self.outputs.pop(0)
        if isinstance(output, Exception):
            raise output
        return output


def test_generate_spec_retries_flat_outline_once():
    """兜底：首轮全 level=1 且超阈值 → 带纠正指令重试一次；重试仍平级或抛错则保留首轮。"""
    import asyncio

    from backend.agent.bid_wizard_agent import generate_spec

    def run(llm):
        return asyncio.run(
            generate_spec(llm, analysis={}, requirements_text="", material_index_text="", time_budget_seconds=300)
        )

    llm = _ScriptedLLM([_flat_spec_payload(20), _TREE_SPEC_PAYLOAD])
    spec = run(llm)
    assert len(llm.prompts) == 2
    assert "上一次输出不合格" not in llm.prompts[0]
    assert "上一次输出不合格" in llm.prompts[1] and "全部 20 个章节" in llm.prompts[1]
    assert llm.prompts[1].startswith(llm.prompts[0])  # 纠正指令是追加，不改原上下文
    assert [node["level"] for node in spec] == [1, 2, 2, 1]
    assert [node["node_id"] for node in spec] == ["1", "1.1", "1.2", "2"]

    llm = _ScriptedLLM([_flat_spec_payload(20), _flat_spec_payload(15)])  # 重试仍平级 → 保留首轮
    assert len(run(llm)) == 20 and len(llm.prompts) == 2

    llm = _ScriptedLLM([_flat_spec_payload(20), RuntimeError("模型输出不是合法 JSON，请重试")])  # 重试失败不丢首轮
    assert len(run(llm)) == 20 and len(llm.prompts) == 2

    llm = _ScriptedLLM([_flat_spec_payload(5), _TREE_SPEC_PAYLOAD])  # 未超阈值不重试
    assert len(run(llm)) == 5 and len(llm.prompts) == 1

    llm = _ScriptedLLM([_TREE_SPEC_PAYLOAD, _flat_spec_payload(20)])  # 首轮已是多级不重试
    assert len(run(llm)) == 4 and len(llm.prompts) == 1


def test_generate_spec_retries_shallow_outline_for_deep_target():
    """目录深度纠偏（2026-11-19 用户实测：选 5 级生成 2-3 级）：目标 ≥5 且差两级以上 →
    点名层级要求重试一次；更深才替换；默认 4 级不触发（沿用历史行为，防全民双倍调用）。
    夹具必须是合规树（每个父级 ≥2 子级）——生成链路现在会脱「独生章节」。"""
    import asyncio

    from backend.agent.bid_wizard_agent import generate_spec, spec_max_level

    def node(title, level):
        return {"title": title, "level": level, "article_count": 1, "text_count": 400}

    shallow = [  # max 3 级、无独生
        node("技术方案", 1), node("方案架构", 2), node("网络架构", 3), node("数据架构", 3),
        node("安全设计", 2),
        node("实施方案", 1), node("实施计划", 2), node("培训方案", 2),
    ]
    deep4 = [  # max 4 级（差一级，可接受）
        node("技术方案", 1), node("方案架构", 2), node("网络架构", 3),
        node("组网设计", 4), node("协议适配", 4),
        node("数据架构", 3),
        node("安全设计", 2),
        node("实施方案", 1), node("实施计划", 2), node("培训方案", 2),
    ]
    deep5 = [  # max 5 级
        node("技术方案", 1), node("方案架构", 2), node("网络架构", 3),
        node("组网设计", 4), node("拓扑规划", 5), node("带宽规划", 5),
        node("协议适配", 4),
        node("数据架构", 3),
        node("安全设计", 2),
        node("实施方案", 1), node("实施计划", 2), node("培训方案", 2),
    ]
    options5 = {"parts": ["technical"], "charts": True, "outline_depth": 5}

    def run(llm):
        return asyncio.run(
            generate_spec(
                llm,
                analysis={},
                requirements_text="",
                material_index_text="",
                generation_options=options5,
                time_budget_seconds=300,
            )
        )

    llm = _ScriptedLLM([shallow, deep5])
    spec = run(llm)
    assert len(llm.prompts) == 2 and llm.prompts[1].startswith(llm.prompts[0])
    assert "上一次输出层级不足" in llm.prompts[1] and "逐级细分到第 5 级" in llm.prompts[1]
    assert spec_max_level(spec) == 5  # 更深 → 替换

    llm = _ScriptedLLM([shallow, shallow])  # 重试仍 3 级 → 保留首轮
    assert spec_max_level(run(llm)) == 3 and len(llm.prompts) == 2

    llm = _ScriptedLLM([shallow, RuntimeError("模型输出不是合法 JSON，请重试")])  # 重试失败不丢首轮
    assert spec_max_level(run(llm)) == 3 and len(llm.prompts) == 2

    # 默认 4 级（未选深度）：同样浅的大纲不触发纠偏（历史行为）
    llm = _ScriptedLLM([shallow])
    spec = asyncio.run(
        generate_spec(llm, analysis={}, requirements_text="", material_index_text="", time_budget_seconds=300)
    )
    assert len(llm.prompts) == 1 and spec_max_level(spec) == 3

    # 选 5 但已到 4 级（差一级，可接受）→ 不重试
    llm = _ScriptedLLM([deep4])
    spec = run(llm)
    assert len(llm.prompts) == 1 and spec_max_level(spec) == 4


def test_merge_single_child_spec_variants():
    """脱「独生章节」（2026-11-19 用户反馈：某层级只有自己一个节点不符合标书目录要求）：
    独生中间节点 → 子树上提一级；独生叶子链 → 逐级吸收进父级；合规树原样返回。"""
    from backend.agent.bid_wizard_agent import merge_single_child_spec, normalize_spec

    def node(title, level, summary="", text_count=400):
        return {"title": title, "level": level, "article_count": 1, "text_count": text_count, "summary": summary}

    # ①独生中间节点：网络架构是技术方案的独生子、自己有两个孩子 → 删除网络架构、孩子上提
    spec = normalize_spec(
        [node("技术方案", 1), node("网络架构", 2), node("组网设计", 3), node("协议适配", 3)]
    )
    merged = merge_single_child_spec(spec)
    assert [(n["title"], n["node_id"], n["level"]) for n in merged] == [
        ("技术方案", "1", 1), ("组网设计", "1.1", 2), ("协议适配", "1.2", 2),
    ]

    # ②独生叶子链：网络架构(独生子、叶) 被技术方案吸收（摘要/篇幅继承）
    spec = normalize_spec(
        [node("技术方案", 1, summary="总体设计"), node("网络架构", 2, summary="组网要点", text_count=600)]
    )
    merged = merge_single_child_spec(spec)
    assert [(n["title"], n["node_id"]) for n in merged] == [("技术方案", "1")]
    assert "组网要点" in merged[0]["summary"] and merged[0]["text_count"] == 600

    # ③合规树（父级下均 ≥2 子级）→ 原样返回（同一对象，不触发重编号）
    spec = normalize_spec(
        [node("技术方案", 1), node("网络架构", 2), node("数据架构", 2), node("实施方案", 1)]
    )
    assert merge_single_child_spec(spec) is spec


def test_generate_spec_skips_retry_when_time_budget_exhausted(monkeypatch):
    """首轮已用掉大半预算（150s×2.2 > 300s）时不重试，避免整个同步微任务超时把首轮结果一起丢掉。"""
    import asyncio
    from types import SimpleNamespace

    from backend.agent import bid_wizard_agent

    ticks = iter([0.0, 150.0])
    monkeypatch.setattr(bid_wizard_agent, "time", SimpleNamespace(monotonic=lambda: next(ticks, 150.0)))

    llm = _ScriptedLLM([_flat_spec_payload(20), _TREE_SPEC_PAYLOAD])
    spec = asyncio.run(
        bid_wizard_agent.generate_spec(
            llm, analysis={}, requirements_text="", material_index_text="", time_budget_seconds=300
        )
    )
    assert len(llm.prompts) == 1 and len(spec) == 20

    # 不传预算（离线脚本/测试）→ 不受时间限制，照常重试
    ticks = iter([0.0, 150.0])
    llm = _ScriptedLLM([_flat_spec_payload(20), _TREE_SPEC_PAYLOAD])
    spec = asyncio.run(
        bid_wizard_agent.generate_spec(llm, analysis={}, requirements_text="", material_index_text="")
    )
    assert len(llm.prompts) == 2 and len(spec) == 4


# ------------------------------------------------------------------ JSON 交互容错（2026-09-15 首轮问卷不是合法 JSON）

_Q_ITEM = '{"topic": "商务", "question": "报价策略？", "why": "价格 30 分", "suggested_answer": "见\\"素材#1\\" [1]", "source": "推断", "inferred": true}'
_SPEC_NODE = '{"title": "技术方案", "level": 1, "article_count": 2, "text_count": 400, "charts": [{"type": "table", "title": "对比表"}]}'


def test_parse_json_payload_tolerant_trailing_and_leading_noise():
    from backend.agent.bid_wizard_agent import parse_json_payload_tolerant

    body = '{"questions": [' + _Q_ITEM + "]}"
    # V1 能解的原样通过
    assert parse_json_payload_tolerant(body)["questions"][0]["topic"] == "商务"
    assert parse_json_payload_tolerant("```json\n" + body + "\n```")["questions"][0]["topic"] == "商务"
    # JSON 后追加带括号的说明：V1 括号切片会切进垃圾，raw_decode 只取首个完整值
    assert parse_json_payload_tolerant(body + "\n\n以上共 1 题（见附录[2]，{说明}）。")["questions"][0]["why"] == "价格 30 分"
    # JSON 前有带方括号的说明：先出现的 '[' 是垃圾，取覆盖最长的候选
    assert parse_json_payload_tolerant("参考要素[1]后给出问卷：" + body)["questions"][0]["topic"] == "商务"
    # Spec 顶层数组：先出现的 '{' 只是首个元素，仍应取整个数组
    parsed = parse_json_payload_tolerant("大纲如下：[" + _SPEC_NODE + "," + _SPEC_NODE + "] 完")
    assert isinstance(parsed, list) and len(parsed) == 2
    assert parse_json_payload_tolerant("完全不是 JSON 的一段话") is None
    assert parse_json_payload_tolerant("") is None


def test_salvage_truncated_json_keeps_complete_elements_only():
    from backend.agent.bid_wizard_agent import salvage_truncated_json

    # 顶层对象内数组：第 3 题输出到一半被截断 → 保留前 2 题
    truncated = '{"questions": [' + _Q_ITEM + ", " + _Q_ITEM + ', {"topic": "技术", "question": "等保三级'
    salvaged = salvage_truncated_json(truncated)
    assert isinstance(salvaged, dict) and len(salvaged["questions"]) == 2
    assert salvaged["questions"][1]["suggested_answer"] == '见"素材#1" [1]'  # 字符串内引号/方括号不干扰扫描
    # 尾逗号形态（截断恰好落在逗号后）
    assert len(salvage_truncated_json('{"questions": [' + _Q_ITEM + ",")["questions"]) == 1
    # 顶层数组（Spec）：第 3 节截断在 charts 数组之后——残缺节点不能被救出，只保留 2 个完整节点
    spec_truncated = "[" + _SPEC_NODE + ", " + _SPEC_NODE + ', {"charts": [{"type": "mermaid"}], "title": "实施方'
    salvaged = salvage_truncated_json(spec_truncated)
    assert isinstance(salvaged, list) and len(salvaged) == 2 and salvaged[1]["charts"][0]["type"] == "table"
    # 招标要素：scoring 数组截断 → basic 完整保留 + 已完整的 scoring 项
    analysis = '{"basic": {"project_name": "智慧园区", "budget": "1200 万"}, "scoring_criteria": [{"item": "价格", "score": 30}, {"item": "技术", "sc'
    salvaged = salvage_truncated_json(analysis)
    assert salvaged["basic"]["budget"] == "1200 万" and salvaged["scoring_criteria"] == [{"item": "价格", "score": 30}]
    # 首个元素都没完整 → 无可救援
    assert salvage_truncated_json('{"questions": [{"topic": "商务", "question": "报') is None
    assert salvage_truncated_json("没有 JSON") is None
    # 前导带方括号说明 + 截断对象：取救出文本最长者（对象），不被垃圾 [1] 抢走
    salvaged = salvage_truncated_json("参考[1]：" + truncated)
    assert isinstance(salvaged, dict) and len(salvaged["questions"]) == 2
    # 完整 JSON 原样救出（含代码块围栏）
    assert len(salvage_truncated_json("```json\n[" + _SPEC_NODE + "]\n```")) == 1


class _ScriptedResponses:
    """按顺序回放 LLMResponse 形态（content/usage/thinking），记录每次 user_prompt。"""

    def __init__(self, contents):
        self.contents = list(contents)
        self.prompts: list[str] = []

    async def __call__(self, system_prompt, user_prompt):
        self.prompts.append(user_prompt)
        return SimpleNamespace(content=self.contents.pop(0), usage=SimpleNamespace(completion_tokens=123), thinking="x" * 10)


def _wizard_llm_with(contents, timeout=300.0):
    from backend.agent.bid_wizard_agent import WizardLLM

    llm = WizardLLM.__new__(WizardLLM)  # 绕过 __init__，不创建真实 LLM client
    llm.timeout = timeout
    llm.client = None
    scripted = _ScriptedResponses(contents)
    llm._generate_response = scripted
    return llm, scripted


def test_wizard_llm_generate_json_retries_once_then_salvages():
    import asyncio

    from backend.agent.bid_wizard_agent import JSON_RETRY_ADDENDUM

    body = '{"questions": [' + _Q_ITEM + "]}"
    truncated = '{"questions": [' + _Q_ITEM + ", " + _Q_ITEM + ', {"topic": "技'

    llm, scripted = _wizard_llm_with([body])  # 首次即合法：一次调用、不带纠正语
    assert asyncio.run(llm.generate_json("sys", "user"))["questions"][0]["topic"] == "商务"
    assert scripted.prompts == ["user"]

    llm, scripted = _wizard_llm_with(["模型走神写了一段散文", body])  # 首次不可解析 → 带纠正语重试成功
    assert len(asyncio.run(llm.generate_json("sys", "user"))["questions"]) == 1
    assert scripted.prompts[0] == "user" and scripted.prompts[1] == "user" + JSON_RETRY_ADDENDUM
    assert "不是合法 JSON" in JSON_RETRY_ADDENDUM

    llm, scripted = _wizard_llm_with(["散文", truncated])  # 重试仍不可解析但可救援 → 保留完整的 2 题
    assert len(asyncio.run(llm.generate_json("sys", "user"))["questions"]) == 2
    assert len(scripted.prompts) == 2

    llm, scripted = _wizard_llm_with([truncated, "散文"])  # 重试比首轮更差 → 退回救援首轮
    assert len(asyncio.run(llm.generate_json("sys", "user"))["questions"]) == 2

    llm, scripted = _wizard_llm_with(["散文", "还是散文"])  # 两次都不可解析且无可救援 → 原文案报错
    with pytest.raises(RuntimeError, match="模型输出不是合法 JSON"):
        asyncio.run(llm.generate_json("sys", "user"))
    assert len(scripted.prompts) == 2


def test_wizard_llm_generate_json_skips_retry_when_budget_exhausted(monkeypatch):
    """首轮已用 150s（×2.2 ≥ 300s 超时）→ 不重试，直接救援首轮；救不出则报错，只调用一次。"""
    import asyncio

    from backend.agent import bid_wizard_agent

    truncated = '{"questions": [' + _Q_ITEM + ', {"topic": "技'

    ticks = iter([0.0, 150.0])
    monkeypatch.setattr(bid_wizard_agent, "time", SimpleNamespace(monotonic=lambda: next(ticks, 150.0)))
    llm, scripted = _wizard_llm_with([truncated, "不该被调用"])
    assert len(asyncio.run(llm.generate_json("sys", "user"))["questions"]) == 1
    assert scripted.prompts == ["user"]

    ticks = iter([0.0, 150.0])
    llm, scripted = _wizard_llm_with(["散文", "不该被调用"])
    with pytest.raises(RuntimeError, match="模型输出不是合法 JSON"):
        asyncio.run(llm.generate_json("sys", "user"))
    assert scripted.prompts == ["user"]

    # 首轮很快（30s×2.2 < 300s）→ 照常重试
    ticks = iter([0.0, 30.0])
    llm, scripted = _wizard_llm_with(["散文", '{"questions": [' + _Q_ITEM + "]}"])
    assert len(asyncio.run(llm.generate_json("sys", "user"))["questions"]) == 1
    assert len(scripted.prompts) == 2


class TestGenerationOptionsApi:
    """生成要求（决策 38-42）与问答历史（决策 43）的 API 回归。"""

    @pytest.fixture(autouse=True)
    def _stub_env(self, monkeypatch):
        from backend.config import get_settings
        from backend.tasks.document_parser import parse_document

        monkeypatch.setattr(parse_document, "delay", lambda *args, **kwargs: None)
        monkeypatch.setattr(get_settings(), "bid_wizard_access_mode", "enabled")

        import backend.services.sales as sales_service
        import backend.services.task_lifecycle as lifecycle

        async def _fake_async(*args, **kwargs):
            return None

        monkeypatch.setattr(lifecycle, "authorize_billable_task_start", _fake_async)
        monkeypatch.setattr(lifecycle, "finalize_task_usage", _fake_async)
        monkeypatch.setattr(
            sales_service, "multiplier_for_task", lambda config, task_kind: Decimal("1")
        )

    async def _prepare_wizard(self, client, auth_headers) -> dict:
        """向导（需求确认阶段）+ 已解析招标文件 + 一道题的问卷（未保存需求）。"""
        created = (
            await client.post("/api/bid-wizard/wizards", json={}, headers=auth_headers)
        ).json()
        await client.post(
            f"/api/bid-wizard/wizards/{created['id']}/tender",
            files={"file": ("tender.pdf", b"%PDF-1.4\n regression tender\n", "application/pdf")},
            headers=auth_headers,
        )
        from backend.models import BidWizard, Document, async_session_factory, engine

        async with async_session_factory() as session:
            wizard = (
                await session.execute(select(BidWizard).where(BidWizard.id == created["id"]))
            ).scalar_one()
            wizard.analysis = {"project_name": "回归测试"}
            wizard.questionnaire = normalize_questionnaire(
                {"questions": [{"question": "交付周期？", "suggested_answer": "45 天", "topic": "交付"}]}
            )
            wizard.stage = "requirement"
            documents = (
                await session.execute(
                    select(Document).where(
                        Document.project_id == wizard.project_id, Document.doc_type == "tender"
                    )
                )
            ).scalars().all()
            for document in documents:
                document.status = "parsed"
            await session.commit()
        await engine.dispose()
        return created

    @staticmethod
    def _answers() -> list[dict]:
        return [{"question_id": "q1", "action": "adopted", "answer": None}]

    async def test_save_requirements_stores_and_preserves_generation_options(self, client, auth_headers):
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"
        saved = await client.put(
            f"{base}/requirements",
            json={
                "answers": self._answers(),
                "generation_options": {
                    "parts": ["technical", "technical"],
                    "word_count": 50000,
                    "charts": False,
                },
            },
            headers=auth_headers,
        )
        assert saved.status_code == 200
        assert saved.json()["requirements"]["generation_options"] == {
            "parts": ["technical"],
            "word_count": 50000,
            "charts": False,
            "fig_mode": "bidfig",
            "outline_depth": 4,  # 缺省目录层数=4（2026-11-19）
        }
        # 不带 generation_options 再保存（老客户端 / 只改作答）→ 沿用已保存值
        again = await client.put(
            f"{base}/requirements", json={"answers": self._answers()}, headers=auth_headers
        )
        assert again.status_code == 200
        assert again.json()["requirements"]["generation_options"]["word_count"] == 50000

    async def test_save_requirements_rejects_out_of_range(self, client, auth_headers):
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"
        for options in (
            {"parts": [], "word_count": 50000},
            {"parts": ["technical"], "word_count": 999},
            {"parts": ["technical"], "word_count": 5_000_001},  # 字数上限 500 万（2026-12-09 自 100 万放开）
            {"parts": ["marketing"], "word_count": 50000},
        ):
            response = await client.put(
                f"{base}/requirements",
                json={"answers": self._answers(), "generation_options": options},
                headers=auth_headers,
            )
            assert response.status_code == 422, options

    async def test_enter_outline_requires_word_count_forward_only(self, client, auth_headers):
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"
        # 草稿：字数为空可保存（决策 40：保存不拦）
        draft = await client.put(
            f"{base}/requirements",
            json={
                "answers": self._answers(),
                "generation_options": {"parts": ["technical"], "charts": True},
            },
            headers=auth_headers,
        )
        assert draft.status_code == 200
        assert draft.json()["requirements"]["generation_options"]["word_count"] is None
        blocked = await client.post(f"{base}/stage", json={"stage": "outline"}, headers=auth_headers)
        assert blocked.status_code == 400
        assert "字数要求" in blocked.json()["detail"]

        filled = await client.put(
            f"{base}/requirements",
            json={
                "answers": self._answers(),
                "generation_options": {"parts": ["technical"], "word_count": 20000},
            },
            headers=auth_headers,
        )
        assert filled.status_code == 200
        entered = await client.post(f"{base}/stage", json={"stage": "outline"}, headers=auth_headers)
        assert entered.status_code == 200 and entered.json()["stage"] == "outline"

    async def test_backward_to_outline_not_gated(self, client, auth_headers):
        """存量向导（无生成要求）从撰写阶段回退到大纲不受字数门禁影响（决策 42）。"""
        wizard = await self._prepare_wizard(client, auth_headers)
        from backend.models import BidWizard, async_session_factory, engine

        async with async_session_factory() as session:
            row = (
                await session.execute(select(BidWizard).where(BidWizard.id == wizard["id"]))
            ).scalar_one()
            row.stage = "writing"
            row.requirements = {"questions": []}
            await session.commit()
        await engine.dispose()
        response = await client.post(
            f"/api/bid-wizard/wizards/{wizard['id']}/stage",
            json={"stage": "outline"},
            headers=auth_headers,
        )
        assert response.status_code == 200 and response.json()["stage"] == "outline"

    async def test_save_spec_clears_charts_when_disabled(self, client, auth_headers):
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"
        spec_payload = {
            "spec": [
                {
                    "title": "技术方案",
                    "level": 1,
                    "summary": "总体",
                    "article_count": 2,
                    "text_count": 400,
                    "charts": [{"type": "table", "title": "参数表", "points": "对比"}],
                }
            ]
        }
        for charts, expect_kept in ((False, False), (True, True)):
            await client.put(
                f"{base}/requirements",
                json={
                    "answers": self._answers(),
                    "generation_options": {"parts": ["technical"], "word_count": 20000, "charts": charts},
                },
                headers=auth_headers,
            )
            saved = await client.put(f"{base}/spec", json=spec_payload, headers=auth_headers)
            assert saved.status_code == 200
            node_charts = saved.json()["spec"][0]["charts"]
            if expect_kept:
                assert node_charts[0]["title"] == "参数表"
            else:
                assert node_charts is None  # 配图=否：手工带图表保存也被清空

    async def test_spec_generation_passes_constraints_and_clears_charts(
        self, client, auth_headers, monkeypatch
    ):
        from backend.agent import bid_wizard_agent

        seen: dict[str, str] = {}

        class FakeLLM:
            def __init__(self, timeout=None):
                pass

            async def generate_json(self, system_prompt, user_prompt):
                seen["prompt"] = user_prompt
                return [
                    {
                        "title": "技术方案",
                        "level": 1,
                        "summary": "总体",
                        "article_count": 2,
                        "text_count": 400,
                        "charts": [{"type": "mermaid", "title": "架构图", "points": "分层"}],
                    }
                ]

        monkeypatch.setattr(bid_wizard_agent, "WizardLLM", FakeLLM)
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"
        await client.put(
            f"{base}/requirements",
            json={
                "answers": self._answers(),
                "generation_options": {"parts": ["technical"], "word_count": 50000, "charts": False},
            },
            headers=auth_headers,
        )
        generated = await client.post(f"{base}/spec", headers=auth_headers)
        assert generated.status_code == 200
        assert "仅技术部分" in seen["prompt"] and "40,000–60,000" in seen["prompt"]
        assert generated.json()["spec"][0]["charts"] is None  # AI 违约输出的图表被强制清空

        revised = await client.post(
            f"{base}/spec/revise", json={"instruction": "再细一点"}, headers=auth_headers
        )
        assert revised.status_code == 200
        assert "修订后的大纲仍须满足" in seen["prompt"] and "不配图" in seen["prompt"]
        assert revised.json()["spec"][0]["charts"] is None

    _UNSET = object()

    @classmethod
    async def _set_wizard_state(cls, wizard_id: str, *, analysis=_UNSET, spec=_UNSET) -> None:
        """直接改向导行的 analysis / spec（只改传入的字段）。"""
        from backend.models import BidWizard, async_session_factory, engine

        async with async_session_factory() as session:
            row = (
                await session.execute(select(BidWizard).where(BidWizard.id == wizard_id))
            ).scalar_one()
            if analysis is not cls._UNSET:
                row.analysis = analysis
            if spec is not cls._UNSET:
                row.spec = spec
            await session.commit()
        await engine.dispose()

    async def test_save_spec_over_limit_gets_readable_422(self, client, auth_headers):
        """2026-11-25 生产工单：满额大纲再加章节，Pydantic 默认报错把整份大纲回显成 30KB 数组，
        页面只能显示「请求失败（422）」。超上限改给可读文案；其余字段校验仍是标准数组形态。"""
        from backend.agent.bid_draft_agent import OUTLINE_MAX_NODES

        wizard = await self._prepare_wizard(client, auth_headers)
        url = f"/api/bid-wizard/wizards/{wizard['id']}/spec"

        def payload(count, **overrides):
            node = {"title": "技术方案", "level": 1, "summary": "总体", "article_count": 2, "text_count": 400}
            node.update(overrides)
            return {"spec": [dict(node) for _ in range(count)]}

        full = await client.put(url, json=payload(OUTLINE_MAX_NODES), headers=auth_headers)
        assert full.status_code == 200 and len(full.json()["spec"]) == OUTLINE_MAX_NODES
        assert full.json()["spec_notice"] is None  # 手工保存不做取舍

        over = await client.put(url, json=payload(OUTLINE_MAX_NODES + 1), headers=auth_headers)
        assert over.status_code == 422
        assert over.json()["detail"] == (
            "大纲最多 %d 个章节（含子章节），当前 %d 个——请先删除或合并 1 个章节再保存"
            % (OUTLINE_MAX_NODES, OUTLINE_MAX_NODES + 1)
        )

        bad = await client.put(url, json=payload(1, title=""), headers=auth_headers)
        assert bad.status_code == 422 and isinstance(bad.json()["detail"], list)

    async def test_confirm_gate_message_names_items_and_way_out(self, client, auth_headers):
        """确认门禁文案：点名漏项、讲清「标题/摘要原样写出评分项名称」的判定口径；
        大纲满额时指引改为「先删减再添加」，不再把用户引向保存 422。"""
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"
        from backend.agent.bid_draft_agent import OUTLINE_MAX_NODES

        analysis = {"scoring_items": [{"title": "维保期承诺", "weight": "2分", "criteria": "承诺延长维保期得2分"}]}
        # 覆盖判定按 node_id 取祖先链——落库的 spec 都经 normalize_spec 带 node_id
        node = {"node_id": "1", "title": "技术方案", "level": 1, "summary": "总体", "article_count": 1, "text_count": 400}

        await self._set_wizard_state(
            wizard["id"],
            analysis=analysis,
            spec=[dict(node, node_id=str(index + 1)) for index in range(OUTLINE_MAX_NODES)],
        )
        blocked = await client.post(f"{base}/spec/confirm", headers=auth_headers)
        assert blocked.status_code == 422
        detail = blocked.json()["detail"]
        assert "「维保期承诺」2分" in detail and "原样写出评分项名称" in detail
        assert f"大纲已达 {OUTLINE_MAX_NODES} 个章节上限" in detail and "「AI 修改」" not in detail

        await self._set_wizard_state(
            wizard["id"], spec=[dict(node, node_id=str(index + 1)) for index in range(3)]
        )
        detail = (await client.post(f"{base}/spec/confirm", headers=auth_headers)).json()["detail"]
        assert "「维保期承诺」2分" in detail and "「AI 修改」" in detail and "上限" not in detail

        covered = dict(node, summary="延长维保期，响应得分点：维保期承诺")
        await self._set_wizard_state(wizard["id"], spec=[covered, dict(node, node_id="2")])
        passed = await client.post(f"{base}/spec/confirm", headers=auth_headers)
        assert passed.status_code == 200 and passed.json()["spec_confirmed_at"]

    async def test_spec_generate_and_revise_tell_user_about_dropped_chapters(
        self, client, auth_headers, monkeypatch
    ):
        """超上限取舍的说明随生成/AI 修改的响应下发（spec_notice 只随响应、不落库）。"""
        from decimal import Decimal

        import backend.services.sales as sales_service
        from backend.agent import bid_draft_agent, bid_wizard_agent

        # 本类其余用例只桩 multiplier_for_task；走 _run_qa_task 的生成/修订还需 OCR 倍率桩
        monkeypatch.setattr(sales_service, "ocr_multiplier_for_task", lambda config: Decimal("1"))

        def node(title, level, summary="小节摘要"):
            return {"title": title, "level": level, "summary": summary, "article_count": 1, "text_count": 400}

        chapters = bid_draft_agent.OUTLINE_MAX_NODES // 3  # 满额大纲：一级章各带两个二级小节
        last = chapters - 1
        # 上限不是 3 的倍数时，多出来的名额给第 0 章加小节（不产生独生章节）
        pad = bid_draft_agent.OUTLINE_MAX_NODES - chapters * 3

        def wide_outline(prefix):
            outline = []
            for index in range(chapters):
                outline += [node(f"{prefix}{index}", 1, "章摘要"), node(f"{prefix}{index}甲", 2), node(f"{prefix}{index}乙", 2)]
                for name in "丙丁"[:pad] if index == 0 else "":
                    outline.append(node(f"{prefix}{index}{name}", 2))
            return outline + [
                node("维保期承诺", 1, "延长维保期，响应得分点：维保期承诺"),
                node("响应文件制作", 1, "目录与索引编排，响应得分点：响应文件制作"),
                node("供应商后评估配合", 1, "配合采购人后评估"),
            ]

        outputs = [wide_outline("章"), wide_outline("改")]

        class FakeLLM:
            def __init__(self, timeout=None):
                pass

            async def generate_json(self, system_prompt, user_prompt):
                return outputs.pop(0)

        monkeypatch.setattr(bid_wizard_agent, "WizardLLM", FakeLLM)
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"
        await self._set_wizard_state(
            wizard["id"],
            analysis={"scoring_items": [
                {"title": "维保期承诺", "weight": "2分", "criteria": "承诺延长维保期得2分"},
                {"title": "响应文件制作", "weight": "1分", "criteria": "目录索引编排清楚得满分"},
            ]},
        )
        await client.put(
            f"{base}/requirements",
            json={
                "answers": self._answers(),
                "generation_options": {"parts": ["technical"], "word_count": 50000, "charts": False},
            },
            headers=auth_headers,
        )

        generated = await client.post(f"{base}/spec", headers=auth_headers)
        assert generated.status_code == 200
        assert len(generated.json()["spec"]) == bid_draft_agent.OUTLINE_MAX_NODES
        notice = generated.json()["spec_notice"]
        assert "比上限多 3 个" in notice and f"「章{last}乙」" in notice and "维保期承诺" not in notice

        revised = await client.post(
            f"{base}/spec/revise", json={"instruction": "再补充一些章节"}, headers=auth_headers
        )
        assert revised.status_code == 200
        assert f"「改{last}乙」" in revised.json()["spec_notice"]
        assert revised.json()["spec_previous"] == generated.json()["spec"]

        rolled_back = await client.post(f"{base}/spec/rollback", headers=auth_headers)
        assert rolled_back.status_code == 200 and rolled_back.json()["spec_notice"] is None

    async def test_spec_revise_budget_scales_with_outline_size(self, client, auth_headers, monkeypatch):
        """AI 修改是整份重写：预算随大纲章数放宽（60 章 180s、满额 120 章封顶 300s），
        小大纲不低于 120s。模型客户端与同步微任务用同一个预算。"""
        from decimal import Decimal

        import backend.services.sales as sales_service
        from backend.agent import bid_draft_agent, bid_wizard_agent
        from backend.api import bid_wizard as api

        monkeypatch.setattr(sales_service, "ocr_multiplier_for_task", lambda config: Decimal("1"))
        limit = bid_draft_agent.OUTLINE_MAX_NODES
        assert api._spec_revise_timeout_seconds(1) == api._QA_TIMEOUT_SECONDS
        assert api._spec_revise_timeout_seconds(60) == 180
        assert api._spec_revise_timeout_seconds(limit) == api._QA_HEAVY_TIMEOUT_SECONDS
        assert api._spec_revise_timeout_seconds(limit * 10) == api._QA_HEAVY_TIMEOUT_SECONDS  # 封顶
        budgets = [api._spec_revise_timeout_seconds(size) for size in range(0, 400, 7)]
        assert budgets == sorted(budgets)  # 大纲越大预算只增不减

        seen: dict[str, object] = {}

        class FakeLLM:
            def __init__(self, *, timeout):
                seen["llm_timeout"] = timeout

            async def generate_json(self, system_prompt, user_prompt):
                return [{"title": "总体方案", "level": 1, "summary": "总体", "article_count": 1, "text_count": 400}]

        original_run = api._run_qa_task

        async def spy_run(db, wizard, current_user, *, action, runner, timeout_seconds=api._QA_TIMEOUT_SECONDS):
            seen["task_timeout"] = timeout_seconds
            return await original_run(
                db, wizard, current_user, action=action, runner=runner, timeout_seconds=timeout_seconds
            )

        monkeypatch.setattr(bid_wizard_agent, "WizardLLM", FakeLLM)
        monkeypatch.setattr(api, "_run_qa_task", spy_run)
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"
        node = {"title": "技术方案", "level": 1, "summary": "总体", "article_count": 1, "text_count": 400}

        await self._set_wizard_state(wizard["id"], spec=[dict(node) for _ in range(limit)])
        revised = await client.post(f"{base}/spec/revise", json={"instruction": "改一下"}, headers=auth_headers)
        assert revised.status_code == 200
        assert seen == {"llm_timeout": 300, "task_timeout": 300}

        await self._set_wizard_state(wizard["id"], spec=[dict(node) for _ in range(20)])
        revised = await client.post(f"{base}/spec/revise", json={"instruction": "改一下"}, headers=auth_headers)
        assert revised.status_code == 200
        assert seen == {"llm_timeout": 120, "task_timeout": 120}

    async def test_questionnaire_generation_scoped_by_generation_options(
        self, client, auth_headers, monkeypatch
    ):
        """2026-10-07 需求①：开始检查按生成内容限定范围——未勾商务 → 不检查商务材料。"""
        from backend.agent import bid_wizard_agent

        seen: dict[str, str] = {}

        class FakeLLM:
            def __init__(self, timeout=None):
                pass

            async def generate_json(self, system_prompt, user_prompt):
                seen["prompt"] = user_prompt
                return {
                    "questions": [
                        {"question": "交付周期？", "suggested_answer": "45 天", "topic": "交付"}
                    ]
                }

        monkeypatch.setattr(bid_wizard_agent, "WizardLLM", FakeLLM)
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"

        generated = await client.post(
            f"{base}/questionnaire",
            json={"generation_options": {"parts": ["technical"], "charts": True}},
            headers=auth_headers,
        )
        assert generated.status_code == 200
        assert "仅技术部分" in seen["prompt"]
        assert "严禁提出或追问商务部分相关内容" in seen["prompt"]

        # 不带载荷且无已保存生成要求：同样按仅技术部分检查
        # （2026-10-23 商务屏蔽后收紧；旧口径"全面检查"已废弃——否则首轮问卷仍会问商务问题）
        plain = await client.post(f"{base}/questionnaire", headers=auth_headers)
        assert plain.status_code == 200
        assert "仅技术部分" in seen["prompt"]
        assert "严禁提出或追问商务部分相关内容" in seen["prompt"]

    async def test_questionnaire_round_scoped_by_saved_generation_options(
        self, client, auth_headers, monkeypatch
    ):
        """再次检查/自动追问按已保存的生成要求限定范围（保存作答时随 requirements 落库）。"""
        from backend.agent import bid_wizard_agent

        seen: dict[str, str] = {}

        class FakeLLM:
            def __init__(self, timeout=None):
                pass

            async def generate_json(self, system_prompt, user_prompt):
                seen["prompt"] = user_prompt
                return {"questions": []}

        monkeypatch.setattr(bid_wizard_agent, "WizardLLM", FakeLLM)
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"
        await client.put(
            f"{base}/requirements",
            json={
                "answers": self._answers(),
                "generation_options": {"parts": ["technical"], "word_count": 20000, "charts": True},
            },
            headers=auth_headers,
        )
        rounded = await client.post(f"{base}/questionnaire/round", headers=auth_headers)
        assert rounded.status_code == 200
        assert "仅技术部分" in seen["prompt"]
        assert "严禁提出或追问商务部分相关内容" in seen["prompt"]

    async def test_qa_history_persists_adopts_and_caps(self, client, auth_headers, monkeypatch):
        from backend.agent import bid_wizard_agent

        async def _fake_answer(llm, **kwargs):
            return f"回答：{kwargs['question']}"

        class FakeLLM:
            def __init__(self, timeout=None):
                pass

        monkeypatch.setattr(bid_wizard_agent, "WizardLLM", FakeLLM)
        monkeypatch.setattr(bid_wizard_agent, "answer_sidebar_question", _fake_answer)
        wizard = await self._prepare_wizard(client, auth_headers)
        base = f"/api/bid-wizard/wizards/{wizard['id']}"
        await client.put(f"{base}/requirements", json={"answers": self._answers()}, headers=auth_headers)

        first = await client.post(f"{base}/qa/ask", json={"question": "质保几年？"}, headers=auth_headers)
        assert first.status_code == 200 and first.json()["answer"] == "回答：质保几年？"
        second = await client.post(f"{base}/qa/ask", json={"question": "有没有等保？"}, headers=auth_headers)
        assert second.status_code == 200

        detail = (await client.get(base, headers=auth_headers)).json()
        history = detail["qa_history"]
        assert [item["question"] for item in history] == ["质保几年？", "有没有等保？"]  # 时序正序
        assert all(item["adopted"] is False and item["created_at"] for item in history)

        adopted = await client.post(
            f"{base}/qa/adopt",
            json={"question": "质保几年？", "answer": "回答：质保几年？"},
            headers=auth_headers,
        )
        assert adopted.status_code == 200
        body = adopted.json()
        assert [item["adopted"] for item in body["qa_history"]] == [True, False]
        assert body["requirements"]["supplementals"][0]["question"] == "质保几年？"

        # 上限 50：预置 50 条后再提问 → 仍 50 条且最旧被丢
        from backend.models import BidWizard, async_session_factory, engine

        async with async_session_factory() as session:
            row = (
                await session.execute(select(BidWizard).where(BidWizard.id == wizard["id"]))
            ).scalar_one()
            row.qa_history = [
                {
                    "question": f"旧问题 {index}",
                    "answer": "旧答案",
                    "created_at": "2026-09-14T00:00:00",
                    "adopted": False,
                }
                for index in range(50)
            ]
            await session.commit()
        await engine.dispose()
        await client.post(f"{base}/qa/ask", json={"question": "第 51 问"}, headers=auth_headers)
        capped = (await client.get(base, headers=auth_headers)).json()["qa_history"]
        assert len(capped) == 50
        assert capped[0]["question"] == "旧问题 1" and capped[-1]["question"] == "第 51 问"


# ------------------------------------------------- 父章节导语化（2026-10-22 生产重复缺陷）


def test_chapter_intro_plan_marks_parents_with_selected_children():
    from backend.agent.bid_wizard_agent import chapter_intro_plan

    spec_scope = [
        {"node_id": "1", "title": "商务报价方案", "level": 1},
        {"node_id": "1.1", "title": "报价总体策略", "level": 2},
        {"node_id": "2", "title": "无子节同批的章", "level": 1},
        {"node_id": "10", "title": "父章", "level": 1},
        {"node_id": "10.4", "title": "父节", "level": 2},
        {"node_id": "10.4.1", "title": "叶子小节", "level": 3},
    ]
    plan = chapter_intro_plan(spec_scope)
    # 同批含子节的父节点逐层进 plan："10" 有同批子节 "10.4"（写导语），"10.4" 又有
    # "10.4.1"（也只写导语）；"2" 无子节同批、叶子节点不进
    assert plan == {"1": ["报价总体策略"], "10": ["父节"], "10.4": ["叶子小节"]}


def test_chapter_intro_plan_childless_and_empty():
    from backend.agent.bid_wizard_agent import chapter_intro_plan

    assert chapter_intro_plan([]) == {}
    assert chapter_intro_plan([{"node_id": "3", "title": "整章单独生成", "level": 1}]) == {}


def test_sanitize_chapter_intro_truncates_at_first_heading():
    from backend.agent.bid_wizard_agent import sanitize_chapter_intro

    body = "导语段落一。\n\n导语段落二。\n\n### 2.1 越界小节\n\n小节正文。\n"
    assert sanitize_chapter_intro(body) == "导语段落一。\n\n导语段落二。"


def test_sanitize_chapter_intro_leading_heading_falls_back_to_first_para():
    from backend.agent.bid_wizard_agent import sanitize_chapter_intro

    body = "### 2.1 小节\n小节内首段。\n\n后续段落。\n"
    assert sanitize_chapter_intro(body) == "小节内首段。"


def test_sanitize_chapter_intro_plain_body_passthrough():
    from backend.agent.bid_wizard_agent import sanitize_chapter_intro

    assert sanitize_chapter_intro("  只有一段导语。 ") == "只有一段导语。"


async def test_generate_section_intro_only_uses_intro_prompt(tmp_path, monkeypatch):
    from backend.agent import bid_wizard_agent

    agent = bid_wizard_agent.BidWizardWriteAgent(
        task_id="t-intro", workspace_dir=tmp_path, session_factory=None
    )
    monkeypatch.setattr(agent, "_publish", lambda *args, **kwargs: None)

    async def noop_set_status(node_id, **fields):
        return None

    monkeypatch.setattr(agent, "_set_section_status", noop_set_status)
    monkeypatch.setattr(bid_wizard_agent, "read_material_chunks_text", lambda *args, **kwargs: "素材")

    class FakeLLM:
        def __init__(self):
            self.calls = []

        async def generate(self, system_prompt, user_prompt):
            self.calls.append((system_prompt, user_prompt))
            return "本章导语总起段。\n\n### 2.1 越界小节\n\n小节正文。"

    fake = FakeLLM()
    agent.llm = fake
    node = {"node_id": "2", "title": "商务报价方案", "level": 1, "article_count": 4, "text_count": 800}
    await agent._generate_section(
        node,
        analysis={},
        requirements_text="",
        spec=[node, {"node_id": "2.1", "title": "报价总体策略", "level": 2}],
        material_refs=[],
        prev_sections=[],
        intro_children=["报价总体策略"],
    )
    system_prompt, user_prompt = fake.calls[0]
    assert "章首导语" in system_prompt
    assert "报价总体策略" in user_prompt  # 子节标题只作预告
    content = (tmp_path / "sections" / "2.md").read_text(encoding="utf-8")
    assert content.startswith("# 商务报价方案")
    assert "越界小节" not in content and "###" not in content
    assert "本章导语总起段" in content


# ------------------------------------------------------------------ 评分台账 / 图表引擎（23 号 O2/O8，2026-10-23）


def test_bound_analysis_normalizes_scoring_items():
    """评分台账（O2）：_bound_analysis 白名单补 scoring_items——title 必填、weight/criteria 缺省空串。"""
    from backend.agent.bid_draft_agent import _bound_analysis

    analysis = _bound_analysis(
        {
            "scoring_items": [
                {"title": "总体建设方案", "weight": "9分", "criteria": "方案完整性"},
                {"weight": "3分"},  # 无 title 丢弃
                "not-a-dict",
                {"title": "  项目经理答辩  ", "criteria": "讲解与答辩能力"},
            ]
        }
    )
    assert analysis["scoring_items"] == [
        {"title": "总体建设方案", "weight": "9分", "criteria": "方案完整性"},
        {"title": "项目经理答辩", "weight": "", "criteria": "讲解与答辩能力"},
    ]
    # 旧向导/无评分办法：空列表（全链路判空跳过）
    assert _bound_analysis({})["scoring_items"] == []
    assert _bound_analysis({"scoring_items": "bad"})["scoring_items"] == []


def test_scoring_items_of_and_render_text():
    from backend.agent.bid_wizard_agent import render_score_items_text, scoring_items_of

    assert scoring_items_of(None) == []
    assert scoring_items_of({"scoring_items": [{"title": "技术方案", "weight": "12分"}]}) == [
        {
            "title": "技术方案",
            "weight": "12分",
            "criteria": "",
            "is_business": False,
            # 33 号 §5.1/§5.2：得分依据是否投标人既有事实（持证人数/行驶证/过往经验…）
            "needs_bidder_facts": False,
        }
    ]
    text = render_score_items_text([{"title": "技术方案", "weight": "12分", "criteria": "完整可行"}])
    assert "技术方案" in text and "12分" in text and "完整可行" in text
    empty = render_score_items_text([])
    assert "无直接对应" in empty


def test_score_items_for_node_matches_via_ancestor_chain():
    """节点自身/祖先的标题或摘要命中评分项标题即算响应（spec 规则 7 的回查口径）。"""
    from backend.agent.bid_wizard_agent import score_items_for_node

    spec = [
        {"node_id": "5", "title": "总体建设方案", "summary": "响应得分点：总体建设方案（9分）"},
        {"node_id": "5.3", "title": "系统架构", "summary": ""},
        {"node_id": "6", "title": "售后服务", "summary": "响应得分点：售后服务方案"},
    ]
    items = [{"title": "总体建设方案", "weight": "9分", "criteria": ""}]
    hits = score_items_for_node(spec, spec[1], items)
    assert [h["title"] for h in hits] == ["总体建设方案"]  # 5.3 经祖先 5 命中
    assert score_items_for_node(spec, spec[2], items) == []


def test_score_coverage_matrix_flags_uncovered_items():
    from backend.agent.bid_wizard_agent import score_coverage_matrix

    spec = [{"node_id": "5", "title": "总体建设方案", "summary": ""}]
    items = [
        {"title": "总体建设方案", "weight": "9分", "criteria": ""},
        {"title": "项目经理", "weight": "3分", "criteria": ""},
    ]
    matrix = score_coverage_matrix(spec, ["5"], items)
    assert matrix[0]["covered_by"] == ["5"]
    assert matrix[1]["covered_by"] == []
    assert score_coverage_matrix(spec, ["5"], []) == []


def test_section_system_prompt_switches_fig_mode():
    from backend.agent.bid_draft_agent import SECTION_SYSTEM_PROMPT_BIDFIG
    from backend.agent.bid_wizard_agent import (
        _WIZARD_SECTION_CHART_RULES,
        _WIZARD_SECTION_SYSTEM_PROMPT_BASE,
        _WIZARD_WORDING_RULES,
        section_system_prompt,
    )

    assert section_system_prompt(charts_enabled=True) == (
        _WIZARD_SECTION_SYSTEM_PROMPT_BASE + _WIZARD_WORDING_RULES + _WIZARD_SECTION_CHART_RULES
    )
    # bidfig 引擎：切 V1 bidfig 系统 prompt；不配图时以 charts_enabled 为准（无图就无引擎）
    # 措辞铁律（2026-10-24）bidfig 版同样注入（其复自旧 draft prompt，自身无措辞约束）
    assert section_system_prompt(charts_enabled=True, fig_mode="bidfig") == (
        SECTION_SYSTEM_PROMPT_BIDFIG + _WIZARD_WORDING_RULES
    )
    assert "不得输出任何 Markdown 表格" in section_system_prompt(charts_enabled=False, fig_mode="bidfig")


# ------------------------------------------------------------------ 批次五 E2E 加固（2026-10-23）


def test_section_system_prompt_bidfig_forbids_mermaid():
    """E1：bidfig 模式系统 prompt 明令禁止 mermaid——撰写 E2E 实测混出 29%（16/56）。"""
    from backend.agent.bid_draft_agent import SECTION_SYSTEM_PROMPT_BIDFIG

    assert "严禁输出任何 mermaid 代码块" in SECTION_SYSTEM_PROMPT_BIDFIG
    assert "仍用 mermaid" not in SECTION_SYSTEM_PROMPT_BIDFIG
    assert "一律改用 Markdown 表格表达" in SECTION_SYSTEM_PROMPT_BIDFIG  # 占比类改表格


def test_bidfig_fence_payloads_and_validate():
    """E2 基础：validate_bidfig_payload 带具体报错（供回炉反馈），bidfig_fence_payloads 定位失败块。"""
    import json

    from backend.agent.bidfig import bidfig_fence_payloads, validate_bidfig_payload

    ok = json.dumps(
        {"kind": "gantt", "title": "进度", "tasks": [{"name": "部署", "phase": 0, "start": "2026-11-01", "end": "2026-12-10"}]}
    )
    bad = json.dumps(
        {
            "kind": "flow",
            "title": "实施流程",
            "phases": [{"name": "P%d" % i} for i in range(6)],
            "steps": [{"name": "调研"}],
        }
    )
    assert validate_bidfig_payload(ok) == ""
    assert "phases 最多 5 个阶段列" in validate_bidfig_payload(bad)
    assert "JSON 解析失败" in validate_bidfig_payload("{not-json")

    md = "前文\n\n```bidfig\n%s\n```\n\n```bidfig\n%s\n```\n" % (ok, bad)
    fences = bidfig_fence_payloads(md)
    assert [fence["error"] == "" for fence in fences] == [True, False]


def test_tighten_bidfig_fences_repairs_degrades_and_skips_valid():
    """E2 收紧重渲：失败块带报错回炉一次——修好换 JSON；回炉无效/块数对不上降级占位；全好零调用。"""
    import asyncio
    import json

    from backend.agent.bid_wizard_agent import tighten_bidfig_fences
    from backend.agent.bidfig import INVALID_PLACEHOLDER, validate_bidfig_payload

    bad = json.dumps(
        {
            "kind": "flow",
            "title": "实施流程",
            "phases": [{"name": "P%d" % i} for i in range(6)],
            "steps": [{"name": "调研"}],
        }
    )
    good = json.dumps(
        {
            "kind": "flow",
            "title": "实施流程",
            "phases": [{"name": "准备", "steps": [{"name": "调研"}]}, {"name": "实施", "steps": [{"name": "部署"}]}],
        }
    )
    body = "说明文字\n\n```bidfig\n%s\n```\n\n收尾段落" % bad

    class RepairLLM:
        async def generate(self, system_prompt, user_prompt):
            assert "phases 最多 5 个阶段列" in user_prompt  # 具体报错原样喂回 LLM
            return "```bidfig\n%s\n```" % good

    fixed, stats = asyncio.run(tighten_bidfig_fences(RepairLLM(), body))
    assert stats == {"repaired": 1, "degraded": 0}
    assert good in fixed and bad not in fixed
    assert validate_bidfig_payload(fixed.split("```bidfig\n")[1].split("\n```")[0]) == ""

    class GarbageLLM:
        async def generate(self, system_prompt, user_prompt):
            return "抱歉，我无法修正。"

    degraded, stats2 = asyncio.run(tighten_bidfig_fences(GarbageLLM(), body))
    assert stats2 == {"repaired": 0, "degraded": 1}
    assert INVALID_PLACEHOLDER in degraded and bad not in degraded

    class WrongCountLLM:
        async def generate(self, system_prompt, user_prompt):
            return "```bidfig\n%s\n```\n```bidfig\n%s\n```" % (good, good)  # 失败 1 块却回 2 块

    mismatch, stats3 = asyncio.run(tighten_bidfig_fences(WrongCountLLM(), body))
    assert stats3 == {"repaired": 0, "degraded": 1}
    assert INVALID_PLACEHOLDER in mismatch and good not in mismatch  # 宁降级不误替

    class BoomLLM:
        async def generate(self, system_prompt, user_prompt):
            raise AssertionError("valid body must not trigger repair call")

    ok_body = "```bidfig\n%s\n```" % good
    same, stats4 = asyncio.run(tighten_bidfig_fences(BoomLLM(), ok_body))
    assert same == ok_body and stats4 == {"repaired": 0, "degraded": 0}


def test_fig_stats_of_counts_fences_and_degradations():
    """E1 观察：summary.fig_stats 统计全稿 mermaid/bidfig/降级块与命中章节。"""
    import json

    from backend.agent.bid_wizard_agent import fig_stats_of
    from backend.agent.bidfig import INVALID_PLACEHOLDER

    good = json.dumps(
        {"kind": "flow", "title": "流程", "phases": [{"name": "准备"}], "steps": [{"name": "调研"}]}
    )
    done = [
        {"node_id": "5", "content": "# 5\n\n```bidfig\n%s\n```\n" % good},
        {"node_id": "6", "content": "# 6\n\n```mermaid\nflowchart TD\nA-->B\n```\n\n%s\n" % INVALID_PLACEHOLDER},
        {"node_id": "7", "content": "# 7\n纯文字\n"},
    ]
    stats = fig_stats_of(done, "bidfig")
    assert stats["fig_mode"] == "bidfig"
    assert (stats["bidfig"], stats["mermaid"], stats["degraded"]) == (1, 1, 1)
    assert stats["nodes"] == {"5": {"mermaid": 0, "bidfig": 1, "degraded": 0},
                              "6": {"mermaid": 1, "bidfig": 0, "degraded": 1}}


def test_is_business_scoring_item_and_matrix_claim_rules():
    """E3：商务/报价类得分点——不注入技术章 prompt、覆盖矩阵不认领（covered_by 恒空）。"""
    from backend.agent.bid_wizard_agent import (
        is_business_scoring_item,
        score_coverage_matrix,
        score_items_for_node,
        scoring_items_of,
    )

    assert is_business_scoring_item("报价", "投标报价得分") is True
    assert is_business_scoring_item("商务部分响应") is True
    assert is_business_scoring_item("总体建设方案", "方案完整性") is False
    assert is_business_scoring_item("项目班子人员资质") is False  # 宽泛词 + 技术语境豁免

    items = scoring_items_of(
        {
            "scoring_items": [
                {"title": "报价", "weight": "60分", "criteria": "最低价得分"},
                {"title": "技术方案", "weight": "9分", "criteria": ""},
            ]
        }
    )
    assert [item["is_business"] for item in items] == [True, False]

    spec = [
        {"node_id": "2", "title": "商务标生成模块设计", "summary": "响应得分点：报价（60分）"},
        {"node_id": "5", "title": "技术方案", "summary": "响应得分点：技术方案"},
    ]
    # 商务项不注入章节 prompt（E2E 实测曾出现"报价 60 分"被产品商务标模块设计章认领）
    assert [h["title"] for h in score_items_for_node(spec, spec[0], items)] == []
    assert [h["title"] for h in score_items_for_node(spec, spec[1], items)] == ["技术方案"]
    # 矩阵：商务项即便被章节点名也不认领，行上带 is_business 供前端标"商务人工准备"
    matrix = score_coverage_matrix(spec, ["2", "5"], items)
    by_title = {row["title"]: row for row in matrix}
    assert by_title["报价"]["is_business"] is True and by_title["报价"]["covered_by"] == []
    assert by_title["技术方案"]["is_business"] is False and by_title["技术方案"]["covered_by"] == ["5"]


def test_rejection_items_structured_upgrade_backcompat():
    """E4：rejection_items 升级 {title, requirement}——存量平铺字符串兼容读取，key 名不变。"""
    from backend.agent.bid_draft_agent import ANALYSIS_USER_TEMPLATE, _bound_analysis, normalize_rejection_items

    assert normalize_rejection_items(
        [{"title": "保证金", "requirement": "足额缴纳，否则否决"}, "未按要求盖章签字", {"requirement": "无标题丢弃"}, 42]
    ) == [
        {"title": "保证金", "requirement": "足额缴纳，否则否决"},
        {"title": "未按要求盖章签字", "requirement": ""},
        {"title": "42", "requirement": ""},  # 非字符串照旧口径 str 化保留（与 _strings 行为一致）
    ]
    assert normalize_rejection_items("bad") == []
    assert normalize_rejection_items(None) == []
    assert _bound_analysis({"rejection_items": [{"title": "保证金", "requirement": "x"}]})["rejection_items"] == [
        {"title": "保证金", "requirement": "x"}
    ]
    # 分析 prompt 同步结构化（key 只增不改口径：名字不变、形状升级并声明兼容）
    assert '"rejection_items": [{"title"' in ANALYSIS_USER_TEMPLATE


def test_wizard_response_analysis_egress_normalizes_rejection():
    """E4：存量平铺 rejection_items 经 WizardResponse 出参归一为 {title, requirement}（前端统一两行展示）。"""
    from datetime import datetime, timezone

    from backend.schemas.bid_wizard import WizardResponse

    wizard = WizardResponse.model_validate(
        {
            "id": "w1",
            "project_id": "p1",
            "stage": "material",
            "status": "active",
            "analysis": {"rejection_items": ["未按要求盖章签字"]},
            "questionnaire": None,
            "requirements": None,
            "spec": None,
            "spec_previous": None,
            "spec_confirmed_at": None,
            "requirements_stale": False,
            "spec_stale": False,
            "error_message": None,
            "created_at": datetime(2026, 10, 23, tzinfo=timezone.utc),
            "updated_at": datetime(2026, 10, 23, tzinfo=timezone.utc),
        }
    )
    assert wizard.analysis["rejection_items"] == [{"title": "未按要求盖章签字", "requirement": ""}]


# ------------------------------------------------------------------ 审读修订选章与继续修订
# 2026-11-19 生产工单（用户 13581858001，向导 2cc65be3）：60 章成稿、AI 审读优化后页面
# 显示 20 章——本轮修订清单被误读成全稿章数；且修订按大纲序截断，11 个含 high 问题的
# 章被静默跳过。落地三件套：severity 优先选章 / 继续修订分段（用户决定）/ UI 全稿口径。


def _rev_finding(node_id: str, severity: str) -> dict[str, str]:
    return {"node_id": node_id, "severity": severity, "where": "", "issue": "问题描述"}


def _rev_chapters(*node_ids: str) -> list[dict]:
    return [{"node_id": node_id, "title": node_id, "content": "正文"} for node_id in node_ids]


def test_prioritize_review_revisions_orders_high_first():
    """生产工单回归：大纲序前部仅 medium、后部含 high 时，high 章必须先进修订集。"""
    from backend.agent.bid_wizard_agent import prioritize_review_revisions

    chapters = _rev_chapters(*[str(i) for i in range(1, 31)])
    findings = [_rev_finding(str(i), "medium") for i in range(1, 11)] + [
        _rev_finding(str(i), "high") for i in range(11, 26)
    ]
    actionable, pending = prioritize_review_revisions(chapters, findings, limit=20)
    high_nodes = {str(i) for i in range(11, 26)}
    # 15 个 high 章全部入选（旧实现按大纲序会把后部 high 挤出）、medium 前 5 章补位
    assert high_nodes.issubset(set(actionable))
    assert len(actionable) == 20
    assert all(item["top_severity"] == "medium" for item in pending)
    assert len(pending) == 5
    assert [item["node_id"] for item in pending] == [str(i) for i in range(6, 11)]


def test_prioritize_review_revisions_tie_by_outline_order():
    from backend.agent.bid_wizard_agent import prioritize_review_revisions

    chapters = _rev_chapters("1", "1.1", "2", "2.1")
    findings = [_rev_finding("2", "high"), _rev_finding("1", "high"), _rev_finding("1.1", "medium")]
    actionable, pending = prioritize_review_revisions(chapters, findings, limit=2)
    assert actionable == ["1", "2"]  # 同级按大纲序
    assert pending == [{"node_id": "1.1", "top_severity": "medium"}]


def test_prioritize_review_revisions_continue_round_uses_candidates():
    """续修轮：candidates 限定上轮 pending 清单——非候选章的 high 发现不挤占本轮名额。"""
    from backend.agent.bid_wizard_agent import prioritize_review_revisions

    chapters = _rev_chapters("1", "2", "3", "4")
    findings = [_rev_finding("1", "high"), _rev_finding("3", "high"), _rev_finding("4", "medium")]
    actionable, pending = prioritize_review_revisions(
        chapters, findings, limit=1, candidates=["3", "4"]
    )
    assert actionable == ["3"]
    assert pending == [{"node_id": "4", "top_severity": "medium"}]


def test_prioritize_review_revisions_no_high_medium_findings():
    from backend.agent.bid_wizard_agent import prioritize_review_revisions

    actionable, pending = prioritize_review_revisions(
        _rev_chapters("1", "2"), [_rev_finding("1", "low")]
    )
    assert actionable == []
    assert pending == []


def test_estimate_review_continue_usage_scales_with_pending_words():
    """续修预估口径：无读全稿项（0 字仍含固定上下文开销），completion 按整章重写假设。"""
    from backend.agent.bid_wizard_agent import estimate_review_continue_usage

    prompt, completion = estimate_review_continue_usage(20_000)
    assert prompt > 4_000
    assert completion > 0
    zero_prompt, zero_completion = estimate_review_continue_usage(0)
    assert zero_prompt == 4_000
    assert zero_completion == 0


class TestReviewContinueApi:
    """继续修订守卫（HTTP 层；创建 happy path 走 E2E——POST 会触发 outbox 派发）。"""

    @pytest.fixture(autouse=True)
    def _enable_access(self, monkeypatch):
        from backend.config import get_settings

        monkeypatch.setattr(get_settings(), "bid_wizard_access_mode", "enabled")

    async def _make_wizard(self, client, auth_headers) -> dict:
        return (
            await client.post(
                "/api/bid-wizard/wizards", json={"project_name": "续修守卫测试"}, headers=auth_headers
            )
        ).json()

    async def test_continue_rejected_for_non_review_task(self, client, auth_headers):
        from backend.tests.test_bid_wizard import TestSectionsResetAndLatestApi

        wizard = await self._make_wizard(client, auth_headers)
        task = await TestSectionsResetAndLatestApi._seed_task(
            wizard,
            status="completed",
            sections=[{"node_id": "1", "status": "written"}],
        )
        resp = await client.get(
            f"/api/bid-wizard/writing-tasks/{task['id']}/review-continue-estimate",
            headers=auth_headers,
        )
        assert resp.status_code == 400
        resp = await client.post(
            f"/api/bid-wizard/writing-tasks/{task['id']}/review-continue", headers=auth_headers
        )
        assert resp.status_code == 400

    async def test_continue_rejected_without_pending_or_not_completed(self, client, auth_headers):
        from backend.tests.test_bid_wizard import TestSectionsResetAndLatestApi

        wizard = await self._make_wizard(client, auth_headers)
        # 已完成但无剩余待修订章
        done = await TestSectionsResetAndLatestApi._seed_task(
            wizard,
            status="completed",
            sections=[{"node_id": "1", "status": "written"}],
            summary={"action": "review", "revision_pending": []},
        )
        resp = await client.get(
            f"/api/bid-wizard/writing-tasks/{done['id']}/review-continue-estimate",
            headers=auth_headers,
        )
        assert resp.status_code == 400
        # 有待修订章但任务未完成（running）→ 拒绝
        running = await TestSectionsResetAndLatestApi._seed_task(
            wizard,
            status="running",
            sections=[{"node_id": "1", "status": "written"}],
            summary={
                "action": "review",
                "revision_pending": [{"node_id": "2", "top_severity": "high"}],
            },
        )
        resp = await client.get(
            f"/api/bid-wizard/writing-tasks/{running['id']}/review-continue-estimate",
            headers=auth_headers,
        )
        assert resp.status_code == 400
        # completed + pending 非空 → 可预估（chapters 只计待修订章）
        ready = await TestSectionsResetAndLatestApi._seed_task(
            wizard,
            status="completed",
            sections=[{"node_id": "1", "status": "written"}, {"node_id": "2", "status": "generated"}],
            summary={
                "action": "review",
                "chapters_total": 2,
                "revision_pending": [{"node_id": "2", "top_severity": "high"}],
            },
        )
        resp = await client.get(
            f"/api/bid-wizard/writing-tasks/{ready['id']}/review-continue-estimate",
            headers=auth_headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["chapters"] == 1  # 只算待修订章，不是全稿章数

    async def test_full_review_capped_after_review_task(self, client, auth_headers):
        """一轮封顶：对审读任务再发完整审读 → 400（继续走 review-continue）。"""
        from backend.tests.test_bid_wizard import TestSectionsResetAndLatestApi

        wizard = await self._make_wizard(client, auth_headers)
        review = await TestSectionsResetAndLatestApi._seed_task(
            wizard,
            status="completed",
            sections=[{"node_id": "1", "status": "written"}],
            summary={
                "action": "review",
                "revision_pending": [{"node_id": "2", "top_severity": "high"}],
            },
        )
        resp = await client.post(
            f"/api/bid-wizard/writing-tasks/{review['id']}/review", headers=auth_headers
        )
        assert resp.status_code == 400
