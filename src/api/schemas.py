from __future__ import annotations

"""
HTTP 接口的请求/响应模型。

每个字段都带 description：它直接渲染进 /docs，是这层对外契约的文档本体。
"""

from importlib import metadata
from typing import Any

from pydantic import BaseModel, Field, field_validator

_FALLBACK_VERSION = "0.0.0"


def package_version() -> str:
    """读已安装包的版本；元数据缺失时回退，避免接口因为打包方式而启动失败。"""

    try:
        return metadata.version("gaoclaw")
    except metadata.PackageNotFoundError:
        return _FALLBACK_VERSION


API_VERSION = package_version()


class CostInfo(BaseModel):
    """模型单价，单位：美元 / 百万 token。"""

    input: float = Field(0.0, description="输入 token 单价（美元 / 百万 token）")
    output: float = Field(0.0, description="输出 token 单价（美元 / 百万 token）")
    cache_read: float = Field(0.0, description="命中缓存的输入 token 单价（美元 / 百万 token）")
    cache_write: float = Field(0.0, description="写入缓存的 token 单价（美元 / 百万 token）")


class ModelInfo(BaseModel):
    """单个模型的静态信息，来自 models.yaml。"""

    id: str = Field(..., description="模型 ID，作为请求体里的 model 字段发给上游")
    name: str = Field(..., description="展示名")
    api: str = Field(..., description="协议实现：anthropic-messages / openai-standard 等")
    provider: str = Field(..., description="所属 provider（models.yaml 里 providers 的键）")
    base_url: str = Field(..., description="上游地址，官方服务或自建网关")
    context_window: int = Field(..., description="上下文窗口（token）")
    max_tokens: int = Field(..., description="单次输出上限（token）")
    reasoning: bool = Field(..., description="是否支持推理/思考输出")
    input: list[str] = Field(..., description="支持的输入模态：text / image")
    cost: CostInfo = Field(..., description="单价，单位：美元 / 百万 token")


class ModelsResponse(BaseModel):
    """`GET /v1/models` 的响应。"""

    providers: list[str] = Field(..., description="已配置的 provider 列表")
    models: list[ModelInfo] = Field(..., description="全部已配置模型的扁平列表")


class HealthResponse(BaseModel):
    """`GET /healthz` 的响应；不返回任何密钥信息。"""

    status: str = Field(..., description="固定为 ok")
    version: str = Field(..., description="GaoClaw 包版本")
    read_only: bool = Field(..., description="当前进程是否处于只读模式")
    provider: str = Field(..., description="默认 provider")
    model_id: str = Field(..., description="默认模型 ID")


class SessionSummary(BaseModel):
    """会话摘要，来自磁盘上的会话目录。"""

    session_id: str = Field(..., description="会话 ID")
    created_at: str | None = Field(None, description="创建时间（UTC ISO8601）；旧数据可能缺失")
    message_count: int | None = Field(None, description="会话树里的消息条数")
    last_usage: dict[str, Any] | None = Field(
        None, description="最近一次 LLM 调用的用量；只有活跃会话（会话池）才能提供，本层只读端点返回 null"
    )
    cumulative_usage: dict[str, Any] | None = Field(
        None, description="会话累积用量；同样只有活跃会话才能提供，本层只读端点返回 null"
    )


class SessionDetail(SessionSummary):
    """`GET /v1/sessions/{session_id}` 的响应：摘要 + 元数据 + entry 列表。"""

    updated_at: str | None = Field(None, description="最近更新时间（UTC ISO8601）")
    provider: str | None = Field(None, description="会话创建时的 provider")
    model_id: str | None = Field(None, description="会话创建时的模型 ID")
    leaf_id: str | None = Field(None, description="当前叶子 entry id（fork 的默认分叉点）")
    entries: list[dict[str, Any]] = Field(..., description="会话树里的 entry 列表（含 depth / is_leaf / preview）")


class SessionsResponse(BaseModel):
    """`GET /v1/sessions` 的响应。"""

    sessions: list[SessionSummary] = Field(..., description="按创建时间倒序排列的会话摘要")


class SessionTreeResponse(BaseModel):
    """`GET /v1/sessions/{session_id}/tree` 的响应。"""

    session_id: str = Field(..., description="会话 ID")
    tree: list[dict[str, Any]] = Field(..., description="按 parent_id 组织成树的 entry 节点（每个节点含 children）")


class ForkRequest(BaseModel):
    """`POST /v1/sessions/{session_id}/fork` 的请求体。"""

    entry_id: str = Field(..., description="分叉点 entry id；从该 entry 起的历史会复制进新会话")


class ForkResponse(BaseModel):
    """`POST /v1/sessions/{session_id}/fork` 的响应。"""

    session_id: str = Field(..., description="新会话 ID")


class UsageResponse(BaseModel):
    """`GET /v1/usage` 的响应。"""

    by: str = Field(..., description="实际使用的分组维度：model / day / session")
    groups: dict[str, dict[str, Any]] = Field(..., description="分组键 → 该组的 calls / token 明细 / cost_usd")
    total: dict[str, Any] = Field(..., description="所有分组的合计")


class ChatRequest(BaseModel):
    """`POST /v1/chat` 与 `POST /v1/chat/stream` 的请求体。

    刻意**不声明** `read_only` / `workspace`：这两项是服务端策略，客户端多传的字段
    会被 Pydantic 直接丢弃（默认 `extra="ignore"`），既不能覆盖也不能被误当成有效参数。
    """

    prompt: str = Field(..., description="用户消息正文；空字符串或纯空白会返回 422")
    session_id: str | None = Field(None, description="要恢复的会话 ID；不传则新建会话并返回新 ID")
    provider: str | None = Field(None, description="覆盖 provider；不传则用服务端配置")
    model_id: str | None = Field(None, description="覆盖模型 ID；不传则用服务端配置")
    system_prompt: str | None = Field(None, description="覆盖系统提示词；不传则用工作区资源或会话元数据")

    @field_validator("prompt")
    @classmethod
    def _reject_blank_prompt(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prompt 不能为空或纯空白")
        return value


class ChatCost(BaseModel):
    """一轮对话的花费（美元），取自最后一次 LLM 调用的 usage.cost。"""

    input: float = Field(0.0, description="输入侧花费（美元）")
    output: float = Field(0.0, description="输出侧花费（美元）")
    total: float = Field(0.0, description="总花费（美元）")


class ChatResponse(BaseModel):
    """`POST /v1/chat` 的响应。"""

    session_id: str = Field(..., description="本轮对话所属的会话 ID（新建时即为新 ID）")
    text: str = Field(..., description="最终助手消息里的文本内容（拼接所有 text 块）")
    stop_reason: str = Field(..., description="最后一次 LLM 调用的结束原因：stop / toolUse / length / error 等")
    usage: dict[str, Any] = Field(..., description="最近一次 LLM 调用的 token 明细；无调用时为空对象")
    cost: ChatCost = Field(..., description="最近一次 LLM 调用的花费")
    read_only: bool = Field(..., description="服务端实际生效的只读开关；客户端无法通过请求体改变它")


class ErrorBody(BaseModel):
    """错误体。"""

    code: str = Field(..., description="机器可读的错误码，如 unauthorized / not_found / internal_error")
    message: str = Field(..., description="人类可读的错误说明")


class ErrorResponse(BaseModel):
    """所有非 2xx 响应的统一结构。"""

    error: ErrorBody = Field(..., description="错误详情")
