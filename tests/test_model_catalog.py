from __future__ import annotations

"""
`ai.model_catalog` 加载器测试：yaml 加载、环境变量插值、回退、报错、缓存刷新。
"""

from pathlib import Path

import pytest

from ai import model_catalog
from ai.model_catalog import (
    MissingEnvVarError,
    ModelCatalog,
    ModelConfigError,
    ModelNotFoundError,
    get_catalog,
    load_catalog,
    reload,
)

_MINIMAL = """
providers:
  demo:
    models:
      demo-small:
        id: demo-small
        name: Demo Small
        api: openai-standard
        base_url: https://demo.example.com/v1
        reasoning: false
        input: [text]
        context_window: 8000
        max_tokens: 1024
        cost:
          input: 0.5
          output: 1.5
        headers:
          X-Tenant: gaoclaw
"""


def _write(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _restore_catalog(monkeypatch: pytest.MonkeyPatch):
    """每个用例结束后把全局缓存还原成真实配置，避免用例互相污染。"""
    yield
    monkeypatch.delenv(model_catalog.CONFIG_ENV_VAR, raising=False)
    reload()


def test_load_catalog_from_yaml(tmp_path: Path) -> None:
    config = _write(tmp_path / "models.yaml", _MINIMAL)

    catalog = load_catalog(config)

    assert isinstance(catalog, ModelCatalog)
    model = catalog.get_model("demo", "demo-small")
    assert model.id == "demo-small"
    assert model.name == "Demo Small"
    assert model.api == "openai-standard"
    assert model.provider == "demo"
    assert model.base_url == "https://demo.example.com/v1"
    assert model.reasoning is False
    assert model.input == ["text"]
    assert model.context_window == 8000
    assert model.max_tokens == 1024
    assert model.cost.input == 0.5
    assert model.cost.output == 1.5
    assert model.headers == {"X-Tenant": "gaoclaw"}
    assert catalog.providers() == ["demo"]
    assert [m.id for m in catalog.get_models("demo")] == ["demo-small"]
    assert catalog.get_models("nope") == []


def test_env_interpolation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEMO_BASE_URL", "https://relay.example.com/v1")
    monkeypatch.setenv("DEMO_KEY", "sk-test-123")
    config = _write(
        tmp_path / "models.yaml",
        """
providers:
  demo:
    models:
      demo-small:
        id: demo-small
        name: Demo Small
        api: openai-standard
        base_url: ${DEMO_BASE_URL}
        reasoning: false
        input: [text]
        context_window: 8000
        max_tokens: 1024
        headers:
          Authorization: Bearer ${DEMO_KEY}
""",
    )

    model = load_catalog(config).get_model("demo", "demo-small")

    assert model.base_url == "https://relay.example.com/v1"
    assert model.headers == {"Authorization": "Bearer sk-test-123"}


def test_missing_env_var_reports_field_and_name(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("DEMO_MISSING_KEY", raising=False)
    config = _write(
        tmp_path / "models.yaml",
        _MINIMAL.replace("https://demo.example.com/v1", "${DEMO_MISSING_KEY}"),
    )

    with pytest.raises(MissingEnvVarError) as excinfo:
        load_catalog(config)

    message = str(excinfo.value)
    assert "DEMO_MISSING_KEY" in message
    assert "base_url" in message
    assert str(config) in message


def test_missing_yaml_falls_back_to_builtin(tmp_path: Path) -> None:
    catalog = load_catalog(tmp_path / "does-not-exist.yaml")

    assert "builtin" in catalog.source
    assert catalog.get_model("anthropic", "claude-sonnet-4-5").api == "anthropic-messages"
    assert catalog.get_model("anthropic", "glm-4.7").base_url == "https://open.bigmodel.cn/api/anthropic"
    assert catalog.get_model("openai-standard", "gpt-4o-mini").max_tokens == 16384
    assert catalog.providers() == ["anthropic", "openai-standard"]


def test_unknown_model_and_provider_raise_with_hint(tmp_path: Path) -> None:
    catalog = load_catalog(_write(tmp_path / "models.yaml", _MINIMAL))

    with pytest.raises(ModelNotFoundError) as model_exc:
        catalog.get_model("demo", "nope")
    assert "nope" in str(model_exc.value)
    assert "demo-small" in str(model_exc.value)

    with pytest.raises(ModelNotFoundError) as provider_exc:
        catalog.get_model("nope", "demo-small")
    assert "nope" in str(provider_exc.value)
    assert "demo" in str(provider_exc.value)

    # 兼容旧契约：调用方按 KeyError 捕获仍然成立。
    assert isinstance(model_exc.value, KeyError)


def test_yaml_syntax_error_mentions_file(tmp_path: Path) -> None:
    config = _write(tmp_path / "models.yaml", "providers: [unclosed\n  - oops\n")

    with pytest.raises(ModelConfigError) as excinfo:
        load_catalog(config)

    assert str(config) in str(excinfo.value)
    assert "YAML" in str(excinfo.value)


def test_missing_required_field_is_reported(tmp_path: Path) -> None:
    config = _write(tmp_path / "models.yaml", _MINIMAL.replace("        max_tokens: 1024\n", ""))

    with pytest.raises(ModelConfigError) as excinfo:
        load_catalog(config)

    message = str(excinfo.value)
    assert "max_tokens" in message
    assert "providers.demo.models.demo-small" in message


def test_reload_picks_up_changes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config = _write(tmp_path / "models.yaml", _MINIMAL)
    monkeypatch.setenv(model_catalog.CONFIG_ENV_VAR, str(config))

    first = reload()
    assert [m.id for m in first.get_models("demo")] == ["demo-small"]

    # 缓存生效：直接改文件，get_catalog 仍返回旧快照。
    _write(config, _MINIMAL + "      demo-large:\n        id: demo-large\n        name: Demo Large\n"
                             "        api: openai-standard\n        base_url: https://demo.example.com/v1\n"
                             "        reasoning: false\n        input: [text]\n        context_window: 16000\n"
                             "        max_tokens: 2048\n")
    assert [m.id for m in get_catalog().get_models("demo")] == ["demo-small"]

    reloaded = reload()
    assert [m.id for m in reloaded.get_models("demo")] == ["demo-small", "demo-large"]
    assert reloaded.get_model("demo", "demo-large").context_window == 16000


def test_project_models_yaml_is_valid() -> None:
    catalog = load_catalog()

    assert catalog.source.endswith("models.yaml")
    assert catalog.providers() == ["anthropic", "openai-standard", "my-gateway"]
    assert catalog.get_model("anthropic", "claude-sonnet-4-5").cost.output == 15.0
    assert catalog.get_model("anthropic", "glm-4.7").base_url == "https://open.bigmodel.cn/api/anthropic"
    assert catalog.get_model("openai-standard", "gpt-4o-mini").context_window == 128000
    assert catalog.get_model("my-gateway", "demo-gpt-4o").api == "openai-standard"


def test_compat_layer_keeps_signatures() -> None:
    from ai.models import get_model, get_models, get_providers

    model = get_model("anthropic", "glm-4.7")
    assert model.id == "glm-4.7"
    assert get_model("anthropic", "glm-4.7") is model
    assert {m.id for m in get_models("anthropic")} == {"claude-sonnet-4-5", "glm-4.7"}
    assert "anthropic" in get_providers()
