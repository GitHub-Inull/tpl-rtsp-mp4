"""Deterministic tests for the per-event ingest lock registry (M1-R)."""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from _api_helpers import web  # noqa: F401 - pytest fixture


def _clear_registry(web):
    with web._YOLO_EVENT_INGEST_LOCKS_GUARD:
        web._YOLO_EVENT_INGEST_LOCKS.clear()


def test_ingest_lock_registry_never_evicts_active_entries(web, monkeypatch):
    _clear_registry(web)
    monkeypatch.setattr(web, "_YOLO_EVENT_INGEST_LOCKS_MAX", 4)
    entered = threading.Event()
    release = threading.Event()
    intervals = []
    intervals_lock = threading.Lock()

    def hold(key, delay=0.0):
        with web._event_ingest_lock("camera1", key):
            start = time.monotonic()
            entered.set()
            if delay:
                time.sleep(delay)
            release.wait(5)
            end = time.monotonic()
            with intervals_lock:
                intervals.append((key, start, end))

    first = threading.Thread(target=hold, args=("same-key", 0.05), daemon=True)
    first.start()
    assert entered.wait(3)
    # Fill and overflow the registry while the first key is still held.
    for index in range(20):
        with web._event_ingest_lock("camera1", f"other-{index}"):
            pass
    # A second same-key request must use the same lock and wait for the first.
    second = threading.Thread(target=hold, args=("same-key", 0.0), daemon=True)
    second.start()
    time.sleep(0.05)
    release.set()
    first.join(5)
    second.join(5)
    assert not first.is_alive() and not second.is_alive()
    same = sorted((start, end) for key, start, end in intervals if key == "same-key")
    assert len(same) == 2
    assert same[0][1] <= same[1][0], "same-key critical sections overlapped"
    assert all(start > 0 and end >= start for _, start, end in intervals)


def test_ingest_lock_registry_bounded_after_release(web, monkeypatch):
    _clear_registry(web)
    monkeypatch.setattr(web, "_YOLO_EVENT_INGEST_LOCKS_MAX", 256)
    with ThreadPoolExecutor(max_workers=8) as pool:
        def enter(i):
            with web._event_ingest_lock("camera1", f"k-{i}"):
                return i

        list(pool.map(enter, range(300)))
    with web._YOLO_EVENT_INGEST_LOCKS_GUARD:
        assert len(web._YOLO_EVENT_INGEST_LOCKS) <= 256


def test_ingest_lock_is_not_removed_while_waiter_is_pending(web, monkeypatch):
    _clear_registry(web)
    monkeypatch.setattr(web, "_YOLO_EVENT_INGEST_LOCKS_MAX", 2)
    order = []
    entered = threading.Event()
    release = threading.Event()

    def first():
        with web._event_ingest_lock("camera1", "same"):
            entered.set()
            release.wait(5)
            order.append("first")

    def second():
        with web._event_ingest_lock("camera1", "same"):
            order.append("second")

    t1 = threading.Thread(target=first, daemon=True)
    t1.start()
    assert entered.wait(3)
    t2 = threading.Thread(target=second, daemon=True)
    t2.start()
    time.sleep(0.05)
    release.set()
    t1.join(5)
    t2.join(5)
    assert order == ["first", "second"]
    with web._YOLO_EVENT_INGEST_LOCKS_GUARD:
        assert not web._YOLO_EVENT_INGEST_LOCKS


def test_registry_overflow_never_evicts_held_or_waited_lock(web, monkeypatch):
    _clear_registry(web)
    monkeypatch.setattr(web, "_YOLO_EVENT_INGEST_LOCKS_MAX", 1)
    key = "camera1\x00same"
    entered = threading.Event()
    release = threading.Event()
    first_in = threading.Event()
    second_in = threading.Event()
    order = []

    def holder():
        with web._event_ingest_lock("camera1", "same"):
            entered.set()
            release.wait(5)
            order.append("first")

    t1 = threading.Thread(target=holder, daemon=True)
    t1.start()
    assert entered.wait(3)
    # Force >max distinct keys while the first key is still held.
    for i in range(300):
        with web._event_ingest_lock("camera1", f"pressure-{i}"):
            pass
    # A waiter enters for the same key before the holder releases.
    def waiter():
        with web._event_ingest_lock("camera1", "same"):
            second_in.set()
            order.append("second")

    t2 = threading.Thread(target=waiter, daemon=True)
    t2.start()
    time.sleep(0.05)
    release.set()
    t1.join(5)
    t2.join(5)
    assert order == ["first", "second"]
    with web._YOLO_EVENT_INGEST_LOCKS_GUARD:
        assert key not in web._YOLO_EVENT_INGEST_LOCKS
