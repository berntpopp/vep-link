"""Tests for vep_link.logging_config."""

from __future__ import annotations

import logging
import sys

import pytest

from vep_link.logging_config import configure_logging


def test_configure_logging_json_returns_logger() -> None:
    log = configure_logging("INFO", "json")
    # Should not raise when emitting.
    log.info("hello", key="value")


def test_configure_logging_console() -> None:
    log = configure_logging("DEBUG", "console")
    log.debug("debug-event")


def test_configure_logging_defaults() -> None:
    # No args -> falls back to settings (INFO/json by default).
    log = configure_logging()
    log.info("default-event")


def test_logging_routes_to_stderr_not_stdout(capsys: pytest.CaptureFixture[str]) -> None:
    """Configured stdlib StreamHandler and structlog must write to sys.stderr, not sys.stdout."""
    log = configure_logging("INFO", "json")
    stream_handlers = [
        h for h in logging.getLogger().handlers if isinstance(h, logging.StreamHandler)
    ]
    assert stream_handlers
    assert all(h.stream is sys.stderr for h in stream_handlers)
    assert all(h.stream is not sys.stdout for h in stream_handlers)

    logging.getLogger("vep_link.test_stderr").info("stdlib-stderr-check")
    log.info("structlog-stderr-check")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "stdlib-stderr-check" in captured.err
    assert "structlog-stderr-check" in captured.err
