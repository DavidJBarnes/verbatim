"""Tests for config and logging."""

from __future__ import annotations

import json
import logging

from verbatim.core import logging as vlog
from verbatim.core.config import Settings, missing_capabilities


def test_settings_defaults_present():
    """Every documented tunable has a default and is readable."""
    s = Settings(_env_file=None)
    assert s.ingest_sample_rate == 16000
    assert s.stt_stage1_model == "distil-large-v3"
    assert s.stt_stage2_model == "large-v3"
    assert s.vram_ceiling_gb == 7.2
    assert s.match_candidate_threshold > s.match_near_miss_threshold


def test_missing_capabilities_reports_each_missing_secret():
    """A settings object with no secrets reports all optional degradations."""
    s = Settings(_env_file=None)
    notes = missing_capabilities(s)
    joined = "\n".join(notes)
    assert "ANTHROPIC_API_KEY" in joined
    assert "NTFY_URL" in joined
    assert "KALSHI_API_KEY_ID" in joined
    # HF token is intentionally a hard-fail, not listed here.
    assert "HF_TOKEN" not in joined


def test_missing_capabilities_empty_when_all_present():
    """No degradation notes when all optional secrets are set."""
    s = Settings(
        _env_file=None,
        anthropic_api_key="a",
        ntfy_url="http://n",
        ntfy_topic="t",
        kalshi_api_key_id="k",
        kalshi_private_key_path="/tmp/k.pem",
    )
    assert missing_capabilities(s) == []


def test_json_logging_is_single_line_json(capsys):
    """JSON formatter emits parseable single-line records with extras."""
    vlog.configure_logging("INFO")
    log = vlog.get_logger("verbatim.test")
    log.info("hello", stream_id=7, score=91.5)
    err = capsys.readouterr().out.strip().splitlines()[-1]
    payload = json.loads(err)
    assert payload["message"] == "hello"
    assert payload["logger"] == "verbatim.test"
    assert payload["stream_id"] == 7
    assert payload["level"] == "INFO"


def test_logging_configure_is_idempotent():
    """Reconfiguring does not stack handlers."""
    vlog.configure_logging("INFO")
    vlog.configure_logging("DEBUG")
    assert len(logging.getLogger().handlers) == 1


def test_get_logger_configures_on_first_use(monkeypatch):
    """get_logger triggers configuration when not yet configured."""
    monkeypatch.setattr(vlog, "_CONFIGURED", False)
    logging.getLogger().handlers.clear()
    log = vlog.get_logger("verbatim.lazy")
    assert log.name == "verbatim.lazy"
    assert logging.getLogger().handlers


def test_json_formatter_includes_exception(capsys):
    """Exception info is serialized into the JSON payload."""
    vlog.configure_logging("INFO")
    log = vlog.get_logger("verbatim.exc")
    try:
        raise ValueError("boom")
    except ValueError:
        log.exception("failed")
    line = capsys.readouterr().out.strip().splitlines()[-1]
    payload = json.loads(line)
    assert "boom" in payload["exc_info"]


def test_text_logging_mode(capsys, monkeypatch):
    """Non-JSON mode emits plain text lines."""
    monkeypatch.setattr(vlog.settings, "log_json", False)
    vlog.configure_logging("INFO")
    log = vlog.get_logger("verbatim.text")
    log.info("plain message")
    out = capsys.readouterr().out
    assert "plain message" in out
    # restore JSON mode for other tests
    monkeypatch.setattr(vlog.settings, "log_json", True)
    vlog.configure_logging("INFO")
