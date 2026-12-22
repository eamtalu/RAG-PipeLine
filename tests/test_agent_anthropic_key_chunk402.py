"""Chunk 402: the direct Anthropic client gets its key from the settings, not the process.

The Teams consumer process loads only its own environment file through systemd; the app reads
the server's `.env` into its settings, not into the process environment. So a client that
looks for ANTHROPIC_API_KEY in the process environment found nothing there, and every routed
question would have failed at the classifier. The key now travels from the settings snapshot
to the adapter, and it never appears in a printed or logged form of the settings.
"""

import dataclasses

from app.agent.contracts import ModelSettings
from app.agent.gateway.context import snapshot_settings
from app.agent.router.providers import adapter_for

KEY = "sk-ant-test-0000"


def _settings(name="anthropic:claude-haiku-5-5", **fields) -> ModelSettings:
    return ModelSettings(name=name, ollama_base_url="", think=False, context_tokens=4000,
                         bedrock_region="eu-west-2", max_tokens=600, **fields)


def test_the_direct_client_is_given_the_key_from_the_settings():
    arguments = adapter_for("anthropic:claude-haiku-5-5").arguments(
        _settings(anthropic_api_key=KEY, anthropic_workspace_id="wrkspc_example"))
    assert arguments == {"api_key": KEY,
                         "default_headers": {"anthropic-workspace-id": "wrkspc_example"}}


def test_without_a_key_in_the_settings_the_client_looks_as_before():
    assert adapter_for("anthropic:claude-haiku-5-5").arguments(_settings()) == {}


def test_the_key_never_reaches_another_provider():
    arguments = adapter_for("bedrock_converse:qwen.qwen3-32b-v1:0").arguments(
        _settings("bedrock_converse:qwen.qwen3-32b-v1:0", anthropic_api_key=KEY))
    assert "api_key" not in arguments


def test_the_key_is_not_in_the_printed_settings(monkeypatch):
    from app.settings import settings

    monkeypatch.setattr(settings, "anthropic_api_key", f" {KEY} ")
    snapshot = snapshot_settings()
    assert snapshot.model.anthropic_api_key == KEY
    assert KEY not in repr(snapshot) and KEY not in repr(snapshot.model)
    assert KEY not in str(dataclasses.replace(snapshot.model, name="x"))
