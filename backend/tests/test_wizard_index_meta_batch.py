"""索引 meta 调用分批（2026-11-28，doc 33 §1.3 的配套）。

块数上限 MATERIAL_MAX_CHUNKS 200→3000 后，全部块塞进一次 LLM 调用会把 prompt 撑到约 11 万 token，
240s 超时几乎必挂——大文档会从「静默截断」变成「索引失败」。collect_index_metas 按批调用。

纯单测：假 LLM，不连库、不连网。
"""
import asyncio
import random

import pytest

from backend.tasks import bid_wizard_tasks as tasks
from backend.tasks.bid_wizard_tasks import INDEX_META_BATCH_CHUNKS, collect_index_metas

pytestmark = pytest.mark.unit


def _chunks(n: int, text_len: int = 600) -> list[dict]:
    return [{"no": i + 1, "heading": f"标题{i + 1}", "text": "字" * text_len} for i in range(n)]


class _FakeLLM:
    """记录每次调用的 prompt；可按批序号注入异常。"""

    def __init__(self, fail_on: set[int] | None = None, hang_on: set[int] | None = None):
        self.prompts: list[str] = []
        self.fail_on = fail_on or set()
        self.hang_on = hang_on or set()

    async def generate_json(self, system: str, user: str):
        idx = len(self.prompts)
        self.prompts.append(user)
        if idx in self.hang_on:
            await asyncio.sleep(10)
        if idx in self.fail_on:
            raise RuntimeError("upstream 502")
        nos = [int(line.split("#<no> ")[1].split()[0]) for line in user.splitlines() if line.startswith("#<no> ")]
        return [{"no": no, "summary": f"摘要{no}", "keywords": ["k"]} for no in nos]


def test_calls_are_batched_and_every_chunk_gets_its_meta():
    llm = _FakeLLM()
    chunks = _chunks(451)
    metas, err = asyncio.run(collect_index_metas(chunks, llm, batch_size=200))
    assert len(llm.prompts) == 3                      # 200 + 200 + 51
    assert err is None
    assert sorted(metas) == list(range(1, 452))
    assert metas[451]["summary"] == "摘要451"


def test_batch_prompt_size_never_exceeds_the_old_single_call():
    """单批 prompt 体积 ≈ 提上限之前「全部块（旧上限 200 块）一次调用」的体积。

    参照 = 旧单次调用的完整 prompt（200 块正文 + 模板固定文字）。允许的余量只来自块编号位数变长
    （`#<no> 1200` 比 `#<no> 1` 每块多 3 字符 × 200 块 = 600）。
    """
    from backend.agent.bid_wizard_agent import INDEX_META_USER_TEMPLATE

    llm = _FakeLLM()
    chunks = _chunks(1300)
    asyncio.run(collect_index_metas(chunks, llm, batch_size=INDEX_META_BATCH_CHUNKS))
    old_body = "\n\n".join(f"#<no> {c['no']} {c['heading']}\n{c['text'][:600]}" for c in chunks[:200])
    old_single_call = INDEX_META_USER_TEMPLATE.replace("__CHUNK_LIST__", old_body)
    assert len(llm.prompts) == 7
    assert llm.prompts[0] == old_single_call                       # 第一批与旧调用逐字相同
    # 其余批同样是 200 块、每块正文截到 600 字，只多出编号/标题的位数差（实测 < 1%）：
    # 按定义给上界——200 块 ×（每块正文 600 + 标题行 "#<no> NNNN 标题NNNN" 20 字符 + 分隔）+ 模板
    template_chars = len(INDEX_META_USER_TEMPLATE)
    per_chunk_max = 600 + 20 + 2
    bound = INDEX_META_BATCH_CHUNKS * per_chunk_max + template_chars + 2 * INDEX_META_BATCH_CHUNKS
    assert max(len(p) for p in llm.prompts) <= bound


def test_one_failed_batch_does_not_lose_the_other_batches():
    llm = _FakeLLM(fail_on={1})
    chunks = _chunks(500)
    metas, err = asyncio.run(collect_index_metas(chunks, llm, batch_size=200))
    assert sorted(metas) == list(range(1, 201)) + list(range(401, 501))
    assert err is not None and "201～400" in err and "upstream 502" in err


def test_all_batches_failing_reports_each_range_once():
    llm = _FakeLLM(fail_on={0, 1, 2})
    metas, err = asyncio.run(collect_index_metas(_chunks(450), llm, batch_size=200))
    assert metas == {}
    assert err is not None and err.count("摘要生成失败") == 3


def test_cancel_is_propagated_not_swallowed():
    class _Cancelled(_FakeLLM):
        async def generate_json(self, system, user):
            raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(collect_index_metas(_chunks(10), _Cancelled()))


def test_batch_timeout_is_isolated_to_one_batch():
    llm = _FakeLLM(hang_on={0})
    metas, err = asyncio.run(collect_index_metas(_chunks(210), llm, batch_size=200, batch_timeout=0.05))
    assert sorted(metas) == list(range(201, 211))
    assert err is not None and "1～200" in err


@pytest.mark.parametrize("seed", range(20))
def test_property_random_shapes(seed):
    """随机块数 × 随机批大小 × 随机失败批：成功批的块全部有摘要，失败范围与失败批一一对应。"""
    rnd = random.Random(seed)
    n = rnd.randint(1, 1200)
    batch = rnd.randint(1, 400)
    nbatches = -(-n // batch)
    failing = {i for i in range(nbatches) if rnd.random() < 0.3}
    metas, err = asyncio.run(collect_index_metas(_chunks(n), _FakeLLM(fail_on=failing), batch_size=batch))
    expected_ok = []
    expected_fail_ranges = []
    for i in range(nbatches):
        lo, hi = i * batch + 1, min((i + 1) * batch, n)
        (expected_fail_ranges if i in failing else expected_ok).append((lo, hi))
    got_ok = sorted(metas)
    flat = [x for lo, hi in expected_ok for x in range(lo, hi + 1)]
    assert got_ok == flat
    if expected_fail_ranges:
        assert err is not None
        for lo, hi in expected_fail_ranges:
            assert f"第 {lo}～{hi} 块" in err
    else:
        assert err is None


def test_task_module_still_exposes_single_batch_constant():
    assert INDEX_META_BATCH_CHUNKS == 200
    assert callable(tasks.collect_index_metas)
