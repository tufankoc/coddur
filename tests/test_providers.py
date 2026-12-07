from __future__ import annotations

from pathlib import Path

import pytest

from coddur import providers
from coddur.config import CoddurConfig, load_config
from coddur.engine import PipelineEngine
from coddur.orchestrator import build_aider_env
from coddur.pipeline import (
    AgentStage,
    apply_preset,
    load_default_pipeline,
    load_presets,
)
from coddur.providers import (
    ProviderError,
    ProviderNotConfigured,
    extract_reply,
    is_chat_model,
    provider_settings,
    resolve_provider,
)


def test_extract_reply_handles_content_reasoning_and_lists() -> None:
    assert extract_reply({"choices": [{"message": {"content": "hello"}}]}) == "hello"
    # Akıl yürütme modeli content=None döndürürse reasoning_content kullanılır
    assert (
        extract_reply({"choices": [{"message": {"content": None, "reasoning_content": "think"}}]})
        == "think"
    )
    # Çok kipli içerik listesi birleştirilir
    assert (
        extract_reply({"choices": [{"message": {"content": [{"text": "a"}, {"text": "b"}]}}]})
        == "ab"
    )
    with pytest.raises(ProviderError):
        extract_reply({"choices": []})
    with pytest.raises(ProviderError):
        extract_reply({"choices": [{"message": {"content": ""}, "finish_reason": "length"}]})


def test_is_chat_model_filters_embeddings_and_guards() -> None:
    assert is_chat_model("nvidia/nemotron-3.5-lightning-30b-a3b") is True
    assert is_chat_model("poolside/laguna-xs-2.1") is True
    assert is_chat_model("nvidia/llama-3.2-nv-embedqa-1b-v1") is False
    assert is_chat_model("nvidia/nemotron-3.5-content-safety") is False
    assert is_chat_model("nvidia/nvclip") is False


def test_provider_settings_merges_defaults_with_yaml_override() -> None:
    cfg = load_config()
    nv = provider_settings(cfg, "nvidia")
    assert nv.kind == "cloud"
    assert nv.free is True
    assert nv.max_rpm == 40
    assert nv.base_url == "https://integrate.api.nvidia.com/v1"

    # YAML yalnızca birkaç alanı ezse bile varsayılanlar korunur
    partial = CoddurConfig.model_validate({"providers": {"nvidia": {"max_rpm": 10}}})
    merged = provider_settings(partial, "nvidia")
    assert merged.max_rpm == 10
    assert merged.default_model == "nvidia/nemotron-3.5-lightning-30b-a3b"
    assert merged.base_url.endswith("/v1")


def test_resolve_provider_requires_key_and_reads_secret(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(providers, "SECRETS_PATH", tmp_path / "secrets.json")
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    cfg = CoddurConfig.model_validate({"providers": {"nvidia": {}}})

    with pytest.raises(ProviderNotConfigured):
        resolve_provider(cfg, "nvidia")

    providers.write_provider_secret("nvidia", "nvapi-test-key-123")
    resolved = resolve_provider(cfg, "nvidia")
    assert resolved.api_key == "nvapi-test-key-123"
    assert resolved.kind == "cloud"
    assert resolved.timeout >= 60

    # Ortam değişkeni dosyadaki anahtardan önce gelir
    monkeypatch.setenv("NVIDIA_API_KEY", "nvapi-from-env")
    assert resolve_provider(cfg, "nvidia").api_key == "nvapi-from-env"


def test_provider_status_uses_live_catalog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(providers, "SECRETS_PATH", tmp_path / "secrets.json")
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    providers.write_provider_secret("nvidia", "nvapi-test-key-123")
    cfg = CoddurConfig.model_validate({"providers": {"nvidia": {}}})
    monkeypatch.setattr(
        providers,
        "fetch_model_catalog",
        lambda provider, timeout=12.0: [
            {"id": "nvidia/nemotron-3.5-bolt-e4b", "label": "Bolt", "kind": "chat", "context": 32768, "roles": [], "note": ""}
        ],
    )
    status = providers.provider_status(cfg, "nvidia")
    assert status["online"] is True
    assert status["key_set"] is True
    assert status["models"][0]["id"] == "nvidia/nemotron-3.5-bolt-e4b"


def test_presets_apply_provider_and_models_but_keep_prompts() -> None:
    presets = load_presets()
    ids = [p["id"] for p in presets]
    assert {"local_5060", "nvidia_free", "hybrid_cloud_brain", "nvidia_heavy"} <= set(ids)

    defaults = load_default_pipeline()
    original_coder_prompt = next(s for s in defaults if s.role == "coder").system_prompt
    staged = apply_preset(defaults, "nvidia_free")

    coder = next(s for s in staged if s.role == "coder")
    lead = next(s for s in staged if s.role == "lead")
    assert coder.provider == "nvidia"
    assert coder.model == "poolside/laguna-xs-2.1"
    assert coder.editor_model == "poolside/laguna-xs-2.1"
    assert coder.fallback_provider == "lmstudio"
    assert lead.disable_thinking is True
    assert coder.system_prompt == original_coder_prompt

    with pytest.raises(KeyError):
        apply_preset(defaults, "does_not_exist")


def test_fallback_stage_switches_provider_and_stops_loop() -> None:
    stage = AgentStage(
        role="coder",
        label="Coder",
        provider="nvidia",
        model="poolside/laguna-xs-2.1",
        editor_model="poolside/laguna-xs-2.1",
        fallback_provider="lmstudio",
        fallback_model="qwen2.5-coder-14b-instruct",
    )
    fallback = PipelineEngine._fallback_stage(stage)
    assert fallback is not None
    assert fallback.provider == "lmstudio"
    assert fallback.model == "qwen2.5-coder-14b-instruct"
    assert fallback.editor_model == "qwen2.5-coder-14b-instruct"
    assert fallback.fallback_provider is None
    assert fallback.fallback_model is None

    # Yedek tanımlı değilse None; aynı sağlayıcı+model ise döngü engellenir
    assert PipelineEngine._fallback_stage(AgentStage(role="lead", label="L", model="m")) is None
    same = AgentStage(
        role="lead",
        label="L",
        provider="nvidia",
        model="m",
        fallback_provider="nvidia",
        fallback_model="m",
    )
    assert PipelineEngine._fallback_stage(same) is None


def test_build_aider_env_accepts_cloud_override() -> None:
    cfg = load_config()
    env = build_aider_env(cfg, base_url="https://integrate.api.nvidia.com/v1/", api_key="nvapi-x")
    assert env["OPENAI_API_BASE"] == "https://integrate.api.nvidia.com/v1"
    assert env["OPENAI_API_KEY"] == "nvapi-x"

    default_env = build_aider_env(cfg)
    assert default_env["OPENAI_API_KEY"] == "lm-studio"


def test_group_todos_by_model_separates_same_model_on_different_providers() -> None:
    from coddur.engine import group_todos_by_model

    by_role = {
        "coder": AgentStage(
            role="coder", label="C", provider="nvidia", model="shared-model", editor_model="shared-model"
        ),
        "uncensored": AgentStage(
            role="uncensored", label="U", provider="lmstudio", model="shared-model"
        ),
    }
    grouped = group_todos_by_model(
        [
            {"index": 1, "assigned_to": "coder", "title": "a"},
            {"index": 2, "assigned_to": "uncensored", "title": "b"},
        ],
        by_role,
    )
    assert len(grouped) == 2
    assert grouped[0][0] == "coder"
    assert grouped[1][0] == "uncensored"


def test_parse_file_blocks_supports_headers_fences_and_json() -> None:
    from coddur.direct_coder import parse_file_blocks

    header_reply = (
        "### FILE: pkg/app.py\n```python\nprint('hi')\n```\n"
        "### FILE: tests/test_app.py\n```python\ndef test_x():\n    assert True\n```"
    )
    blocks = parse_file_blocks(header_reply)
    assert [b[0] for b in blocks] == ["pkg/app.py", "tests/test_app.py"]
    assert blocks[0][1].strip() == "print('hi')"

    fence_reply = "```python src/main.py\nprint(1)\n```"
    blocks = parse_file_blocks(fence_reply)
    assert blocks[0][0] == "src/main.py"

    json_reply = '{"files": {"a.txt": "hello"}}'
    assert parse_file_blocks(json_reply) == [("a.txt", "hello")]

    assert parse_file_blocks("no files here") == []


def test_parse_file_blocks_rejects_path_traversal() -> None:
    from coddur.direct_coder import parse_file_blocks

    reply = "### FILE: ../evil.py\n```python\nprint('x')\n```"
    assert parse_file_blocks(reply) == []


def test_apply_file_blocks_stays_inside_workspace(tmp_path: Path) -> None:
    from coddur.direct_coder import apply_file_blocks

    written = apply_file_blocks(tmp_path, [("sub/new.py", "x = 1\n"), ("../escape.py", "bad")])
    assert written == ["sub/new.py"]
    assert (tmp_path / "sub" / "new.py").read_text() == "x = 1\n"
    assert not (tmp_path.parent / "escape.py").exists()
