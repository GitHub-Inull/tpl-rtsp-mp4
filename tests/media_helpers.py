"""Offline 20 fps camera: each second has its own RGB identity and keyframe."""
import json
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass, fields
from pathlib import Path

import pytest

from app import media
from app.config import Settings, ensure_directories, load_settings
from app.db import Database
from app.probe import probe_keyframes, probe_media


COLORS = [bytes.fromhex(c) for c in (
    'ff0000', '00ff00', '0000ff', 'ffff00', '00ffff', 'ff00ff', 'ffffff', '808080',
    'ff8000', '800080', '008080', '000000', '800000', '008000', '000080', '808000',
)]


def ffmpeg(*args, data=None):
    result = subprocess.run(
        ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin', '-y', *args],
        input=data, capture_output=True, timeout=30,
    )
    assert result.returncode == 0, result.stderr.decode(errors='replace')
    return result.stdout


def generate(path, second, length, codec='h264', audio_seconds=None):
    # One raw RGB input frame per second; fps repeats it exactly 20 times.
    data = b''.join(color * (128 * 96) for color in COLORS[second:second + length])
    encoder = ['-c:v', 'libx264', '-g', '20', '-sc_threshold', '0']
    if codec != 'h264':
        if b'libx265' not in ffmpeg('-encoders'):
            pytest.skip('HEVC samples require libx265')
        params = 'keyint=20:min-keyint=20:scenecut=0:log-level=error:pools=1'
        if codec == 'hevc':  # Camera-style, no B-frame reordering.
            params += ':bframes=0'
        encoder = ['-c:v', 'libx265', '-x265-params', params, '-tag:v', 'hvc1']
    ffmpeg('-f', 'rawvideo', '-pixel_format', 'rgb24', '-video_size', '128x96',
           '-framerate', '1', '-i', 'pipe:0', '-f', 'lavfi', '-i',
           f'sine=frequency=440:duration={audio_seconds or length}', '-vf', 'fps=20',
           *encoder, '-preset', 'ultrafast', '-pix_fmt', 'yuv420p', '-c:a', 'aac',
           str(path), data=data)


def decode(path, *input_options):
    raw = ffmpeg(*input_options, '-i', str(path), '-vf', 'crop=2:2:10:10,format=rgb24',
                 '-f', 'rawvideo', '-')
    assert raw and len(raw) % 12 == 0
    frames = []
    for offset in range(0, len(raw), 12):
        rgb = raw[offset:offset + 3]
        distances = [max(abs(x - y) for x, y in zip(rgb, c)) for c in COLORS]
        assert min(distances) < 40, rgb
        frames.append(distances.index(min(distances)))
    return frames


def assert_window(path, start, end, *, tail=False, tolerance=100):
    """Check first colour and all transitions; HLS can include a post-roll."""
    frames = decode(path)
    duration = end - start
    assert len(frames) * 50 >= duration - tolerance
    if not tail:
        assert len(frames) * 50 <= duration + tolerance
    for index, color in enumerate(frames):
        t = start + index * 50
        if t >= end - tolerance:
            break
        assert max(start, t - tolerance) // 1000 <= color <= (t + tolerance) // 1000, (t, color)


def assert_manifest(text, durations):
    lines = text.splitlines()
    assert lines[0] == 'ffconcat version 1.0'
    assert all(line.startswith('file ') for line in lines[1::2])
    assert len(lines[1::2]) == len(durations)
    assert lines[2::2] == [f'duration {ms / 1000:.3f}' for ms in durations]


@dataclass
class Camera:
    settings: Settings
    db: Database
    output: Path

    def add(self, second, length=4, *, shift=0, codec='h264', audio_seconds=None):
        start = second * 1000 + shift
        path = self.settings.record_dir / f'{start}-{length}.mp4'
        generate(path, second, length, codec, audio_seconds)
        info = probe_media(self.settings, path)
        assert info['duration_ms'] == (audio_seconds or length) * 1000
        keys = probe_keyframes(self.settings, path, info['start_time_ms'])
        assert keys == list(range(0, length * 1000, 1000))
        self.db.upsert_segment(dict(
            info, path=str(path), camera_id='cam', start_ms=start,
            end_ms=start + info['duration_ms'], mtime_ns=path.stat().st_mtime_ns,
            keyframes_ms=json.dumps(keys),
        ))
        return path

    def clip(self, start, end, *, exact=True):
        return media.run_clip(
            self.settings, self.db, camera_id='cam', start_ms=start, end_ms=end,
            exact=exact, height=0, preset='ultrafast', crf=23,
            output_path=self.output, log_path=self.output.with_suffix('.log'),
        )

    @contextmanager
    def hls(self, start, end, transcode=False, allow_gaps=False):
        manager = media.HlsManager(self.settings, self.db)
        try:
            session = manager.create_session(
                camera_id='cam',
                start_ms=start,
                end_ms=end,
                transcode=transcode,
                allow_gaps=allow_gaps,
            )
            assert session.process.wait(timeout=20) == 0, session.log_path.read_bytes()
            yield session
        finally:
            manager.close_all()


@pytest.fixture
def camera(tmp_path, monkeypatch):
    for key in {field.name.upper() for field in fields(Settings)} | {'WEB_HOST', 'WEB_PORT'}:
        monkeypatch.delenv(key, raising=False)
    for key, value in dict(DATA_DIR=str(tmp_path), CAMERA_ID='cam', APP_ROLE='web',
                           FFMPEG_BIN='ffmpeg', FFPROBE_BIN='ffprobe', TRANSCODE_HEIGHT='144',
                           TRANSCODE_PRESET='ultrafast', TRANSCODE_CRF='23', HLS_SEGMENT_SECONDS='2',
                           HLS_WAIT_SECONDS='10', HLS_TRANSCODE_WAIT_SECONDS='15',
                           PLAYBACK_TRANSCODE='0', CLIP_TIMEOUT_SECONDS='30').items():
        monkeypatch.setenv(key, value)
    settings = load_settings()
    ensure_directories(settings)
    db = Database(settings.db_path)
    db.init()
    return Camera(settings, db, tmp_path / 'output.mp4')


@pytest.fixture
def manifests(monkeypatch, camera):
    """Read the real temporary ffconcat files before run_clip removes them."""
    texts = []
    write = media._write_concat_file

    def capture(entries, target):
        write(entries, target)
        text = target.read_text(encoding='utf-8')
        durations = [probe_media(camera.settings, path)['duration_ms'] for path, _ in entries]
        assert_manifest(text, durations)
        texts.append(text)

    monkeypatch.setattr(media, '_write_concat_file', capture)
    return texts
