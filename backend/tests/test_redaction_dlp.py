"""Tests for expanded sensitive-data redaction patterns and fail-closed DLP gate."""
from __future__ import annotations

import json

import pytest

from app import copilot_client
from app.audit_log import HashChainedAuditLogger, get_audit_logger, set_audit_logger
from app.config import settings
from app.redaction import (
    FileCustomPatternLoader,
    check_egress_safe,
    redact,
    redact_with_stats,
)


class _CapturingSink:
    def __init__(self) -> None:
        self.events: list[dict] = []

    def emit(self, entry: dict) -> None:
        self.events.append(entry)


@pytest.fixture()
def audit_capture(tmp_path):
    sink = _CapturingSink()
    previous = get_audit_logger()
    set_audit_logger(HashChainedAuditLogger(path=str(tmp_path / "audit.jsonl"), sinks=[sink]))
    try:
        yield sink
    finally:
        set_audit_logger(previous)


class TestExpandedRedactionPatterns:
    def test_redacts_manufacturing_lot_wafer_and_fab_site_codes(self):
        sample = (
            "lot_id=L2026WW14 wafer=W12345 fab=F32 site_code=PG01 "
            "inline LOT-9A8B7C and WAFER-AB12-03 at FAB-42 and SITE-PG01 "
            "on product M79060-001 step PWR_STRESS."
        )
        scrubbed = redact(sample)
        assert "L2026WW14" not in scrubbed
        assert "W12345" not in scrubbed
        assert "F32" not in scrubbed
        assert "PG01" not in scrubbed
        assert "LOT-9A8B7C" not in scrubbed
        assert "WAFER-AB12-03" not in scrubbed
        assert "FAB-42" not in scrubbed
        assert "SITE-PG01" not in scrubbed
        assert "[REDACTED_LOT_ID]" in scrubbed
        assert "[REDACTED_WAFER_ID]" in scrubbed
        assert "[REDACTED_SITE]" in scrubbed
        # Non-sensitive product code and step name are preserved.
        assert "M79060-001" in scrubbed
        assert "PWR_STRESS" in scrubbed
        assert check_egress_safe(scrubbed).allowed is True

    def test_redacts_emails_internal_urls_and_full_unc_paths(self):
        sample = (
            "Contact eng.alice@intel.com or see https://mfg.intel.com/runs/42 "
            "and http://10.20.30.40:8080/logs and \\\\filesrv01\\mfg_share\\unit\\debug.log"
        )
        scrubbed = redact(sample)
        assert "eng.alice@intel.com" not in scrubbed
        assert "mfg.intel.com" not in scrubbed
        assert "10.20.30.40" not in scrubbed
        assert "filesrv01" not in scrubbed
        assert "mfg_share" not in scrubbed
        assert "[REDACTED_EMAIL]" in scrubbed
        assert "[REDACTED_INTERNAL_URL]" in scrubbed
        assert check_egress_safe(scrubbed).allowed is True

    def test_redacts_pem_keys_jwts_and_api_tokens(self):
        jwt_tok = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
        gh_tok = "ghp_1234567890abcdef1234567890abcdef"
        aws_key = "AKIAIOSFODNN7EXAMPLE"
        pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAtest\n-----END RSA PRIVATE KEY-----"
        sample = f"jwt={jwt_tok} pat={gh_tok} aws={aws_key} Authorization: Bearer supersecrettoken123\n{pem}"

        outcome = redact_with_stats(sample)
        assert jwt_tok not in outcome.text
        assert gh_tok not in outcome.text
        assert aws_key not in outcome.text
        assert "MIIEpAIBAAKCAQEAtest" not in outcome.text
        assert "supersecrettoken123" not in outcome.text
        assert outcome.hits >= 5
        assert check_egress_safe(outcome.text).allowed is True

    def test_custom_deny_patterns_file_json_and_text(self, tmp_path, monkeypatch):
        json_file = tmp_path / "extra_patterns.json"
        json_file.write_text(
            json.dumps([
                {"name": "codename", "pattern": r"\bPROJECT_FALCON\b", "replacement": "[REDACTED_CODENAME]"},
            ]),
            encoding="utf-8",
        )
        monkeypatch.setattr(settings, "REDACTION_EXTRA_PATTERNS_FILE", str(json_file))

        raw = "Failure observed on PROJECT_FALCON board during boot."
        blocked = check_egress_safe(raw)
        assert blocked.allowed is False
        assert "codename" in blocked.matched_rules

        scrubbed = redact(raw)
        assert "PROJECT_FALCON" not in scrubbed
        assert "[REDACTED_CODENAME]" in scrubbed
        assert check_egress_safe(scrubbed).allowed is True

        # Plain-text line-delimited format also supported.
        txt_file = tmp_path / "extra.txt"
        txt_file.write_text("# comment\n\\bSECRET_DIE_REV_X\\b\n", encoding="utf-8")
        loader = FileCustomPatternLoader(str(txt_file))
        res = check_egress_safe("Found SECRET_DIE_REV_X", extra_loader=loader)
        assert res.allowed is False
        assert "custom_line_2" in res.matched_rules


class TestFailClosedPreSendDlpGate:
    def test_missing_or_invalid_custom_patterns_file_fails_closed(self, tmp_path, monkeypatch):
        monkeypatch.setattr(settings, "REDACTION_EXTRA_PATTERNS_FILE", str(tmp_path / "does_not_exist.json"))
        result = check_egress_safe("Clean hardware message")
        assert result.allowed is False
        assert "custom_dlp_patterns_unavailable" in result.reasons

        bad_regex = tmp_path / "bad.json"
        bad_regex.write_text(json.dumps([{"name": "broken", "pattern": "[unclosed"}]), encoding="utf-8")
        monkeypatch.setattr(settings, "REDACTION_EXTRA_PATTERNS_FILE", str(bad_regex))
        bad_res = check_egress_safe("Clean hardware message")
        assert bad_res.allowed is False
        assert "custom_dlp_patterns_unavailable" in bad_res.reasons

    def test_copilot_complete_blocks_unredacted_prompt_and_emits_audit_event(
        self, monkeypatch, audit_capture
    ):
        called = False

        class _BoomTransport:
            def complete(self, *args, **kwargs):  # noqa: ANN002, ANN003
                nonlocal called
                called = True
                raise AssertionError("Transport must not be called when DLP blocks egress")

        monkeypatch.setattr(settings, "LLM_PROVIDER", "copilot_http")
        monkeypatch.setattr(copilot_client, "is_http_available", lambda: True)
        monkeypatch.setattr(copilot_client, "_get_transport", lambda: _BoomTransport())

        with pytest.raises(copilot_client.CopilotEgressBlockedError) as exc_info:
            copilot_client.complete(
                "system",
                "Failure for eng.bob@intel.com at FAB-42 with token ghp_abcdef1234567890",
                "claude-sonnet-5.5",
            )

        assert called is False
        assert "email_address" in exc_info.value.matched_rules
        assert "github_token" in exc_info.value.matched_rules
        blocked_events = [e for e in audit_capture.events if e["action"] == "ai.egress_blocked"]
        assert len(blocked_events) == 1
        assert blocked_events[0]["outcome"] == "denied"
        # Audit event must never record raw secrets.
        serialized = json.dumps(blocked_events[0])
        assert "ghp_abcdef1234567890" not in serialized
        assert "eng.bob@intel.com" not in serialized

    def test_analyze_with_metrics_degrades_safely_to_offline_stub_on_dlp_block(
        self, monkeypatch, audit_capture
    ):
        transport_calls = 0

        class _NeverCalledTransport:
            def complete(self, *args, **kwargs):  # noqa: ANN002, ANN003
                nonlocal transport_calls
                transport_calls += 1
                raise AssertionError("Outbound AI call must be aborted by DLP gate")

        monkeypatch.setattr(settings, "LLM_PROVIDER", "copilot_http")
        monkeypatch.setattr(settings, "COPILOT_ENABLE_MINI_ENRICH", False)
        monkeypatch.setattr(copilot_client, "is_available", lambda: True)
        monkeypatch.setattr(copilot_client, "is_http_available", lambda: True)
        monkeypatch.setattr(copilot_client, "_get_transport", lambda: _NeverCalledTransport())

        result = copilot_client.analyze_with_metrics(
            "E_PWR",
            "Voltage droop",
            "Unscrubbed snippet containing -----BEGIN PRIVATE KEY----- and lot=L123456",
        )

        assert transport_calls == 0
        assert result.source == "stub"
        assert "AI egress blocked by DLP gate" in result.suggested_solution
        assert any(e["action"] == "ai.egress_blocked" for e in audit_capture.events)


class TestAiEgressAuditAndProductionBudgets:
    def test_complete_emits_ai_egress_audit_metadata_without_raw_prompt(
        self, monkeypatch, audit_capture
    ):
        from app.analyzer import analyze_job
        from app.job_registry import Job
        from app.models import UnitRecord

        class _FakeTransport:
            def complete(self, system_prompt, user_prompt, model):  # noqa: ARG002
                return copilot_client.CopilotCompletion(
                    text=json.dumps({
                        "root_cause": "12V VRM droop on socket U12",
                        "suggested_solution": "Inspect pogo pin P12",
                        "confidence": 0.9,
                        "root_cause_category": "power",
                        "needs_more_evidence": False,
                    }),
                    input_tokens=142,
                    output_tokens=38,
                )

        monkeypatch.setattr(settings, "LLM_PROVIDER", "copilot_http")
        monkeypatch.setattr(settings, "COPILOT_ENABLE_MINI_ENRICH", False)
        monkeypatch.setattr(copilot_client, "is_available", lambda: True)
        monkeypatch.setattr(copilot_client, "is_http_available", lambda: True)
        monkeypatch.setattr(copilot_client, "_get_transport", lambda: _FakeTransport())

        rec = UnitRecord(
            unit_id="u-egress",
            serial_number="SN-1",
            product_code="M79060-001",
            result="FAIL",
            error_code="E_PWR",
            error_message="Voltage droop on 10.1.2.3 by user=alice",
            debug_excerpt="12V rail dropped on 10.1.2.3 lot_id=L998877",
            run_folder="u-egress",
        )
        job = Job(job_id="job-egress", owner_id="sub-alice", owner_login="alice", records=[rec])

        analyze_job(job, analyze_failure=copilot_client.analyze_with_metrics)

        egress_events = [e for e in audit_capture.events if e["action"] == "ai.egress"]
        assert len(egress_events) == 1
        ev = egress_events[0]
        assert ev["outcome"] == "success"
        assert ev["actor_id"] == "sub-alice"
        meta = ev["metadata"]
        assert meta["actor_id"] == "sub-alice"
        assert meta["product_code"] == "M79060-001"
        assert meta["model"] == settings.COPILOT_REASONING_MODEL
        assert len(meta["prompt_sha256"]) == 64
        assert meta["input_chars"] > 0
        assert meta["input_tokens"] == 142
        assert meta["output_tokens"] == 38
        assert meta["redaction_hits"] >= 3
        # Raw prompt / log content must never appear in audit record.
        raw_dump = json.dumps(ev)
        assert "12V rail dropped" not in raw_dump
        assert "10.1.2.3" not in raw_dump
        assert "L998877" not in raw_dump

    def test_production_prompt_budgets_tighten_defaults_and_enforce_ceiling(
        self, monkeypatch, audit_capture
    ):
        from app.config import Settings

        cfg = Settings()
        cfg.ENVIRONMENT = "production"
        cfg.DEBUG_EXCERPT_CHAR_BUDGET = 6000
        cfg.FTRUNNER_SNIPPET_CHAR_BUDGET = 2000
        cfg.PRODUCT_KNOWLEDGE_MAX_CONTEXT_CHARS = 4000
        cfg.PRODUCT_KNOWLEDGE_TOP_K = 4
        cfg.PRODUCT_ACRONYM_MAX_PROMPT_ENTRIES = 40
        cfg.AI_MAX_PROMPT_CHARS = 24000

        cfg.apply_production_prompt_budgets()
        assert cfg.DEBUG_EXCERPT_CHAR_BUDGET == 4000
        assert cfg.FTRUNNER_SNIPPET_CHAR_BUDGET == 1500
        assert cfg.PRODUCT_KNOWLEDGE_MAX_CONTEXT_CHARS == 2500
        assert cfg.PRODUCT_KNOWLEDGE_TOP_K == 3
        assert cfg.PRODUCT_ACRONYM_MAX_PROMPT_ENTRIES == 25
        assert cfg.AI_MAX_PROMPT_CHARS == 12000

        # Hard prompt ceiling blocks oversized prompts fail-closed before transport.
        monkeypatch.setattr(settings, "AI_MAX_PROMPT_CHARS", 100)
        monkeypatch.setattr(settings, "LLM_PROVIDER", "copilot_http")
        monkeypatch.setattr(copilot_client, "is_http_available", lambda: True)
        with pytest.raises(copilot_client.CopilotEgressBlockedError, match="AI_MAX_PROMPT_CHARS"):
            copilot_client.complete("sys", "x" * 150, "claude-sonnet-5.5")
        assert any(
            e["action"] == "ai.egress_blocked"
            and "prompt_budget_exceeded" in (e["metadata"].get("reasons") or [])
            for e in audit_capture.events
        )

