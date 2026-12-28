"""API_TOKEN / YOLO token must always be handled as strings.

Real incident: a TrueNAS Custom App YAML had ``API_TOKEN: "0189191415411"``;
a YAML/JSON numeric coercion turned a leading-zero token into the float
``1.89191415411e+11`` and POST /api/events failed with 401.  These tests cover
the code-level defenses: the env loader keeps the literal string and the
deployment YAMLs keep the token quoted/string-typed.
"""

import re
from pathlib import Path

import yaml

from app.config import load_settings

ROOT = Path(__file__).resolve().parents[1]
LEADING_ZERO_TOKEN = "0189191415411"


def test_api_token_keeps_leading_zero_literal(backend_env, monkeypatch):
    monkeypatch.setenv("API_TOKEN", LEADING_ZERO_TOKEN)
    settings = load_settings()
    assert settings.api_token == LEADING_ZERO_TOKEN
    assert isinstance(settings.api_token, str)
    # Never the YAML/YAML-1.1 numeric interpretation of the same digits.
    assert "e+" not in settings.api_token.lower()
    assert settings.api_token != str(float(LEADING_ZERO_TOKEN))


def test_yolo_tokens_keep_leading_zero_literal(backend_env, monkeypatch):
    monkeypatch.setenv("YOLO_SERVICE_URL", "http://127.0.0.1:8765")
    monkeypatch.setenv("YOLO_SERVICE_TOKEN", LEADING_ZERO_TOKEN)
    settings = load_settings()
    assert settings.yolo_service_token == LEADING_ZERO_TOKEN
    assert settings.yolo_service_url == "http://127.0.0.1:8765"


def test_tokens_are_not_coerced_by_numeric_looking_values(backend_env, monkeypatch):
    # Values that float() accepts but must stay literal strings.
    for value in ("1234567890123", "1e5", "0x10", "00", " 007 "):
        monkeypatch.setenv("API_TOKEN", value)
        assert load_settings().api_token == value.strip()


def test_public_truenas_example_token_is_a_string():
    # The tracked public Custom App example must keep API_TOKEN quoted so YAML
    # cannot turn a leading-zero token into a number.  Do not read the private
    # user configuration (truenas-custom-app.yml) here.
    for name in ("truenas-custom-app-single.yml",):
        text = (ROOT / name).read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        services = data["services"]
        assert services
        for service in services.values():
            env = service["environment"]
            if "API_TOKEN" in env:
                assert isinstance(env["API_TOKEN"], str), (name, type(env["API_TOKEN"]))
        for line in text.splitlines():
            match = re.match(r"^\s+([A-Z][A-Z0-9_]+):\s+(.+?)\s*$", line)
            if not match:
                continue
            key, raw = match.groups()
            if not raw or raw.startswith("#"):
                continue
            assert not re.match(r"^0[0-9]", raw), (name, key, raw)
            assert not re.match(r"^[0-9.]+e[+-]?[0-9]+$", raw, re.I), (name, key, raw)


def test_quoted_token_roundtrips_as_string_in_compose_examples():
    for name in ("docker-compose.yml", "docker-compose.all.yml"):
        data = yaml.safe_load((ROOT / name).read_text(encoding="utf-8"))
        for service in data["services"].values():
            env = service.get("environment") or {}
            if "API_TOKEN" in env:
                assert isinstance(env["API_TOKEN"], str), name


def test_leading_zero_api_token_authenticates_events_endpoint(tmp_path, monkeypatch):
    """The real incident: Bearer 0189191415411 must be accepted (not 1.89e+11)."""
    from importlib.util import module_from_spec, spec_from_file_location

    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("APP_ROLE", "web")
    monkeypatch.setenv("API_TOKEN", LEADING_ZERO_TOKEN)
    spec = spec_from_file_location("app.web", ROOT / "app" / "web.py")
    module = module_from_spec(spec)
    import sys

    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    assert module.settings.api_token == LEADING_ZERO_TOKEN

    from fastapi.testclient import TestClient

    client = TestClient(module.app)
    try:
        response = client.post(
            "/api/events",
            json={"start": 1735689600100, "end": 1735689600800},
            headers={"Authorization": f"Bearer {LEADING_ZERO_TOKEN}"},
        )
        assert response.status_code == 200, response.text
        # The numeric/scientific-notation variant must NOT be accepted.
        numeric = client.post(
            "/api/events",
            json={"start": 1735689600100, "end": 1735689600800},
            headers={"Authorization": f"Bearer {float(LEADING_ZERO_TOKEN)!r}"},
        )
        assert numeric.status_code == 401, numeric.text
    finally:
        client.close()

