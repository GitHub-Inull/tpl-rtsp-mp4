"""P1-01 / P1-06: deployment contracts without a Docker daemon."""
import json
import re
from pathlib import Path

import pytest
import yaml

from app.config import load_settings
from scripts import healthcheck

ROOT = Path(__file__).resolve().parents[1]
PROBE = ['python', '/app/scripts/healthcheck.py']
COMMON = dict(SEGMENT_SECONDS=300, RECORDER_STATUS_MAX_AGE_SECONDS=15,
              RECORDER_MAX_WRITE_AGE_SECONDS=30)
RECORDER = dict(RECORD_AUDIO_MODE='auto', RECORD_AUDIO_BITRATE='64k', RECORD_FMP4=False)
WEB = dict(WORKER_HEARTBEAT_STALE_SECONDS=15, INDEXER_HEARTBEAT_STALE_SECONDS=120,
           SEGMENT_BOUNDARY_SNAP_MS=100, RANGE_GAP_TOLERANCE_MS=500)
RETENTION = dict(RECORD_RETENTION_DAYS=60, EVENT_RETENTION_DAYS=90, EXPORT_RETENTION_DAYS=7,
                 MIN_FREE_SPACE_GB=100, MIN_FREE_SPACE_PERCENT=10)


def read(name):
    return (ROOT / name).read_text(encoding='utf-8')


def test_dockerfile_role_aware_probe():
    docker = re.sub(r'\\\s*\n', ' ', read('Dockerfile'))
    assert re.search(r'(?m)^COPY\s+scripts/healthcheck\.py\s+\./scripts/', docker)
    command, = re.findall(r'(?m)^HEALTHCHECK\s+.*?CMD\s+(\[.*\])', docker)
    assert json.loads(command) == PROBE  # no forced --role or HTTP-only command
    assert set(healthcheck.ROLES) == {'web', 'recorder', 'all'}


def test_application_and_example_defaults(monkeypatch, tmp_path):
    example = dict(re.findall(r'^([A-Z0-9_]+)=(.*)$', read('.env.example'), re.M))
    expected = COMMON | WEB | RECORDER | RETENTION
    monkeypatch.setenv('APP_ROLE', 'all')
    monkeypatch.setenv('DATA_DIR', str(tmp_path))
    for key, value in expected.items():
        monkeypatch.delenv(key, raising=False)
        assert example[key] == str(value).lower()
    settings = load_settings()
    for key, value in expected.items():
        # Bare installs never opt in to deletion. Only Compose recommends limits.
        assert getattr(settings, key.lower()) == (0 if key in RETENTION else value)
        monkeypatch.setenv(key, example[key])
    configured = load_settings()
    for key, value in expected.items():
        assert getattr(configured, key.lower()) == value
    assert healthcheck.DEFAULT_STATUS_MAX_AGE_SECONDS == settings.recorder_status_max_age_seconds
    assert healthcheck.DEFAULT_MAX_WRITE_AGE_SECONDS == settings.recorder_max_write_age_seconds


def test_auth_env_example_and_compose_defaults():
    auth = {
        'AUTH_SESSION_TTL_SECONDS': '604800',
        'AUTH_COOKIE_SECURE': 'false',
        'AUTH_MAX_FAILED_ATTEMPTS': '10',
        'AUTH_LOCKOUT_SECONDS': '900',
        'AUDIT_LOG_RETENTION_DAYS': '0',
    }
    example = dict(re.findall(r'^([A-Z0-9_]+)=(.*)$', read('.env.example'), re.M))
    for key, value in auth.items():
        assert example[key] == value
    two = yaml.safe_load(read('docker-compose.yml'))['services']
    single = yaml.safe_load(read('docker-compose.all.yml'))['services']['archive']
    for service in (two['web'], single):
        for key, value in auth.items():
            assert service['environment'][key] == '${' + key + ':-' + value + '}'
    for key in auth:
        assert key not in two['recorder']['environment']


@pytest.mark.parametrize('file,roles', [('docker-compose.yml', {'web': 'web', 'recorder': 'recorder'}),
                                        ('docker-compose.all.yml', {'archive': 'all'})])
def test_compose(file, roles):
    services = yaml.safe_load(read(file))['services']
    assert services.keys() == roles.keys()
    assert len({service['image'] for service in services.values()}) == 1
    for name, role in roles.items():
        service = services[name]
        env = service['environment']
        assert env['APP_ROLE'] == role and env['DATA_DIR'] == '/data'
        assert '${DATA_HOST_PATH:-./data}:/data' in service['volumes']
        check = service['healthcheck']
        assert check['test'] == ['CMD', *PROBE]
        assert check['retries'] > 0 and int(check['timeout'].removesuffix('s')) > healthcheck.DEFAULT_HTTP_TIMEOUT_SECONDS
        expected = COMMON.copy()
        if role != 'recorder':
            assert service['ports'] == ['${WEB_PORT:-8080}:8080'] and int(env['WEB_PORT']) == 8080
            assert env['API_TOKEN'] == '${API_TOKEN:-}'
            expected.update(WEB | RETENTION)
        else:
            assert not service.get('ports') and 'API_TOKEN' not in env
        if role != 'web':
            assert env['RTSP_URL'].startswith('${RTSP_URL:?')
            expected.update(RECORDER)
        else:
            assert 'RTSP_URL' not in env
        for key, value in expected.items():
            assert env[key] == '${' + key + ':-' + str(value).lower() + '}'


def test_live_preview_example_and_compose():
    example = dict(re.findall(r'^([A-Z0-9_]+)=(.*)$', read('.env.example'), re.M))
    assert example['LIVE_RTSP_URL'] == 'rtsp://USER:PASSWORD@CAMERA_HOST:23456/stream2'
    assert example['LIVE_TRANSCODE'] == 'true'
    assert example['LIVE_HLS_SEGMENT_SECONDS'] == '2'
    assert example['LIVE_HLS_LIST_SIZE'] == '6'
    assert example['LIVE_IDLE_SECONDS'] == '60'
    assert example['LIVE_START_TIMEOUT_SECONDS'] == '25'
    compose = yaml.safe_load(read('docker-compose.yml'))['services']
    assert 'LIVE_RTSP_URL' in compose['web']['environment']
    assert 'LIVE_TRANSCODE' in compose['web']['environment']
    assert 'LIVE_RTSP_URL' not in compose['recorder']['environment']
    all_env = yaml.safe_load(read('docker-compose.all.yml'))['services']['archive']['environment']
    assert 'LIVE_RTSP_URL' in all_env and 'LIVE_TRANSCODE' in all_env


def test_ghcr_workflow_and_auto_update():
    workflow = read('.github/workflows/publish-image.yml')
    for token in (
        'packages: write',
        'ghcr.io',
        'docker/build-push-action@v6',
        'platforms: linux/amd64',
        'branches: [main]',
        'github.sha',
        'secrets.GITHUB_TOKEN',
        'workflow_dispatch',
    ):
        assert token in workflow, token
    script = read('scripts/auto-update.sh')
    assert 'docker compose pull' in script and 'docker compose up -d' in script
    for name in ('docker-compose.yml', 'docker-compose.all.yml'):
        services = yaml.safe_load(read(name))['services']
        for service in services.values():
            assert 'ghcr.io/github-inull/tpl-rtsp-mp4' in service['image']
            assert 'IMAGE_TAG' in service['image']


def test_truenas_custom_app_yamls_are_self_contained():
    expected = {
        'truenas-custom-app.yml': {'web': 'web', 'recorder': 'recorder'},
        'truenas-custom-app-single.yml': {'archive': 'all'},
    }
    for filename, roles in expected.items():
        data = yaml.safe_load(read(filename))
        assert set(data['services']) == set(roles)
        for name, role in roles.items():
            service = data['services'][name]
            assert service['image'] == 'ghcr.io/github-inull/tpl-rtsp-mp4:latest'
            assert 'build' not in service and 'env_file' not in service
            env = service['environment']
            assert env['APP_ROLE'] == role
            assert env['DATA_DIR'] == '/data'
            assert '/mnt/pool/apps/tpl-rtsp-mp4/data:/data' in service['volumes']
            for value in env.values():
                assert '${' not in str(value)
        assert data['services'][list(roles)[0]]['ports'] == ['8080:8080']
    two = yaml.safe_load(read('truenas-custom-app.yml'))['services']
    assert two['web']['environment']['LIVE_RTSP_URL'].endswith('/stream2')
    assert two['recorder']['environment']['RTSP_URL'].endswith('/stream1')
    assert 'RTSP_URL' not in two['web']['environment']
    assert 'LIVE_RTSP_URL' not in two['recorder']['environment']


def test_readme_test_instructions():
    readme = read('README.md')
    assert 'tests/' in readme and 'requirements-dev.txt' in readme


def test_public_deployment_examples_have_no_literal_credentials():
    # Positive file list: never open private .env, recordings, docs or the venv.
    files = [ROOT / name for name in ('README.md', '.env.example', 'docker-compose.yml', 'docker-compose.all.yml')]
    files.extend(p for p in (ROOT / 'scripts').rglob('*') if p.suffix in {'.py', '.sh', '.ps1', '.yml', '.md'})
    patterns = [r'rtsp[s]?://([^/\s@]+:[^/\s@]+)@',
                r'''(?:\bAPI_TOKEN\s*[:=]\s*|Authorization:\s*Bearer\s+|--token\s+)["']?([^\s"'`]+)''']
    placeholders = {'USER:PASSWORD', 'replace-with-a-long-random-token', '${API_TOKEN:-}', '<API_TOKEN>', '...'}
    findings = []
    for path in files:
        for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            for pattern in patterns:
                if any(value not in placeholders for value in re.findall(pattern, line, re.I)):
                    findings.append(f'{path.relative_to(ROOT)}:{number}')
    assert not findings, findings  # report locations only, never the matched text
