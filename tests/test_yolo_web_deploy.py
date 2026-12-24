"""Deployment/config documentation guard for the optional YOLO proxy."""
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def read(name):
    return (ROOT / name).read_text(encoding="utf-8")


def test_yolo_env_example_and_public_compose_are_wired():
    example = dict(re.findall(r"^([A-Z0-9_]+)=(.*)$", read(".env.example"), re.M))
    assert example["YOLO_SERVICE_URL"] == ""
    assert example["YOLO_SERVICE_TOKEN"] == ""
    assert example["YOLO_SERVICE_TIMEOUT_SECONDS"] == "10"
    example_text = read(".env.example")
    assert "# YOLO_SERVICE_URL=http://YOLO_HOST:8000" in example_text
    assert "# YOLO_SERVICE_TOKEN=replace-with-a-yolo-service-token" in example_text
    # README documents the configuration and the server-side-only token rule.
    readme = read("README.md")
    for key in (
        "YOLO_SERVICE_URL",
        "YOLO_SERVICE_TOKEN",
        "YOLO_SERVICE_TIMEOUT_SECONDS",
        "YOLO_PREVIEW_TIMEOUT_SECONDS",
        "YOLO_CAPTION_TIMEOUT_SECONDS",
    ):
        assert key in readme, key
    assert "不安装 ultralytics/torch" in readme
    # The documented full test command must exclude only the private YAML
    # deployment assertion, not run a bare pytest invocation.
    assert (
        "python -m pytest --deselect "
        "tests/test_deploy_static.py::test_truenas_custom_app_yamls_are_self_contained"
        in readme
    )

    two = yaml.safe_load(read("docker-compose.yml"))["services"]
    single = yaml.safe_load(read("docker-compose.all.yml"))["services"]["archive"]
    for service in (two["web"], single):
        env = service["environment"]
        assert env["YOLO_SERVICE_URL"] == "${YOLO_SERVICE_URL:-}"
        assert env["YOLO_SERVICE_TOKEN"] == "${YOLO_SERVICE_TOKEN:-}"
        assert env["YOLO_SERVICE_TIMEOUT_SECONDS"] == "${YOLO_SERVICE_TIMEOUT_SECONDS:-10}"
    # The recorder must not receive the YOLO token/URL.
    for key in ("YOLO_SERVICE_URL", "YOLO_SERVICE_TOKEN", "YOLO_SERVICE_TIMEOUT_SECONDS"):
        assert key not in two["recorder"]["environment"]


def test_nas_runtime_does_not_install_yolo_dependencies():
    runtime = read("requirements.txt")
    dockerfile = read("Dockerfile")
    for name in ("ultralytics", "torch", "torchvision"):
        assert name not in runtime
        assert name not in dockerfile
    # The proxy uses only the standards library; no third-party HTTP client is
    # added to the NAS runtime requirements.
    for name in ("requests", "httpx", "aiohttp"):
        assert name not in runtime
