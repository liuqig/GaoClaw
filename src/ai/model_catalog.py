from __future__ import annotations

"""
模型目录加载器：把模型表从源码搬到 `models.yaml`。

设计要点：
1. 配置文件缺失时回退到内置默认集，保证 pip 安装后（没有仓库根目录）也能跑；
2. 文件与内置默认集走同一条 `_build_catalog` 校验路径，避免两套解析逻辑漂移；
3. 加载结果进程内缓存，`reload()` 显式刷新（测试与热更新用）；
4. 所有字符串值支持 `${ENV_NAME}` 插值，密钥不落盘到配置文件。
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml

from .router import RoutingPolicy, split_model_ref
from .types import Cost, Model

# 显式指定配置文件路径的环境变量（便于多环境切换与测试）。
CONFIG_ENV_VAR = "GAOCLAW_MODELS_FILE"
CONFIG_FILENAME = "models.yaml"

# 每个模型必须提供的字段，缺一个都无法构造出可用的 Model。
REQUIRED_MODEL_FIELDS: tuple[str, ...] = (
    "id",
    "name",
    "api",
    "base_url",
    "reasoning",
    "input",
    "context_window",
    "max_tokens",
)

_ALLOWED_COST_FIELDS: tuple[str, ...] = ("input", "output", "cache_read", "cache_write")
_ALLOWED_MODALITIES: tuple[str, ...] = ("text", "image")

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


class ModelCatalogError(Exception):
    """模型目录相关错误的基类。"""


class ModelConfigError(ModelCatalogError):
    """配置文件不合法：YAML 语法、结构、必填字段、类型。"""


class MissingEnvVarError(ModelConfigError):
    """配置里引用了未定义的环境变量。"""


class ModelNotFoundError(ModelCatalogError, KeyError):
    """provider 或 model_id 不在目录里。

    继承 KeyError 是为了兼容旧版 `get_model` 的异常契约。
    """

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""


# 配置文件完全缺失时的保底模型集。只保留随包分发的真实模型，
# 演示用的自定义网关条目仅存在于 models.yaml 中。
_BUILTIN_MODELS: dict[str, Any] = {
    "providers": {
        "anthropic": {
            "models": {
                "claude-sonnet-4-5": {
                    "id": "claude-sonnet-4-5",
                    "name": "Claude Sonnet 4.5",
                    "api": "anthropic-messages",
                    "base_url": "https://api.anthropic.com",
                    "reasoning": True,
                    "input": ["text", "image"],
                    "context_window": 200_000,
                    "max_tokens": 8_192,
                    "cost": {"input": 3.0, "output": 15.0, "cache_read": 0.3, "cache_write": 3.75},
                },
                "glm-4.7": {
                    "id": "glm-4.7",
                    "name": "GLM-4.7",
                    "api": "anthropic-messages",
                    "base_url": "https://open.bigmodel.cn/api/anthropic",
                    "reasoning": True,
                    "input": ["text", "image"],
                    "context_window": 200_000,
                    "max_tokens": 8_192,
                    "cost": {"input": 0.6, "output": 2.2, "cache_read": 0.11, "cache_write": 0.0},
                },
            }
        },
        "openai-standard": {
            "models": {
                "gpt-4o-mini": {
                    "id": "gpt-4o-mini",
                    "name": "GPT-4o mini",
                    "api": "openai-standard",
                    "base_url": "https://api.openai.com/v1",
                    "reasoning": False,
                    "input": ["text", "image"],
                    "context_window": 128_000,
                    "max_tokens": 16_384,
                    "cost": {"input": 0.15, "output": 0.6, "cache_read": 0.075, "cache_write": 0.0},
                }
            }
        },
    }
}


@dataclass
class ModelCatalog:
    """一次加载得到的模型目录快照。"""

    models: dict[str, dict[str, Model]]
    source: str
    routing: dict[str, RoutingPolicy] | None = None
    default_policy: str | None = None

    def get_model(self, provider: str, model_id: str) -> Model:
        """获取单个模型，找不到抛 `ModelNotFoundError`（KeyError 子类）。"""
        provider_models = self.models.get(provider)
        if provider_models is None:
            known = ", ".join(self.models) or "<无>"
            raise ModelNotFoundError(
                f"未知 provider {provider!r}（配置来源：{self.source}）。"
                f"已配置的 provider：{known}。"
                f"请在 {CONFIG_FILENAME} 的 providers.{provider}.models 下添加模型，"
                f"或改用 get_providers() 返回的名字。"
            )
        try:
            return provider_models[model_id]
        except KeyError:
            known = ", ".join(provider_models) or "<无>"
            raise ModelNotFoundError(
                f"未知 model_id {model_id!r}（provider={provider!r}，配置来源：{self.source}）。"
                f"该 provider 下已配置的模型：{known}。"
                f"请在 {CONFIG_FILENAME} 的 providers.{provider}.models 下添加该模型。"
            ) from None

    def get_models(self, provider: str) -> list[Model]:
        """获取某 provider 的全部模型；provider 不存在时返回空列表。"""
        return list(self.models.get(provider, {}).values())

    def providers(self) -> list[str]:
        """按配置文件中的顺序列出 provider。"""
        return list(self.models.keys())


def resolve_config_path() -> Path:
    """解析配置文件路径（不保证存在）。

    优先级：`GAOCLAW_MODELS_FILE` > 项目根目录 > 当前工作目录。
    """
    override = os.environ.get(CONFIG_ENV_VAR)
    if override:
        return Path(override).expanduser()
    project_root = Path(__file__).resolve().parents[2] / CONFIG_FILENAME
    if project_root.is_file():
        return project_root
    return Path.cwd() / CONFIG_FILENAME


def load_catalog(path: str | Path | None = None) -> ModelCatalog:
    """从磁盘加载模型目录，不读写缓存。

    `path` 为空时按 `resolve_config_path()` 解析；文件不存在则回退内置默认集。
    """
    config_path = Path(path).expanduser() if path is not None else resolve_config_path()
    if not config_path.is_file():
        return _build_catalog(_BUILTIN_MODELS, source=f"<builtin，未找到 {config_path}>")
    text = config_path.read_text(encoding="utf-8")
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ModelConfigError(
            f"无法解析 {config_path}：YAML 语法错误 —— {exc}。"
            f"请检查缩进是否一致（用空格不用 Tab）、字符串里的冒号是否加引号。"
        ) from exc
    return _build_catalog(raw, source=str(config_path))


def _build_catalog(raw: Any, source: str) -> ModelCatalog:
    if not isinstance(raw, dict):
        raise ModelConfigError(
            f"{source} 的顶层必须是一个映射（providers: ...），当前是 {type(raw).__name__}。"
        )
    interpolated = _interpolate(raw, "$", source)
    providers_raw = interpolated.get("providers")
    if not isinstance(providers_raw, dict) or not providers_raw:
        raise ModelConfigError(
            f"{source} 缺少 providers 段（或为空）。期望结构：providers.<provider>.models.<model_id>。"
        )

    models: dict[str, dict[str, Model]] = {}
    for provider_name, provider_raw in providers_raw.items():
        provider = str(provider_name)
        if not isinstance(provider_raw, dict):
            raise ModelConfigError(f"{source} 的 providers.{provider} 必须是映射，当前是 {type(provider_raw).__name__}。")
        models_raw = provider_raw.get("models")
        if not isinstance(models_raw, dict) or not models_raw:
            raise ModelConfigError(
                f"{source} 的 providers.{provider} 缺少 models 段（或为空）。"
                f"期望结构：providers.{provider}.models.<model_id>。"
            )
        models[provider] = {
            str(model_key): _build_model(provider, str(model_key), model_raw, source)
            for model_key, model_raw in models_raw.items()
        }
    routing, default_policy = _build_routing(interpolated.get("routing"), models, source)
    return ModelCatalog(models=models, source=source, routing=routing, default_policy=default_policy)


def _build_routing(
    raw: Any,
    models: dict[str, dict[str, Model]],
    source: str,
) -> tuple[dict[str, RoutingPolicy] | None, str | None]:
    """解析顶层 `routing:` 段。没有该段时返回 (None, None)，行为与加路由之前完全一致。"""
    if raw is None:
        return None, None
    where = f"{source} 的 routing"
    if not isinstance(raw, dict):
        raise ModelConfigError(f"{where} 必须是映射，当前是 {type(raw).__name__}。")
    if _as_optional_bool(raw.get("disabled"), f"{where}.disabled"):
        return None, None
    policies_raw = raw.get("policies")
    if not isinstance(policies_raw, dict) or not policies_raw:
        raise ModelConfigError(
            f"{where} 缺少 policies 段（或为空）。期望结构：routing.policies.<name>.primary。"
            f"想临时关掉整条路由请写 routing.disabled: true。"
        )
    policies = {
        str(name): _build_policy(str(name), policy_raw, models, source, f"{where}.policies.{name}")
        for name, policy_raw in policies_raw.items()
    }
    default_policy = raw.get("default_policy")
    if default_policy is None:
        return policies, None
    default_policy = str(default_policy)
    if default_policy not in policies:
        known = ", ".join(policies) or "<无>"
        raise ModelConfigError(
            f"{where}.default_policy 指向不存在的策略 {default_policy!r}。已配置的策略：{known}。"
            f"请改成其中之一，或在 {CONFIG_FILENAME} 的 routing.policies 下添加该策略。"
        )
    return policies, default_policy


def _build_policy(
    name: str,
    raw: Any,
    models: dict[str, dict[str, Model]],
    source: str,
    where: str,
) -> RoutingPolicy:
    if not isinstance(raw, dict):
        raise ModelConfigError(f"{where} 必须是映射，当前是 {type(raw).__name__}。")
    primary = raw.get("primary")
    if not isinstance(primary, str) or not primary.strip():
        raise ModelConfigError(f"{where} 缺少 primary，期望形如 primary: anthropic/claude-sonnet-4-5。")
    _require_model_ref(primary.strip(), models, source, f"{where}.primary")

    fallbacks_raw = raw.get("fallbacks") or []
    if isinstance(fallbacks_raw, str):
        fallbacks_raw = [fallbacks_raw]
    if not isinstance(fallbacks_raw, list):
        raise ModelConfigError(f"{where}.fallbacks 必须是列表，当前是 {type(fallbacks_raw).__name__}。")
    fallbacks: list[str] = []
    for index, ref in enumerate(fallbacks_raw):
        if not isinstance(ref, str):
            raise ModelConfigError(f"{where}.fallbacks[{index}] 必须是字符串，当前是 {type(ref).__name__}。")
        _require_model_ref(ref.strip(), models, source, f"{where}.fallbacks[{index}]")
        fallbacks.append(ref.strip())

    max_attempts = _as_int(raw.get("max_attempts", 3), f"{where}.max_attempts")
    if max_attempts < 1:
        raise ModelConfigError(f"{where}.max_attempts 必须 >= 1，当前是 {max_attempts}。")
    return RoutingPolicy(
        name=name,
        primary=primary.strip(),
        fallbacks=fallbacks,
        max_attempts=max_attempts,
        base_delay_ms=_as_int(raw.get("base_delay_ms", 800), f"{where}.base_delay_ms"),
        max_delay_ms=_as_int(raw.get("max_delay_ms", 8000), f"{where}.max_delay_ms"),
        jitter=_as_optional_bool(raw.get("jitter"), f"{where}.jitter", default=True),
        disabled=_as_optional_bool(raw.get("disabled"), f"{where}.disabled"),
    )


def _require_model_ref(ref: str, models: dict[str, dict[str, Model]], source: str, where: str) -> None:
    try:
        provider, model_id = split_model_ref(ref)
    except ValueError as exc:
        raise ModelConfigError(f"{where} 的模型引用不合法（配置来源：{source}）：{exc}") from exc
    if model_id in models.get(provider, {}):
        return
    known = ", ".join(f"{name}/{key}" for name, table in models.items() for key in table) or "<无>"
    raise ModelConfigError(
        f"{where} 引用了不存在的模型 {ref!r}（配置来源：{source}）。"
        f"已配置的模型：{known}。"
        f"请在 {CONFIG_FILENAME} 的 providers.{provider}.models 下添加 {model_id!r}，"
        f"或把 {where} 改成上面列出的某个引用。"
    )


def _build_model(provider: str, model_key: str, raw: Any, source: str) -> Model:
    where = f"{source} 的 providers.{provider}.models.{model_key}"
    if not isinstance(raw, dict):
        raise ModelConfigError(f"{where} 必须是映射，当前是 {type(raw).__name__}。")
    missing = [name for name in REQUIRED_MODEL_FIELDS if name not in raw]
    if missing:
        raise ModelConfigError(
            f"{where} 缺少必填字段：{', '.join(missing)}。"
            f"每个模型至少需要 {', '.join(REQUIRED_MODEL_FIELDS)}。"
        )

    return Model(
        id=str(raw["id"]),
        name=str(raw["name"]),
        api=str(raw["api"]),
        provider=str(raw.get("provider") or provider),
        base_url=str(raw["base_url"]),
        reasoning=_as_bool(raw["reasoning"], f"{where}.reasoning"),
        input=_as_modalities(raw["input"], f"{where}.input"),
        context_window=_as_int(raw["context_window"], f"{where}.context_window"),
        max_tokens=_as_int(raw["max_tokens"], f"{where}.max_tokens"),
        cost=_as_cost(raw.get("cost"), where),
        headers=_as_str_map(raw.get("headers"), f"{where}.headers"),
        compat=_as_str_map(raw.get("compat"), f"{where}.compat"),
    )


def _as_cost(raw: Any, where: str) -> Cost:
    if raw is None:
        return Cost()
    if not isinstance(raw, dict):
        raise ModelConfigError(
            f"{where}.cost 必须是映射，例如 cost: {{input: 3.0, output: 15.0}}，当前是 {type(raw).__name__}。"
        )
    unknown = [key for key in raw if key not in _ALLOWED_COST_FIELDS]
    if unknown:
        raise ModelConfigError(
            f"{where}.cost 含未知字段：{', '.join(map(str, unknown))}。"
            f"可用字段：{', '.join(_ALLOWED_COST_FIELDS)}（单位：美元 / 每百万 token）。"
        )
    return Cost(**{key: _as_float(value, f"{where}.cost.{key}") for key, value in raw.items()})


def _as_modalities(raw: Any, where: str) -> list[Literal["text", "image"]]:
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list) or not raw:
        raise ModelConfigError(
            f"{where} 必须是非空列表或单个字符串，可用值：{', '.join(_ALLOWED_MODALITIES)}。"
        )
    result: list[Literal["text", "image"]] = []
    for item in raw:
        if item not in _ALLOWED_MODALITIES:
            raise ModelConfigError(
                f"{where} 含不支持的模态 {item!r}，可用值：{', '.join(_ALLOWED_MODALITIES)}。"
            )
        result.append(item)
    return result


def _as_str_map(raw: Any, where: str) -> dict[str, Any] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ModelConfigError(f"{where} 必须是映射，当前是 {type(raw).__name__}。")
    return {str(key): value for key, value in raw.items()}


def _as_int(raw: Any, where: str) -> int:
    if isinstance(raw, bool):
        raise ModelConfigError(f"{where} 必须是整数，当前是布尔值。")
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ModelConfigError(f"{where} 必须是整数，当前是 {raw!r}。") from exc


def _as_float(raw: Any, where: str) -> float:
    if isinstance(raw, bool):
        raise ModelConfigError(f"{where} 必须是数字，当前是布尔值。")
    try:
        return float(raw)
    except (TypeError, ValueError) as exc:
        raise ModelConfigError(f"{where} 必须是数字，当前是 {raw!r}。") from exc


def _as_bool(raw: Any, where: str) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str) and raw.strip().lower() in ("true", "false"):
        return raw.strip().lower() == "true"
    raise ModelConfigError(f"{where} 必须是 true 或 false，当前是 {raw!r}。")


def _as_optional_bool(raw: Any, where: str, default: bool = False) -> bool:
    if raw is None:
        return default
    return _as_bool(raw, where)


def _interpolate(value: Any, path: str, source: str) -> Any:
    """递归把 `${ENV_NAME}` 替换成环境变量值，未定义则报错。"""
    if isinstance(value, str):
        return _ENV_PATTERN.sub(lambda match: _lookup_env(match.group(1), path, source), value)
    if isinstance(value, list):
        return [_interpolate(item, f"{path}[{index}]", source) for index, item in enumerate(value)]
    if isinstance(value, dict):
        return {key: _interpolate(item, f"{path}.{key}", source) for key, item in value.items()}
    return value


def _lookup_env(name: str, path: str, source: str) -> str:
    value = os.environ.get(name)
    if value is None:
        raise MissingEnvVarError(
            f"{source} 的字段 {path} 引用了未定义的环境变量 ${{{name}}}。"
            f"请先设置环境变量 {name}（例如在 .env / 启动脚本里导出），"
            f"或把该字段改成字面量。"
        )
    return value


_cached_catalog: ModelCatalog | None = None


def get_catalog() -> ModelCatalog:
    """返回进程内缓存的模型目录，首次调用时才读盘。"""
    global _cached_catalog
    if _cached_catalog is None:
        _cached_catalog = load_catalog()
    return _cached_catalog


def reload(path: str | Path | None = None) -> ModelCatalog:
    """强制重新加载并刷新缓存（测试、配置热更新用）。"""
    global _cached_catalog
    _cached_catalog = load_catalog(path)
    return _cached_catalog


def get_routing_policy(name: str | None = None) -> RoutingPolicy | None:
    """取一条路由策略；`name` 为空时取 `routing.default_policy`。

    没有 `routing:` 段（或整段 `disabled: true`）时返回 None，调用方据此走原路径。
    返回的策略可能带 `disabled: true`（单条策略被关掉），由调用方决定是否使用。
    """
    catalog = get_catalog()
    if not catalog.routing:
        return None
    if name is None:
        name = catalog.default_policy
        if name is None:
            return None
    policy = catalog.routing.get(name)
    if policy is None:
        known = ", ".join(catalog.routing) or "<无>"
        raise ModelConfigError(
            f"未知的路由策略 {name!r}（配置来源：{catalog.source}）。已配置的策略：{known}。"
            f"请在 {CONFIG_FILENAME} 的 routing.policies 下添加该策略。"
        )
    return policy
