import socket
from unittest.mock import patch

import httpx
import pytest

from app.adapters.eval.deterministic_provider import HttpSUTTarget
from app.adapters.llm import ModelConfig, ModelProviders, OpenAICompatibleLLMAdapter
from app.core.context import AccessContext
from app.core.eval_policy import EgressDenied, is_local_endpoint, resolve_profiles
from app.core.redaction import Redactor
from app.core.security_guards import resolve_endpoint, validate_outbound_url
from app.adapters.knowledge._network import validate_and_pin_http_url
from app.core.errors import ServiceError
from app.schemas.governance import ModelProfile


@pytest.mark.parametrize("host", ["api.deepseek.com", "api.openai.com", "models.example.org"])
def test_model_fakeip_opt_in(monkeypatch, host):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("198.18.0.19", 443))])
    url = f"https://{host}/v1"
    monkeypatch.delenv("LLM_FAKEIP_HOSTS", raising=False)
    with pytest.raises(ValueError):
        resolve_endpoint(url, model_endpoint=True)
    monkeypatch.setenv("LLM_FAKEIP_HOSTS", f"other.example.org, {host}")
    assert validate_outbound_url(url, model_endpoint=True) == url
    assert resolve_endpoint(url, model_endpoint=True) == "198.18.0.19"
    with pytest.raises(ValueError):
        resolve_endpoint(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://api.deepseek.com",
        "https://api.deepseek.com:8443",
        "https://api.deepseek.com.evil.example",
        "https://198.18.0.19",
        "https://api.deepseek.com@other.example",
        "https://other.example",
    ],
)
def test_model_fakeip_scope(monkeypatch, url):
    monkeypatch.setenv("LLM_FAKEIP_HOSTS", "api.deepseek.com,198.18.0.19,*")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("198.18.0.19", 443))])
    with pytest.raises(ValueError):
        resolve_endpoint(url, model_endpoint=True, allow_operator_local=True)


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.1", "169.254.169.254", "::ffff:192.168.0.1"])
def test_model_rejects_mixed_answers(monkeypatch, ip):
    monkeypatch.setenv("LLM_FAKEIP_HOSTS", "api.deepseek.com")
    answers = [(0, 0, 0, "", (addr, 443)) for addr in ("198.18.0.19", ip)]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: answers)
    with pytest.raises(ValueError):
        resolve_endpoint("https://api.deepseek.com", model_endpoint=True, allow_operator_local=True)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://198.18.0.19/v1",
        "http://198.19.255.254:8080/v1",
        "https://[::ffff:198.18.0.19]/v1",
        "https://api.deepseek.com/v1",
    ],
)
def test_fakeip_never_classified_as_local_endpoint(endpoint):
    assert is_local_endpoint(endpoint) is False


def test_fakeip_model_profile_never_bypasses_egress_control(monkeypatch):
    monkeypatch.setenv("LLM_FAKEIP_HOSTS", "api.deepseek.com")
    profile = ModelProfile(
        id="deepseek-fakeip",
        name="DeepSeek Fake-IP",
        vendor="deepseek",
        protocol="openai_compatible",
        endpoint="https://api.deepseek.com/v1",
        model="deepseek-chat",
        is_local=False,
    )
    with pytest.raises(EgressDenied):
        resolve_profiles({"judge_profile_id": profile.id}, {profile.id: profile}, allowed=False)
    with pytest.raises(EgressDenied):
        resolve_profiles({"endpoint": "https://198.18.0.19/v1"}, {}, allowed=False)
    resolved = resolve_profiles(
        {"judge_profile_id": profile.id}, {profile.id: profile}, allowed=True
    )
    assert resolved["judge"].id == profile.id


def test_settings_models_and_jenkins_fakeip_enforcement(authenticated, monkeypatch):
    _app, client, auth_headers = authenticated
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("198.18.0.19", 443))])
    monkeypatch.delenv("LLM_FAKEIP_HOSTS", raising=False)
    profile_payload = {
        "profiles": [
            {
                "id": "deepseek-remote",
                "name": "DeepSeek",
                "vendor": "deepseek",
                "protocol": "openai_compatible",
                "endpoint": "https://api.deepseek.com/v1",
                "model": "deepseek-chat",
                "is_local": False,
            }
        ]
    }
    # Disabled by default -> rejected
    r = client.put("/api/v1/settings/models", json=profile_payload, headers=auth_headers)
    assert r.status_code == 422

    # Opt-in allowlist -> accepted for non-local HTTPS model profile
    monkeypatch.setenv("LLM_FAKEIP_HOSTS", "api.deepseek.com")
    r = client.put("/api/v1/settings/models", json=profile_payload, headers=auth_headers)
    assert r.status_code == 200
    assert r.json()["profiles"][0]["is_local"] is False

    # Marking a Fake-IP endpoint as is_local=True is rejected (both hostname and IP literal)
    for bad_ep in ("https://api.deepseek.com/v1", "https://198.18.0.19/v1"):
        local_payload = {
            "profiles": [
                {
                    "id": "fake-local",
                    "name": "Fake Local",
                    "vendor": "deepseek",
                    "protocol": "openai_compatible",
                    "endpoint": bad_ep,
                    "model": "deepseek-chat",
                    "is_local": True,
                }
            ]
        }
        r = client.put("/api/v1/settings/models", json=local_payload, headers=auth_headers)
        assert r.status_code == 422

    # Jenkins integration NEVER gets LLM_FAKEIP_HOSTS opt-in
    r = client.put(
        "/api/v1/settings/jenkins",
        json={"url": "https://api.deepseek.com", "username": "ci"},
        headers=auth_headers,
    )
    assert r.status_code == 422


def test_http_model_adapter_fakeip_pinning_and_local_rejection(monkeypatch):
    monkeypatch.setenv("LLM_FAKEIP_HOSTS", "api.deepseek.com")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("198.18.0.19", 443))])

    captured: dict[str, object] = {}

    class _FakePinnedTransport(httpx.BaseTransport):
        def __init__(self, pinned_ip: str, **kwargs):
            captured["pinned_ip"] = pinned_ip

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            captured["url"] = str(request.url)
            captured["host_header"] = request.headers.get("host")
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": '{"ok": true}'}}]},
            )

    remote_cfg = ModelConfig(
        endpoint="https://api.deepseek.com/v1",
        model="deepseek-chat",
        credential_id="cred-1",
        token="sk-test",
        protocol="openai_compatible",
        supports_json_mode=True,
        is_local=False,
    )
    ctx = AccessContext("admin", "ws-1", "ADMIN", "corr-1")
    adapter = OpenAICompatibleLLMAdapter(ModelProviders(), remote_cfg, Redactor(["sk-test"]))
    with patch("app.adapters.llm.PinnedGitTransport", _FakePinnedTransport):
        out = adapter._request_text(
            ctx,
            [{"role": "user", "content": "hi"}],
            operation="generate_candidates",
            max_tokens=64,
            response_bytes=4096,
            timeout_seconds=5.0,
        )
    assert out == '{"ok": true}'
    assert captured["pinned_ip"] == "198.18.0.19"
    assert captured["url"] == "https://api.deepseek.com/v1/chat/completions"

    # A profile marked is_local=True MUST NOT use LLM_FAKEIP_HOSTS
    local_cfg = ModelConfig(
        endpoint="https://api.deepseek.com/v1",
        model="deepseek-chat",
        credential_id="cred-1",
        token="sk-test",
        protocol="openai_compatible",
        supports_json_mode=True,
        is_local=True,
    )
    local_adapter = OpenAICompatibleLLMAdapter(ModelProviders(), local_cfg, Redactor(["sk-test"]))
    with pytest.raises(ServiceError) as exc_info:
        local_adapter._request_text(
            ctx,
            [{"role": "user", "content": "hi"}],
            operation="generate_candidates",
            max_tokens=64,
            response_bytes=4096,
            timeout_seconds=5.0,
        )
    assert exc_info.value.status == 503


def test_http_sut_target_rejects_fakeip(monkeypatch):
    monkeypatch.setenv("LLM_FAKEIP_HOSTS", "api.deepseek.com")
    monkeypatch.setattr(
        socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("198.18.0.19", 443))]
    )
    with pytest.raises(ValueError):
        HttpSUTTarget("https://api.deepseek.com", allow_remote=False)
    with pytest.raises(ValueError):
        HttpSUTTarget("https://api.deepseek.com", allow_remote=True)


def test_knowledge_http_connector_rejects_fakeip(monkeypatch):
    monkeypatch.setenv("LLM_FAKEIP_HOSTS", "api.deepseek.com")
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(0, 0, 0, "", ("198.18.0.19", 443))])
    with pytest.raises(ServiceError):
        validate_and_pin_http_url("https://api.deepseek.com/docs", allow_local_or_private=False)
    with pytest.raises(ServiceError):
        validate_and_pin_http_url("https://api.deepseek.com/docs", allow_local_or_private=True)
