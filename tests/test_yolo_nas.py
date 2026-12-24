"""NAS event client: auth header, payload, bounded retries and safe failure."""

from __future__ import annotations

import json
import logging

import pytest

from test_yolo_helpers import make_settings
from tools.yolo_monitor.nas import NasEventClient, validate_base_url


class FakeTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request, timeout, max_bytes):
        self.requests.append((request, timeout, max_bytes))
        result = self.responses.pop(0)
        if isinstance(result, Exception):
            raise result
        return result


def test_nas_post_sets_bearer_and_targets_events_endpoint():
    transport = FakeTransport([(200, {}, b'{"ok":true}')])
    sleeps = []
    client = NasEventClient(
        "http://nas.local:8080/",
        "nas-token-secret",
        timeout=3.0,
        max_retries=2,
        transport=transport,
        sleep=sleeps.append,
    )
    payload = {"camera_id": "camera2", "external_id": "e1", "start": "a", "end": "b"}
    assert client.post_event(payload) is True
    assert sleeps == []
    request, timeout, max_bytes = transport.requests[0]
    assert request.full_url == "http://nas.local:8080/api/events"
    assert request.get_method() == "POST"
    assert request.get_header("Authorization") == "Bearer nas-token-secret"
    assert request.get_header("Content-type").startswith("application/json")
    assert json.loads(request.data.decode("utf-8")) == payload
    assert timeout == 3.0
    assert max_bytes == 65536
    assert "nas-token-secret" not in repr(client)


def test_nas_retries_transport_timeouts_with_backoff_then_succeeds():
    transport = FakeTransport([TimeoutError("t"), TimeoutError("t"), (200, {}, b"{}")])
    sleeps = []
    client = NasEventClient(
        "http://nas.local",
        "tok",
        max_retries=2,
        transport=transport,
        sleep=sleeps.append,
    )
    assert client.post_event({"a": 1}) is True
    assert len(transport.requests) == 3
    assert sleeps == [0.5, 1.0]
    assert client.attempts == 3
    assert client.retries == 2


def test_nas_retries_5xx_but_not_4xx_or_redirects():
    transport = FakeTransport([(500, {}, b""), (503, {}, b""), (200, {}, b"{}")])
    sleeps = []
    client = NasEventClient("http://nas.local", "tok", max_retries=2, transport=transport, sleep=sleeps.append)
    assert client.post_event({"a": 1}) is True
    assert sleeps == [0.5, 1.0]

    t400 = FakeTransport([(400, {}, b"")])
    client400 = NasEventClient("http://nas.local", "tok", max_retries=2, transport=t400, sleep=lambda _: None)
    assert client400.post_event({"a": 1}) is False
    assert len(t400.requests) == 1

    t302 = FakeTransport([(302, {"Location": "http://evil"}, b"")])
    client302 = NasEventClient("http://nas.local", "tok", max_retries=2, transport=t302, sleep=lambda _: None)
    assert client302.post_event({"a": 1}) is False
    assert len(t302.requests) == 1


def test_nas_exhausted_retries_returns_false_without_leaking(caplog):
    transport = FakeTransport([(500, {}, b""), (500, {}, b""), (500, {}, b"")])
    client = NasEventClient(
        "http://nas.local",
        "secret-token-value",
        max_retries=2,
        transport=transport,
        sleep=lambda _: None,
    )
    with caplog.at_level(logging.WARNING):
        assert client.post_event({"caption": "private text", "thumbnail_base64": "AAAA"}) is False
    assert len(transport.requests) == 3
    assert "secret-token-value" not in caplog.text
    assert "private text" not in caplog.text
    assert "AAAA" not in caplog.text

    t = FakeTransport([RuntimeError("secret-token-value")])
    with caplog.at_level(logging.WARNING):
        assert NasEventClient("http://nas.local", "tok", max_retries=2, transport=t, sleep=lambda _: None).post_event({"a": 1}) is False
    assert "secret-token-value" not in caplog.text


def test_nas_from_settings_is_optional_and_degrades_on_invalid_url(tmp_path, caplog):
    settings = make_settings(tmp_path)
    assert NasEventClient.from_settings(settings, {}) is None
    assert NasEventClient.from_settings(settings, {"NAS_API_URL": "http://nas.local"}) is None
    assert NasEventClient.from_settings(settings, {"API_TOKEN": "tok"}) is None
    client = NasEventClient.from_settings(
        settings, {"NAS_API_URL": "http://nas.local:9000", "API_TOKEN": "tok"}
    )
    assert client is not None
    assert client.endpoint == "http://nas.local:9000/api/events"
    with caplog.at_level(logging.WARNING):
        bad = NasEventClient.from_settings(
            settings,
            {"NAS_API_URL": "http://user:pass@nas.local", "API_TOKEN": "tok"},
        )
    assert bad is None
    assert "pass" not in caplog.text


@pytest.mark.parametrize(
    "url",
    [
        "",
        "ftp://nas.local",
        "http://user:pass@nas.local",
        "http://nas.local/path?x=1",
        "http://nas.local/#frag",
        "http://nas.local:99999",
        "http://nas.local/bad space",
    ],
)
def test_validate_base_url_rejects_bad_urls(url):
    with pytest.raises(ValueError):
        validate_base_url(url)


def test_nas_client_validates_constructor_inputs():
    with pytest.raises(ValueError):
        NasEventClient("http://nas.local", "")
    with pytest.raises(ValueError):
        NasEventClient("http://nas.local", "tok", timeout=0)
    with pytest.raises(ValueError):
        NasEventClient("http://nas.local", "tok", max_retries=-1)
