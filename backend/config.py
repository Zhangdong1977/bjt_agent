"""Configuration management for the bid review agent backend."""

from pathlib import Path
from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings."""

    model_config = SettingsConfigDict(
        env_file=Path(__file__).parent / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )

    # Application
    app_name: str = "Bid Review Agent"
    app_version: str = "1.0.0"
    debug: bool = False

    # API
    api_prefix: str = "/api"

    # Security
    secret_key: str = ""  # Must be set via environment variable
    algorithm: Literal["HS256", "HS512"] = "HS256"
    access_token_expire_minutes: int = 60 * 24  # 1 day
    refresh_token_expire_days: int = 7  # 7 days

    # 运营台用量同步：机器对机器鉴权（静态 API Key + 可选 IP 白名单）
    # 运营台与本端共享 usage_sync_api_key；运营台不使用用户 JWT。
    usage_sync_api_key: str = ""          # env: USAGE_SYNC_API_KEY，必填（运营台与本端共享）
    usage_sync_ip_allowlist: str = ""     # env: USAGE_SYNC_IP_ALLOWLIST，逗号分隔，可选

    # Operate platform integration. Must be set per environment; do not fall
    # back to production from dev/pre-release.
    operate_api_base_url: str = ""
    operate_api_timeout_seconds: float = 5.0

    # operate-two 充值桥接内部接口共享密钥（X-Internal-Token）。env: OPERATE_INTERNAL_TOKEN
    # 须与 operate-two application-*.yml 的 document.bocom.internalToken 同值；为空则真实支付路径不可用。
    operate_internal_token: str = ""

    # 充值套餐全部使用真实交行支付；以下配置只控制套餐可见性。
    billing_hidden_package_codes: str = ""   # env: BILLING_HIDDEN_PACKAGE_CODES，逗号分隔，prod="test"
    # 测试套餐（code="test"）显式开关。默认 False——fail-closed：即使漏配
    # BILLING_HIDDEN_PACKAGE_CODES，prod 也不会暴露 1 分钱测试套餐。dev 在 .env 设 true 开启。
    billing_test_package_enabled: bool = False  # env: BILLING_TEST_PACKAGE_ENABLED
    # A user may run only this many billable top-level tasks at once.  This is
    # separate from the sub-agent concurrency inside one task.
    # 2026-09-11 定为 3：=1 时结算异步窗口（秒级）内连发下一个任务必 409 扰人；
    # 悬挂回收由 reconcile 兜底（迁移 042 修复后最迟 ~7 分钟），3 足以限流。
    billing_max_active_tasks_per_user: int = 3
    # Terminal tasks whose worker disappeared are finalized by reconciliation
    # after this grace period, allowing late usage writes to land first.
    billing_orphan_finalize_grace_seconds: int = 300

    # AI编标（bid-wizard）功能开关：enabled / disabled / whitelist。默认 disabled——
    # 发版即暗启动，白名单表 bid_wizard_whitelist 配合 whitelist 模式放量（doc 20 §4.1）。
    # env: BID_WIZARD_ACCESS_MODE
    bid_wizard_access_mode: str = "disabled"
    # 素材索引任务的并发上限：素材常批量上传， authorize_billable_task_start 用它覆盖
    # 默认的 1，避免"传第二份素材被 409"（余额检查仍生效）。env: BID_WIZARD_INDEX_MAX_ACTIVE
    bid_wizard_index_max_active_tasks: int = 5
    # 素材池上限（份）与单份素材大小上限（MB）——对齐 documents 既有约束风格。
    bid_wizard_material_max_count: int = 200
    # 自动追问轮数上限：是否追问、问几轮由 AI 判断（返回空=结束），程序只封顶
    # （2026-09-11 反馈⑱）。manual「再次检查」不占此配额。env: BID_WIZARD_FOLLOWUP_MAX_ROUNDS
    bid_wizard_followup_max_rounds: int = 5
    # 未充值用户免费试用（2026-11-29 用户决策，services/bid_wizard_free_trial.py）：可用余额 ≤ 0 的
    # 用户每个自然日（北京时间）可免费跑的「解读 / 问卷 / 追问」同步微任务次数；有余额的用户不受
    # 此限、照常计费。生成大纲及之后仍须点数。设为 0 = 关闭免费试用（零余额用户回到一律 402）。
    # env: BID_WIZARD_FREE_TRIAL_DAILY_LIMIT
    bid_wizard_free_trial_daily_limit: int = 5

    # outbox 自愈清扫器（本地联调拓扑专用，默认关闭）：共享预发布 PG 时，预发布旧版
    # beat 每 10s 扫共享 outbox 表，遇到它不认识的 kind（如 bid_wizard_*）会 KeyError
    # 把行打进 retry 死循环；本开关让 backend 进程定期只重派白名单 kind 的行，保证新
    # kind 任务最终送达。生产/预发布不配此 env（走各自的 celery beat 全量重派）。
    # env: TASK_OUTBOX_SWEEPER_KINDS（逗号分隔，如 bid_wizard_index,bid_wizard_write）
    task_outbox_sweeper_kinds: str = ""

    # Database
    database_url: str = ""  # Must be set via environment variable

    # Connection pool tuning (for PgBouncer cluster deployment)
    db_use_pgbouncer: bool = False  # Set true when connecting through PgBouncer (env: DB_USE_PGBOUNCER)
    db_pool_size: int = 10  # SQLAlchemy pool_size (env: DB_POOL_SIZE, PgBouncer: 5)
    db_max_overflow: int = 20  # SQLAlchemy max_overflow (env: DB_MAX_OVERFLOW, PgBouncer: 5)

    # Redis
    redis_url: str = ""  # Must be set via environment variable

    # RAG Memory Service
    rag_memory_service_url: str = "http://localhost:3001"

    # OCR Service (empty = local RapidOCR, url = remote microservice)
    ocr_service_url: str = ""
    ocr_model_dir: Path = Path(__file__).parent.parent / "models" / "RapidOcr"

    # 图像理解引擎切换：minimax（默认，MiniMax MCP VLM）/ baidu（百度云 OCR）/ volcengine（火山视觉）
    # env: IMAGE_UNDERSTANDING_PROVIDER。决定哪个后端实现 understand_image 工具。
    image_understanding_provider: str = "minimax"

    # 百度云 OCR（通用文字识别-高精度版 accurate_basic）
    baidu_ocr_app_id: str = ""  # env: BAIDU_OCR_APP_ID
    baidu_ocr_api_key: str = ""  # env: BAIDU_OCR_API_KEY
    baidu_ocr_secret_key: str = ""  # env: BAIDU_OCR_SECRET_KEY
    baidu_ocr_endpoint: str = "https://aip.baidubce.com/rest/2.0/ocr/v1/accurate_basic"

    # 百度云印章识别（rest/2.0/ocr/v1/seal）：provider=baidu 时 understand_image
    # 附带印章检测并合并进返回文本。开关用于计费/故障时无需发版即可关闭。
    baidu_seal_detect_enabled: bool = True  # env: BAIDU_SEAL_DETECT_ENABLED
    baidu_seal_endpoint: str = "https://aip.baidubce.com/rest/2.0/ocr/v1/seal"

    # 印章识别节流（同一任务内同一枚印章只识别一次）：
    #   converge（默认）  —— 任务级指纹收敛：连续 N 张图无新印章指纹后跳过
    #                        后续印章调用（指纹 = 规范化章面文字 + 编号）；
    #   signature_gate    —— 落款门控：仅 OCR 文本含签署/落款关键词的图片才调
    #                        （印章调用改到 OCR 返回后串行，保逐位置语义）。
    # 另有 UsageContext.seal_required 任务门控（仅勾选 E001 等印章相关规则的
    # 执行流发起），与本节流模式叠加生效。
    baidu_seal_mode: str = "converge"  # env: BAIDU_SEAL_MODE
    baidu_seal_converge_after: int = 8  # env: BAIDU_SEAL_CONVERGE_AFTER（0=不按窗口收敛）
    baidu_seal_max_calls_per_task: int = 30  # env: BAIDU_SEAL_MAX_CALLS_PER_TASK（0=不限）

    # 图片预识别（doc 25 号方案一）：审查任务启动前对项目全部已解析图片批量
    # OCR 打类型标签、跨任务缓存，标签注入 get_section_images/doc_search 输出。
    # 关闭后工具输出回到无标签形态（不回滚 d1c8c07/b4e75ba 的修复与门禁）。
    image_preannotate_enabled: bool = True  # env: IMAGE_PREANNOTATE_ENABLED
    image_preannotate_concurrency: int = 5  # env: IMAGE_PREANNOTATE_CONCURRENCY
    image_preannotate_max_images_per_task: int = 3000  # env: IMAGE_PREANNOTATE_MAX_IMAGES_PER_TASK
    # understand_image 前置命中图片预识别标注缓存（document_image_annotations
    # 的 OCR 全文）：命中直接返回不调百度，消除"预识别已付费、子 agent 再付费
    # 看同一张图"的重复计费，跨任务重审同样命中。印章场景（seal_required）
    # 不命中——缓存全文无【印章检测】小节。
    ocr_annotation_cache_enabled: bool = True  # env: OCR_ANNOTATION_CACHE_ENABLED

    # Duplicate S2 selective image/OCR channel.  Hashing is always local;
    # OCR/VLM calls are separately switchable and bounded so an upload never
    # fans out into unmetered paid calls.
    duplicate_ocr_enabled: bool = True
    duplicate_remote_ocr_enabled: bool = False
    duplicate_vision_enabled: bool = False
    duplicate_ocr_max_images: int = 24
    duplicate_remote_ocr_max_calls: int = 4
    duplicate_vision_max_calls: int = 2
    duplicate_ocr_min_local_confidence: float = 0.72
    duplicate_scan_text_threshold: int = 30

    # S2-4 release switches and calibrated thresholds.  Batch mode remains
    # opt-in until the pre-release acceptance gate is signed off.
    duplicate_batch_enabled: bool = False
    duplicate_algorithm_version: str = "duplicate-s2-4.2"
    duplicate_candidate_min_score: float = 0.45
    duplicate_lexical_min_score: float = 0.16
    duplicate_structure_min_score: float = 0.50
    duplicate_near_exact_min_score: float = 0.72
    duplicate_image_min_score: float = 0.78
    duplicate_pair_max_candidates: int = 400
    duplicate_batch_max_candidates: int = 1200

    # S2-2B semantic recall is opt-in until S2-4 calibration approves the
    # thresholds.  Turning it off leaves the deterministic S2-1 channels in
    # place and performs zero embedding-provider calls.
    duplicate_semantic_enabled: bool = False
    # Semantic recall provider is independent from the main LLM provider.
    # ``llm`` performs one bounded task-local semantic clustering call and is
    # the safe default when no dedicated embedding endpoint is provisioned.
    duplicate_semantic_provider: Literal["llm", "minimax", "volcengine"] = "llm"
    duplicate_embedding_batch_size: int = 32
    duplicate_embedding_timeout_seconds: float = 45.0
    duplicate_embedding_max_blocks: int = 400
    duplicate_embedding_max_input_chars: int = 500_000
    duplicate_embedding_min_chars: int = 24
    duplicate_semantic_min_score: float = 0.72
    duplicate_embedding_breaker_failures: int = 3
    duplicate_embedding_breaker_cooldown_seconds: int = 120

    # LLM Provider: "minimax", "volcengine", "deepseek", or "tencent"
    llm_provider: str = "minimax"

    # MiniMax
    mini_agent_api_key: str = ""
    mini_agent_api_base: str = "https://api.minimaxi.com"
    mini_agent_model: str = "MiniMax-M2.7-highspeed"
    minimax_embedding_model: str = "embo-01"

    # Volcengine / 火山引擎
    volcengine_api_key: str = ""
    volcengine_api_base: str = "https://ark.cn-beijing.volces.com/api/v3"
    volcengine_model: str = "doubao-seed-2-0-pro-260215"
    # thinking=False 的调用（审查汇总层）是否显式关闭思考。火山方舟、千帆都认
    # {"thinking": {"type": "disabled"}}；网关不认这个参数时设为 false
    volcengine_disable_thinking: bool = True  # env: VOLCENGINE_DISABLE_THINKING
    volcengine_embedding_model: str = "doubao-embedding"

    # DeepSeek
    deepseek_api_key: str = ""
    deepseek_api_base: str = "https://api.deepseek.com/v1"
    deepseek_model: str = "deepseek-v4-flash"

    # Tencent Cloud TokenHub（腾讯云大模型服务平台，OpenAI 兼容协议）
    # 对接文档: https://cloud.tencent.com/document/product/1823/132248
    tencent_api_key: str = ""
    tencent_api_base: str = "https://tokenhub.tencentmaas.com/v1"
    tencent_model: str = "deepseek-v4-flash"

    # Mini-Max MCP
    minimax_api_key: str = ""
    minimax_api_host: str = "https://api.minimaxi.com"

    # Workspace
    workspace_dir: Path = Path("./workspace")
    knowledge_base_dir: Path = Path("./workspace/knowledge")

    # Rule Library
    rule_library_dir: Path = Path(__file__).parent.parent / "docs" / "rules"
    duplicate_rule_library_dir: Path = (
        Path(__file__).parent.parent / "docs" / "rules-duplicate"
    )

    @property
    def project_root(self) -> Path:
        """Get the backend project root."""
        return Path(__file__).resolve().parent.parent

    @property
    def rule_library_path(self) -> Path:
        """Get an existing rule library path for the current runtime.

        Local Windows development can inherit the Linux deployment path from
        .env. When that configured path is not available, fall back to this
        worktree's bundled rules.
        """
        configured = self.rule_library_dir
        configured_path = configured if configured.is_absolute() else self.project_root / configured
        configured_path = configured_path.resolve()

        if configured_path.exists() and configured_path.is_dir():
            return configured_path

        default_path = (self.project_root / "docs" / "rules").resolve()
        configured_text = configured.as_posix().replace("\\", "/")
        if configured_text.endswith("/docs/rules") and default_path.exists() and default_path.is_dir():
            return default_path

        return configured_path

    @property
    def duplicate_rule_library_path(self) -> Path:
        """Resolve the technical-bid duplicate-check rule directory."""
        configured = self.duplicate_rule_library_dir
        configured_path = configured if configured.is_absolute() else self.project_root / configured
        configured_path = configured_path.resolve()
        if configured_path.exists() and configured_path.is_dir():
            return configured_path

        default_path = (self.project_root / "docs" / "rules-duplicate").resolve()
        configured_text = configured.as_posix().replace("\\", "/")
        if configured_text.endswith("/docs/rules-duplicate"):
            return default_path
        return configured_path

    @property
    def knowledge_base_path(self) -> Path:
        """Get absolute knowledge base path."""
        if self.knowledge_base_dir.is_absolute():
            return self.knowledge_base_dir
        return Path(__file__).parent.parent / self.knowledge_base_dir

    # File Upload
    max_upload_size_mb: int = 1024  # Single-file limit: 1 GiB
    max_upload_size_bytes: int = 1024 * 1024 * 1024  # 1 GiB in bytes

    # 标书检查项目每类文档（tender 招标 / bid 投标）的数量上限，草稿上传与
    # 关联到项目两处闸门共用；前端 CheckView/ProjectView 的「已达上限」提示
    # 与之配套。env: REVIEW_DOC_ROLE_LIMIT。
    review_doc_role_limit: int = 50

    # —— 开放 API 通道（/api/v1/open，WorkBuddy skill 等第三方客户端）——
    # 总开关：关闭时整层 404。env: OPEN_API_ENABLED。
    open_api_enabled: bool = False
    # 每用户未关联项目的 source='api' 文档数量上限（防滥用）。env: OPEN_API_MAX_UNATTACHED_DOCUMENTS。
    open_api_max_unattached_documents: int = 50
    # 对外报告链接前缀（签名 share 链接拼绝对地址用）。env: PUBLIC_BASE_URL。
    public_base_url: str = "https://check.aibjt.com:30002"
    # 开放通道每分钟请求上限（按 API key 维度限流）。env: OPEN_API_RATE_PER_MINUTE。
    open_api_rate_per_minute: int = 60

    # 单连接上传限速（字节/秒）；0 表示不限速。env: UPLOAD_BYTES_PER_SEC。
    # 后端流式分块读取 + 时间补偿实现：因 nginx proxy_request_buffering off，
    # 后端读慢会 TCP 反压到浏览器，端到端限速成立。默认 4 MiB/s（1GiB ≈ 256s）。
    # 集群并发上限由 nginx limit_conn 控制，见 deploy/nginx/bjt-cluster。
    upload_bytes_per_sec: int = 4 * 1024 * 1024  # 4 MB/s

    # XLSX 解析输出上限（每个工作表）。标书报价清单表动辄上千行，而审查流程
    # 对解析产物无分段截断（全文进 LLM），全量转换会 token 失控并易触发解析
    # 软超时；超出部分在 Markdown 中以省略提示标注。env: XLSX_MAX_ROWS/COLS_PER_SHEET。
    xlsx_max_rows_per_sheet: int = 300
    xlsx_max_cols_per_sheet: int = 64

    # Rate Limiting
    rate_limit_per_minute: int = 60  # Default rate limit per minute
    rate_limit_auth_per_minute: int = 10  # Stricter limit for auth endpoints

    # 暗标检查方案解析接口的按用户限频（任务 36，services/blind_check_parse_limiter.py）：粘贴解析每次
    # 1 次模型调用、上传要求文档解析单次最多 8 次，都不扣积分，不限频会被刷量烧模型额度。
    # 两个接口各自的开关与数值分开配；按登录用户记分钟窗 + 天窗（天窗按北京时间自然日），
    # 先到哪个上限按哪个拒（429 + Retry-After）。上限 0 或负数 = 关闭该窗；Redis 不可用时放行。
    # 粘贴解析 POST /api/blind-check/scheme/parse
    blind_check_scheme_parse_limit_enabled: bool = True  # env: BLIND_CHECK_SCHEME_PARSE_LIMIT_ENABLED
    blind_check_scheme_parse_per_minute: int = 10  # env: BLIND_CHECK_SCHEME_PARSE_PER_MINUTE
    blind_check_scheme_parse_per_day: int = 200  # env: BLIND_CHECK_SCHEME_PARSE_PER_DAY
    # 上传要求文档解析 POST /api/blind-check/scheme/parse-document
    blind_check_scheme_doc_parse_limit_enabled: bool = True  # env: BLIND_CHECK_SCHEME_DOC_PARSE_LIMIT_ENABLED
    blind_check_scheme_doc_parse_per_minute: int = 5  # env: BLIND_CHECK_SCHEME_DOC_PARSE_PER_MINUTE
    blind_check_scheme_doc_parse_per_day: int = 50  # env: BLIND_CHECK_SCHEME_DOC_PARSE_PER_DAY
    # 暗标检查批注文档（任务 20，services/blind_check_annotate.py + blind_check_anchors.py）：每个问题逐处加批注。
    # 整份文档最多加多少条批注、每个检测项最多给多少处加批注（0 = 不限）——防 Word 打开几千条批注时卡死；
    # 超出的只放预览书签、不加批注。并发点击时后到的请求最多等多少秒，让先到的请求把文件生成完
    # （等不到就自己重新生成）。
    blind_check_annotate_max_per_item: int = 0  # env: BLIND_CHECK_ANNOTATE_MAX_PER_ITEM
    blind_check_annotate_max_comments: int = 3000  # env: BLIND_CHECK_ANNOTATE_MAX_COMMENTS
    blind_check_annotate_wait_seconds: int = 60  # env: BLIND_CHECK_ANNOTATE_WAIT_SECONDS

    # Sub-Agent Concurrency
    max_sub_agent_concurrency: int = 2  # Max parallel sub-agents (env: MAX_SUB_AGENT_CONCURRENCY)
    max_llm_concurrency: int = 0  # Max concurrent LLM API calls, 0 = same as max_sub_agent_concurrency (env: MAX_LLM_CONCURRENCY)

    # Sub-Agent Heartbeat
    sub_agent_heartbeat_timeout: int = 300  # Heartbeat timeout in seconds (env: SUB_AGENT_HEARTBEAT_TIMEOUT)

    # Agent Token Limit (上下文压缩触发阈值，DeepSeek/MiniMax 支持 1M 上下文)
    agent_token_limit: int = 800000  # 800K tokens, 环境变量: AGENT_TOKEN_LIMIT

    # Sub-Agent 最大执行步数（单项检查脑容量上限，brain_capacity = actual_steps / max_steps × 100%）
    sub_agent_max_steps: int = 500  # 环境变量: SUB_AGENT_MAX_STEPS

    # LLM 单次调用超时与超时重试（防偶发卡顿毁掉整个子任务）。
    # 生产实测：deepseek-v4-flash 偶发单次调用卡死 180s，原实现直接放弃整个子任务（已积累的
    # 数十步核实成果全丢）。改为超时后重试 N 次，挽救偶发性卡顿。注意与 httpx 客户端 timeout
    # (120s, bid_review_agent.py create_llm_client) 的关系：httpx 先超时会触发内层 async_retry；
    # 此处覆盖的是 asyncio.timeout(180s) 触发的更外层 TimeoutError（httpx 未触发的卡死场景）。
    llm_call_timeout: int = 180  # 单次 LLM 调用的 asyncio 超时秒数 (env: LLM_CALL_TIMEOUT)
    llm_timeout_max_retries: int = 2  # 超时后最多重试次数（总尝试 = 1 + 此值）(env: LLM_TIMEOUT_MAX_RETRIES)
    llm_timeout_retry_delay: float = 5.0  # 重试前固定等待秒数（给模型端恢复时间）(env: LLM_TIMEOUT_RETRY_DELAY)
    # 子代理等待集群 TPM 令牌桶放行的最大排队秒数（2026-12-03 事故修复：原默认 90s 排队
    # 失败会直接丢弃已跑数十步的子代理并触发全量重跑放大风暴；排队期间定期刷新心跳并响应
    # cancel_event，单次排队保住 FIFO 队位，默认 360s 足以容纳多企业任务并发波峰）。
    # env: LLM_RATE_LIMIT_WAIT_TIMEOUT
    llm_rate_limit_wait_timeout: float = 360.0

    # Agent Progress Watchdog
    # 500 步任务下单步偶发慢（读大文档 + 长思考）需要更长容忍，避免误判卡死
    agent_progress_timeout: int = 1200  # Max seconds without SSE events before task is considered hung (env: AGENT_PROGRESS_TIMEOUT)

    # Agent Total Timeout (absolute hard ceiling, independent of event stream).
    # 500 步任务的绝对上界（平均 ~30s/步 ≈ 4.2h，6h 留充足余量）。这是最终兜底，
    # 无论事件流如何都会终止卡死任务。与 Celery soft_time_limit/time_limit 配合。
    agent_total_timeout: int = 21600  # Absolute max seconds for a review task, 6h (env: AGENT_TOTAL_TIMEOUT)

    # 标书审查汇总层（doc 29）：任务完成时在总体报告里产出"整体修改清单 + 预估评分表"。
    # 默认全部开启（2026-11-29 用户决策，doc 33 §七 4/5 两项"开启"）。此前按 doc 33 §3.1 先发 P0、
    # P1/P2 与判定表默认关闭等预发布真实模型数据。P1/P2 每个任务多 5～18 次 LLM 调用。
    # 节点的 backend/.env 不在 git 里、各节点独立维护（2026-11-29 实测 node1 有该文件且进程从中读取
    # LLM key；deploy/node-configs/nodeN.env 是 08-28 的旧文件），所以用代码默认值生效、不改节点文件。
    # 需要临时回退时在节点 backend/.env 置 false 后重启 review worker 与 backend。
    # REVIEW_CONSOLIDATION_ENABLED=false：关闭原子化（清单退回一个检查项一行，不依赖 LLM）
    review_consolidation_enabled: bool = True
    # REVIEW_GROUPING_ENABLED=false：关闭跨大类归组（归组只标记不删除，依赖 LLM）
    review_grouping_enabled: bool = True
    # REVIEW_SCORE_TABLE_ENABLED=false：预估评分表退回 3 行大类级（招标评分办法台账 + 逐项对账，依赖 LLM）
    review_score_table_enabled: bool = True
    # 原子化 + 评分台账阶段的预算（秒）；耗尽后未完成的检查项按条目切分，报告照常生成
    review_consolidation_budget_seconds: float = 90.0
    # 单次汇总调用的超时（秒）
    review_consolidation_call_timeout: float = 60.0
    # 单进程内汇总调用的并行上限
    review_consolidation_concurrency: int = 6
    # 汇总层调用等集群限流器放行的最长时间（秒）。原先写死 10 秒：与在跑的检查任务并发时汇总层的小请求
    # 排在大请求后面，2026-12-03 有 25 次调用等不到而退化成逐条罗列（38 号复盘；子代理观测到的最长
    # 排队 43 秒）。限流等待不占调用超时与阶段预算；单任务累计等待超过下一个配置的额度后，余下调用
    # 回到 10 秒短等待并照常降级。 env: REVIEW_CONSOLIDATION_RATE_LIMIT_WAIT
    review_consolidation_rate_limit_wait: float = 90.0
    # 单任务汇总层累计等限流的额度（秒） env: REVIEW_CONSOLIDATION_RATE_WAIT_TOTAL
    review_consolidation_rate_wait_total: float = 150.0
    # 严重度判定表（doc 33 §3.3，只覆盖 A009/B001/C001/E001）：按表改写清单行等级；表外行等级不动、
    # 标待确认（2026-12-04 起，此前降成 major）。默认开启（2026-11-29 用户决策：看过口径说明后决定
    # 开启）——表的 critical/major 划分是按规则与复盘反例编制的，E001 的「未加盖公章」等会从 major
    # 变为 critical。 REVIEW_SEVERITY_TABLE_ENABLED=false 关闭（清单行等级回到模型判定）。
    review_severity_table_enabled: bool = True
    # 图片取证完整性门禁（doc 33 §3.2）：指控「与所附证照不一致」而子代理列出的同类图片没有全部识别时，
    # 该清单行只能判待确认（等级不动）。零 LLM、确定性，默认开启。 REVIEW_IMAGE_EVIDENCE_GATE_ENABLED=false 关闭。
    review_image_evidence_gate_enabled: bool = True
    # 代码预检（2026-12-05 用户反馈 P0-3 / P2-8）：审查前程序扫描招标 / 投标文件的解析结果，把定位线索
    # （否决条款穷举等）写进目标规则子代理的任务提示词；子代理报告没覆盖到的否决条款兜底成
    # 「预检提示（未经 AI 确认）」明细。零 LLM、确定性，默认开启。
    # REVIEW_PRECHECKS_ENABLED=false 关闭（不再注入提示词，也不出兜底行）。
    review_prechecks_enabled: bool = True

    # Heartbeat Fail-Closed
    heartbeat_fail_threshold: int = 3  # Consecutive heartbeat check failures before fail-closed (x5s poll ≈ 15s tolerance) (env: HEARTBEAT_FAIL_THRESHOLD)

    # Experience Self-Learning
    experience_injection_enabled: bool = False
    experience_max_inject: int = 3
    experience_maturity_threshold: float = 0.6
    experience_confidence_retire: float = 0.1
    experience_quality_threshold: float = 0.5

    # Celery
    celery_broker_url: str = ""  # Must be set via environment variable
    celery_result_backend: str = ""  # Must be set via environment variable

    # 集群节点期望清单（系统状态页用）。JSON 字符串，env: CLUSTER_NODE_SPECS。
    # 形如 [{"name":"node1","label":"节点1 (192.168.40.110)","roles":["review","parser"]}]。
    # 为空时仅展示实际响应的 worker；配置后整节点掉线也能显示为 offline。
    cluster_node_specs: str = ""
    # Proxy
    http_proxy: str = "http://127.0.0.1:7890"
    https_proxy: str = "http://127.0.0.1:7890"

    @property
    def workspace_path(self) -> Path:
        """Get absolute workspace path."""
        if self.workspace_dir.is_absolute():
            return self.workspace_dir
        return Path(__file__).parent.parent / self.workspace_dir


@lru_cache
def get_settings() -> Settings:
    """Get cached settings instance."""
    return Settings()
