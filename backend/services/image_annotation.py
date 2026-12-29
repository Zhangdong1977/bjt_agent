"""图片预识别服务（doc 25 号方案一）：批量 OCR + 类型标签 + 跨任务缓存。

审查任务启动前对项目全部已解析文档的落盘图片批量 OCR：

- 结果持久化 ``document_image_annotations``（同一张图全库只识别一次，
  failed 视为终态不重试）；
- 标签（关键词词表命中）与首行摘要写入任务内 store，由
  get_section_images / doc_search 输出时附在图片名后——子 agent 从
  「按文件名盲选」变为「按内容类型选图」，根治「证明材料藏在未识别
  图片中」被断言「未提供」的误报（2026-11-11 doc 25 号事故）。

预识别复用 BaiduOcrTool 执行通道（归一化/重试/用量记录全继承），并显式
设置 ``seal_required=False`` 的 UsageContext——印章检测仅 E001 需要，
预识别逐张发印章请求纯属浪费且拖慢一倍。

2026-11-28 成本与竞态加固（doc 32 号复盘 / 33 号方案 1.5、4.1.1、4.1.2、4.3）：

- **按规则选图**：用户勾选的规则全部不依赖图片文字时整轮跳过（任务级
  做/不做——OCR 之前无法知道一张图属于哪条规则）；未登记的规则前缀默认
  「需要」，宁可多识别不可漏；
- **装饰图预筛**：alt/邻近文本命中保守装饰词表 **且** 文件很小（字节或
  像素）的小图直接落 ``decorative`` 标签不 OCR，两个条件同时满足才标；
- **写库幂等**：``INSERT … ON CONFLICT DO NOTHING``，同项目两个审查连发
  不再撞 ``uq_dia_document_image``（原先 OCR 费照付、标签全丢）；
- **同项目互斥**：Redis 锁 ``preannotate:<project_id>``，后到的任务等先到
  的做完后直接复用其标签（同一批图重复 OCR 是纯浪费）；
- **可取消 + 可见进度**：预识别分批进行，批间检查取消标志并上报进度。
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import random
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Awaitable, Callable

from sqlalchemy import inspect as sa_inspect
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import get_settings
from backend.models import Document, DocumentImageAnnotation, User
from backend.services.usage_context import (
    UsageContext,
    reset_usage_context,
    set_usage_context,
)

logger = logging.getLogger(__name__)

# 参与预识别的位图后缀；wmf/emf 等矢量格式 OCR 通道不支持，跳过
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".webp", ".tif", ".tiff"}

# OCR 文本中的印章小节起始标记（BaiduOcrTool 返回尾部可能附带）
_SEAL_SECTION_MARK = "【印章检测】"

# 标签行状态：ok=识别成功；failed=OCR 失败（终态，不重试）；
# decorative=装饰图预筛命中，未 OCR（终态；消费方与 failed 同口径——
# 不进工具输出的标签映射、不被 understand_image 当作缓存命中）。
STATUS_OK = "ok"
STATUS_FAILED = "failed"
STATUS_DECORATIVE = "decorative"


# ---- 4.1.1 按规则选图：规则文档前缀 → 检查内容是否依赖图片里的文字 ----
# 判断依据 = docs/rules-all/ 下各规则文档的检查项（2026-11-28 逐份核对）。
# True  = 检查项要求识别证照/签章/扫描件/截图里的文字，需要预识别标签；
# False = 检查项只看正文文字层（结构、填写完整性、日期金额、标点）。
# ⚠️ 新规则文档上线必须在此登记；**未登记的前缀默认需要**（宁可多识别）。
_RULE_PREFIX_NEEDS_IMAGES: dict[str, bool] = {
    "A001": False,  # 投标文件待填项空白漏填——遍历正文/表格的填写位
    "A002": False,  # 投标文件框架与招标模板一致性——章节/条款/固定文字比对
    "A003": False,  # 项目名称/编号/保证金/报价/日期等手填信息与招标要求比对
    "A004": False,  # 投标函填写项核查（营业执照等主体信息靠正文/其它规则佐证）
    "A005": True,   # 法人身份证明：证件正反面扫描件 + 营业执照扫描件信息比对
    "A006": True,   # 授权委托书：法人/委托代理人身份证扫描件信息比对
    "A007": True,   # 投标保证金：银行转账回单/支付截图识别
    "A008": False,  # 投标报价：大小写/多处一致/限价——纯文字数字
    "A009": True,   # 明确否决条款：证明材料图片内容解析（执照有效期等）
    "A010": False,  # 标点/错别字/格式——逐句审校正文
    "A011": False,  # 名称与编号一致性——正文文字层全文检索（图片不作武断判定）
    "A012": False,  # 承诺与声明：文字层检索 + 内容要点比对（签章归 E001）
    "A013": False,  # 语言与逻辑：场景用词 / 模板残留 / 重复 / 逻辑矛盾——通读正文文字层
    "B001": True,   # 资格项：营业执照/资质证书/审计报告等图片型证明材料
    "C001": False,  # 重点项（★▲*）：响应文字比对；业绩数量依赖正文/其它规则
    "C002": True,   # 项目负责人：身份证/社保/资格证书图片解析
    "D001": True,   # 业绩得分：合同/订单/发票/验收证明扫描件关键信息识别
    "D002": True,   # 企业证书得分：体系认证/资质证书扫描件 + 查询截图识别
    "D003": True,   # 团队人员得分：身份证/社保/资格证书图片解析
    "E001": True,   # 签字盖章：落款处公章/签字（印章图像）
}
# 规则文档文件名前缀：「A001 检查….md」→ "A001"
_RULE_PREFIX_RE = re.compile(r"^\s*([A-Z]\d{3})")

# 预识别被跳过的原因（stats["skipped"]）
SKIP_DISABLED = "disabled"
SKIP_NO_IMAGE_RULES = "no_image_rules"


def rule_prefix(rule_doc: str) -> str | None:
    """取规则文档文件名的前缀（开头的大写字母+三位数字）；取不到返回 None。"""
    if not rule_doc:
        return None
    match = _RULE_PREFIX_RE.match(Path(str(rule_doc)).name)
    return match.group(1) if match else None


def rules_need_images(rule_docs: list[str] | None) -> bool:
    """用户勾选的规则是否需要图片预识别。

    - ``rule_docs`` 为 None 或空 = 未指定（检查全部）→ 保持现状全量预识别；
    - 勾选的规则**全部**登记为不需要图片 → False（整轮跳过）；
    - 任一规则需要图片、或前缀未登记/取不到 → True（宁可多识别不可漏）。
    """
    if not rule_docs:
        return True
    for doc in rule_docs:
        prefix = rule_prefix(doc)
        if prefix is None or _RULE_PREFIX_NEEDS_IMAGES.get(prefix, True):
            return True
    return False


# ---- 4.1.2 装饰图预筛 ----
# 两个条件**同时满足**才标 decorative，避免误杀真有内容的图：
#   ① 文本：alt 或 md 中该引用所在行（±1 行）的纯文字命中保守装饰词表；
#   ② 大小：文件字节数很小，**或**像素最短边很小。
# 解析器不保留图片在文档中的显示尺寸，这里的「小」只能按文件本身度量；
# 被缩小显示的大扫描件像素并不小 → 不会被误标（偏保守）。
_DECOR_MAX_BYTES = 10 * 1024          # < 10KB（15 号：84% 的 OCR 失败图是 <10KB 极小图）
_DECOR_MIN_SIDE_PX = 100              # 最短边 < 100px
# 装饰词表（保守）：命中即视为「文本明确是装饰图」。词表只匹配小写英文单词
# 边界与中文整词；"line" 这类英文词必须带词边界，避免命中 "deadline"/"outline"。
_DECORATIVE_KEYWORDS_RE = re.compile(
    r"logo|icon|页眉|页脚|页码|横线|分隔线|分割线|箭头|图标|"
    r"(?<![a-z])(?:line|arrow|border)(?![a-z])",
    re.IGNORECASE,
)
# 图片引用所在行的「纯文字」= 去掉全部图片引用与 markdown 标记后的剩余文字
_MD_IMAGE_ONLY_LINE_RE = re.compile(
    r"!\[(?:\\.|[^\]])*\]\((?:[^()]|\([^()]*\))+|[^)]*\)"
)
_MD_DECOR_CONTEXT_LINES = 1           # 邻近文本：引用行 ±1 行


def _decorative_text_hit(alt: str | None, context_text: str | None) -> bool:
    """alt 或邻近文本是否明确把该图说成装饰图。"""
    for text in (alt or "", context_text or ""):
        if text and _DECORATIVE_KEYWORDS_RE.search(text):
            return True
    return False


def _image_shortest_side_px(path: Path) -> int | None:
    """读图片像素最短边；读不出（格式不支持/文件损坏/无 PIL）返回 None。"""
    try:
        from PIL import Image  # Pillow 是声明依赖；延迟 import 与 OCR 工具一致

        with Image.open(path) as img:
            return min(img.size) if img.size else None
    except Exception:  # noqa: BLE001 — 尺寸只是辅助信号，读不出就不比尺寸
        return None


def is_decorative_image(
    path: Path,
    alt: str | None = None,
    context_text: str | None = None,
    *,
    size_bytes: int | None = None,
    shortest_side_px: int | None = None,
) -> bool:
    """装饰图预筛：文本命中装饰词表 **且** 文件很小。

    ``size_bytes`` / ``shortest_side_px`` 供调用方传入已知值（单测亦可直接
    传参）；``shortest_side_px`` 传 ``None`` 表示「未知」，会尝试读文件头。
    拿不到尺寸就只比字节数。
    """
    if not _decorative_text_hit(alt, context_text):
        return False
    if size_bytes is None:
        try:
            size_bytes = path.stat().st_size
        except OSError:
            return False
    if size_bytes < _DECOR_MAX_BYTES:
        return True
    if shortest_side_px is None:
        shortest_side_px = _image_shortest_side_px(path)
    return shortest_side_px is not None and shortest_side_px < _DECOR_MIN_SIDE_PX


# ---- 4.1.2：从解析产物 md 读每张图的 alt 与邻近文字 ----
def _load_image_hints(
    markdown_path: str | None,
) -> dict[str, tuple[str | None, str | None]]:
    """解析 md，返回 {图片文件名: (alt, 邻近纯文字)}；md 读不到返回空 dict。

    邻近纯文字 = 引用行 ±N 行去掉图片引用后的剩余文字（含引用行自身的文字）。
    同一文件被多处引用时取第一处（装饰图通常连续重复出现，取哪处都一样）。
    """
    if not markdown_path:
        return {}
    try:
        lines = Path(markdown_path).read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return {}

    # 延迟 import：markdown_images 是纯工具模块，避免测试环境加载顺序问题
    from backend.utils.markdown_images import IMAGE_REF_RE

    hints: dict[str, tuple[str | None, str | None]] = {}
    for idx, line in enumerate(lines):
        for match in IMAGE_REF_RE.finditer(line):
            name = Path(match.group(2)).name
            if name in hints:
                continue
            lo = max(0, idx - _MD_DECOR_CONTEXT_LINES)
            hi = min(len(lines), idx + _MD_DECOR_CONTEXT_LINES + 1)
            context_parts = []
            for ctx_line in lines[lo:hi]:
                text = _MD_IMAGE_ONLY_LINE_RE.sub(" ", ctx_line)
                text = re.sub(r"^#+\s*|[*_>`|]+", " ", text)
                text = text.strip()
                if text:
                    context_parts.append(text)
            alt = match.group(1).replace("\\[", "[").replace("\\]", "]").replace("\\\\", "\\").strip()
            hints[name] = (alt or None, " ".join(context_parts) or None)
    return hints


# ---- 1.5 同项目预识别互斥（Redis 锁）----
_LOCK_PREFIX = "preannotate:"
# 模块级常量 + 环境变量覆盖（仿 llm_rate_limiter 读 _max_concurrent 的写法）
_LOCK_TTL_SECONDS = int(os.getenv("IMAGE_PREANNOTATE_LOCK_TTL", "600"))            # 10 分钟
_LOCK_WAIT_SECONDS = int(os.getenv("IMAGE_PREANNOTATE_LOCK_WAIT", "180"))          # 后到的最多等 3 分钟
_LOCK_POLL_SECONDS = (2.0, 3.0)   # 轮询间隔区间
# 释放锁：值等于自己的 token 才删（原子）
_LOCK_RELEASE_LUA = (
    "if redis.call('GET', KEYS[1]) == ARGV[1] then "
    "return redis.call('DEL', KEYS[1]) else return 0 end"
)

# ---- 4.3 分批 / 取消 / 进度 ----
# 每批并发 OCR 的张数：批内并发受 image_preannotate_concurrency 约束，批间落库、
# 检查取消、上报进度。批太小会让进度事件过密，太大则取消响应慢。
_OCR_BATCH_SIZE = int(os.getenv("IMAGE_PREANNOTATE_BATCH_SIZE", "20"))
# 每处理多少张上报一次进度（「正在识别第 N/总 张图片」）
_PROGRESS_EVERY = int(os.getenv("IMAGE_PREANNOTATE_PROGRESS_EVERY", "20"))


def _get_preannotate_redis():
    """预识别用 Redis 客户端；未配置或不可用返回 None（调用方降级为不加锁）。"""
    settings = get_settings()
    if not settings.redis_url:
        return None
    try:
        import redis as redis_lib

        return redis_lib.Redis.from_url(
            settings.redis_url,
            max_connections=2,
            socket_timeout=3.0,
            socket_connect_timeout=3.0,
            decode_responses=True,
        )
    except Exception:  # noqa: BLE001 — Redis 不可用不阻塞预识别
        return None


def _lock_key(project_id: str) -> str:
    return f"{_LOCK_PREFIX}{project_id}"


class ProjectPreannotateLock:
    """同项目预识别互斥锁（``SET NX EX``）。

    ``acquire()`` 语义：

    - 拿到锁 → 返回 ``"acquired"``，调用方做完后 ``release()``；
    - 锁被别人持有 → 轮询等待，等到锁释放 → 返回 ``"waited"``（调用方直接跑
      差集：先到者已把标签写库，后到者全部命中已有行，不再 OCR）；
    - 等到上限仍拿不到 → 返回 ``"timeout"``；**不让任务失败**，调用方照常
      继续（此时差集逻辑 + 幂等 upsert 保证不重复、不报错）；
    - Redis 不可用 → 返回 ``"unavailable"``，不加锁直接跑。

    锁值带随机 token，``release`` 只删自己的锁（防先到者超时后误删后到者的锁）。
    """

    def __init__(self, client, project_id: str, *, sleep=None):
        self._client = client
        self._key = _lock_key(project_id)
        self._token = uuid.uuid4().hex
        self._sleep = sleep or asyncio.sleep

    async def acquire(self) -> str:
        if self._client is None:
            return "unavailable"
        deadline = time.monotonic() + _LOCK_WAIT_SECONDS
        while True:
            try:
                got = self._client.set(self._key, self._token, nx=True, ex=_LOCK_TTL_SECONDS)
            except Exception as exc:  # noqa: BLE001 — Redis 故障降级为不加锁
                logger.warning("[preannotate] 锁操作失败，降级为不加锁: %s", exc)
                return "unavailable"
            if got:
                return "acquired"
            if time.monotonic() >= deadline:
                logger.warning(
                    "[preannotate] 等待项目锁超时（%ss），继续执行（靠幂等 upsert 兜底）: %s",
                    _LOCK_WAIT_SECONDS, self._key,
                )
                return "timeout"
            await self._sleep(random.uniform(*_LOCK_POLL_SECONDS))

    def release(self) -> None:
        """只删除自己持有的锁（值等于本实例 token 才删），防超时后误删后到者的锁。"""
        if self._client is None:
            return
        try:
            self._client.eval(_LOCK_RELEASE_LUA, 1, self._key, self._token)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[preannotate] 释放项目锁失败（TTL 兜底）: %s", exc)


# ---- 标签词表（有序扫描，首条命中即停；mode: all=全部命中, any=任一命中）----
# 设计原则：限定词组合的规则在前（如「事务所+执照」），宽泛规则在后（如单「营业执照」），
# 避免投标人的营业执照抢走会计师事务所营业执照的标签；「会计师事务所」
# 单词兜底放最后，避免抢走审计报告首页（事务所名+审计报告同页）的标签。
_LABEL_RULES: list[tuple[str, str, tuple[str, ...]]] = [
    ("会计师事务所营业执照", "all", ("会计师事务所", "营业执照")),
    ("会计师事务所执业证书", "all", ("会计师事务所", "执业证书")),
    # 截图特异词须在「审计报告」前：查验截图页常含「审计报告查验结果」字样，
    # 先命中审计报告会让赋码查验凭证（B001 赋码核验依据）失去独立标签。
    ("查询/公示截图", "any", ("统一监管平台", "信用中国", "官网截图", "查验结果")),
    ("审计报告", "any", ("审计报告", "审字[", "审字（", "审计意见")),
    ("财务报表", "any", ("资产负债表", "利润表", "现金流量表", "所有者权益变动表")),
    ("财务状况说明书", "any", ("财务状况说明书",)),
    ("注册会计师证书", "any", ("注册会计师证书", "注册会计师.", "CPA")),
    ("纳税证明", "any", ("完税证明", "纳税证明", "税收缴款书")),
    ("社保证明", "any", ("社会保险费", "社保缴纳", "缴纳社会保险", "社会保险费缴纳")),
    ("银行凭证", "any", ("回单", "进账单", "转账凭证", "业务回执", "电子回单")),
    ("开户许可证", "any", ("开户许可证", "基本存款账户")),
    ("营业执照", "any", ("营业执照",)),
    ("资质证书", "any", ("资质证书", "资质等级", "建筑业企业资质", "资质等级证书")),
    ("安全生产许可证", "any", ("安全生产许可证",)),
    ("竣工验收材料", "any", ("竣工验收", "验收记录", "验收申请", "竣工验收备案")),
    ("中标通知书", "any", ("中标通知书", "中标结果", "成交通知书")),
    ("业绩合同", "any", ("合同编号", "合同书", "协议书", "施工合同")),
    ("人员证书", "any", ("建造师", "安全生产考核合格证书", "执业资格证书", "职称证书", "岗位证书")),
    ("身份证明", "any", ("居民身份证", "法定代表人身份证明", "身份证明书")),
    ("查询/公示截图", "any", ("查询结果", "公示")),
    ("财务附注", "any", ("附注", "会计报表附注")),
    ("会计师事务所文件", "any", ("会计师事务所", "会计师协会")),
]

# 摘要最长字符数（首行文本，作无标签时的类型线索）
_SUMMARY_MAX_CHARS = 40
# 摘要候选行跳过的「无信息量」行：纯数字/极短行
_MIN_SUMMARY_LINE_LEN = 6


def classify_ocr_text(ocr_text: str | None) -> tuple[str | None, str | None]:
    """对 OCR 全文打类型标签，返回 (label, summary)。

    label 未命中词表时为 None；summary 取首个有信息量的行（截断到 40 字）。
    """
    if not ocr_text:
        return None, None
    # 剥离印章小节（预识别上下文已关印章，防御性处理）
    text = ocr_text.split(_SEAL_SECTION_MARK, 1)[0]

    label = None
    for rule_label, mode, keywords in _LABEL_RULES:
        if mode == "all":
            hit = all(kw in text for kw in keywords)
        else:
            hit = any(kw in text for kw in keywords)
        if hit:
            label = rule_label
            break

    summary = None
    for line in text.splitlines():
        stripped = line.strip()
        if len(stripped) >= _MIN_SUMMARY_LINE_LEN and not stripped.replace(".", "").replace(",", "").isdigit():
            summary = stripped[:_SUMMARY_MAX_CHARS]
            break
    return label, summary


def format_annotation_display(label: str | None, summary: str | None) -> str:
    """渲染注入工具输出的后缀串；无任何信息返回空串。"""
    if label and summary:
        return f"{label}（{summary}）"
    return label or summary or ""


# ---- 任务内标注 store（doc_name -> {image_name: display}）----
# 与审查任务同生命周期：预识别完成后写入、任务 finally 清空。celery worker
# 内同一任务为串行执行，无跨任务并发写；锁仅防御性兜底。
_DOC_ANNOTATIONS: dict[str, dict[str, str]] = {}
_STORE_LOCK = threading.Lock()


def set_doc_annotations(doc_name: str, mapping: dict[str, str]) -> None:
    """写入某文档的 {图片文件名: 展示后缀} 全量映射。"""
    with _STORE_LOCK:
        _DOC_ANNOTATIONS[doc_name] = dict(mapping)


def get_annotation_display(doc_name: str | None, image_name: str) -> str:
    """取某文档某图片的展示后缀；无标注返回空串。"""
    if not doc_name:
        return ""
    with _STORE_LOCK:
        return _DOC_ANNOTATIONS.get(doc_name, {}).get(image_name, "")


def clear_annotation_store() -> None:
    """清空任务内标注 store（任务结束时调用）。"""
    with _STORE_LOCK:
        _DOC_ANNOTATIONS.clear()


async def _build_usage_context(
    session: AsyncSession, user_id: str, task_id: str, project_id: str
) -> UsageContext:
    """构造预识别用 UsageContext（seal_required 恒 False）。

    反查本地 User 拿 sys_user 维度的口径与 SubAgentExecutor 一致；
    UsageContext 同时让 BaiduOcrTool 的用量记录正确归属到本任务。
    """
    user = (
        await session.execute(select(User).where(User.id == user_id))
    ).scalar_one_or_none()
    return UsageContext(
        external_user_id=user.external_user_id if user else None,
        local_user_id=user_id,
        user_name=(user.username if user else user_id) or str(user_id),
        enterprise_name=user.enterprise_name if user else None,
        interior_user=bool(user.interior_user) if user and user.interior_user is not None else False,
        project_id=project_id,
        task_id=task_id,
        todo_id=None,
        seal_required=False,
    )


async def _upsert_annotations(session: AsyncSession, rows: list[DocumentImageAnnotation]) -> int:
    """幂等入库，返回实际插入行数。

    ``INSERT … ON CONFLICT (document_id, image_name) DO NOTHING``：同项目两个
    审查连发时，后到者与先到者未提交的行相撞会被静默跳过（2026-11-23 生产
    ``UniqueViolationError``：240 张图 OCR 费照付、标签全丢）。
    先 select 已有再求差集的逻辑保留，这里只是把 insert 换成幂等。

    唯一性由迁移 050 的唯一索引 ``uq_dia_document_image`` 提供。若某环境由
    ``create_all()`` 建表且从未跑过迁移（模型类上没有声明唯一约束），PG 会报
    「no unique or exclusion constraint matching」——此时回退到普通插入（行为
    与改造前一致）并打 ERROR 提醒补跑迁移。
    """
    if not rows:
        return 0
    values = [
        {
            "id": row.id,
            "document_id": row.document_id,
            "image_name": row.image_name,
            "label": row.label,
            "summary": row.summary,
            "ocr_text": row.ocr_text,
            "provider": row.provider,
            "status": row.status,
        }
        for row in rows
    ]
    try:
        dialect_name = session.get_bind().dialect.name
    except Exception:  # noqa: BLE001 — 取不到 bind（极少见）时按非 PG 处理，走普通插入
        dialect_name = None
    if dialect_name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        stmt = pg_insert(DocumentImageAnnotation).values(values).on_conflict_do_nothing(
            index_elements=["document_id", "image_name"]
        )
        try:
            result = await session.execute(stmt)
            return int(result.rowcount or 0)
        except Exception as exc:  # noqa: BLE001 — 仅「无匹配唯一索引」才回退
            if "no unique or exclusion constraint" not in str(exc):
                raise
            await session.rollback()
            logger.error(
                "[preannotate] document_image_annotations 缺少唯一索引 uq_dia_document_image，"
                "回退普通插入；请执行迁移 050（%s）", exc,
            )
    session.add_all(rows)
    return len(rows)


async def _pending_images(
    session: AsyncSession,
    document: Document,
    max_images: int,
) -> tuple[list[Path], dict[str, tuple[str | None, str | None]], int]:
    """列出一文档尚无标签行的图片，返回 (待处理路径, {文件名: (alt, 邻近文字)}, 已有标签行数)。

    保留原「先 select 已有再求差集」的逻辑；``max_images`` 仍是单任务上限。
    已有行数即「缓存命中数」：后到的同项目任务等锁后跑到这里，全部图片都
    已有行 → pending 为空、cached = N，不再 OCR。
    """
    images_dir = Path(document.parsed_images_dir)
    if not images_dir.is_dir():
        logger.warning("[preannotate] images dir 不存在: %s", images_dir)
        return [], {}, 0

    existing_names = set(
        (
            await session.execute(
                select(DocumentImageAnnotation.image_name).where(
                    DocumentImageAnnotation.document_id == document.id
                )
            )
        ).scalars().all()
    )
    pending = [
        p for p in sorted(images_dir.iterdir())
        if p.is_file() and p.suffix.lower() in _IMAGE_SUFFIXES and p.name not in existing_names
    ]
    if len(pending) > max_images:
        logger.info(
            "[preannotate] %s 待识别 %d 张超过单任务上限 %d，本次截断（其余下次任务继续）",
            document.original_filename, len(pending), max_images,
        )
        pending = pending[:max_images]
    return pending, _load_image_hints(document.parsed_markdown_path), len(existing_names)


def _build_row(
    document: Document,
    path: Path,
    *,
    label: str | None,
    summary: str | None,
    ocr_text: str | None,
    status: str,
) -> DocumentImageAnnotation:
    return DocumentImageAnnotation(
        id=str(uuid.uuid4()),
        document_id=document.id,
        image_name=path.name,
        label=label,
        summary=summary,
        ocr_text=ocr_text,
        provider="baidu",
        status=status,
    )


# PDF 注释外观（电子签章 / 签名域 / 图章）落图的摘要行来源：解析时已知，未经 OCR
PROVIDER_PDF_ANNOT = "pdf-annot"


def _pdf_annot_rows(document: Document) -> list[DocumentImageAnnotation]:
    """从正文旁的旁路 JSON 取 PDF 电子签章落图的摘要行（只取落图确实还在的）。

    label 留空：汇总层的图片取证门禁把「有标签」的图当作已经核对过；摘要照常进
    图片清单 / 搜索输出（``_write_doc_store`` 一并带出）。
    """
    from backend.parsers.pdf_annot_appearances import load_pdf_annot_sidecar

    if not document.parsed_markdown_path or not document.parsed_images_dir:
        return []
    data = load_pdf_annot_sidecar(document.parsed_markdown_path)
    if not data:
        return []
    images_dir = Path(document.parsed_images_dir)
    if not images_dir.is_dir():
        return []
    on_disk = {p.name for p in images_dir.iterdir() if p.is_file()}
    return [
        DocumentImageAnnotation(
            id=str(uuid.uuid4()),
            document_id=document.id,
            image_name=item["image_name"],
            label=None,
            summary=item["summary"],
            ocr_text=None,
            provider=PROVIDER_PDF_ANNOT,
            status=STATUS_OK,
        )
        for item in data.get("rows") or []
        if item.get("image_name") in on_disk and item.get("summary")
    ]


def _is_expired(obj) -> bool:
    try:
        return bool(sa_inspect(obj).expired)
    except Exception:  # noqa: BLE001 — 非 ORM 对象（测试里的假文档）不过期
        return False


async def _refresh_if_expired(session: AsyncSession, document: Document) -> None:
    """rollback 会让会话里的对象全部过期；异步上下文下再读其属性会抛 MissingGreenlet。"""
    if not _is_expired(document):
        return
    try:
        await session.refresh(document)
    except Exception:  # noqa: BLE001
        logger.exception("[preannotate] 文档对象刷新失败 %s", getattr(document, "id", "?"))


async def _upsert_pdf_annot_rows(session: AsyncSession, docs: list[Document]) -> int:
    """给 PDF 电子签章的落图入库摘要行，先于「待识别清单」——返回入库行数。

    解析时已经知道每枚章是什么（旁路 JSON），不必再逐张 OCR——一个上千枚签章的
    项目全发一遍要十几分钟。入库后它们不在待识别清单里，也不占单任务上限。
    不致命：出错回滚并把文档对象刷新回来，预识别照常进行（只是多花 OCR 钱）。
    """
    inserted = 0
    for document in docs:
        # 前面的文档若回滚过，会话里的对象都已过期
        await _refresh_if_expired(session, document)
        try:
            rows = _pdf_annot_rows(document)
            if not rows:
                continue
            doc_id = document.id
            inserted += await _upsert_annotations(session, rows)
            await session.commit()
            logger.info("[preannotate] 文档 %s PDF 签章摘要行 %d 条（未 OCR）", doc_id, len(rows))
        except Exception as exc:  # noqa: BLE001
            # PG 事务一旦出错后续语句都会被拒，必须先 rollback
            logger.warning("[preannotate] PDF 签章摘要行入库失败（继续预识别）: %s", exc)
            try:
                await session.rollback()
            except Exception:  # noqa: BLE001
                logger.exception("[preannotate] PDF 签章摘要行回滚失败")
        # _upsert_annotations 的内部回退路径（缺唯一索引）自己 rollback 过，也会让对象过期
        await _refresh_if_expired(session, document)
    return inserted


async def _write_doc_store(session: AsyncSession, document: Document) -> None:
    """把该文档全部 ``status=ok`` 的标签写进任务内 store（含历史标注）。

    ``decorative`` / ``failed`` 行都不进映射：前者没有文字内容，后者未识别——
    两者在工具输出里维持无标签形态，由「无法确认」门禁兜底。
    """
    all_rows = (
        await session.execute(
            select(DocumentImageAnnotation).where(
                DocumentImageAnnotation.document_id == document.id,
                DocumentImageAnnotation.status == STATUS_OK,
            )
        )
    ).scalars().all()
    mapping = {
        row.image_name: format_annotation_display(row.label, row.summary)
        for row in all_rows
    }
    set_doc_annotations(document.original_filename, mapping)


async def _annotate_document(
    session: AsyncSession,
    document: Document,
    ocr_tool,
    semaphore: asyncio.Semaphore,
    max_images: int,
    *,
    should_cancel: Callable[[], bool] | None = None,
    on_batch_done: Callable[[int], Awaitable[None]] | None = None,
) -> dict[str, int]:
    """识别单文档的未标注图片并入库。

    返回 ``{"new", "failed", "decorative", "cached", "cancelled", "processed"}``：

    - ``new``：OCR 实际入库的行数（含 failed 行；竞态下被 DO NOTHING 跳过的不计）；
    - ``failed``：OCR 失败的行数；
    - ``decorative``：被装饰图预筛标记、未 OCR 的张数；
    - ``cached``：进入本文档前已有的标签行数（后到的同项目任务应 = 全部图片数）；
    - ``cancelled``：1 = 途中取消，后续批次未做；
    - ``processed``：本文档已走过的张数（装饰图 + 已 OCR 的批），供上层累计进度。

    分批进行（每批 ``_OCR_BATCH_SIZE`` 张）：批内并发 OCR，批间落库、检查取消
    标志、上报进度。取消时已完成的批次照常入库（下次任务/重审可复用），被取消
    的批次不计入任何统计。
    """
    pending, hints, cached = await _pending_images(session, document, max_images)

    # 装饰图预筛：alt/邻近文字命中装饰词表且文件很小 → 不 OCR
    to_ocr: list[Path] = []
    decor_rows: list[DocumentImageAnnotation] = []
    for path in pending:
        alt, context = hints.get(path.name, (None, None))
        if is_decorative_image(path, alt, context):
            decor_rows.append(_build_row(
                document, path, label=None, summary=None, ocr_text=None,
                status=STATUS_DECORATIVE,
            ))
        else:
            to_ocr.append(path)

    decor_inserted = await _upsert_annotations(session, decor_rows)
    if decor_rows:
        await session.commit()
        logger.info(
            "[preannotate] %s 装饰图预筛 %d 张（入库 %d）未 OCR",
            document.original_filename, len(decor_rows), decor_inserted,
        )

    async def recognize_one(path: Path) -> tuple[Path, str | None]:
        async with semaphore:
            result = await ocr_tool.execute(
                prompt="文档图片预识别（内容类型标注）",
                image_source=str(path),
            )
        return path, (result.content if result.success else None)

    stats = {
        "new": 0, "failed": 0, "decorative": len(decor_rows), "cached": cached,
        "cancelled": 0,
        "processed": len(decor_rows),
    }
    done = 0
    total = len(to_ocr)
    try:
        for start in range(0, total, _OCR_BATCH_SIZE):
            if should_cancel is not None and should_cancel():
                stats["cancelled"] = 1
                break
            batch = to_ocr[start:start + _OCR_BATCH_SIZE]
            results = await asyncio.gather(*(recognize_one(p) for p in batch))
            rows: list[DocumentImageAnnotation] = []
            failed_in_batch = 0
            for path, text in results:
                label, summary = classify_ocr_text(text)
                if text is not None:
                    rows.append(_build_row(document, path, label=label, summary=summary,
                                           ocr_text=text, status=STATUS_OK))
                else:
                    failed_in_batch += 1
                    rows.append(_build_row(document, path, label=None, summary=None,
                                           ocr_text=None, status=STATUS_FAILED))
            inserted_now = await _upsert_annotations(session, rows)
            await session.commit()
            stats["new"] += inserted_now
            stats["failed"] += failed_in_batch
            done += len(batch)
            stats["processed"] += len(batch)
            if on_batch_done is not None:
                await on_batch_done(done)
    except Exception as exc:  # noqa: BLE001 — 已提交的批次不丢：仍写 store、仍计统计
        # 之前各批已 commit，这里 rollback 只丢弃失败批的未提交内容；PG 事务一旦
        # 出错后续语句都会被拒，必须先 rollback 才能继续 select。
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001
            logger.exception("[preannotate] 文档 %s 回滚失败", document.id)
        stats["error"] = str(exc)[:300]
        logger.error(
            "[preannotate] 文档 %s 预识别在第 %d/%d 张处中断（已入库 %d 张）: %s",
            document.id, done, total, stats["new"], exc,
        )
    await _write_doc_store(session, document)
    return stats


async def preannotate_project_documents(
    session: AsyncSession,
    project_id: str,
    user_id: str,
    task_id: str,
    *,
    rule_docs: list[str] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    on_progress: Callable[[int, int], Awaitable[None]] | None = None,
) -> dict[str, int | str]:
    """对项目全部已解析文档批量预识别。

    返回统计 ``{"docs": n, "new": m, "failed": k, "decorative": d, "cached": c}``；
    跳过/中止时另带 ``"skipped"`` 或 ``"cancelled"`` 取值：

    - ``skipped="disabled"``：配置开关关闭（store 为空，工具输出维持无标签形态）；
    - ``skipped="no_image_rules"``：``rule_docs`` 勾选的规则全部不依赖图片文字
      （4.1.1；``rule_docs`` 为 None/空 = 未指定，保持全量）；
    - ``cancelled=1``：预识别途中任务被取消，已完成的批次已入库。

    Args:
        rule_docs: 用户勾选的规则文档文件名（``task.selected_rule_docs``）。
        should_cancel: 同步返回「任务是否已被取消」；每批之间检查一次。
        on_progress: ``await on_progress(done, total)``——项目级累计已完成张数与
            待 OCR 总张数（不含装饰图与已缓存），每 ``_PROGRESS_EVERY`` 张或
            批结束时调用一次。

    其它口径：

    - 单文档失败不致命（记录日志继续），整体异常向上抛由调用方兜底；
    - failed / decorative 行为终态：不重试（避免反复消耗配额），其图片在
      门禁口径下仍算「未识别」，由「无法确认」兜底；
    - 同项目互斥：拿 Redis 锁 ``preannotate:<project_id>``，拿不到就等先到的
      做完再跑差集（全部命中已有行）；拿不到锁且超时也继续，不让任务失败。
    """
    settings = get_settings()
    if not settings.image_preannotate_enabled:
        return {"docs": 0, "new": 0, "failed": 0, "skipped": SKIP_DISABLED}

    if not rules_need_images(rule_docs):
        logger.info(
            "[preannotate] task=%s project=%s: 勾选的规则均不依赖图片文字，跳过预识别 rule_docs=%s",
            task_id, project_id, rule_docs,
        )
        return {"docs": 0, "new": 0, "failed": 0, "skipped": SKIP_NO_IMAGE_RULES}

    from backend.agent.tools.baidu_ocr import BaiduOcrTool

    token = set_usage_context(
        dataclasses.replace(
            await _build_usage_context(session, user_id, task_id, project_id),
            seal_required=False,
        )
    )
    lock = ProjectPreannotateLock(_get_preannotate_redis(), project_id)
    lock_state = await lock.acquire()
    if lock_state == "waited":
        logger.info(
            "[preannotate] task=%s project=%s: 等到同项目先到的预识别完成，直接复用其标签",
            task_id, project_id,
        )
    elif lock_state in ("timeout", "unavailable"):
        # 两条降级路径都不让任务失败：timeout = 等锁超时照常跑（靠幂等 upsert
        # 兜底重复）；unavailable = Redis 不可用不加锁。带上 task 便于排查重复 OCR。
        logger.warning(
            "[preannotate] task=%s project=%s: 项目锁 %s，继续执行（不互斥）",
            task_id, project_id, "等待超时" if lock_state == "timeout" else "不可用",
        )
    try:
        docs = (
            await session.execute(
                select(Document).where(
                    Document.project_id == project_id,
                    Document.status == "parsed",
                    Document.parsed_images_dir.isnot(None),
                )
            )
        ).scalars().all()

        # PDF 电子签章 / 签名域 / 图章的落图：解析时已知道是什么，先把摘要行入库，
        # 下面的进度分母与待识别清单里就没有它们（不再逐张 OCR）
        await _upsert_pdf_annot_rows(session, docs)

        ocr_tool = BaiduOcrTool()
        semaphore = asyncio.Semaphore(max(1, settings.image_preannotate_concurrency))
        max_images = settings.image_preannotate_max_images_per_task

        totals = {"docs": 0, "new": 0, "failed": 0, "decorative": 0, "cached": 0, "cancelled": 0}
        # 进度分母：各文档「去掉已有标签行」的待处理图片数之和（装饰图预筛在
        # 之后才做，分母里可能含少量将被标 decorative 的图——进度只是观感，
        # 允许这种小幅偏差；为 0 时完全不发进度事件）。
        pending_counts = await _count_pending_images(session, docs, max_images)
        pending_total = sum(pending_counts)
        done_total = 0
        doc_base = 0
        last_reported = -1

        async def report_progress(force: bool = False) -> None:
            nonlocal last_reported
            if on_progress is None or pending_total <= 0:
                return
            if not force and done_total - last_reported < _PROGRESS_EVERY and done_total != pending_total:
                return
            last_reported = done_total
            await on_progress(done_total, pending_total)

        if pending_total > 0:
            await report_progress(force=True)

        for doc, doc_pending in zip(docs, pending_counts):
            if should_cancel is not None and should_cancel():
                totals["cancelled"] = 1
                break

            async def _on_doc_batch_done(doc_done: int, _base: int = doc_base) -> None:
                nonlocal done_total
                done_total = _base + doc_done
                await report_progress()

            try:
                doc_stats = await _annotate_document(
                    session, doc, ocr_tool, semaphore, max_images,
                    should_cancel=should_cancel, on_batch_done=_on_doc_batch_done,
                )
            except Exception:  # noqa: BLE001 — 兜底：_annotate_document 已吞掉 OCR/落库异常，
                # 走到这里说明连 store 都没写成；不阻塞其余文档
                logger.exception("[preannotate] 文档 %s 预识别失败", doc.id)
                doc_stats = {"new": 0, "failed": 0, "decorative": 0, "cached": 0, "cancelled": 0}
                doc_stats["error"] = "unexpected"

            if doc_stats.get("error"):
                # 中途出错：已提交的批次已入库并计入 stats，剩余的图本次不再做
                totals["docs_failed"] = totals.get("docs_failed", 0) + 1
            for key in ("new", "failed", "decorative", "cached", "cancelled"):
                totals[key] += doc_stats.get(key, 0)
            totals["docs"] += 1
            # 进度基数：正常/取消 = 实际走过的张数；中途出错 = 该文档的待处理数
            # （剩余的图本次不会再做，这样下一篇文档的进度不会回退，done 单调不减）
            doc_base += doc_pending if doc_stats.get("error") else doc_stats.get("processed", 0)
            if doc_stats.get("cancelled"):
                break
        await session.commit()
        if pending_total > 0 and not totals["cancelled"]:
            await report_progress(force=True)
        stats = dict(totals)
        logger.info("[preannotate] task=%s project=%s: %s", task_id, project_id, stats)
        return stats
    finally:
        lock.release()
        reset_usage_context(token)


async def _count_pending_images(
    session: AsyncSession, docs: list[Document], max_images: int
) -> list[int]:
    """各文档「去掉已有标签行」后的待处理图片数（截断到单文档上限，与实际处理一致）。"""
    counts: list[int] = []
    for doc in docs:
        pending, _hints, _cached = await _pending_images(session, doc, max_images)
        counts.append(len(pending))
    return counts
