import logging
import threading
import time
from pathlib import Path

import pytest

from src.mybootstrap_core_itskovichanton.events import event_bus
from src.mybootstrap_core_itskovichanton.logger import (
    EVENT_LOG_FILE_ARCHIVED,
    TimedCompressedRotatingFileHandler,
)


def _midnight(year, month, day) -> int:
    return int(time.mktime((year, month, day, 0, 0, 0, 0, 0, -1)))


def _handler(path: Path, name: str) -> tuple[logging.Logger, TimedCompressedRotatingFileHandler]:
    handler = TimedCompressedRotatingFileHandler(str(path), name=name)
    logger = logging.getLogger(name)
    logger.handlers.clear()
    logger.setLevel(logging.INFO)
    logger.propagate = False
    logger.addHandler(handler)
    return logger, handler


def _listen():
    seen = []

    def on_archived(event):
        seen.append(event)

    event_bus.add_event(on_archived, EVENT_LOG_FILE_ARCHIVED)
    return seen


def _stop(handler, logger):
    handler.wait_compressed()
    handler.close()
    event_bus.remove_event("on_archived", EVENT_LOG_FILE_ARCHIVED)
    logger.handlers.clear()


def test_midnight_rollover_gzips_with_real_date_and_keeps_old_archives(tmp_path: Path):
    path = tmp_path / "svc.txt"
    path.write_text("yesterday\n", encoding="utf-8")
    old = tmp_path / "svc.txt.2020-01-01.gz"
    old.write_bytes(b"do-not-touch")
    logger, handler = _handler(path, "rollover-keep-archives")
    handler.rolloverAt = _midnight(2026, 12, 7)
    seen = _listen()
    try:
        logger.info("today")
    finally:
        _stop(handler, logger)

    assert path.read_text(encoding="utf-8").rstrip().endswith("today")
    assert not (tmp_path / "svc.txt.2026-12-06_23").exists()
    archived = tmp_path / "svc.txt.2026-12-06_23.gz"
    assert archived.is_file()
    assert archived.read_bytes()[:2] == b"\x1f\x8b"
    import gzip
    assert gzip.decompress(archived.read_bytes()) == b"yesterday\n"
    assert old.read_bytes() == b"do-not-touch"
    assert len(seen) == 1
    assert seen[0].archive == str(archived)
    assert seen[0].label == "2026-12-06_23"
    assert seen[0].logger == "rollover-keep-archives"
    assert list(tmp_path.glob("*.gz")) == [old, archived] or set(tmp_path.glob("*.gz")) == {old, archived}


def test_existing_gz_for_that_day_is_not_overwritten(tmp_path: Path):
    path = tmp_path / "svc.txt"
    path.write_text("fresh\n", encoding="utf-8")
    occupied = tmp_path / "svc.txt.2026-12-06_23.gz"
    occupied.write_bytes(b"not-a-gzip-keep-me")
    logger, handler = _handler(path, "rollover-no-overwrite")
    handler.rolloverAt = _midnight(2026, 12, 7)
    seen = _listen()
    try:
        logger.info("today")
    finally:
        _stop(handler, logger)

    assert occupied.read_bytes() == b"not-a-gzip-keep-me"
    assert seen
    new_archive = Path(seen[0].archive)
    assert new_archive != occupied
    assert new_archive.is_file()
    import gzip
    assert gzip.decompress(new_archive.read_bytes()) == b"fresh\n"
    plain = [p.name for p in tmp_path.iterdir() if p.is_file() and not p.name.endswith(".gz") and p.name != "svc.txt"]
    assert plain == []


def test_txt_stays_when_gzip_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    path = tmp_path / "svc.txt"
    path.write_text("keep-me\n", encoding="utf-8")
    logger, handler = _handler(path, "rollover-gzip-fails")
    handler.rolloverAt = _midnight(2026, 12, 7)

    def boom(self, src, dest):
        raise OSError("disk full")

    monkeypatch.setattr(TimedCompressedRotatingFileHandler, "_write_gzip", boom)
    seen = _listen()
    try:
        logger.info("today")
    finally:
        _stop(handler, logger)

    assert seen == []
    rotated = tmp_path / "svc.txt.2026-12-06_23"
    assert rotated.read_text(encoding="utf-8") == "keep-me\n"
    assert path.read_text(encoding="utf-8").rstrip().endswith("today")
    assert list(tmp_path.glob("*.gz")) == []


def test_leftover_rotation_is_archived_on_next_start_without_touching_live_log(tmp_path: Path):
    path = tmp_path / "svc.txt"
    path.write_text("live\n", encoding="utf-8")
    leftover = tmp_path / "svc.txt.2026-12-05"
    leftover.write_text("orphaned\n", encoding="utf-8")
    logger, handler = _handler(path, "rollover-recover")
    seen = _listen()
    try:
        logger.info("still-live")
    finally:
        _stop(handler, logger)

    assert not leftover.exists()
    archived = tmp_path / "svc.txt.2026-12-05.gz"
    import gzip
    assert gzip.decompress(archived.read_bytes()) == b"orphaned\n"
    text = path.read_text(encoding="utf-8")
    assert "live" in text and "still-live" in text
    assert [event.label for event in seen] == ["2026-12-05"]


def test_emit_returns_while_gzip_is_still_running(tmp_path: Path):
    path = tmp_path / "svc.txt"
    path.write_text("live\n", encoding="utf-8")
    leftover = tmp_path / "svc.txt.2026-12-05"
    leftover.write_text("orphaned\n", encoding="utf-8")
    logger, handler = _handler(path, "rollover-async")
    release = threading.Event()
    original = TimedCompressedRotatingFileHandler._write_gzip

    def slow(self, src, dest):
        release.wait(5)
        original(self, src, dest)

    TimedCompressedRotatingFileHandler._write_gzip = slow
    logged = threading.Event()

    def write():
        logger.info("still-live")
        logged.set()

    worker = threading.Thread(target=write)
    worker.start()
    try:
        assert logged.wait(0.5)
        assert leftover.exists()
        started = time.perf_counter()
        handler.close()
        assert time.perf_counter() - started < 0.5
        release.set()
    finally:
        release.set()
        worker.join(5)
        TimedCompressedRotatingFileHandler._write_gzip = original
        handler.wait_compressed()
        handler.close()
        logger.handlers.clear()

    assert not leftover.exists()
