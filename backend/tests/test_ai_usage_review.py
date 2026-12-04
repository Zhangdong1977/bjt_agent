"""AI 用量看板改动复核脚本（不连数据库、不拉重型依赖）。

复核策略分两层：
A. 纯逻辑模块（usage_context / cost_calculator）：真实 import + 功能测试
   这两个模块只依赖标准库，可独立验证 contextvar 隔离与费用估算。
B. 依赖 backend 包的模块（models/recorder/admin）：py_compile 语法已过，
   此处用 AST 做结构断言（字段/函数/路由存在），避免被 mini_agent/tiktoken/
   chromadb 等重型链式依赖阻断。

运行：D:\miniconda3\envs\bjt-review\python.exe backend\tests\test_ai_usage_review.py
"""
import ast
import os
import sys
import importlib.util
from datetime import date

_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, _ROOT)

failures = []


def check(name, cond, detail=""):
    status = "PASS" if cond else "FAIL"
    print(f"[{status}] {name}" + (f"  -- {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def _load_module_by_path(modname, filepath):
    """从文件路径加载模块，绕过包 __init__（避免触发重型依赖链）。"""
    spec = importlib.util.spec_from_file_location(modname, filepath)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# ============ A. 纯逻辑模块功能测试 ============
print("--- A. usage_context / cost_calculator 功能测试 ---")

# usage_context.py 只依赖标准库 contextvars + dataclasses，可直接加载
ctx_mod = _load_module_by_path(
    "review_usage_context",
    os.path.join(_ROOT, "backend", "services", "usage_context.py"),
)
UsageContext = ctx_mod.UsageContext
set_usage_context = ctx_mod.set_usage_context
get_usage_context = ctx_mod.get_usage_context
reset_usage_context = ctx_mod.reset_usage_context

check("默认 context 为 None", get_usage_context() is None)
ctx = UsageContext(
    external_user_id=1001, local_user_id="loc-1", user_name="alice",
    enterprise_name="Acme", interior_user=True, project_id="proj-1",
    task_id="task-1", todo_id="todo-1",
)
tok = set_usage_context(ctx)
got = get_usage_context()
check("set 后可 get", got is not None and got.todo_id == "todo-1" and got.external_user_id == 1001)
reset_usage_context(tok)
check("reset 后回 None", get_usage_context() is None)

# cost_calculator.py 纯函数，可直接加载
cost_mod = _load_module_by_path(
    "review_cost_calculator",
    os.path.join(_ROOT, "backend", "services", "cost_calculator.py"),
)
estimate_cost = cost_mod.estimate_cost

# —— DeepSeek 双档计价时刻（计费口径：高峰=北京周一至周五 9:00-12:00、14:00-18:00）——
# 2026-08-17 是周一。北京 20:00（UTC 12:00）= 空闲；北京 10:00（UTC 02:00）= 高峰。显式传 at 保证确定性。
from datetime import datetime, timezone as _tz

AT_OFFPEAK = datetime(2026, 8, 17, 12, 0, tzinfo=_tz.utc)   # 北京 20:00
AT_PEAK = datetime(2026, 8, 17, 2, 0, tzinfo=_tz.utc)       # 北京 10:00

c_ds = estimate_cost(provider="deepseek", model="deepseek-chat",
                     prompt_tokens=1_000_000, completion_tokens=1_000_000,
                     status="success", at=AT_OFFPEAK)
# deepseek-chat 未显式列入价目表，走 __default__（= v4-flash 空闲价：miss 1.5 + output 4.5）
check("deepseek success 空闲估算 = miss1.5+output4.5", c_ds is not None and abs(c_ds - 6.0) < 1e-6, f"got {c_ds}")

# —— deepseek-v4-flash 三档费率（中国官方人民币价目表，每百万 token）——
# 空闲：缓存命中 0.05 / 缓存未命中 1.5 / 输出 4.5；高峰：0.10 / 3.0 / 9.0
c_hit = estimate_cost(provider="deepseek", model="deepseek-v4-flash",
                      prompt_cache_hit_tokens=1_000_000, prompt_cache_miss_tokens=0,
                      completion_tokens=0, status="success", at=AT_OFFPEAK)
check("v4-flash 空闲全命中1M = 0.05元", c_hit is not None and abs(c_hit - 0.05) < 1e-9, f"got {c_hit}")
c_miss = estimate_cost(provider="deepseek", model="deepseek-v4-flash",
                       prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=1_000_000,
                       completion_tokens=0, status="success", at=AT_OFFPEAK)
check("v4-flash 空闲全未命中1M = 1.5元", c_miss is not None and abs(c_miss - 1.5) < 1e-9, f"got {c_miss}")
c_out = estimate_cost(provider="deepseek", model="deepseek-v4-flash",
                      prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=0,
                      completion_tokens=1_000_000, status="success", at=AT_OFFPEAK)
check("v4-flash 空闲输出1M = 4.5元", c_out is not None and abs(c_out - 4.5) < 1e-9, f"got {c_out}")
# 混合（空闲）：命中 0.5M + 未命中 0.5M + 输出 0.2M = 0.5*0.05 + 0.5*1.5 + 0.2*4.5 = 1.675
c_mix = estimate_cost(provider="deepseek", model="deepseek-v4-flash",
                      prompt_cache_hit_tokens=500_000, prompt_cache_miss_tokens=500_000,
                      completion_tokens=200_000, status="success", at=AT_OFFPEAK)
check("v4-flash 空闲混合计价 = 1.675元", c_mix is not None and abs(c_mix - 1.675) < 1e-9, f"got {c_mix}")
# 无 cache 拆分信息时兜底（miss=prompt_tokens）
c_fallback = estimate_cost(provider="deepseek", model="deepseek-v4-flash",
                           prompt_tokens=1_000_000, completion_tokens=0,
                           status="success", at=AT_OFFPEAK)
check("v4-flash 空闲无cache拆分兜底 miss=prompt = 1.5元", c_fallback is not None and abs(c_fallback - 1.5) < 1e-9, f"got {c_fallback}")

# —— 高峰档（北京 10:00）：命中 0.10 / 未命中 3.0 / 输出 9.0；混合 = 0.05+1.5+1.8 = 3.35 ——
c_hit_p = estimate_cost(provider="deepseek", model="deepseek-v4-flash",
                        prompt_cache_hit_tokens=1_000_000, prompt_cache_miss_tokens=0,
                        completion_tokens=0, status="success", at=AT_PEAK)
check("v4-flash 高峰全命中1M = 0.10元", c_hit_p is not None and abs(c_hit_p - 0.10) < 1e-9, f"got {c_hit_p}")
c_miss_p = estimate_cost(provider="deepseek", model="deepseek-v4-flash",
                         prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=1_000_000,
                         completion_tokens=0, status="success", at=AT_PEAK)
check("v4-flash 高峰全未命中1M = 3.0元", c_miss_p is not None and abs(c_miss_p - 3.0) < 1e-9, f"got {c_miss_p}")
c_out_p = estimate_cost(provider="deepseek", model="deepseek-v4-flash",
                        prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=0,
                        completion_tokens=1_000_000, status="success", at=AT_PEAK)
check("v4-flash 高峰输出1M = 9.0元", c_out_p is not None and abs(c_out_p - 9.0) < 1e-9, f"got {c_out_p}")
c_mix_p = estimate_cost(provider="deepseek", model="deepseek-v4-flash",
                        prompt_cache_hit_tokens=500_000, prompt_cache_miss_tokens=500_000,
                        completion_tokens=200_000, status="success", at=AT_PEAK)
check("v4-flash 高峰混合计价 = 3.35元", c_mix_p is not None and abs(c_mix_p - 3.35) < 1e-9, f"got {c_mix_p}")

# —— 峰谷边界（按 [起, 止) 半开区间：整点起止算空闲）——
def _miss_at(dt):
    return estimate_cost(provider="deepseek", model="deepseek-v4-flash",
                         prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=1_000_000,
                         completion_tokens=0, status="success", at=dt)

BOUNDARIES = [
    ("北京9:00 整算高峰", datetime(2026, 8, 17, 1, 0, tzinfo=_tz.utc), 3.0),
    ("北京11:59 算高峰", datetime(2026, 8, 17, 3, 59, 30, tzinfo=_tz.utc), 3.0),
    ("北京12:00 整算空闲", datetime(2026, 8, 17, 4, 0, tzinfo=_tz.utc), 1.5),
    ("北京13:00 午间算空闲", datetime(2026, 8, 17, 5, 0, tzinfo=_tz.utc), 1.5),
    ("北京14:00 整算高峰", datetime(2026, 8, 17, 6, 0, tzinfo=_tz.utc), 3.0),
    ("北京17:59 算高峰", datetime(2026, 8, 17, 9, 59, 30, tzinfo=_tz.utc), 3.0),
    ("北京18:00 整算空闲", datetime(2026, 8, 17, 10, 0, tzinfo=_tz.utc), 1.5),
    ("北京8:59 算空闲", datetime(2026, 8, 17, 0, 59, 30, tzinfo=_tz.utc), 1.5),
    ("北京3:00 凌晨算空闲（跨日）", datetime(2026, 8, 16, 19, 0, tzinfo=_tz.utc), 1.5),
    # 周末一律空闲（2026-08-28 起计费口径：高峰仅限周一至周五；8-22 周六、8-23 周日）
    ("北京周六10:00 算空闲（周末不计高峰）", datetime(2026, 8, 22, 2, 0, tzinfo=_tz.utc), 1.5),
    ("北京周六15:00 算空闲（周末不计高峰）", datetime(2026, 8, 22, 7, 0, tzinfo=_tz.utc), 1.5),
    ("北京周日9:00 整算空闲（周末不计高峰）", datetime(2026, 8, 23, 1, 0, tzinfo=_tz.utc), 1.5),
    ("北京周日17:59 算空闲（周末不计高峰）", datetime(2026, 8, 23, 9, 59, 30, tzinfo=_tz.utc), 1.5),
]
for label, dt, want in BOUNDARIES:
    got = _miss_at(dt)
    check(f"峰谷边界 {label} = {want}元", got is not None and abs(got - want) < 1e-9, f"got {got}")

check("error 不计费", estimate_cost(provider="deepseek", status="error") is None)
check("timeout 不计费", estimate_cost(provider="deepseek", status="timeout") is None)
c_ocr = estimate_cost(provider="baidu_ocr", status="success")
check("baidu_ocr success = 0.018", c_ocr is not None and abs(c_ocr - 0.018) < 1e-9, f"got {c_ocr}")
check("未知 provider 返回 None", estimate_cost(provider="xxx", status="success") is None)
c_default = estimate_cost(provider="deepseek", model="unknown-model",
                          prompt_tokens=1, completion_tokens=0, status="success", at=AT_OFFPEAK)
check("deepseek 未知 model 走兜底价", c_default is not None, f"got {c_default}")
# minimax / volcengine 也应可用
check("minimax 可估算", estimate_cost(provider="minimax", model="MiniMax-M2.7-highspeed",
                                       prompt_tokens=0, completion_tokens=0, status="success") is not None)
check("volcengine 可估算", estimate_cost(provider="volcengine", status="success") is not None)

# —— tencent（腾讯云 TokenHub）：deepseek-v4-flash 原厂直供，峰谷双档与 deepseek 官方同价 ——
# 空闲：命中 0.05 / 未命中 1.5 / 输出 4.5；高峰：0.10 / 3.0 / 9.0（来源 product/1823/130055）
c_t_off = estimate_cost(provider="tencent", model="deepseek-v4-flash",
                        prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=1_000_000,
                        completion_tokens=0, status="success", at=AT_OFFPEAK)
check("tencent v4-flash 空闲全未命中1M = 1.5元", c_t_off is not None and abs(c_t_off - 1.5) < 1e-9, f"got {c_t_off}")
c_t_peak = estimate_cost(provider="tencent", model="deepseek-v4-flash",
                         prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=1_000_000,
                         completion_tokens=0, status="success", at=AT_PEAK)
check("tencent v4-flash 高峰全未命中1M = 3.0元", c_t_peak is not None and abs(c_t_peak - 3.0) < 1e-9, f"got {c_t_peak}")
c_t_mix = estimate_cost(provider="tencent", model="deepseek-v4-flash",
                        prompt_cache_hit_tokens=500_000, prompt_cache_miss_tokens=500_000,
                        completion_tokens=200_000, status="success", at=AT_PEAK)
check("tencent v4-flash 高峰混合计价 = 3.35元", c_t_mix is not None and abs(c_t_mix - 3.35) < 1e-9, f"got {c_t_mix}")
c_t_out_off = estimate_cost(provider="tencent", model="deepseek-v4-flash",
                            prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=0,
                            completion_tokens=1_000_000, status="success", at=AT_OFFPEAK)
check("tencent v4-flash 空闲输出1M = 4.5元", c_t_out_off is not None and abs(c_t_out_off - 4.5) < 1e-9, f"got {c_t_out_off}")
c_t_def = estimate_cost(provider="tencent", model="unknown-model",
                        prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=1_000_000,
                        completion_tokens=0, status="success", at=AT_OFFPEAK)
check("tencent 未知 model 走兜底价", c_t_def is not None and abs(c_t_def - 1.5) < 1e-9, f"got {c_t_def}")

# ============ B. 结构断言（AST，避开重型依赖 import）============
print("\n--- B. models / recorder / admin 结构断言（AST）---")


def _parse(filepath):
    with open(filepath, encoding="utf-8") as f:
        return ast.parse(f.read())


def _class_fields(tree, classname):
    """提取某 class 内的赋值字段名（含 Mapped[...] 与 Column）。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef) and node.name == classname:
            names = []
            for stmt in node.body:
                if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
                    names.append(stmt.target.id)
            return names
    return []


def _func_names(tree):
    return {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) or isinstance(n, ast.AsyncFunctionDef)}


def _router_paths(tree):
    """提取 @router.get/post(...) 装饰的路由 path。"""
    paths = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for dec in node.decorator_list:
                call = dec if isinstance(dec, ast.Call) else None
                if call and isinstance(call.func, ast.Attribute) and call.func.value.id == "router":
                    if call.args and isinstance(call.args[0], ast.Constant):
                        paths.add(call.args[0].value)
    return paths


# B1. ai_usage_record.py 字段
tree_rec = _parse(os.path.join(_ROOT, "backend", "models", "ai_usage_record.py"))
fields = _class_fields(tree_rec, "AiUsageRecord")
expected_fields = {
    "external_user_id", "local_user_id", "user_name", "enterprise_name", "interior_user",
    "project_id", "task_id", "todo_id", "usage_type", "provider", "model", "status",
    "prompt_tokens", "completion_tokens", "total_tokens",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens",
    "ocr_calls", "ocr_images", "ocr_words_result_num", "image_size_bytes",
    "latency_ms", "endpoint", "error_code", "error_message", "raw_usage",
    "cost_cny", "usage_date",
}
missing = expected_fields - set(fields)
check("AiUsageRecord 字段齐全", not missing, f"缺失: {missing}")
check("session_id 已合并为 task_id", "session_id" not in fields and "task_id" in fields,
      f"fields={fields}")
check("AiUsageRecord 表名 ai_usage_records",
      any(isinstance(n, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in n.targets)
          and isinstance(n.value, ast.Constant) and n.value.value == "ai_usage_records"
          for n in ast.walk(tree_rec)))

# B2. user.py 新增字段
tree_user = _parse(os.path.join(_ROOT, "backend", "models", "user.py"))
uf = _class_fields(tree_user, "User")
check("User 有 external_user_id", "external_user_id" in uf)
check("User 有 enterprise_name", "enterprise_name" in uf)
check("User 有 interior_user", "interior_user" in uf)

# B3. usage_recorder.py 函数
tree_rr = _parse(os.path.join(_ROOT, "backend", "services", "usage_recorder.py"))
rr_funcs = _func_names(tree_rr)
check("record_llm_usage 存在", "record_llm_usage" in rr_funcs)
check("record_ocr_usage 存在", "record_ocr_usage" in rr_funcs)
check("_write_one 存在", "_write_one" in rr_funcs)
check("_spawn 存在", "_spawn" in rr_funcs)
# 关键：调用 usage_context.get_usage_context（归属来源）+ cost_calculator.estimate_cost
src_rr = open(os.path.join(_ROOT, "backend", "services", "usage_recorder.py"), encoding="utf-8").read()
check("recorder 引用 get_usage_context", "get_usage_context" in src_rr)
check("recorder 引用 estimate_cost", "estimate_cost" in src_rr)
check(
    "recorder 支持终态确认刷新且失败不静默",
    "flush_task_usage" in rr_funcs
    and "_pending_writes" in src_rr
    and "failed after retries" in src_rr,
)

# B4. admin.py 路由
tree_adm = _parse(os.path.join(_ROOT, "backend", "api", "admin.py"))
adm_paths = _router_paths(tree_adm)
check("admin 路由 /usage/records 存在", "/usage/records" in adm_paths, f"paths={adm_paths}")
src_adm = open(os.path.join(_ROOT, "backend", "api", "admin.py"), encoding="utf-8").read()
check("admin 用 X-Internal-Key 鉴权", "X-Internal-Key" in src_adm and "verify_internal_key" in src_adm)
check("admin 游标用 created_at+id 复合", "created_at" in src_adm and "next_cursor" in src_adm)

# B4b. 任务类型维度贯通运营台：汇总模型的 task_type 列由迁移 043 以裸 SQL 加入，
#      模型不声明则 ORM 读不到；/usage/tasks 序列化须把它带给运营台镜像表做筛选/展示。
def _dict_attr_values(tree, funcname):
    """提取某函数内 dict 字面量的 (键, 属性名) 对，只收值为 x.attr 形式的条目。"""
    pairs = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name == funcname:
            for node in ast.walk(fn):
                if isinstance(node, ast.Dict):
                    for k, v in zip(node.keys, node.values):
                        if isinstance(k, ast.Constant) and isinstance(v, ast.Attribute):
                            pairs.add((k.value, v.attr))
    return pairs


tree_sum = _parse(os.path.join(_ROOT, "backend", "models", "ai_usage_task_summary.py"))
check("AiUsageTaskSummary 声明 task_type", "task_type" in _class_fields(tree_sum, "AiUsageTaskSummary"))
check("admin._serialize_task 带出 task_type",
      ("task_type", "task_type") in _dict_attr_values(tree_adm, "_serialize_task"))

# B5. auth.py 登录落库扩展字段
src_auth = open(os.path.join(_ROOT, "backend", "api", "auth.py"), encoding="utf-8").read()
check("auth.py 读取 userId", "external_user_id = ext_result.get" in src_auth or '"userId"' in src_auth)
check("auth.py 落库 enterprise_name", "user.enterprise_name = enterprise_name" in src_auth)
check("auth.py JWT claims 含 external_user_id", '"external_user_id"' in src_auth)
check("auth.py mock 分支补默认值", "external_user_name = body.username" in src_auth)

# B6. sub_agent_executor.py 设 usage context
src_sae = open(os.path.join(_ROOT, "backend", "agent", "master", "sub_agent_executor.py"), encoding="utf-8").read()
check("SubAgentExecutor 设 usage_context", "set_usage_context" in src_sae and "UsageContext" in src_sae)
check("SubAgentExecutor finally 重置", "reset_usage_context" in src_sae)
check("SubAgentExecutor 反查 User 拿归属", "select(User)" in src_sae)

# B7. bid_review_agent.py 三出口接入
src_bra = open(os.path.join(_ROOT, "backend", "agent", "bid_review_agent.py"), encoding="utf-8").read()
# success / error / timeout 三处都应调 record_llm_usage
n_llm_calls = src_bra.count("record_llm_usage")
check("LLM 接入至少 3 处出口(success/error/timeout)", n_llm_calls >= 3, f"实际 {n_llm_calls} 处")

# B8. baidu_ocr.py OCR 出口接入
src_ocr = open(os.path.join(_ROOT, "backend", "agent", "tools", "baidu_ocr.py"), encoding="utf-8").read()
n_ocr_calls = src_ocr.count("record_ocr_usage")
check("OCR 接入至少 4 处出口(success/百度错/超时/异常)", n_ocr_calls >= 4, f"实际 {n_ocr_calls} 处")

# B9. config.py 新配置项
src_cfg = open(os.path.join(_ROOT, "backend", "config.py"), encoding="utf-8").read()
check("config 有 usage_sync_api_key", "usage_sync_api_key" in src_cfg)
check("config 有 usage_sync_ip_allowlist", "usage_sync_ip_allowlist" in src_cfg)
check("config 有 tencent provider 三件套",
      all(f in src_cfg for f in ("tencent_api_key", "tencent_api_base", "tencent_model")))

# B12. tencent provider 接入链路（factory 分支 + recorder 模型解析）
src_fac = open(os.path.join(_ROOT, "backend", "services", "llm_factory.py"), encoding="utf-8").read()
check("llm_factory 有 tencent 分支", '"tencent"' in src_fac and "tencent_api_key" in src_fac)
check("llm_factory tencent 走 OPENAI 兼容协议", src_fac.count('provider=LLMProvider.OPENAI') >= 3)
check("recorder _resolve_llm_model 支持 tencent", "tencent_model" in src_rr)

# B10. 模型注册到 __init__.py
src_init = open(os.path.join(_ROOT, "backend", "models", "__init__.py"), encoding="utf-8").read()
check("models/__init__ 注册 AiUsageRecord", "from .ai_usage_record import AiUsageRecord" in src_init
      and '"AiUsageRecord"' in src_init)

# B11. api/__init__.py + main.py 注册 admin router
src_api_init = open(os.path.join(_ROOT, "backend", "api", "__init__.py"), encoding="utf-8").read()
src_main = open(os.path.join(_ROOT, "backend", "main.py"), encoding="utf-8").read()
check("api/__init__ 导出 admin_router", "admin_router" in src_api_init)
check("main.py 注册 admin router", "admin_router" in src_main)

# ============ 结果 ============
print("\n" + "=" * 40)
if failures:
    print(f"FAILURES: {len(failures)}\n  - " + "\n  - ".join(failures))
    sys.exit(1)
else:
    print("ALL CHECKS PASSED")
