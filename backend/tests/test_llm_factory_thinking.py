"""create_llm_client 的 thinking 开关在每个 provider 上都要生效（37 号 P2）.

volcengine 分支此前不看 thinking：审查汇总层传 thinking=False，请求里却没有带
{"thinking": {"type": "disabled"}}，结构化整理类调用照样带着思考跑。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from backend.config import Settings
from backend.services import llm_factory
from backend.services.llm_factory import _NonThinkingOpenAIClient, create_llm_client

VOLC = dict(
    llm_provider="volcengine",
    volcengine_api_key="volc-key",
    volcengine_api_base="https://ark.example/api/v3",
    volcengine_model="doubao-seed-2-0-pro-260215",
    volcengine_disable_thinking=True,
)


def _use(monkeypatch, **overrides):
    values = dict(VOLC, **overrides)
    monkeypatch.setattr(llm_factory, "get_settings", lambda: SimpleNamespace(**values))


def _inner(client):
    return client._client


def _base_url(inner) -> str:
    # AsyncOpenAI.base_url 是带尾斜杠的 httpx.URL
    return str(inner.client.base_url).rstrip("/")


def test_volcengine_disables_thinking_when_requested(monkeypatch):
    _use(monkeypatch)

    client = create_llm_client(timeout=30, thinking=False)

    assert isinstance(_inner(client), _NonThinkingOpenAIClient)
    # 关闭思考的客户端沿用同一网关与模型，不能串到别的 provider 上
    assert _base_url(_inner(client)) == VOLC["volcengine_api_base"]
    assert _inner(client).model == VOLC["volcengine_model"]
    assert client.timeout == 30


def test_volcengine_keeps_default_client_when_thinking(monkeypatch):
    _use(monkeypatch)

    client = create_llm_client(thinking=True)

    assert not isinstance(_inner(client), _NonThinkingOpenAIClient)


def test_volcengine_switch_off_keeps_old_behaviour(monkeypatch):
    _use(monkeypatch, volcengine_disable_thinking=False)

    client = create_llm_client(thinking=False)

    assert not isinstance(_inner(client), _NonThinkingOpenAIClient)


def test_non_thinking_request_carries_disabled_thinking(monkeypatch):
    _use(monkeypatch)
    client = create_llm_client(thinking=False)
    create = AsyncMock(return_value="resp")
    _inner(client).client.chat.completions.create = create

    resp = asyncio.run(_inner(client)._make_api_request(
        [{"role": "user", "content": "hi"}], tools=None, max_tokens=256,
    ))

    assert resp == "resp"
    create.assert_awaited_once_with(
        model=VOLC["volcengine_model"],
        messages=[{"role": "user", "content": "hi"}],
        extra_body={"thinking": {"type": "disabled"}},
        max_tokens=256,
    )


def test_other_openai_compatible_branches_also_honour_thinking_false(monkeypatch):
    """deepseek / tencent 分支是既有行为，一并钉住，避免以后只修一处."""
    cases = (
        ("deepseek", "deepseek"),
        ("tencent", "tencent"),
    )
    for provider, prefix in cases:
        values = dict(
            llm_provider=provider,
            **{
                f"{prefix}_api_key": f"{prefix}-key",
                f"{prefix}_api_base": f"https://{prefix}.example/v1",
                f"{prefix}_model": f"{prefix}-model",
            },
        )
        monkeypatch.setattr(llm_factory, "get_settings", lambda values=values: SimpleNamespace(**values))

        off = _inner(create_llm_client(thinking=False))
        on = create_llm_client(thinking=True)

        assert isinstance(off, _NonThinkingOpenAIClient), provider
        assert _base_url(off) == values[f"{prefix}_api_base"], provider
        assert not isinstance(_inner(on), _NonThinkingOpenAIClient), provider
        assert _inner(on).reasoning_mode == "deepseek", provider


def test_switch_defaults_to_on():
    assert Settings.model_fields["volcengine_disable_thinking"].default is True
