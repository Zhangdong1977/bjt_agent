"""Bid Review Agent - extends Mini-Agent with custom tools.

This agent is responsible for comparing tender documents against bid documents
and identifying non-compliant items.
"""

import asyncio
import json
import logging
import re
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Optional

# Ensure Mini-Agent path is in sys.path before importing mini_agent modules
from backend.utils.mini_agent_utils import setup_mini_agent_path
setup_mini_agent_path()

from mini_agent.agent import Agent as BaseAgent
from mini_agent.schema import Message

from backend.services.llm_factory import create_llm_client
from mini_agent.tools.mcp_loader import load_mcp_tools_async, cleanup_mcp_connections
from mini_agent.tools.file_tools import WriteTool, ReadTool

from backend.config import get_settings
from backend.utils.time_utils import ensure_utc_aware, utc_now
from backend.utils.review_report_md import (
    OBSERVATION_CHECK_ITEM,
    OBSERVATION_MAX_ITEMS,
    OBSERVATION_SECTION_TITLE,
    extract_field as _extract_md_field,
    extract_observation_section,
    parse_observation_items,
    parse_page_number,
    parse_section_severity,
    split_check_item_sections,
    strip_observation_section,
)
from backend.agent.tools.doc_search import DocSearchTool
from backend.agent.tools.rag_search import RAGSearchTool
from backend.agent.tools.comparator import ComparatorTool
from backend.agent.tools.structure_tools import (
    DocumentTocTool,
    SectionContentTool,
    SectionImagesTool,
    ImageOcrTool,
    StructureDataLoader,
)
from backend.agent.tools import MergeDeciderTool
from backend.agent.prompt import SYSTEM_PROMPT_WITH_RULE, build_system_prompt_with_rule
from backend.parsers.pdf_annot_appearances import describe_for_inventory
from backend.services.usage_context import seal_required_for_rule_doc

settings = get_settings()

# 模块级 logger：向 root 传播、**进节点主日志**（node*_review_*.log）。子代理实例的
# self._logger 是 `sub_agent.<todo_id>`，logging_config 里对它 propagate=False、只写
# per-todo 的 sub_agent_*.log——所以原有的超时 logger.error 在节点日志里一条都搜不到
# （复盘 §7.3：usage 表 14 条 timeout、节点日志 0 条）。需要进节点日志的告警走这个 logger。
_observability_logger = logging.getLogger(__name__)

# 任务提示词里的「执行要求」（run_review 的 task；单独成常量是为了能对提示词做单测）
_TASK_EXEC_REQUIREMENTS = """执行要求：
对上述每一个检查项，你必须：
1. 调用 search_tender_doc(文档类型="tender", query="关键词") 查找招标书中的要求
2. 调用 search_tender_doc(文档类型="bid", query="关键词") 查找投标书中所有对应位置
3. 如需精确判断，调用 compare_bid(requirement=..., bid_content=...) 进行深入比对
4. 如搜索结果含 image_refs，优先使用 understand_image 分析图片；understand_image 失败时再用 get_image_ocr
5. 如果 get_section_images 返回"无图片"，不要立即判定为无图片。改用 search_tender_doc(query="相关关键词") 搜索，结果可能包含 image_refs
6. 判定"未提供某证明材料图片"前，必须先用 get_section_images 核对该材料所在章节的完整图片清单（关键词搜索只覆盖命中行附近，多张扫描件常连排在同一超长行，搜索结果可能只展示部分图片）；章节内仍有未识别图片时，该材料只能判定"无法确认（另有 N 张图片未识别）"，不得判定"未提供"，禁止以"未识别的均为报表正文"等推测替代核对
7. 判定投标文件"未提供/缺失"某材料、印章或签字之前，先在投标文件中检索该材料自身有无声明或递交方式说明（如"XX 另册单独递交""开标时现场提供""原件备查"）。声明不能替代招标文件要求随投标文件提交的材料，但结论必须如实写成"材料未随投标文件附上（投标文件声明为 XX 方式递交）"，并按招标文件对递交方式的要求定级：招标文件允许另行递交/现场递交的，不高于 minor；招标文件要求随附而未附的，按缺失判定
8. 数值类逐项核对单位与量纲：金额、比例、期限、数量必须带单位，且与招标文件要求同一口径——"8" 与 "8%"、"万元" 与 "元"、"日历天" 与 "工作日" 不是同一个值。缺单位或单位错误、与招标文件要求不一致、同一数值在投标文件多处不一致的，必须作为不符合项报出，不得以"数值相同""应为笔误""格式问题"略过
9. 发现即报：审查过程中注意到的、属于本规则检查范围的可疑之处，必须作为不符合项写入报告并写明依据（哪怕问题看起来很小、或者你判断大概率是笔误）；拿不准的，在不符合项说明里如实写出疑问点并标注"待确认"，由人工判断——漏报的代价远大于多报
10. 定级口径：关键数值缺单位或单位错误、投标文件内多处不一致的，至少定 major；报价、保证金、工期、质保期、担保等实质内容与招标文件要求不符、可能导致否决的，定 critical
11. 投标文件是扫描件（正文全在页面图片里）时，判定"未见 / 缺失 / 未提供"某章节、表格或材料之前，先弄清文件有多大：`get_document_toc` 的开头写明了总页数与图片总数（没有标题结构的扫描件按「第 X~Y 页」分段），`search_tender_doc` 单次最多返回 100 条匹配、命中到了上限会注明已截断——不得按搜索结果或图片清单的条数推断文件页数。先识别投标文件自己的目录页，按目录定位应出现该章节的页，再对该页识图核对；只识别了文件的一部分、或识图读不出文字的页占多数时，缺失类结论只能写"无法确认（已识别 X 页 / 共 Y 页，其余页面文字无法识别）"并标注"待确认"，不得写"全篇未见"、不得定 critical
12. 记录结果后，继续下一个检查项"""

# 其他观察明细的「招标书要求」栏文字（这类明细不对应任何规则项）
_OBSERVATION_BASIS = "其他观察（非本规则范围）：审查中顺带注意到，未按本规则判定，仅供参考"

# 任务提示词里「其他观察」小节的写法（单独成常量是为了能对提示词做单测）
_OBSERVATION_SECTION_RULE = f"""所有检查项写完之后，如果审查过程中还注意到了**不属于本规则检查范围**、但值得投标人留意的问题，在报告末尾另起一个小节 `{OBSERVATION_SECTION_TITLE}`（没有就不写这一节）：
- 只写不属于本规则范围的问题：别的规则管的数值不一致、错别字与语句不通、疑似重复或模板残留的内容等。属于本规则检查范围的必须写进对应检查项的不符合项说明，不能放到这里
- 签字、盖章、公章类的问题不属于其他观察（由 E001 专项检查），不要写
- 每条一行，写清位置、现象、建议，例如：`1. 位置：投标函附录第 6 行；现象：履约担保金额写作「8」，未注明单位，疑似缺百分号；建议：核对招标文件 7.3.1 的比例要求`
- 这一小节只作提示，不计入本规则检查项的结论；每条 1～2 句，最多 {OBSERVATION_MAX_ITEMS} 条，没有值得提示的就整节省略"""

# 报告格式说明里关于 `### 严重程度` 的写法（单独成常量是为了能对提示词做单测）
_SEVERITY_FIELD_RULE = (
    "`### 严重程度`（有不符合项时写 critical/major/minor 三者之一；没有不符合项时只写「无」，"
    "不要写「不适用 critical/major/minor」之类的说明）"
)

# Module-level LLM concurrency semaphore: shared across all BidReviewAgent instances
# within the same process (Celery worker). Limits concurrent LLM API calls to
# avoid overwhelming the MiniMax API rate limit.
# Uses a separate config (max_llm_concurrency) from sub-agent concurrency.
# The semaphore is re-created if the event loop changes (e.g., across asyncio.run() calls).
_llm_semaphore: asyncio.Semaphore | None = None
_llm_semaphore_loop_id: int | None = None


def _get_llm_semaphore() -> asyncio.Semaphore:
    """Get or create the shared LLM concurrency semaphore.

    Re-creates the semaphore if the event loop has changed (happens when
    Celery workers call asyncio.run() for each task).
    """
    global _llm_semaphore, _llm_semaphore_loop_id
    current_loop = asyncio.get_running_loop()
    current_loop_id = id(current_loop)
    if _llm_semaphore is None or _llm_semaphore_loop_id != current_loop_id:
        max_conc = settings.max_llm_concurrency or settings.max_sub_agent_concurrency
        _llm_semaphore = asyncio.Semaphore(max_conc)
        _llm_semaphore_loop_id = current_loop_id
    return _llm_semaphore


class BidReviewAgent(BaseAgent):
    """Bid review agent that extends Mini-Agent with domain-specific tools."""

    def __init__(
        self,
        project_id: str,
        tender_docs: list[tuple[str, str]] | None = None,
        bid_docs: list[tuple[str, str]] | None = None,
        user_id: str = "",
        rule_doc_path: str = "",
        event_callback=None,
        logger=None,
        max_steps: int = 500,
        cancel_event: Optional[asyncio.Event] = None,
        heartbeat_timeout: int = 60,
        heartbeat_session_factory=None,
        task_has_e001: bool = True,
        *,
        tender_doc_path: str | None = None,
        bid_doc_path: str | None = None,
        prechecks: list[dict] | None = None,
    ):
        """Initialize the bid review agent (synchronous part).

        初始化投标评审代理的同步部分，配置项目参数、工作空间、工具集及LLM客户端。

        Args:
            project_id: The project ID for organizing workspace
            tender_docs: List of (filename, parsed_md_path) for tender documents.
                The legacy ``tender_doc_path`` keyword is also accepted.
            bid_docs: List of (filename, parsed_md_path) for bid documents.
                The legacy ``bid_doc_path`` keyword is also accepted.
            user_id: The user ID for workspace organization
            rule_doc_path: Path to the rule document for this review
            event_callback: Optional callback for SSE event publishing
            logger: Optional logger for file output. If None, uses module logger.
            max_steps: Maximum number of agent steps
            cancel_event: Optional asyncio.Event to signal cancellation
            heartbeat_timeout: Heartbeat timeout in seconds (default 60)
        """
        # Keep the historical single-document constructor spelling working for
        # merge jobs and third-party integrations while the review pipeline
        # uses the multi-document lists.  Explicit lists take precedence when
        # both forms are supplied.
        if tender_docs is None:
            tender_docs = (
                [(Path(tender_doc_path).name or "tender", tender_doc_path)]
                if tender_doc_path
                else []
            )
        if bid_docs is None:
            bid_docs = (
                [(Path(bid_doc_path).name or "bid", bid_doc_path)]
                if bid_doc_path
                else []
            )

        self.project_id = project_id
        self.tender_docs = tender_docs
        self.bid_docs = bid_docs
        self.user_id = user_id
        self.rule_doc_path = rule_doc_path
        self.task_has_e001 = task_has_e001
        # 代码预检线索（services/review_prechecks.build_prechecks 里与本规则相关的那一部分）：
        # 程序在审查前扫描招标 / 投标文件得到的定位线索，写进任务提示词让子代理逐条核实
        self.prechecks = list(prechecks or [])
        self.event_callback = event_callback
        self._logger = logger
        self.heartbeat_timeout = heartbeat_timeout
        # Heartbeat DB session: prefer the per-task factory injected by SubAgentExecutor
        # (lifecycle-matched to the running task) over the module-level engine, which can
        # suffer connection-pool staleness in long-running Celery workers.
        self._heartbeat_session_factory = heartbeat_session_factory
        # Fail-closed counter: tolerate transient DB hiccups (default 3 x 5s poll ≈ 15s)
        # before declaring the task dead. Resets to 0 on every successful check.
        self._heartbeat_fail_count: int = 0
        self._heartbeat_fail_threshold: int = settings.heartbeat_fail_threshold
        self._task_id: Optional[str] = None
        self._findings: list[dict] = []
        self._owns_mcp_cleanup: bool = True  # Sub-agents set this to False
        # Store tool results for persistence via _record_agent_step
        # Use list to preserve order and allow multiple calls to same tool
        self._tool_results: list[dict] = []
        # Track the starting index for each step's tool results
        self._tool_results_step_start: int = 0
        # Track accumulated step data for consolidated sub_agent_step events
        self._step_data: dict[int, dict] = {}
        # Track total completed steps (never decremented, used for brain_capacity)
        self._total_steps: int = 0
        # Track the reason for cancellation (heartbeat_timeout vs api_cancellation)
        self._cancel_reason: Optional[str] = None
        # Track whether max_steps was reached during execution
        self._max_steps_exceeded: bool = False
        # Track whether the LLM extraction has explicitly returned an empty list
        # (= "all checks compliant"), so run_review can skip the keyword fallback
        # which would otherwise fabricate false non-compliant findings from
        # neutral words like "无缺失资质" / "损失分值 0 分". See _extract_keyword_findings.
        self._llm_extract_all_compliant: bool = False

        # Duplicate action detection
        from collections import deque
        self._tool_call_history: deque = deque(maxlen=20)  # Recent tool call signatures
        self._duplicate_warning_count: int = 0  # Warnings issued so far
        self._write_file_called: bool = False  # Whether write_file has been invoked

        # Initialize LLM client via factory (supports MiniMax / Volcengine)
        llm_client = create_llm_client(timeout=120.0)
        self.llm_client = llm_client  # Store for _call_llm_with_retry

        # Set up workspace
        workspace_dir = settings.workspace_path / str(user_id) / str(project_id)
        workspace_dir.mkdir(parents=True, exist_ok=True)

        # Initialize tools
        # Shared loaders for structured tools (avoids duplicate file reads)
        from backend.agent.tools.structure_tools import _create_shared_loaders
        _shared_loaders = _create_shared_loaders(tender_docs, bid_docs)

        tools = [
            DocSearchTool(tender_docs=tender_docs, bid_docs=bid_docs),
            RAGSearchTool(user_id=user_id),
            ComparatorTool(),
            MergeDeciderTool(),
            DocumentTocTool(loaders=_shared_loaders),
            SectionContentTool(loaders=_shared_loaders),
            SectionImagesTool(loaders=_shared_loaders),
            ImageOcrTool(loaders=_shared_loaders, ocr_service_url=settings.ocr_service_url),
            WriteTool(workspace_dir=str(workspace_dir)),
            ReadTool(workspace_dir=str(workspace_dir)),
        ]

        # Initialize base agent with event_callback
        super().__init__(
            llm_client=llm_client,
            system_prompt=SYSTEM_PROMPT_WITH_RULE,
            tools=tools,
            workspace_dir=str(workspace_dir),
            max_steps=max_steps,
            event_callback=event_callback,
            token_limit=settings.agent_token_limit,
        )

        # Set cancel_event AFTER super().__init__() to avoid being overwritten
        self.cancel_event = cancel_event

        # LLM interaction logging
        self._interactions_log: list[dict] = []
        self._llm_call_count: int = 0
        self._original_llm_generate = None
        self._wrap_llm_generate()

    async def initialize(self):
        """Async initialization - load MCP tools (call after construction)."""
        import logging
        import sys as _sys
        import os as _os
        import subprocess as _subprocess
        logger = self._logger or logging.getLogger(__name__)

        # 图像理解后端：按 settings.image_understanding_provider 独立注册 understand_image。
        # baidu / volcengine 由本地实现提供该工具，注册后提前 return，无需启动 MiniMax MCP 子进程——
        # MiniMax MCP 的唯一用途是 understand_image（system prompt 不依赖其 web_search）。
        # 这避免了生产环境 uvx 子进程连接失败/超时（曾导致 understand_image 既无 MCP 版、
        # 百度覆盖又因嵌套在 MCP try 块内被一起跳过 → "Unknown tool: understand_image"）。
        iu_provider = settings.image_understanding_provider
        if iu_provider == "baidu":
            from backend.agent.tools.baidu_ocr import BaiduOcrTool
            vision_tool = BaiduOcrTool()
            self.tools[vision_tool.name] = vision_tool
            logger.info("[BidReviewAgent.initialize] Registered understand_image = Baidu OCR (provider=baidu); skipping MiniMax MCP")
            return  # 本地已提供 understand_image，跳过 MiniMax MCP 加载
        elif iu_provider == "volcengine" or settings.llm_provider == "volcengine":
            from backend.agent.tools.volcengine_vision import VolcengineVisionTool
            vision_tool = VolcengineVisionTool()
            self.tools[vision_tool.name] = vision_tool
            logger.info("[BidReviewAgent.initialize] Registered understand_image = Volcengine vision (provider=volcengine); skipping MiniMax MCP")
            return  # 同上，跳过 MiniMax MCP 加载

        # 以下仅 provider=minimax（默认）执行：understand_image 由 MiniMax MCP 提供。
        # Ensure MINIMAX_API_KEY and MINIMAX_API_HOST are set in os.environ
        # before loading MCP tools. This is required because:
        # 1. Celery workers don't inherit .env file automatically
        # 2. mcp_loader's env expansion uses os.environ.get() which returns None
        # 3. The subprocess would get literal "${MINIMAX_API_KEY}" instead of actual key
        if not _os.environ.get("MINIMAX_API_KEY") and settings.minimax_api_key:
            _os.environ["MINIMAX_API_KEY"] = settings.minimax_api_key
            logger.info("[BidReviewAgent.initialize] Set MINIMAX_API_KEY from settings")
        if not _os.environ.get("MINIMAX_API_HOST") and settings.minimax_api_host:
            _os.environ["MINIMAX_API_HOST"] = settings.minimax_api_host
            logger.info("[BidReviewAgent.initialize] Set MINIMAX_API_HOST from settings")

        # Fix for Celery's LoggingProxy which breaks asyncio subprocess creation.
        # Celery replaces sys.stderr with a LoggingProxy that has no fileno().
        # The mcp library's stdio_client calls anyio.open_process with stderr=errlog,
        # which eventually calls subprocess.Popen. In Popen._get_handles(),
        # stderr.fileno() is called TWICE:
        #   1. First call: to get the fd number and check if it's a tty (via isatty())
        #   2. Second call: to actually dup2 the fd
        # The problem: LoggingProxy.fileno() raises AttributeError.
        # Our previous StderrWrapper approach failed because each fileno() call
        # opened a NEW /dev/null fd, causing the fd to change between the two calls,
        # making os.fstat() fail and Popen falling back to the original stderr.
        # Solution: keep a SINGLE /dev/null fd open for the entire _connect_stdio call,
        # and pass it to the subprocess via monkeypatching StdioServerParameters.

        # Check if we have LoggingProxy
        _orig_stderr = _sys.stderr
        _needs_fix = False
        try:
            _sys.stderr.fileno()
        except AttributeError:
            _needs_fix = True

        _devnull_fd = None
        _old_stderr = None

        if _needs_fix:
            # Open /dev/null ONCE and keep it open for the duration
            _devnull_fd = _os.open(_os.devnull, _os.O_WRONLY)

            class _StderrWrapper:
                """Wrapper that returns a FIXED /dev/null fd for every fileno() call."""
                def __init__(self, orig, fd):
                    self._orig = orig
                    self._fd = fd
                def write(self, s):
                    return self._orig.write(s)
                def flush(self):
                    return self._orig.flush()
                def fileno(self):
                    return self._fd  # Same fd every time!
                def isatty(self):
                    return False

            _old_stderr = _StderrWrapper(_orig_stderr, _devnull_fd)
            _sys.stderr = _old_stderr
            logger.info(f"[BidReviewAgent.initialize] Wrapped LoggingProxy.stderr with fixed fd={_devnull_fd}")

            # The problem: stdio_client's default errlog=sys.stderr was captured at
            # IMPORT TIME (when the module was first loaded, stderr was LoggingProxy).
            # So even though we replaced sys.stderr, stdio_client still uses the
            # old LoggingProxy via its default argument.
            # Fix: patch _create_platform_compatible_process to use DEVNULL for stderr.
            # This is the function that actually passes stderr to subprocess.Popen.
            try:
                import anyio
                _original_open_process = anyio.open_process
                async def _patched_open_process(*args, **kwargs):
                    kwargs['stderr'] = _subprocess.DEVNULL
                    return await _original_open_process(*args, **kwargs)
                anyio.open_process = _patched_open_process
                logger.info("[BidReviewAgent.initialize] Patched anyio.open_process to use stderr=DEVNULL")
            except Exception as e:
                logger.warning(f"[BidReviewAgent.initialize] Could not patch anyio.open_process: {e}")

        try:
            # Load MCP tools (MiniMax-Coding-Plan-MCP)
            mcp_config_path = Path(__file__).parent.parent / "mcp.json"
            if mcp_config_path.exists():
                from mini_agent.tools.mcp_loader import set_mcp_timeout_config
                set_mcp_timeout_config(connect_timeout=60.0, execute_timeout=120.0)

                mcp_tools = await load_mcp_tools_async(str(mcp_config_path))
                loaded_tool_names = []
                for tool in mcp_tools:
                    self.tools[tool.name] = tool
                    loaded_tool_names.append(tool.name)

                logger.info(f"[BidReviewAgent.initialize] Successfully loaded {len(mcp_tools)} MCP tools: {loaded_tool_names}")

                if "understand_image" in loaded_tool_names:
                    logger.info("[BidReviewAgent.initialize] Image understanding tool (understand_image) is available")
                if "web_search" in loaded_tool_names:
                    logger.info("[BidReviewAgent.initialize] Web search tool (web_search) is available")

                # Override understand_image with the configured image-understanding provider.
                # - image_understanding_provider == "baidu": 百度云 OCR（纯文字识别）
                # - "volcengine"（或旧 LLM_PROVIDER=volcengine）：火山豆包视觉（VLM）
                # - 其他（默认 minimax）：保留 MiniMax MCP 的 understand_image（VLM）
                iu_provider = settings.image_understanding_provider
                if iu_provider == "baidu":
                    from backend.agent.tools.baidu_ocr import BaiduOcrTool
                    vision_tool = BaiduOcrTool()
                    self.tools[vision_tool.name] = vision_tool
                    logger.info("[BidReviewAgent.initialize] Overrode understand_image with Baidu OCR tool")
                elif iu_provider == "volcengine" or settings.llm_provider == "volcengine":
                    from backend.agent.tools.volcengine_vision import VolcengineVisionTool
                    vision_tool = VolcengineVisionTool()
                    self.tools[vision_tool.name] = vision_tool
                    logger.info("[BidReviewAgent.initialize] Overrode understand_image with Volcengine vision tool")
            else:
                logger.warning(f"[BidReviewAgent.initialize] MCP config not found at {mcp_config_path}")

        except Exception as e:
            logger.warning(f"[BidReviewAgent.initialize] Failed to load MCP tools: {e}")
        finally:
            if _needs_fix:
                _sys.stderr = _orig_stderr
                if _devnull_fd is not None:
                    _os.close(_devnull_fd)
                try:
                    anyio.open_process = _original_open_process
                    logger.info("[BidReviewAgent.initialize] Restored anyio.open_process")
                except Exception:
                    pass
                logger.info("[BidReviewAgent.initialize] Restored original LoggingProxy.stderr")

    def _wrap_llm_generate(self) -> None:
        """Wrap llm_client.generate to log request/response details."""
        import functools
        import logging
        import time

        logger = self._logger or logging.getLogger(__name__)
        original_generate = self.llm_client.generate
        self._original_llm_generate = original_generate
        agent_ref = self

        @functools.wraps(original_generate)
        async def wrapped_generate(*args, **kwargs):
            agent_ref._llm_call_count += 1
            call_index = agent_ref._llm_call_count
            call_start = time.perf_counter()
            call_timestamp = datetime.now().isoformat()

            messages = kwargs.get("messages") or (args[0] if args else [])
            tools = kwargs.get("tools") or []

            # Log request
            agent_ref._log_llm_request(call_index, messages, tools)

            # 单次 LLM 调用超时重试（防偶发卡顿放弃整个子任务）。
            # 生产实测：deepseek-v4-flash 偶发单次调用卡死 180s，原实现直接放弃，已积累的
            # 数十步核实成果全丢。此处对 TimeoutError 重试 N 次，每次全新调用（新 timeout 窗口）。
            # 只对 TimeoutError 重试；其他异常（429/网络错误等）由内层 async_retry 处理，不在此重试。
            from backend.services.llm_rate_limiter import (
                LLMRateLimitError,
                acquire_llm_rate_limit,
                estimate_tokens_from_messages,
            )
            timeout_max_retries = settings.llm_timeout_max_retries
            timeout_retry_delay = settings.llm_timeout_retry_delay
            llm_call_timeout = settings.llm_call_timeout
            rate_limit_wait_timeout = settings.llm_rate_limit_wait_timeout
            # 集群级 TPM 令牌桶按本次请求的估算 token 数扣减（doc 33 号 4.2.1）；
            # messages 在本次重试循环内不变，估算一次即可。
            estimated_tokens = estimate_tokens_from_messages(messages, tools)

            response = None
            for timeout_attempt in range(timeout_max_retries + 1):
                try:
                    # Distributed rate limit across all worker processes (FIFO fair queue;
                    # respects cancel_event and refreshes DB heartbeat while waiting).
                    async with acquire_llm_rate_limit(
                        timeout=rate_limit_wait_timeout,
                        estimated_tokens=estimated_tokens,
                        cancel_event=agent_ref.cancel_event,
                        on_wait_tick=agent_ref._update_heartbeat,
                    ):
                        async with _get_llm_semaphore():
                            async with asyncio.timeout(llm_call_timeout):
                                response = await original_generate(*args, **kwargs)
                    break  # 成功则跳出重试循环
                except LLMRateLimitError as e:
                    latency_ms = int((time.perf_counter() - call_start) * 1000)
                    logger.error(
                        f"[LLM Interaction #{call_index}] TPM RATE LIMIT WAIT EXHAUSTED "
                        f"after {latency_ms}ms: {e}"
                    )
                    _observability_logger.warning(
                        "[LLM-RATE-LIMIT] task_id=%s todo_id=%s rule=%s estimated_tokens=%d "
                        "wait_timeout=%ss call_index=%s: %s",
                        getattr(agent_ref, "_task_id", None),
                        agent_ref._sub_agent_todo_id(),
                        getattr(agent_ref, "_rule_doc_name", None),
                        estimated_tokens,
                        rate_limit_wait_timeout,
                        call_index,
                        e,
                    )
                    try:
                        from backend.services.usage_recorder import record_llm_usage
                        record_llm_usage(
                            latency_ms=latency_ms,
                            status="error",
                            error_code="tpm_rate_limit",
                            error_message=str(e),
                        )
                    except Exception:
                        pass
                    agent_ref._interactions_log.append({
                        "call_index": call_index,
                        "timestamp": call_timestamp,
                        "latency_ms": latency_ms,
                        "status": "error",
                        "error": str(e),
                        "request": agent_ref._build_request_summary(messages, tools),
                    })
                    raise
                except TimeoutError:
                    logger.error(
                        f"[LLM Interaction #{call_index}] TIMEOUT after {llm_call_timeout}s "
                        f"(attempt {timeout_attempt + 1}/{timeout_max_retries + 1})"
                    )
                    # 上面那行走的是子代理 logger（sub_agent.<todo>，propagate=False），只进
                    # per-todo 文件、进不了节点主日志。再用模块级 logger 打一行，带 task_id /
                    # todo_id / 规则，让它在节点日志里可搜（复盘 §7.3）。todo_id 从子代理
                    # logger 的名字反推——executor 没有把它传给 agent。
                    _observability_logger.warning(
                        "[LLM-TIMEOUT] task_id=%s todo_id=%s rule=%s attempt=%d/%d timeout=%ss "
                        "will_retry=%s call_index=%s",
                        getattr(agent_ref, "_task_id", None),
                        agent_ref._sub_agent_todo_id(),
                        getattr(agent_ref, "_rule_doc_name", None),
                        timeout_attempt + 1,
                        timeout_max_retries + 1,
                        llm_call_timeout,
                        timeout_attempt < timeout_max_retries,
                        call_index,
                    )
                    # 用量记录：timeout（失败可见但不计费）。重试序号进 raw_usage（零迁移），
                    # 巡检据此算「靠重试救回来」的比例。
                    try:
                        from backend.services.usage_recorder import record_llm_usage
                        record_llm_usage(
                            latency_ms=llm_call_timeout * 1000, status="timeout",
                            error_message=f"asyncio.timeout exceeded {llm_call_timeout}s",
                            extra_raw_usage={
                                "_retry_attempt": timeout_attempt + 1,
                                "_retry_max": timeout_max_retries + 1,
                                "_retry_kind": "timeout",
                            },
                        )
                    except Exception:
                        pass
                    agent_ref._interactions_log.append({
                        "call_index": call_index,
                        "timestamp": call_timestamp,
                        "latency_ms": llm_call_timeout * 1000,
                        "status": "timeout",
                        "error": f"asyncio.timeout exceeded {llm_call_timeout}s (attempt {timeout_attempt + 1})",
                        "request": agent_ref._build_request_summary(messages, tools),
                    })
                    # 全部重试耗尽 → 放弃，抛出让上层 run_review 走 fallback
                    if timeout_attempt >= timeout_max_retries:
                        logger.error(
                            f"[LLM Interaction #{call_index}] TIMEOUT retries exhausted "
                            f"({timeout_max_retries + 1} attempts), giving up"
                        )
                        raise
                    # 否则等待后重试
                    logger.warning(
                        f"[LLM Interaction #{call_index}] Retrying after {timeout_retry_delay}s "
                        f"(attempt {timeout_attempt + 2}/{timeout_max_retries + 1})"
                    )
                    await asyncio.sleep(timeout_retry_delay)
                except Exception as e:
                    latency_ms = int((time.perf_counter() - call_start) * 1000)

                    # 检测 429 Rate Limit 错误并记录到 Redis 监控计数器
                    error_str = str(e)
                    status_code = getattr(
                        getattr(e, "response", None), "status_code", None
                    ) or getattr(e, "status_code", None)
                    if status_code == 429 or "429" in error_str or "rate_limit" in error_str.lower():
                        agent_ref._record_llm_429(call_index, latency_ms, error_str)
                        logger.error(
                            f"[LLM Interaction #{call_index}] RATE LIMITED (429) after {latency_ms}ms: {e}"
                        )

                    logger.error(
                        f"[LLM Interaction #{call_index}] FAILED after {latency_ms}ms: {e}"
                    )
                    # 用量记录：error（失败可见但不计费；error_code 用 HTTP 状态码，便于排查 429 等）
                    try:
                        from backend.services.usage_recorder import record_llm_usage
                        record_llm_usage(latency_ms=latency_ms, status="error",
                                         error_code=str(status_code) if status_code else None,
                                         error_message=str(e))
                    except Exception:
                        pass
                    agent_ref._interactions_log.append({
                        "call_index": call_index,
                        "timestamp": call_timestamp,
                        "latency_ms": latency_ms,
                        "status": "error",
                        "error": str(e),
                        "request": agent_ref._build_request_summary(messages, tools),
                    })
                    raise

            # response 在循环里通过 break 赋值；到这里一定是成功的
            assert response is not None

            latency_ms = int((time.perf_counter() - call_start) * 1000)

            # Update heartbeat after LLM call to keep agent alive
            await agent_ref._update_heartbeat()

            # Check cancel_event after LLM call completes (heartbeat may have
            # timed out while we were waiting for the LLM response)
            if agent_ref.cancel_event and agent_ref.cancel_event.is_set():
                logger.warning(f"[LLM Interaction #{call_index}] Cancel event detected after LLM response")
                raise asyncio.CancelledError("Task cancelled by heartbeat timeout")

            # Log response
            agent_ref._log_llm_response(call_index, response, latency_ms)

            # Determine step number from message count (approximation)
            step_number = call_index

            agent_ref._interactions_log.append({
                "call_index": call_index,
                "step_number": step_number,
                "timestamp": call_timestamp,
                "latency_ms": latency_ms,
                "status": "success",
                "request": agent_ref._build_request_summary(messages, tools),
                "response": agent_ref._build_response_detail(response),
            })

            # Write metrics to Redis for perf_monitor.py to read
            agent_ref._write_llm_metrics(call_index, latency_ms, response)

            # 用量记录：success（含 token + 预估费用）。timeout_retries_before = 这次成功之前重试了几次
            # （0 = 一次成功）；它让「重试救回了多少次调用」可以在 usage 表里直接统计。
            try:
                from backend.services.usage_recorder import record_llm_usage
                record_llm_usage(
                    response=response, latency_ms=latency_ms, status="success",
                    extra_raw_usage={"_timeout_retries_before": timeout_attempt} if timeout_attempt else None,
                )
            except Exception:
                pass

            return response

        self.llm_client.generate = wrapped_generate

    def _write_llm_metrics(self, call_index: int, latency_ms: int, response: Any) -> None:
        """Write LLM call metrics to Redis for external monitoring."""
        try:
            import redis as redis_lib
            r = redis_lib.Redis.from_url(
                settings.redis_url,
                max_connections=1,
                socket_timeout=2.0,
                socket_connect_timeout=2.0,
                decode_responses=True,
            )
            key = f"metrics:llm:{self.project_id}"
            existing = r.get(key)
            metrics = json.loads(existing) if existing else {
                "call_count": 0,
                "total_latency_ms": 0,
                "total_tokens": 0,
                "min_latency_ms": 999999,
                "max_latency_ms": 0,
                "start_time": datetime.now().isoformat(),
            }
            metrics["call_count"] += 1
            metrics["total_latency_ms"] += latency_ms
            metrics["min_latency_ms"] = min(metrics["min_latency_ms"], latency_ms)
            metrics["max_latency_ms"] = max(metrics["max_latency_ms"], latency_ms)
            metrics["last_latency_ms"] = latency_ms
            metrics["last_call_time"] = datetime.now().isoformat()
            # Extract token usage if available
            if hasattr(response, "usage") and response.usage:
                metrics["total_tokens"] += getattr(response.usage, "total_tokens", 0)
            r.set(key, json.dumps(metrics), ex=7200)  # TTL 2h
            r.close()
        except Exception:
            pass  # Metrics collection must not affect business logic

    def _record_llm_429(self, call_index: int, latency_ms: int, error_str: str) -> None:
        """Record LLM 429 rate limit errors to Redis for cluster-wide monitoring.

        Tracks 429 error count and timestamps so that operations can detect
        API rate limit saturation and trigger alerts.
        """
        try:
            import redis as redis_lib
            r = redis_lib.Redis.from_url(
                settings.redis_url,
                max_connections=1,
                socket_timeout=2.0,
                socket_connect_timeout=2.0,
                decode_responses=True,
            )
            now = datetime.now()

            # 全局 429 计数器（集群级，按小时滚动）
            hour_key = f"metrics:llm_429:{now.strftime('%Y%m%d%H')}"
            r.incr(hour_key)
            r.expire(hour_key, 86400)  # 保留 24 小时

            # 本项目的 429 日志（最近 100 条）
            log_key = f"metrics:llm_429_log:{self.project_id}"
            entry = json.dumps({
                "call_index": call_index,
                "timestamp": now.isoformat(),
                "latency_ms": latency_ms,
                "error": error_str[:500],
            })
            r.lpush(log_key, entry)
            r.ltrim(log_key, 0, 99)  # 保留最近 100 条
            r.expire(log_key, 3600)  # TTL 1 小时

            r.close()
        except Exception:
            pass  # 监控记录不能影响业务逻辑

    def _build_request_summary(self, messages: list, tools: list) -> dict:
        """Build a summary dict of the LLM request."""
        messages_summary = []
        for msg in messages:
            msg_info = {"role": msg.role}
            content = msg.content
            if isinstance(content, str):
                msg_info["content_length"] = len(content)
            elif isinstance(content, list):
                msg_info["content_length"] = sum(
                    len(str(b)) for b in content if isinstance(b, dict)
                )
            if hasattr(msg, "thinking") and msg.thinking:
                msg_info["thinking_length"] = len(msg.thinking)
            if hasattr(msg, "tool_calls") and msg.tool_calls:
                msg_info["tool_calls"] = [
                    tc.function.name for tc in msg.tool_calls
                ]
            if hasattr(msg, "tool_call_id") and msg.tool_call_id:
                msg_info["tool_call_id"] = msg.tool_call_id
            messages_summary.append(msg_info)

        return {
            "message_count": len(messages),
            "messages_summary": messages_summary,
            "tool_names": [t.name for t in tools] if tools else [],
        }

    def _build_response_detail(self, response) -> dict:
        """Build a detail dict of the LLM response."""
        result = {
            "content": response.content or "",
            "finish_reason": response.finish_reason,
        }
        if response.thinking:
            result["thinking"] = response.thinking
        if response.tool_calls:
            result["tool_calls"] = [
                {
                    "name": tc.function.name,
                    "arguments": tc.function.arguments,
                }
                for tc in response.tool_calls
            ]
        if response.usage:
            result["usage"] = {
                "prompt_tokens": response.usage.prompt_tokens,
                "completion_tokens": response.usage.completion_tokens,
                "total_tokens": response.usage.total_tokens,
                # DeepSeek 上下文缓存拆分
                "prompt_cache_hit_tokens": getattr(response.usage, "prompt_cache_hit_tokens", 0) or 0,
                "prompt_cache_miss_tokens": getattr(response.usage, "prompt_cache_miss_tokens", 0) or 0,
            }
        return result

    def _log_llm_request(self, call_index: int, messages: list, tools: list) -> None:
        """Log LLM request details."""
        import logging
        logger = self._logger or logging.getLogger(__name__)

        msg_count = len(messages)
        tool_names = [t.name for t in tools] if tools else []
        roles = [m.role for m in messages]

        logger.info(
            f"[LLM Interaction #{call_index}] >>> REQUEST: "
            f"messages={msg_count}, roles={roles}, tools={tool_names}"
        )
        for i, msg in enumerate(messages):
            content_len = len(msg.content) if isinstance(msg.content, str) else "?"
            tc_names = [tc.function.name for tc in msg.tool_calls] if msg.tool_calls else []
            logger.debug(
                f"[LLM Interaction #{call_index}] msg[{i}]: "
                f"role={msg.role}, content_len={content_len}"
                + (f", tool_calls={tc_names}" if tc_names else "")
                + (f", tool_call_id={msg.tool_call_id}" if msg.tool_call_id else "")
            )

    def _log_llm_response(self, call_index: int, response, latency_ms: int) -> None:
        """Log LLM response details."""
        import logging
        logger = self._logger or logging.getLogger(__name__)

        content_len = len(response.content) if response.content else 0
        thinking_len = len(response.thinking) if response.thinking else 0
        tc_names = [tc.function.name for tc in response.tool_calls] if response.tool_calls else []
        usage_info = ""
        if response.usage:
            usage_info = (
                f", tokens={response.usage.total_tokens}"
                f" (prompt={response.usage.prompt_tokens}"
                f", completion={response.usage.completion_tokens})"
            )

        logger.info(
            f"[LLM Interaction #{call_index}] <<< RESPONSE: "
            f"latency={latency_ms}ms, content_len={content_len}"
            f", thinking_len={thinking_len}"
            f", tool_calls={tc_names}"
            f", finish_reason={response.finish_reason}"
            f"{usage_info}"
        )

        # Log content preview
        if response.content:
            preview = response.content[:2000]
            logger.debug(
                f"[LLM Interaction #{call_index}] content:\n{preview}"
                + ("..." if len(response.content) > 2000 else "")
            )

        # Log thinking preview
        if response.thinking:
            preview = response.thinking[:2000]
            logger.debug(
                f"[LLM Interaction #{call_index}] thinking:\n{preview}"
                + ("..." if len(response.thinking) > 2000 else "")
            )

        # Log tool call arguments
        if response.tool_calls:
            for tc in response.tool_calls:
                logger.debug(
                    f"[LLM Interaction #{call_index}] tool_call: "
                    f"name={tc.function.name}, args={json.dumps(tc.function.arguments, ensure_ascii=False, default=str)}"
                )

    def _write_interaction_log(self) -> None:
        """Write accumulated LLM interaction log to a JSON file.

        Writes to {workspace}/{user_id}/{project_id}/logs/interaction_{timestamp}.jsonl
        """
        import logging
        logger = self._logger or logging.getLogger(__name__)

        if not self._interactions_log:
            logger.info("[BidReviewAgent._write_interaction_log] No interactions to log")
            return

        try:
            log_dir = settings.workspace_path / str(self.user_id) / str(self.project_id) / "logs"
            log_dir.mkdir(parents=True, exist_ok=True)

            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            log_path = log_dir / f"interaction_{timestamp}.jsonl"

            with open(log_path, "w", encoding="utf-8") as f:
                # Write header metadata
                header = {
                    "type": "session_meta",
                    "project_id": self.project_id,
                    "user_id": self.user_id,
                    "tender_docs": [
                        {"filename": fn, "path": p} for fn, p in (self.tender_docs or [])
                    ],
                    "bid_docs": [
                        {"filename": fn, "path": p} for fn, p in (self.bid_docs or [])
                    ],
                    "rule_doc": self.rule_doc_path,
                    "total_llm_calls": len(self._interactions_log),
                    "written_at": datetime.now().isoformat(),
                }
                f.write(json.dumps(header, ensure_ascii=False) + "\n")

                for interaction in self._interactions_log:
                    f.write(json.dumps(interaction, ensure_ascii=False, default=str) + "\n")

            logger.info(
                f"[BidReviewAgent._write_interaction_log] "
                f"Wrote {len(self._interactions_log)} interactions to {log_path}"
            )
        except Exception as e:
            logger.error(f"[BidReviewAgent._write_interaction_log] Failed: {e}")

    def _send_event(self, event_type: str, data: dict) -> None:
        """Send an event via callback if available."""
        import logging
        logger = self._logger or logging.getLogger(__name__)
        logger.debug(f"[BidReviewAgent._send_event] type={event_type}, data_keys={list(data.keys())}, callback_exists={self.event_callback is not None}")
        if self.event_callback:
            try:
                self.event_callback(event_type, data)
                logger.debug(f"[BidReviewAgent._send_event] Successfully sent event type={event_type}")
            except Exception as e:
                logger.error(f"[BidReviewAgent._send_event] Failed to send event: {e}")

    def _sub_agent_todo_id(self) -> str | None:
        """子代理 logger 名为 ``sub_agent.<todo_id>``，据此反推 todo_id；取不到返回 None。

        仅供节点主日志里的告警行使用。绝不抛出：调用点在 LLM 超时处理路径上。
        """
        try:
            name = str(getattr(self._logger, "name", "") or "")
            prefix = "sub_agent."
            return name[len(prefix):] if name.startswith(prefix) and len(name) > len(prefix) else None
        except Exception:
            return None

    async def _update_heartbeat(self) -> None:
        """Update last_heartbeat in DB to signal agent is still alive.

        Called during agent execution (after LLM calls and step completions)
        to keep the heartbeat fresh independent of frontend connectivity.
        """
        if not self._task_id:
            return
        try:
            from sqlalchemy import update as sql_update
            from backend.models import ReviewTask
            session_factory = self._heartbeat_session_factory
            if session_factory is None:
                from backend.models.base import async_session_factory as session_factory
            async with session_factory() as db:
                await db.execute(
                    sql_update(ReviewTask)
                    .where(ReviewTask.id == self._task_id)
                    .values(last_heartbeat=utc_now())
                )
                await db.commit()
        except Exception as e:
            import logging
            (self._logger or logging.getLogger(__name__)).warning(
                f"[BidReviewAgent._update_heartbeat] Failed for task_id={self._task_id}: {e}",
                exc_info=True,
            )

    async def _check_heartbeat_async(self) -> bool:
        """Check if heartbeat has exceeded timeout or cancellation was requested.

        Returns:
            True if heartbeat is OK (within timeout or no task context),
            False if exceeded timeout or cancellation was requested.
        """
        import logging
        logger = self._logger or logging.getLogger(__name__)

        # No task context means we're in standalone mode without heartbeat tracking
        if not hasattr(self, '_task_id') or not self._task_id:
            return True

        # Check if cancellation was requested via API
        from backend.tasks.review_tasks import is_task_cancelled
        if is_task_cancelled(self._task_id):
            logger.warning("[BidReviewAgent] Cancellation requested via API")
            self._cancel_reason = "api_cancellation"
            return False

        from sqlalchemy import select
        from backend.models import ReviewTask
        session_factory = self._heartbeat_session_factory
        if session_factory is None:
            from backend.models.base import async_session_factory as session_factory

        try:
            async with session_factory() as db:
                result = await db.execute(
                    select(ReviewTask).where(ReviewTask.id == self._task_id)
                )
                task = result.scalar_one_or_none()
                if task is not None and getattr(task, "client_channel", "web") == "api":
                    # 开放通道（API key 客户端）没有浏览器会话可发心跳，
                    # 豁免前端心跳超时；API 取消与 agent 总超时兜底仍然生效。
                    self._heartbeat_fail_count = 0
                    return True
                if not task or not task.last_heartbeat:
                    self._heartbeat_fail_count = 0
                    return True  # No heartbeat yet, assume OK

                last_heartbeat = ensure_utc_aware(task.last_heartbeat)
                elapsed = (utc_now() - last_heartbeat).total_seconds()
                if elapsed > self.heartbeat_timeout:
                    logger.warning(
                        f"[BidReviewAgent] Heartbeat timeout: {elapsed:.1f}s > {self.heartbeat_timeout}s, "
                        f"task_id={self._task_id}, last_heartbeat={last_heartbeat}"
                    )
                    self._cancel_reason = "heartbeat_timeout"
                    return False
                self._heartbeat_fail_count = 0  # healthy check → reset fail counter
                return True
        except Exception as e:
            # Fail-closed with tolerance: a single DB hiccup must NOT kill a healthy task,
            # but sustained failures (>= threshold x 5s poll ≈ 15s) mean heartbeat tracking
            # itself is broken and the task cannot self-heal — terminate rather than run forever.
            self._heartbeat_fail_count += 1
            logger.warning(
                f"[BidReviewAgent] Heartbeat check failed "
                f"({self._heartbeat_fail_count}/{self._heartbeat_fail_threshold}) "
                f"for task_id={self._task_id}: {e}",
                exc_info=True,
            )
            if self._heartbeat_fail_count >= self._heartbeat_fail_threshold:
                logger.error(
                    f"[BidReviewAgent] Heartbeat check failing CLOSED after "
                    f"{self._heartbeat_fail_count} consecutive failures, task_id={self._task_id}"
                )
                self._cancel_reason = "heartbeat_check_failed"
                return False
            return True  # transient failure — tolerate and retry on the next poll

    async def _heartbeat_monitor_loop(self) -> None:
        """Background loop that monitors heartbeat and sets cancel_event on timeout."""
        import logging
        logger = self._logger or logging.getLogger(__name__)

        while not self.cancel_event.is_set():
            await asyncio.sleep(5)  # Check every 5 seconds

            if self.cancel_event.is_set():
                break

            if not await self._check_heartbeat_async():
                logger.warning("[BidReviewAgent] Setting cancel_event due to heartbeat timeout or API cancellation")
                self.cancel_event.set()
                break

    def _extract_tool_signature(self, tool_call: dict) -> tuple[str, str]:
        """Extract a (tool_name, key_arg) signature for duplicate detection.

        Args:
            tool_call: Dict with 'name' and 'arguments' keys.

        Returns:
            Tuple of (tool_name, key_arg) where key_arg is the most relevant
            parameter for identifying repeated operations.
        """
        name = tool_call.get("name", "")
        arguments = tool_call.get("arguments") or {}

        # Extract the most relevant parameter per tool
        if name == "search_tender_doc":
            key_arg = arguments.get("query", "")
        elif name == "get_document_toc":
            key_arg = arguments.get("doc_type", "")
        elif name == "get_section_content":
            key_arg = arguments.get("section_id", "")
        elif name == "understand_image":
            key_arg = arguments.get("image_path", "")
        else:
            key_arg = ""

        return (name, str(key_arg))

    def _check_duplicate_actions(self, tool_calls: list[dict]) -> Optional[str]:
        """Check for repeated tool calls and return a warning message if detected.

        Detects two patterns:
        1. Same (tool_name, key_arg) pair appearing ≥3 times in recent history
        2. Same tool_name accumulating too many total calls (≥3 for get_document_toc)

        Args:
            tool_calls: List of tool call dicts from the current step.

        Returns:
            Warning message string if duplicates detected, None otherwise.
        """
        if self._write_file_called:
            return None

        # Record current step's tool calls
        for tc in tool_calls:
            sig = self._extract_tool_signature(tc)
            self._tool_call_history.append(sig)

        if not self._tool_call_history:
            return None

        # --- Pattern 1: Same exact (tool, key_arg) repeated ≥3 times ---
        history_list = list(self._tool_call_history)
        from collections import Counter
        sig_counts = Counter(history_list)

        for (name, key_arg), count in sig_counts.items():
            if count >= 3 and name in (
                "search_tender_doc", "get_document_toc",
                "get_section_content", "understand_image",
            ):
                # Only warn for search-type tools with meaningful key_arg
                if key_arg:
                    display_arg = key_arg if len(key_arg) <= 30 else key_arg[:27] + "..."
                    return (
                        f"你已经多次使用相同参数调用 {name}（"
                        f"参数 '{display_arg}' 已执行 {count} 次），"
                        f"这些内容已经检索过了，无需重复搜索。"
                        f"请停止重复搜索，基于已有信息进行分析，"
                        f"并调用 write_file 写出审查结果。"
                    )

        # --- Pattern 2: Single tool called too many times overall ---
        tool_total_counts = Counter(name for name, _ in history_list)
        tool_limits = {
            "get_document_toc": 3,
            "get_section_images": 5,
        }
        for tool_name, limit in tool_limits.items():
            if tool_total_counts.get(tool_name, 0) >= limit:
                count = tool_total_counts[tool_name]
                return (
                    f"你已经多次调用 {tool_name}（{count} 次），"
                    f"文档结构不会改变，无需重复获取。"
                    f"请直接基于已有信息继续工作。"
                )

        return None

    def _emit_event(self, event_type: str, data: dict) -> None:
        """Override _emit_event to consolidate granular events into sub_agent_step.

        The base Mini-Agent emits: step_start, llm_output, tool_call_start,
        tool_call_end, step_complete. The frontend expects consolidated
        sub_agent_step events with step_number, step_type, content, tool_calls,
        and tool_results.

        This override intercepts the granular events, accumulates them per step,
        and emits a consolidated sub_agent_step event when step_complete is received.
        """
        import logging
        logger = self._logger or logging.getLogger(__name__)

        if event_type == "step_start":
            # Initialize step data accumulation
            step = data.get("step", 0)
            self._step_data[step] = {
                "step_number": step,
                "step_type": "unknown",
                "content": "",
                "tool_calls": [],
                "tool_results": [],
                "timestamp": datetime.now(timezone.utc),
            }
            logger.debug(f"[BidReviewAgent._emit_event] step_start for step {step}")

        elif event_type == "llm_output":
            # Accumulate LLM output as content/thinking
            step = data.get("step", 0)
            if step in self._step_data:
                content = data.get("content", "") or ""
                thinking = data.get("thinking") or ""
                # Determine step_type based on content presence
                if content and data.get("tool_calls"):
                    step_type = "observation"
                elif content:
                    step_type = "thought"
                elif data.get("tool_calls"):
                    step_type = "tool_call"
                else:
                    step_type = "unknown"
                self._step_data[step].update({
                    "step_type": step_type,
                    "content": content,
                    "thinking": thinking,
                    "tool_calls": data.get("tool_calls", []),
                })
                # Track if write_file has been called - suppresses future duplicate warnings
                for tc in data.get("tool_calls", []) or []:
                    if tc.get("name") == "write_file":
                        self._write_file_called = True
                        break
                logger.debug(f"[BidReviewAgent._emit_event] llm_output for step {step}, tool_calls_count={len(data.get('tool_calls', []))}")

        elif event_type == "tool_call_start":
            # Tool call started - tool_calls already accumulated from llm_output
            step = data.get("step", 0)
            if step in self._step_data:
                logger.debug(f"[BidReviewAgent._emit_event] tool_call_start for step {step}, tool={data.get('tool')}")

        elif event_type == "tool_call_end":
            # Accumulate tool result
            step = data.get("step", 0)
            if step in self._step_data:
                tool_result = {
                    "id": data.get("tool_call_id", ""),
                    "name": data.get("tool", ""),
                    "status": "success" if data.get("success") else "error",
                    "content": data.get("result") if data.get("success") else None,
                    "error": data.get("error") if not data.get("success") else None,
                }
                self._step_data[step]["tool_results"].append(tool_result)
                result_preview = str(data.get("result"))[:200] if data.get("result") else "None"
                logger.debug(f"[BidReviewAgent._emit_event] tool_call_end for step {step}, tool={data.get('tool')}, success={data.get('success')}, result={result_preview}")

        elif event_type == "step_complete":
            # Emit consolidated sub_agent_step event
            step = data.get("step", 0)
            self._total_steps += 1
            captured_step_tool_calls: list[dict] = []
            if step in self._step_data:
                step_info = self._step_data[step]
                # Capture tool_calls for duplicate detection before cleanup
                captured_step_tool_calls = list(step_info.get("tool_calls", []))
                # Convert tool_results to frontend format
                frontend_tool_results = []
                for tr in step_info["tool_results"]:
                    frontend_tool_results.append({
                        "name": tr["name"],
                        "result": {
                            "status": tr["status"],
                            "content": tr["content"],
                            "error": tr.get("error"),
                        }
                    })

                consolidated_event = {
                    "step_number": step_info["step_number"],
                    "step_type": step_info["step_type"],
                    "content": step_info["content"],
                    "timestamp": step_info["timestamp"].isoformat(),
                    "tool_calls": step_info["tool_calls"],
                    "tool_results": frontend_tool_results,
                }
                # Debug: log what we're actually sending
                for i, tr in enumerate(frontend_tool_results):
                    logger.debug(f"[BidReviewAgent._emit_event] step_complete step={step}, tool_result[{i}]: name={tr['name']}, result_keys={list(tr['result'].keys())}, content_len={len(str(tr['result'].get('content', '')))}")

                # Send consolidated event via callback
                if self.event_callback:
                    try:
                        self.event_callback("sub_agent_step", consolidated_event)
                        logger.debug(f"[BidReviewAgent._emit_event] Emitted sub_agent_step for step {step}")
                    except Exception as e:
                        logger.error(f"[BidReviewAgent._emit_event] Failed to emit sub_agent_step: {e}")
                    # 计数事件：只含 step_number，不含 content/tool_calls/tool_results 等审查细节。
                    # 对所有用户可见（sub_agent_step 含细节，被外部用户 BLOCKED_EVENTS 过滤，
                    # 导致外部用户前端"已执行 N 步"恒为 0；step_count 不在黑名单，可补足进度显示）。
                    # todo_id 由 master_agent._create_sub_agent_callback 自动注入，无需手动塞。
                    try:
                        self.event_callback("sub_agent_step_count", {"step_number": step_info["step_number"]})
                    except Exception as e:
                        logger.error(f"[BidReviewAgent._emit_event] Failed to emit sub_agent_step_count: {e}")

                # Clean up
                del self._step_data[step]

            # Update heartbeat after each step to keep agent alive
            if self._task_id:
                try:
                    hb_task = asyncio.ensure_future(self._update_heartbeat())
                    hb_task.add_done_callback(lambda t: t.exception() if not t.cancelled() else None)
                except Exception as e:
                    import logging
                    (self._logger or logging.getLogger(__name__)).warning(
                        f"[BidReviewAgent._emit_event] Failed to schedule heartbeat update "
                        f"for task_id={self._task_id}: {e}",
                        exc_info=True,
                    )

            logger.debug(f"[BidReviewAgent._emit_event] step_complete for step {step}")

            # Duplicate action detection: check and inject warning if needed
            if captured_step_tool_calls:
                warning = self._check_duplicate_actions(captured_step_tool_calls)
                if warning:
                    self._duplicate_warning_count += 1
                    logger.warning(f"[BidReviewAgent] Duplicate action detected (warning #{self._duplicate_warning_count}): {warning[:80]}")
                    # Inject warning as a user message to guide the LLM
                    self.messages.append(Message(
                        role="user",
                        content=f"[系统提醒] {warning}",
                    ))

        elif event_type == "completed":
            # Agent completed - forward to callback
            if self.event_callback:
                try:
                    self.event_callback("completed", data)
                    logger.debug(f"[BidReviewAgent._emit_event] Forwarded completed event")
                except Exception as e:
                    logger.error(f"[BidReviewAgent._emit_event] Failed to emit completed: {e}")

    def _load_rule_doc(self) -> str:
        """Read the rule document full text for building system prompt.

        Returns:
            The full text content of the rule document.
        Raises:
            FileNotFoundError: If rule doc path does not exist.
        """
        from pathlib import Path
        path = Path(self.rule_doc_path)
        if not path.exists():
            raise FileNotFoundError(f"Rule doc not found: {self.rule_doc_path}")
        raw = path.read_bytes()
        try:
            return raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            # Windows deployments may receive legacy GBK/GB18030 rule files
            # from office tooling.  Keep the rule readable instead of failing
            # an otherwise valid task solely on the file's historical codec.
            try:
                return raw.decode("gb18030")
            except UnicodeDecodeError:
                return raw.decode("utf-8", errors="replace")

    def _parse_check_items(self, rule_doc_content: str) -> list[dict]:
        """Parse check items from rule document to extract names and suggested keywords.

        Args:
            rule_doc_content: Full text content of the rule document.

        Returns:
            List of dicts with keys: index, name, suggested_keywords
        """
        items = []
        # Accept variable hash counts (##, ####, #####) for compatibility with different rule file formats
        sections = re.split(r'(?=##+\s*检查项\d+)', rule_doc_content)

        for section in sections:
            if not section.strip():
                continue

            index_match = re.match(r'##+\s*检查项(\d+)', section)
            if not index_match:
                continue
            index = int(index_match.group(1))

            name_match = re.search(r'##+\s*检查项名称\s*\n\s*(.+)', section)
            name = name_match.group(1).strip() if name_match else f"检查项{index}"

            # Derive suggested search keywords from the name
            suggested_keywords = [name.replace("检查", "")]
            for kw in re.findall(r'[一-鿿]{2,}', name):
                if kw not in suggested_keywords:
                    suggested_keywords.append(kw)

            items.append({
                "index": index,
                "name": name,
                "suggested_keywords": suggested_keywords[:3],
            })

        return items

    def _build_system_prompt(self, rule_doc_content: str, experience_skills: list[dict] | None = None) -> str:
        """Build system prompt containing rule document content.

        Args:
            rule_doc_content: Full text content of the rule document.
            experience_skills: Optional list of experience skills to inject.

        Returns:
            System prompt string with rule content embedded.
        """
        inventory_parts = []
        tender_names = [name for name, _ in self.tender_docs]
        bid_names = [name for name, _ in self.bid_docs]
        inventory_parts.append(f"招标文件（共 {len(tender_names)} 份）：")
        for i, (name, path) in enumerate(self.tender_docs, 1):
            inventory_parts.append(f"  {i}. {name}{describe_for_inventory(name, path)}")
        inventory_parts.append(f"投标文件（共 {len(bid_names)} 份）：")
        for i, (name, path) in enumerate(self.bid_docs, 1):
            inventory_parts.append(f"  {i}. {name}{describe_for_inventory(name, path)}")
        doc_inventory = "\n".join(inventory_parts)

        image_dir_parts = []
        for name, path in self.tender_docs:
            img_dir = str(Path(path).parent)
            image_dir_parts.append(f"  招标书 \"{name}\" → {img_dir}/{{image_path}}")
        for name, path in self.bid_docs:
            img_dir = str(Path(path).parent)
            image_dir_parts.append(f"  投标书 \"{name}\" → {img_dir}/{{image_path}}")
        image_directory_map = "\n".join(image_dir_parts)

        experience_guidance = ""
        if experience_skills:
            experience_guidance = self._render_experience_guidance(experience_skills)

        return build_system_prompt_with_rule(
            rule_doc_content=rule_doc_content,
            doc_inventory=doc_inventory,
            image_directory_map=image_directory_map,
            experience_guidance=experience_guidance,
            seal_enabled=seal_required_for_rule_doc(self.rule_doc_path),
            task_has_e001=self.task_has_e001,
        )

    def _render_experience_guidance(self, skills: list[dict]) -> str:
        if not skills:
            return ""

        parts = [
            "> 以下经验来自历史审查案例，由系统自动提炼。",
            "> 请参考但不盲从——若与本次实际情况冲突，以本次为准。",
            "",
        ]
        for i, skill in enumerate(skills[:3], 1):
            form_hint = ""
            if skill.get("skill_form") == "hypothesis":
                form_hint = "（来自失败案例，谨慎参考）"
            parts.append(
                f"### 经验 {i}：{skill['name']}"
                f"（置信度 {skill['confidence']:.2f}，"
                f"成熟度 {skill['maturity_score']:.2f}）{form_hint}"
            )
            parts.append(skill.get("description", ""))
            content = skill.get("content", "")
            if len(content) > 150:
                last_period = content[:150].rfind("。")
                if last_period > 50:
                    content = content[: last_period + 1]
                else:
                    content = content[:150] + "..."
            parts.append(content)
            parts.append("")

        return "\n".join(parts)

    async def run_review(self) -> list[dict]:
        """Run the bid review process using rule file.

        This method:
        1. Loads the rule document
        2. Builds system prompt with rule content
        3. Calls base class run() (reuses Mini-Agent loop with event_callback)
        4. Post-processes to extract findings from md output file

        Returns:
            List of findings with requirement, bid content, compliance status, etc.
        """
        import logging
        import time
        logger = self._logger or logging.getLogger(__name__)
        logger.info(f"[BidReviewAgent.run_review] Starting, tender_docs={self.tender_docs}, bid_docs={self.bid_docs}, rule_doc={self.rule_doc_path}")

        try:
            # 1. Read rule file
            rule_doc_content = self._load_rule_doc()
            logger.info(f"[BidReviewAgent.run_review] Rule doc loaded, size={len(rule_doc_content)} chars")

            # 2. Retrieve experience skills (if enabled)
            experience_skills = None
            if get_settings().experience_injection_enabled:
                try:
                    from backend.experience.retriever import ExperienceRetriever
                    retriever = ExperienceRetriever()
                    group_id = Path(self.rule_doc_path).stem
                    experience_skills = await retriever.retrieve(
                        group_id=group_id,
                        query=rule_doc_content[:500],
                    )
                    if experience_skills:
                        logger.info(f"[BidReviewAgent.run_review] Injected {len(experience_skills)} experience skills")
                except Exception as e:
                    logger.warning(f"Experience retrieval failed: {e}")

            # 3. Build system prompt with experience
            system_prompt = self._build_system_prompt(rule_doc_content, experience_skills)
            self.system_prompt = system_prompt
            # Update system message in messages list
            self.messages[0] = Message(role="system", content=system_prompt)
            logger.info(f"[BidReviewAgent.run_review] System prompt built, size={len(system_prompt)} chars")

            # Log full system prompt (DEBUG: large content, needed only for deep debugging)
            logger.debug(f"[BidReviewAgent.run_review] === SYSTEM PROMPT START ===")
            logger.debug(f"\n{system_prompt}")
            logger.debug(f"[BidReviewAgent.run_review] === SYSTEM PROMPT END ===")

            # 3. Build task prompt with output md path
            # Include task_id + rule_stem to avoid collision:
            # - Parallel sub-agents in same task: different rule_stem
            # - Same project, different re-reviews: different task_id
            task_id = getattr(self, "_task_id", None) or int(time.time())
            rule_stem = Path(self.rule_doc_path).stem
            output_md_path = str(self.workspace_dir / f"review_{task_id}_{rule_stem}.md")
            self._output_md_path = output_md_path

            # Parse check items for explicit enumeration in task prompt
            check_items = self._parse_check_items(rule_doc_content)
            self._parsed_check_items = check_items  # 保存供后续写入数据库
            self._rule_doc_name = Path(self.rule_doc_path).name
            self._check_item_name = check_items[0]["name"] if check_items else None
            check_list_lines = []
            for item in check_items:
                keywords_hint = "、".join(item["suggested_keywords"][:2])
                check_list_lines.append(
                    f"  {item['index']}. {item['name']} — 搜索关键词: {keywords_hint}"
                )
            check_list_str = "\n".join(check_list_lines)
            total_items = len(check_items) if check_items else "所有"

            # Build document inventory listings (multi-document: list of (filename, path))
            def _fmt_doc_inventory(docs: list[tuple[str, str]] | None) -> str:
                if not docs:
                    return "  （无）"
                lines = []
                for fn, p in docs:
                    lines.append(f"  - {fn} → {p}")
                return "\n".join(lines)

            tender_inventory = _fmt_doc_inventory(self.tender_docs)
            bid_inventory = _fmt_doc_inventory(self.bid_docs)

            # 代码预检线索：程序扫描出来的定位线索（否决条款候选、缺单位的数值、勾稽不平的财务表……），
            # 让子代理逐条核实，而不是靠自己想关键词去搜（2026-12-05 用户反馈：招标文件 4.3.6 的
            # 分包书面说明要求，A009 用了 14 种关键词都没搜到）
            precheck_section = ""
            if self.prechecks:
                try:
                    from backend.services.review_prechecks import prechecks_for_rule, render_precheck_section
                    # 只带投给本规则大类的线索（各子代理拿到的是全量）
                    mine = prechecks_for_rule(self.prechecks, self.rule_doc_path)
                    precheck_section = render_precheck_section(mine)
                except Exception as e:  # noqa: BLE001 — 预检渲染失败只是少一段提示
                    logger.warning(f"[BidReviewAgent.run_review] render precheck section failed: {e}")
                    precheck_section = ""

            task = f"""请执行投标文件审查任务。

文档信息：
- 招标书（共 {len(self.tender_docs or [])} 份）：
{tender_inventory}
- 投标书（共 {len(self.bid_docs or [])} 份）：
{bid_inventory}
- 审查结果输出文件: {output_md_path}

共有 {total_items} 个检查项：
{check_list_str}

{precheck_section}{_TASK_EXEC_REQUIREMENTS}

所有 {total_items} 个检查项完成后，调用 write_file 将完整结果写入 {output_md_path}。

写入时每个检查项使用固定小节结构：`## 检查项N: 名称`，内含 `### 规则项`、`### 招标书要求`、`### 投标文件内容`、`### 不符合项说明`、{_SEVERITY_FIELD_RULE}；对每个不符合项还必须追加两个小节：
- `### 页码`：该问题在投标文件中的页码（纯数字；正文引用格式如"第 X 页"时填 X；确实无法定位时填"未知"）
- `### 整改建议`：一句话可执行的修改建议（如"在投标函落款处补盖投标人公章"）

{_OBSERVATION_SECTION_RULE}

⚠️ 重要约束：
- 禁止使用 read_file 读取招标书或投标书（必须使用 search_tender_doc）
- 禁止在一次工具调用中尝试完成多个检查项
- 必须逐项检查，每个检查项至少调用 search_tender_doc 两次
- 必须使用 write_file 写入最终结果
- 图片分析优先使用 understand_image，understand_image 失败时再用 get_image_ocr
- understand_image 的 prompt 中禁止使用"身份证""身份证号码""姓名""护照号码"等敏感词，使用"证件""证件编号""人员名称"等替代
- 如 understand_image 报错（如 1026 敏感内容），回退使用 get_image_ocr 继续审查"""
            self.add_user_message(task)
            logger.info(f"[BidReviewAgent.run_review] Task prompt added, output_md_path={output_md_path}")

            # Log full task prompt (DEBUG: large content, needed only for deep debugging)
            logger.debug(f"[BidReviewAgent.run_review] === TASK PROMPT START ===")
            logger.debug(f"\n{task}")
            logger.debug(f"[BidReviewAgent.run_review] === TASK PROMPT END ===")

            # Create cancel event if not provided
            if self.cancel_event is None:
                self.cancel_event = asyncio.Event()
            elif self.cancel_event.is_set():
                # Cancel event is shared across sub-agents — if already set,
                # propagation from another sub-agent is in progress. Keep it
                # set so this agent also stops immediately.
                logger.warning("[BidReviewAgent.run_review] cancel_event already set, will stop immediately")

            # Start heartbeat monitor as background task
            heartbeat_monitor = asyncio.create_task(
                self._heartbeat_monitor_loop()
            )

            try:
                # 4. Call base class run() - reuses Mini-Agent loop with event_callback
                run_result = await self.run(cancel_event=self.cancel_event)
                logger.info(f"[BidReviewAgent.run_review] Agent.run() completed, result_preview={str(run_result)[:200] if run_result else 'None'}")

                # Check run result for error/cancellation/max-steps conditions
                is_normal = True
                if run_result is None:
                    logger.error("[BidReviewAgent.run_review] Agent.run() returned None")
                    is_normal = False
                elif run_result.startswith("LLM call failed"):
                    logger.error(f"[BidReviewAgent.run_review] {run_result}")
                    is_normal = False
                elif run_result == "Task cancelled by user.":
                    logger.warning("[BidReviewAgent.run_review] Agent execution was cancelled by user")
                    is_normal = False
                elif run_result.startswith("Task couldn't be completed"):
                    logger.warning(f"[BidReviewAgent.run_review] {run_result}")
                    self._max_steps_exceeded = True
                    is_normal = False
            finally:
                heartbeat_monitor.cancel()
                try:
                    await heartbeat_monitor
                except asyncio.CancelledError:
                    pass

                # Write interaction log even if heartbeat monitor was cancelled
                self._write_interaction_log()

            # Log full message history (DEBUG: largest per-run volume source —
            # 5KB content + 2KB thinking preview per message. Needed only for
            # deep debugging; full content also preserved in sub_agent_*.log
            # and the interaction JSON log.)
            logger.debug(f"[BidReviewAgent.run_review] === FULL MESSAGE HISTORY START ===")
            for i, msg in enumerate(self.messages):
                msg_header = f"[Message {i}] role={msg.role}"
                if msg.thinking:
                    msg_header += f", thinking_length={len(msg.thinking)}"
                if msg.tool_calls:
                    msg_header += f", tool_calls={[tc.function.name for tc in msg.tool_calls]}"
                if msg.tool_call_id:
                    msg_header += f", tool_call_id={msg.tool_call_id}"
                logger.debug(f"[BidReviewAgent.run_review] {msg_header}")
                if msg.content:
                    content_preview = msg.content[:5000] + "..." if len(msg.content) > 5000 else msg.content
                    logger.debug(f"[BidReviewAgent.run_review] [Message {i}] content:\n{content_preview}")
                if msg.thinking:
                    thinking_preview = msg.thinking[:2000] + "..." if len(msg.thinking) > 2000 else msg.thinking
                    logger.debug(f"[BidReviewAgent.run_review] [Message {i}] thinking:\n{thinking_preview}")
            logger.debug(f"[BidReviewAgent.run_review] === FULL MESSAGE HISTORY END ===")

            # 5. Post-process: extract findings from md file
            # Log whether WriteTool was ever called (diagnostic)
            write_tool_called = any(
                tc.function.name == "write_file"
                for msg in self.messages
                if msg.role == "assistant" and msg.tool_calls
                for tc in msg.tool_calls
            )
            if not write_tool_called:
                logger.error("[BidReviewAgent.run_review] CRITICAL: WriteTool was NEVER called during the entire execution")

            # Skip post_process for non-recoverable failures (LLM error, cancellation)
            if not is_normal:
                logger.warning("[BidReviewAgent.run_review] Agent did not complete normally, skipping _post_process, trying fallback extraction")
                findings = self._extract_findings_from_messages()
                findings = self._enrich_findings(findings)
                logger.info(f"[BidReviewAgent.run_review] Fallback extraction returned {len(findings)} findings")
                return findings

            # Normal or max-steps: try post_process first.
            # The task prompt asks the LLM to write the report to output_md_path,
            # but it occasionally mistypes the long CJK filename (2026-11-16 prod
            # incident: ..._A002 ....md written as ..._A02 ....md — findings were
            # still recovered from messages, yet todo.result.report_path kept
            # pointing at the missing intended file and the results page 404'd
            # with「无法加载报告内容」). Adopt the actually-written sibling file
            # when its header identifies our rule doc.
            if not Path(output_md_path).exists():
                recovered = self._recover_misnamed_report(output_md_path)
                if recovered:
                    logger.warning(
                        f"[BidReviewAgent.run_review] Expected report missing, "
                        f"adopting misnamed sibling: {recovered}"
                    )
                    output_md_path = recovered
                    self._output_md_path = recovered  # persisted to DB as report_path
            findings = await self._post_process(output_md_path)
            logger.info(f"[BidReviewAgent.run_review] Post-processing completed, found {len(findings)} findings")

            # Fallback: if post_process returned no substantive finding, try extracting from message history.
            # （「其他观察」明细不算：只有观察、没有检查项明细时照旧走兜底）
            # IMPORTANT: distinguish "LLM explicitly judged all-compliant" (the LLM
            # extraction step returned a well-formed empty list) from "extraction
            # genuinely failed". In the former case we must NOT fall back to keyword
            # scanning, which fabricates false non-compliant findings from neutral
            # words that compliant verdicts routinely contain (e.g. D002's required
            # "损失分值 0 分 / 无缺失资质" output). See _extract_keyword_findings.
            substantive = [f for f in findings if f.get("check_item_name") != OBSERVATION_CHECK_ITEM]
            if not substantive:
                if self._llm_extract_all_compliant:
                    logger.info("[BidReviewAgent.run_review] _post_process empty but LLM already judged all-compliant, skipping keyword fallback")
                    return self._enrich_findings(findings)
                logger.warning("[BidReviewAgent.run_review] _post_process returned empty, trying _extract_findings_from_messages")
                findings = self._extract_findings_from_messages() + findings
                logger.info(f"[BidReviewAgent.run_review] Fallback extraction returned {len(findings)} findings")

            return self._enrich_findings(findings)

        except Exception as e:
            logger.exception(f"[BidReviewAgent.run_review] Exception: {e}")
            self._write_interaction_log()
            return []

    def _enrich_findings(self, findings: list[dict]) -> list[dict]:
        for f in findings:
            if "rule_doc_name" not in f:
                f["rule_doc_name"] = getattr(self, "_rule_doc_name", None)
            if "check_item_name" not in f:
                f["check_item_name"] = getattr(self, "_check_item_name", None)
        return findings

    def _extract_findings_from_messages(self) -> list[dict]:
        """Extract structured findings from agent message history.

        Returns:
            List of structured findings if found, empty list otherwise.
        """
        # Phase 1: Try JSON extraction from message content
        findings = self._extract_json_findings()
        if findings:
            return findings

        # Phase 2: Keyword-based fallback extraction for non-JSON analysis text
        return self._extract_keyword_findings()

    def _extract_json_findings(self) -> list[dict]:
        """Extract findings from JSON-formatted content in agent messages."""
        findings = []
        requirement_counter = 1

        for msg in reversed(self.messages):
            if msg.role == "assistant" and msg.content:
                # Try to parse JSON array from content.
                # Use isinstance alone (not `parsed and isinstance`) so an empty
                # array "[]" is recognized as "no findings here" rather than
                # skipped due to bool([]) == False.
                parsed = self._try_parse_json(msg.content)
                if isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, dict) and "requirement_key" in item:
                            normalized = self._normalize_finding(item, requirement_counter)
                            if normalized:
                                findings.append(normalized)
                                requirement_counter += 1
                # Also check for single JSON object
                elif isinstance(parsed, dict) and "requirement_key" in parsed:
                    normalized = self._normalize_finding(parsed, requirement_counter)
                    if normalized:
                        findings.append(normalized)
                        requirement_counter += 1

        return findings

    # Keywords indicating non-compliance in Chinese review analysis text.
    # Only "strong-signal" phrases that almost never appear in a compliant verdict
    # are kept here for the fallback scanner. Neutral words with heavy compliant
    # use (缺失/缺少/不一致/未体现/未说明/未明确) were removed because rules like
    # D002 *require* the agent to emit "损失分值 0 分 / 无缺失资质" even when fully
    # compliant — those words then got misread as non-compliance (false risk items).
    _NON_COMPLIANCE_KEYWORDS = [
        "不通过", "不符合", "不合规", "存在问题",
        "不满足", "未满足", "没有找到", "未找到",
    ]

    # Phrases that, when co-occurring with a non-compliance keyword in the same
    # context block, indicate the keyword is actually being used in a *compliant*
    # / negated sense and must NOT be flagged. Examples these defeat:
    #   "损失分值：0 分（无缺失资质）"  -> 命中"缺失"，但同句有"无缺失"+"0 分"
    #   "未发现问题"                   -> 命中"未"，但同句有"未发现"
    #   "证书均已提供，无不一致"        -> 命中"不一致"，但同句有"无不一致"+"均已"
    # DESIGN RULES (important — a naive substring match backfires easily):
    #   1. Do NOT include bare single chars like "无" or "未" — they appear inside
    #      unrelated words (无法/无关/无效/未知) and suppress genuine findings.
    #      Instead use the "无 + negative noun" combinations that only occur when
    #      the agent is asserting the negative thing is absent (compliant).
    #   2. Do NOT include 符合/满足/一致 alone — they are substrings of the very
    #      non-compliance keywords we scan (不符合/不满足/不一致).
    #   3. Prefer multi-char phrases; only zero/total/absence signals qualify,
    #      since those are unambiguous on the compliant side.
    _COMPLIANCE_NEGATION_PHRASES = (
        # "无 + 负面名词"：合规断言（负面情况不存在）
        "无缺失", "无扣分", "无问题", "无不符", "无不一致",
        "无遗漏", "无缺失项", "无损失", "无不合规",
        # 明确的零值
        "0 分", "0分", "零分", "损失 0", "损失0",
        # 总体通过断言
        "均已", "全部", "齐全", "全部满足", "全部通过", "全部合规",
        "未发现", "未检测到", "不存在",
    )

    def _extract_keyword_findings(self) -> list[dict]:
        """Fallback: extract findings from natural-language analysis text.

        Scans assistant messages for non-compliance indicators and constructs
        semi-structured findings from surrounding context.
        """
        findings = []
        requirement_counter = 1
        seen_contexts: set[str] = set()

        for msg in reversed(self.messages):
            if msg.role != "assistant" or not msg.content:
                continue

            content = msg.content
            # Skip if content looks like JSON (already handled by _extract_json_findings)
            stripped = content.strip()
            if stripped.startswith("{") or stripped.startswith("["):
                continue

            # Search for non-compliance patterns in the text
            for keyword in self._NON_COMPLIANCE_KEYWORDS:
                idx = content.find(keyword)
                if idx < 0:
                    continue

                # Extract the context block around the keyword. Previously this
                # used a hard 200-char window (idx-80 .. idx+len+120), which
                # truncated the explanation mid-sentence (e.g. "有效期至...
                # 2027-09-" cut off mid-date) and made the finding unreadable
                # on the results page. Expand to the surrounding paragraph
                # (delimited by blank lines) so the explanation stays coherent,
                # with a sane upper bound.
                context = self._extract_context_block(content, idx, len(keyword))

                # Negation/compliance guard: if the surrounding sentence reads as
                # a compliant verdict (e.g. "无缺失资质", "损失 0 分", "均已提供，
                # 无不一致"), the keyword hit is a false positive and must be
                # skipped. This is the primary defense against the fallback
                # fabricating risk items for fully-compliant D002-style summaries
                # that the rule *forces* the agent to emit.
                if any(neg in context for neg in self._COMPLIANCE_NEGATION_PHRASES):
                    continue

                # Deduplicate by context to avoid repeating the same finding
                if context in seen_contexts:
                    continue
                seen_contexts.add(context)

                # Try to identify the requirement being discussed
                requirement_content = self._extract_requirement_context(
                    content, idx
                )

                findings.append({
                    "requirement_key": f"req_{requirement_counter:03d}",
                    "requirement_content": requirement_content or context[:200],
                    "bid_content": None,
                    "is_compliant": False,
                    # Downgrade from "major" to "minor": keyword fallback is a
                    # low-confidence path (no LLM verdict), so it should not
                    # surface as a major risk. Frontend/PDF already display
                    # non-compliant findings regardless of severity.
                    "severity": "minor",
                    "location_page": None,
                    "location_line": None,
                    "suggestion": None,
                    "explanation": context,
                })
                requirement_counter += 1

        return findings

    def _extract_context_block(
        self, content: str, keyword_idx: int, keyword_len: int,
        max_chars: int = 2000,
    ) -> str:
        """Extract the paragraph surrounding a keyword match.

        Expands from the keyword to the nearest blank-line paragraph boundaries
        (``\\n\\n``) so the returned context reads as a coherent unit instead of
        being sliced mid-sentence. Falls back to a symmetric window when no
        paragraph boundary is found. Capped at ``max_chars`` to keep findings
        readable and bounded.

        Args:
            content: Full message text.
            keyword_idx: Start index of the matched keyword.
            keyword_len: Length of the matched keyword.
            max_chars: Upper bound on the returned context length.

        Returns:
            Stripped context string.
        """
        match_end = keyword_idx + keyword_len

        # Expand backwards to the nearest paragraph break (or start of content)
        start = content.rfind("\n\n", 0, keyword_idx)
        start = 0 if start < 0 else start + 2

        # Expand forwards to the nearest paragraph break (or end of content)
        end = content.find("\n\n", match_end)
        end = len(content) if end < 0 else end

        block = content[start:end].strip()

        # Enforce the upper bound without slicing mid-word when the paragraph
        # is very long: keep the keyword visible by centering the window on it.
        if len(block) > max_chars:
            rel_idx = keyword_idx - start
            half = max_chars // 2
            ws = max(0, rel_idx - half)
            we = min(len(block), ws + max_chars)
            block = block[ws:we].strip()

        return block

    def _extract_requirement_context(self, content: str, keyword_idx: int) -> str:
        """Extract the requirement description preceding a keyword match."""
        # Look backwards from the keyword for a numbered item or section indicator
        prefix = content[:keyword_idx]

        # Try to find patterns like "1.", "2.", "检查项X:", "要求X:"
        patterns = [
            r'(?:^|\n)\s*(?:\d+[\.\、\)]|检查项|要求|第\d+条)\s*[^\n]{10,200}',
        ]
        for pattern in patterns:
            matches = re.findall(pattern, prefix)
            if matches:
                return matches[-1].strip()

        # Fallback: return the sentence containing or before the keyword
        sentences = re.split(r'[。；\n]', prefix)
        if sentences:
            return sentences[-1].strip()[:300]

        return prefix[-300:] if len(prefix) > 300 else prefix

    def _normalize_finding(self, item: dict, counter: int) -> Optional[dict]:
        """Normalize a finding to match ReviewResult model.

        Args:
            item: Raw finding dict from agent
            counter: Requirement counter for generating keys

        Returns:
            Normalized finding dict matching ReviewResult schema, or None if invalid.
        """
        # Validate required fields - if requirement_content is missing or empty,
        # this is likely a malformed JSON fragment (e.g., just {"explanation": "..."})
        requirement_content = item.get("requirement_content") or item.get("requirement")
        if not requirement_content:
            return None

        # Reject JSON fragments masquerading as requirement_content
        # A proper requirement is natural language text, not a JSON field declaration
        # Examples of malformed content:
        #   '"explanation": "..."'
        #   '"requirement": "..."'
        #   '{"explanation": "...", ...}'
        requirement_str = str(requirement_content).strip()
        if (
            # Starts with " followed by a JSON field name pattern
            (requirement_str.startswith('"') and '":' in requirement_str) or
            # Looks like a JSON object (starts with { and contains JSON fields)
            (requirement_str.startswith('{') and '"' in requirement_str and ':' in requirement_str)
        ):
            return None

        # Reject table headers and pipe-delimited content (e.g., "要求 | 符合状态 | 严重程度")
        # Table headers typically have multiple | delimiters with short values
        if '|' in requirement_str:
            # Count pipe characters - table headers usually have 2+ pipes
            pipe_count = requirement_str.count('|')
            if pipe_count >= 2:
                return None
            # Also reject if it's primarily pipe-delimited structure
            parts = requirement_str.split('|')
            if len(parts) >= 3 and all(len(p.strip()) < 20 for p in parts):
                return None

        # Reject if requirement looks like a table separator line (dashes, equals, etc.)
        if re.match(r'^[-=]{3,}$', requirement_str):
            return None

        # Validate that this looks like a finding, not a random JSON object
        # A proper finding should have either is_compliant or severity
        if "is_compliant" not in item and "severity" not in item:
            # Check if it has at least some finding-related fields
            if not any(key in item for key in ["bid_content", "explanation", "suggestion", "location_page", "location_line"]):
                return None

        # Determine severity with validation
        is_compliant = item.get("is_compliant", True)
        severity = item.get("severity")

        if not is_compliant and not severity:
            # Non-compliant but missing severity - default to "major"
            severity = "major"
        elif not is_compliant and severity:
            # Validate severity against requirement type
            requirement_str = str(requirement_content).lower()
            # Check for optional requirement language
            is_optional_req = any(kw in requirement_str for kw in ["可", "可选", "可给予补充", "可以"])
            # Check for mandatory requirement language
            is_mandatory_req = any(kw in requirement_str for kw in ["必须", "应当", "以", "为准", "强制", "严禁", "不得"])

            if is_optional_req and not is_mandatory_req:
                # Optional requirement should be minor if not provided
                if severity not in ["minor"]:
                    # Override to minor for optional requirements
                    severity = "minor"

        normalized = {
            "requirement_key": item.get("requirement_key") or f"req_{counter:03d}",
            "requirement_content": requirement_content,
            "bid_content": item.get("bid_content"),
            "is_compliant": is_compliant,
            "severity": severity if not is_compliant else None,
            "location_page": item.get("location_page"),
            "location_line": item.get("location_line"),
            "suggestion": item.get("suggestion"),
            "explanation": item.get("explanation", ""),
        }
        # 透传 LLM 标注的检查项名称；仅非空时写入——_enrich_findings 用
        # 「键不存在」判定兜底，写 None 会挡住兜底值导致检查项归位丢失。
        if item.get("check_item_name"):
            normalized["check_item_name"] = item.get("check_item_name")
        return normalized

    def _try_parse_json(self, content: str) -> Optional[list | dict]:
        """Try to parse JSON from content string.

        Args:
            content: Raw content string

        Returns:
            Parsed JSON object/array or None if parsing fails.
        """
        if not content:
            return None

        # Try direct parse
        try:
            return json.loads(content.strip())
        except json.JSONDecodeError:
            pass

        # Try to extract JSON from markdown code blocks (```json ... ``` or ``` ... ```)
        # Pattern matches fenced code blocks with optional json/lang specifier
        json_code_block_match = re.search(
            r'```(?:json)?\s*\n?(.*?)\n?```',
            content,
            re.DOTALL | re.IGNORECASE
        )
        if json_code_block_match:
            json_str = json_code_block_match.group(1).strip()
            try:
                return json.loads(json_str)
            except json.JSONDecodeError:
                pass

        # Try to extract JSON array from content (handles multi-line arrays)
        # Look for [...] ) pattern with balanced brackets
        json_array_match = re.search(r'\[\s*\{.*\}\s*\]', content, re.DOTALL)
        if json_array_match:
            try:
                return json.loads(json_array_match.group(0))
            except json.JSONDecodeError:
                pass

        # Try to extract JSON object (handles multi-line objects)
        json_obj_match = re.search(r'\{[^{}]*"[^"]+"\s*:[^{}]*\}', content, re.DOTALL)
        if json_obj_match:
            try:
                return json.loads(json_obj_match.group(0))
            except json.JSONDecodeError:
                pass

        return None

    def _parse_findings_from_text(self, text: str) -> list[dict]:
        """Parse findings from unstructured text.

        Args:
            text: Agent output text

        Returns:
            List of structured findings parsed from text.
        """
        findings = []
        requirement_counter = 1

        # Check for common patterns indicating no issues found
        if any(phrase in text.lower() for phrase in ["完全符合", "全部符合", "无不符合项", "符合所有要求"]):
            return [{
                "requirement_key": "review_pass",
                "requirement_content": "投标文件审查通过",
                "bid_content": None,
                "is_compliant": True,
                "severity": None,
                "location_page": None,
                "location_line": None,
                "suggestion": None,
                "explanation": "投标文件符合招标所有要求",
            }]

        # Try to extract structured findings from text patterns

        # Pattern 1: Look for numbered items like "1. 要求: xxx" or "1. xxx"
        numbered_items = re.findall(
            r'(?:^|\n)\s*(?:\d+[.、)]\s*)(.+(?:\n(?!\s*(?:\d+[.、)]\s*)[^　\s]).*)*)',
            text,
            re.MULTILINE
        )

        # Pattern 2: Look for lines with compliance keywords
        compliance_lines = []
        for line in text.split('\n'):
            line_lower = line.lower().strip()
            if any(kw in line_lower for kw in ['符合', '不合规', '不满足', '违规', '缺失', '缺少', '未提供']):
                compliance_lines.append(line.strip())

        # Pattern 3: Extract JSON objects - improved to handle nested braces
        # First try to find complete JSON arrays or objects
        json_array_match = re.search(r'\[\s*\{.*\}\s*\]', text, re.DOTALL)
        if json_array_match:
            try:
                parsed = json.loads(json_array_match.group(0))
                if isinstance(parsed, list):
                    for item in parsed:
                        if isinstance(item, dict):
                            normalized = self._normalize_finding(item, requirement_counter)
                            if normalized:
                                findings.append(normalized)
                                requirement_counter += 1
            except json.JSONDecodeError:
                pass

        # Also look for individual JSON objects with proper structure
        # Match { "key": "value", ... } patterns that have multiple fields
        json_object_pattern = r'\{[^{}]*(?:\{[^{}]*\}[^{}]*)*\}'
        for json_str in re.findall(json_object_pattern, text):
            try:
                parsed = json.loads(json_str)
                if isinstance(parsed, dict) and len(parsed) >= 3:
                    normalized = self._normalize_finding(parsed, requirement_counter)
                    if normalized:
                        findings.append(normalized)
                        requirement_counter += 1
            except json.JSONDecodeError:
                continue

        # Pattern 4: Look for severity patterns like "严重程度: critical" or "severity: major"
        severity_patterns = re.findall(
            r'(?:严重程度|severity|级别)\s*[:：]\s*(critical|major|minor|严重|一般|轻微)',
            text,
            re.IGNORECASE
        )

        # Pattern 5: Extract requirement-bid pairs
        requirement_bid_pattern = re.findall(
            r'(?:要求|需求|requirement)[:：]?\s*["\']?([^"\'\n]+)["\']?[^"]*(?:投标|bid|应标)[:：]?\s*["\']?([^"\'\n]+)["\']?',
            text,
            re.IGNORECASE | re.DOTALL
        )

        for req, bid in requirement_bid_pattern:
            findings.append({
                "requirement_key": f"req_{requirement_counter:03d}",
                "requirement_content": req.strip(),
                "bid_content": bid.strip() if bid else None,
                "is_compliant": False,
                "severity": "minor",
                "location_page": None,
                "location_line": None,
                "suggestion": None,
                "explanation": f"发现不符合项：要求 {req.strip()}",
            })
            requirement_counter += 1

        # Pattern 6: Look for "is_compliant" or "compliant" patterns
        compliant_pattern = re.findall(
            r'(?:is_compliant|compliant|合规状态)\s*[:＝=]\s*(true|false|是|否|符合|不合规)',
            text,
            re.IGNORECASE
        )

        # Pattern 7: Try to extract lines that look like finding descriptions
        # Look for lines containing both requirement-like and compliance-like content
        for line in text.split('\n'):
            line = line.strip()
            if not line or len(line) < 10:
                continue

            # Check if line contains a requirement indicator and compliance indicator
            has_requirement = any(kw in line.lower() for kw in ['要求', '需求', '规格', '标准', '规定', '需要', '必须'])
            has_compliance = any(kw in line.lower() for kw in ['符合', '不合规', '不满足', '缺失', '违规', '缺少', '未提供', '通过'])

            if has_requirement or len(compliance_lines) > 0:
                # This looks like a finding line
                is_compliant = not any(kw in line.lower() for kw in ['不合规', '不满足', '缺失', '违规', '缺少', '未提供'])
                severity = self._infer_severity(line)

                findings.append({
                    "requirement_key": f"req_{requirement_counter:03d}",
                    "requirement_content": line[:200] if len(line) > 200 else line,
                    "bid_content": None,
                    "is_compliant": is_compliant,
                    "severity": severity if not is_compliant else None,
                    "location_page": None,
                    "location_line": None,
                    "suggestion": None,
                    "explanation": line,
                })
                requirement_counter += 1

        # Deduplicate findings by content
        seen_content = set()
        unique_findings = []
        for f in findings:
            content_key = f.get("requirement_content", "")[:50]
            if content_key not in seen_content:
                seen_content.add(content_key)
                unique_findings.append(f)

        # If we found structured findings, return them
        if unique_findings:
            return unique_findings[:20]  # Limit to 20 findings

        # Fallback: return full text as summary
        return [{
            "requirement_key": "review_summary",
            "requirement_content": "投标文件审查结果汇总",
            "bid_content": None,
            "is_compliant": True,
            "severity": "minor",
            "location_page": None,
            "location_line": None,
            "suggestion": None,
            "explanation": text[:2000] if len(text) > 2000 else text,
        }]

    def _infer_severity(self, text: str) -> Optional[str]:
        """Infer severity from text content.

        Args:
            text: Text to analyze

        Returns:
            Severity level string or None.
        """
        text_lower = text.lower()

        # Critical indicators
        critical_keywords = ['严重', '关键', '致命', '重大', 'critical', 'fatal']
        if any(kw in text_lower for kw in critical_keywords):
            return "critical"

        # Major indicators
        major_keywords = ['重要', '较大', '主要', 'major', 'important', 'significant']
        if any(kw in text_lower for kw in major_keywords):
            return "major"

        # Minor indicators
        minor_keywords = ['轻微', '一般', '较小', '次要', 'minor', 'small', 'slight']
        if any(kw in text_lower for kw in minor_keywords):
            return "minor"

        return "minor"  # Default to minor

    async def decide_merge(
        self,
        new_finding: dict,
        existing_findings: list[dict],
    ) -> str:
        """调用 LLM 进行合并决策。

        Args:
            new_finding: 新发现的完整信息
            existing_findings: 现有发现列表

        Returns:
            LLM 自然语言决策结果
        """
        tool = MergeDeciderTool()
        result = await tool.execute(new_finding, existing_findings)

        if not result.success:
            raise RuntimeError(f"Merge decider failed: {result.error}")

        return result.content

    async def close(self):
        """Close MCP connections and cleanup resources.

        Only calls cleanup_mcp_connections() when _owns_mcp_cleanup is True.
        Sub-agents set this to False to avoid killing shared MCP connections
        of other concurrently running sub-agents.
        """
        if self._owns_mcp_cleanup:
            await cleanup_mcp_connections()

    async def _call_llm_with_retry(
        self,
        messages: list,
        max_retries: int = 3,
    ) -> Any:
        """Call LLM with retry mechanism.

        Args:
            messages: LLM messages
            max_retries: Maximum retry attempts (default 3)

        Returns:
            LLM response

        Raises:
            Exception: If all retries fail
        """
        import logging
        logger = self._logger or logging.getLogger(__name__)
        last_exception = None

        for attempt in range(1, max_retries + 1):
            try:
                logger.info(f"[BidReviewAgent] LLM attempt {attempt}/{max_retries}")
                async with asyncio.timeout(300.0):
                    response = await self.llm_client.generate(messages=messages)
                logger.info(f"[BidReviewAgent] LLM attempt {attempt} succeeded")
                return response
            except Exception as e:
                last_exception = e
                logger.warning(f"[BidReviewAgent] LLM attempt {attempt} failed: {e}")
                if attempt < max_retries:
                    await asyncio.sleep(1)

        # All retries failed
        logger.error(f"[BidReviewAgent] All {max_retries} LLM attempts failed")
        raise last_exception

    def _recover_misnamed_report(self, expected_path: str) -> Optional[str]:
        """Find the actually-written report when the LLM mistyped the filename.

        The LLM transcribes the long CJK output path itself when calling
        write_file and sometimes drops/duplicates a character (filename only —
        the report body header still names the correct rule doc). Match same
        review_{task_id}_ prefix siblings in the same workspace dir whose head
        contains our rule stem; multiple hits → newest mtime (later write wins).

        Returns the adopted path, or None when nothing matches (caller keeps
        the intended path and falls back to message extraction as before).
        """
        import logging
        logger = self._logger or logging.getLogger(__name__)

        expected = Path(expected_path)
        rule_stem = Path(self.rule_doc_path).stem
        suffix = f"_{rule_stem}.md"
        if not expected.name.endswith(suffix):
            return None
        task_prefix = expected.name[: len(expected.name) - len(suffix)] + "_"

        candidates: list[tuple[float, str]] = []
        try:
            siblings = list(expected.parent.iterdir())
        except OSError:
            return None
        for cand in siblings:
            if cand == expected or not cand.name.startswith(task_prefix) or not cand.is_file():
                continue
            try:
                head = cand.read_text(encoding="utf-8")[:300]
            except (OSError, UnicodeDecodeError):
                continue
            if rule_stem in head:
                candidates.append((cand.stat().st_mtime, str(cand)))
        if not candidates:
            logger.warning(
                f"[BidReviewAgent._recover_misnamed_report] No recoverable sibling "
                f"for missing report: {expected_path}"
            )
            return None
        candidates.sort()
        return candidates[-1][1]

    async def _post_process(self, md_path: str) -> list[dict]:
        """Post-process md file to extract structured findings.

        Args:
            md_path: Path to the markdown output file.

        Returns:
            List of structured findings.
        """
        import logging
        from pathlib import Path
        logger = self._logger or logging.getLogger(__name__)

        # Try to read the md file
        md_file = Path(md_path)
        if not md_file.exists():
            logger.warning(f"[BidReviewAgent._post_process] MD file not found: {md_path}")
            return []

        md_content = md_file.read_text(encoding="utf-8")
        logger.info(f"[BidReviewAgent._post_process] MD file read, size={len(md_content)} chars")

        # Try rule-based parsing first. 「其他观察」明细不算数：只有观察、没有检查项明细（合规明细也算）
        # 说明小节写得不规范，检查项部分还得走 LLM 抽取
        findings = self._parse_md_findings(md_content) or []
        substantive = [f for f in findings if f.get("check_item_name") != OBSERVATION_CHECK_ITEM]
        if substantive:
            logger.info(f"[BidReviewAgent._post_process] Rule-based parsing succeeded, found {len(findings)} findings")
            return findings

        # Fallback to LLM extraction. 「其他观察」小节先摘掉：它不是不符合项，不能被 LLM 抽取
        # 或后面的关键词兜底捞成问题（观察单独解析，等级固定 minor）
        md_for_extraction = strip_observation_section(md_content)
        observations = parse_observation_items(extract_observation_section(md_content))[:OBSERVATION_MAX_ITEMS]
        logger.info("[BidReviewAgent._post_process] Rule-based parsing failed, falling back to LLM extraction")
        findings = await self._llm_extract_findings(md_for_extraction)
        logger.info(f"[BidReviewAgent._post_process] LLM extraction completed, found {len(findings)} findings")
        for i, obs in enumerate(observations, 1):
            findings.append({
                "requirement_key": f"obs_{i:03d}",
                "requirement_content": _OBSERVATION_BASIS,
                "bid_content": obs["location"] or None,
                "is_compliant": False,
                "severity": "minor",
                "location_page": parse_page_number(obs["location"]),
                "location_line": None,
                "suggestion": obs["suggestion"] or "请结合招标文件要求人工核对",
                "explanation": obs["title"] if obs["detail"] == obs["title"] else f"{obs['title']}\n{obs['detail']}",
                "check_item_name": OBSERVATION_CHECK_ITEM,
            })
        return findings

    def _parse_md_findings(self, md_content: str) -> Optional[list[dict]]:
        """Parse findings from md content using rule-based approach.

        Args:
            md_content: Markdown content string.

        Returns:
            List of findings if parsing succeeds, None otherwise.
        """
        import logging
        logger = self._logger or logging.getLogger(__name__)

        findings = []
        requirement_counter = 1

        # 小节切分 / 字段提取 / 页码解析都在 utils/review_report_md.py（与汇总层共用）
        for section in split_check_item_sections(md_content):
            # Extract fields from section
            rule_desc = self._extract_field(section.text, '规则项')
            tender_req = self._extract_field(section.text, '招标书要求')
            bid_content = self._extract_field(section.text, '投标文件内容')
            explanation = self._extract_field(section.text, '不符合项说明')
            severity = self._extract_severity_from_section(section.text)
            # Optional sections introduced for finding anchoring; absent in
            # legacy reports → stay None (fields are nullable).
            # 页码取"第一个有页码的行的首个页码"。旧实现取页码段第一个数字，而报告
            # 常写 `- 不符合项1：12`，取到的是条目序号 1（未知页码也被存成数字）。
            page_text = self._extract_field(section.text, '页码')
            suggestion = self._extract_field(
                section.text, '整改建议'
            ) or self._extract_field(section.text, '建议')
            location_page = parse_page_number(page_text)

            if tender_req:
                finding = {
                    "requirement_key": f"req_{requirement_counter:03d}",
                    "requirement_content": tender_req,
                    "bid_content": bid_content,
                    "is_compliant": severity is None,  # If no severity, it's compliant
                    "severity": severity,
                    "location_page": location_page,
                    "location_line": None,
                    "suggestion": suggestion,
                    "explanation": explanation or "",
                    # 按输出文档「## 检查项N: 名称」头部归位检查项；此前该值被丢弃，
                    # 全部落到 _enrich_findings 的第一个检查项兜底，总体报告按
                    # （规则×检查项）聚合时同规则多条问题会被并成一组、只留一条摘要。
                    "check_item_name": section.name,
                }
                findings.append(finding)
                requirement_counter += 1

        # 其他观察（非本规则范围）：不属于任何检查项，检查项名用固定名称。等级一律 minor——
        # 它是提示不是本规则的判定；汇总层据此不进风险条目、不按判定表定级（见 review_consolidation.common）。
        observations = parse_observation_items(extract_observation_section(md_content))
        if len(observations) > OBSERVATION_MAX_ITEMS:
            logger.info(
                "[BidReviewAgent._parse_md_findings] %d observations found, keeping first %d",
                len(observations), OBSERVATION_MAX_ITEMS,
            )
        for obs in observations[:OBSERVATION_MAX_ITEMS]:
            explanation = obs["title"] if obs["detail"] == obs["title"] else f"{obs['title']}\n{obs['detail']}"
            location_page = parse_page_number(obs["location"])
            findings.append({
                "requirement_key": f"req_{requirement_counter:03d}",
                "requirement_content": _OBSERVATION_BASIS,
                "bid_content": obs["location"] or None,
                "is_compliant": False,
                "severity": "minor",
                "location_page": location_page,
                "location_line": None,
                "suggestion": obs["suggestion"] or "请结合招标文件要求人工核对",
                "explanation": explanation,
                "check_item_name": OBSERVATION_CHECK_ITEM,
            })
            requirement_counter += 1

        if not findings:
            return None

        return findings

    def _extract_field(self, section: str, field_name: str) -> Optional[str]:
        """Extract a field value from a section.

        Args:
            section: Section content.
            field_name: Field name to extract.

        Returns:
            Field value or None if not found.
        """
        return _extract_md_field(section, field_name)

    def _extract_severity_from_section(self, section: str) -> Optional[str]:
        """Extract severity from section.

        解析在 utils/review_report_md.parse_section_severity（「无（不适用
        critical/major/minor）」这类写法不再被当成定级）。

        Args:
            section: Section content.

        Returns:
            Severity string or None if not found/compliant.
        """
        return parse_section_severity(section)

    async def _llm_extract_findings(self, md_content: str) -> list[dict]:
        """Extract findings using LLM.

        Args:
            md_content: Markdown content string.

        Returns:
            List of structured findings.
        """
        import logging
        logger = self._logger or logging.getLogger(__name__)

        extract_prompt = f"""你是一个结构化数据提取专家。请从以下投标文件审查结果的 Markdown 文档中提取所有不符合项，输出为 JSON 数组。

## 输出格式
[
  {{
    "requirement_key": "检查项编号",
    "requirement_content": "招标书要求",
    "bid_content": "投标文件内容",
    "is_compliant": false,
    "severity": "critical/major/minor",
    "location_page": 页码整数或null,
    "location_line": 行号整数或null,
    "suggestion": "整改建议或null",
    "explanation": "不符合项说明"
  }},
  ...
]

## Markdown 内容
{md_content}

## 要求
1. 只提取不符合项（is_compliant=false 的项）
2. severity 必须是 "critical"、"major" 或 "minor" 之一
3. location_page/location_line：从 Markdown 中的页码/位置信息提取（如"第 12 页"→ 12）；文档未提供则填 null，禁止编造
4. suggestion：从 Markdown 中的整改建议/建议小节提取；未提供则填 null，禁止编造
5. 如果所有检查都符合要求，返回空数组 []
6. 输出必须是有效的 JSON 数组"""

        try:
            response = await self.llm_client.generate(
                messages=[
                    Message(role="system", content="你是一个结构化数据提取专家。"),
                    Message(role="user", content=extract_prompt),
                ],
                tools=[],
            )

            if not response.content:
                # No content = extraction failure (LLM returned nothing); do NOT
                # mark all-compliant here — leave the door open for keyword fallback.
                return []

            # Try to parse JSON from response
            parsed = self._try_parse_json(response.content)
            # NOTE: use `isinstance(...)` alone, NOT `parsed and isinstance(...)`.
            # `bool([])` is False, so the old guard skipped the branch entirely
            # when the LLM deliberately returned an empty array (= "all compliant"),
            # which then fell through to the keyword fallback and produced phantom
            # risk items. This was the exact mechanism behind the D002 incident.
            if isinstance(parsed, list):
                findings = []
                for i, item in enumerate(parsed):
                    if isinstance(item, dict):
                        normalized = self._normalize_finding(item, i + 1)
                        if normalized:
                            findings.append(normalized)
                # The LLM successfully parsed its structured verdict. An empty list
                # here is a *deliberate* "all checks compliant" verdict, not a
                # failure to extract. Record it so run_review can skip the keyword
                # fallback, which would otherwise misread compliant phrasing such
                # as "无缺失资质" / "损失分值 0 分" as non-compliance.
                if not findings:
                    self._llm_extract_all_compliant = True
                    logger.info("[BidReviewAgent._llm_extract_findings] LLM returned empty list — all checks compliant, suppress keyword fallback")
                return findings

        except Exception as e:
            logger.exception(f"[BidReviewAgent._llm_extract_findings] LLM extraction failed: {e}")

        return []
