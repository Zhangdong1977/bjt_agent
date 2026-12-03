"""LLM client factory for multi-provider support."""

from backend.config import get_settings
from backend.utils.mini_agent_utils import setup_mini_agent_path

setup_mini_agent_path()

from mini_agent.llm import LLMClient
from mini_agent.llm.openai_client import OpenAIClient
from mini_agent.schema import LLMProvider


class _NonThinkingOpenAIClient(OpenAIClient):
    """同 OpenAIClient，只是显式关闭模型的思考模式.

    TokenHub / DeepSeek 上的 deepseek 系模型默认开启思考，不传 thinking 参数并不会关
    （实测不传时 reasoning_content 照样有几千字）。Mini-Agent 只有"开启"和"不传"
    两种状态，这里补上"关闭"。火山方舟、千帆等 OpenAI 兼容网关同样认这个参数。
    只覆盖发请求这一步，重试与响应解析沿用父类。
    """

    async def _make_api_request(self, api_messages, tools=None, max_tokens=None):
        params = {
            "model": self.model,
            "messages": api_messages,
            "extra_body": {"thinking": {"type": "disabled"}},
        }
        if tools:
            params["tools"] = self._convert_tools(tools)
        if max_tokens is not None:
            params["max_tokens"] = max_tokens
        return await self.client.chat.completions.create(**params)


def _disable_thinking(client: LLMClient, *, api_key: str, timeout: float | None) -> LLMClient:
    """把 LLMClient 里的 OpenAI 兼容客户端换成关闭思考的版本."""
    client._client = _NonThinkingOpenAIClient(
        api_key=api_key,
        api_base=client.api_base,
        model=client.model,
        timeout=timeout,
    )
    return client


def create_llm_client(timeout: float | None = None, *, thinking: bool = True) -> LLMClient:
    """Create LLM client based on settings.llm_provider.

    Args:
        timeout: Optional timeout in seconds for API calls.
        thinking: 是否开启模型的思考模式，默认开启（审查子 agent、总体报告沿用）。
            ``thinking=False`` 用于结构化整理类调用（审查汇总层的拆分 / 归组 /
            台账 / 对账）：这类调用的输出是短 JSON，实测思考 token 占输出的大头，
            关闭后单次调用从十几到几十秒降到几秒。

    Returns:
        Configured LLMClient instance.
    """
    settings = get_settings()

    if settings.llm_provider == "volcengine":
        client = LLMClient(
            api_key=settings.volcengine_api_key,
            provider=LLMProvider.OPENAI,
            api_base=settings.volcengine_api_base,
            model=settings.volcengine_model,
            reasoning_split=False,
            timeout=timeout,
        )
        # 这个分支此前不看 thinking：汇总层传 thinking=False 也照样带着思考跑
        # （37 号 P2）。网关不认 thinking 参数的部署（纯思考模型 / 老模型）把它关掉。
        if not thinking and settings.volcengine_disable_thinking:
            return _disable_thinking(client, api_key=settings.volcengine_api_key, timeout=timeout)
        return client

    if settings.llm_provider == "deepseek":
        client = LLMClient(
            api_key=settings.deepseek_api_key,
            provider=LLMProvider.OPENAI,
            api_base=settings.deepseek_api_base,
            model=settings.deepseek_model,
            reasoning_split=False,
            reasoning_mode="deepseek" if thinking else None,
            timeout=timeout,
        )
        return client if thinking else _disable_thinking(
            client, api_key=settings.deepseek_api_key, timeout=timeout,
        )

    # Tencent Cloud TokenHub: OpenAI 兼容协议，deepseek 系模型思考模式下同样
    # 返回 message.reasoning_content，复用 deepseek 的 reasoning 解析。
    if settings.llm_provider == "tencent":
        client = LLMClient(
            api_key=settings.tencent_api_key,
            provider=LLMProvider.OPENAI,
            api_base=settings.tencent_api_base,
            model=settings.tencent_model,
            reasoning_split=False,
            reasoning_mode="deepseek" if thinking else None,
            timeout=timeout,
        )
        return client if thinking else _disable_thinking(
            client, api_key=settings.tencent_api_key, timeout=timeout,
        )

    # Default: MiniMax
    return LLMClient(
        api_key=settings.mini_agent_api_key,
        provider=LLMProvider.OPENAI,
        api_base=settings.mini_agent_api_base,
        model=settings.mini_agent_model,
        reasoning_split=thinking,
        timeout=timeout,
    )
