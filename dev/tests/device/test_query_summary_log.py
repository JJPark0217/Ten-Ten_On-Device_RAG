"""QuerySummaryLog 시험 (D-39 내부망 질의 요약 로그)."""
from __future__ import annotations

import json
import logging
import math
from datetime import date

import pytest

from ondevice_rag.device.query.query_summary_log import QuerySummaryLog

DAY = date(2026, 11, 14)


def test_writes_one_json_line_per_query(tmp_path):
    log = QuerySummaryLog(tmp_path / "logs", today=lambda: DAY)
    assert log.write("srv-1", "INTERNAL", 1834.4) is True
    assert log.write("srv-2", "INTERNAL", 0.6) is True
    path = tmp_path / "logs" / "query-20261114.jsonl"
    lines = path.read_text(encoding="utf-8").splitlines()
    assert [json.loads(x) for x in lines] == [
        {"query_id": "srv-1", "operating_mode": "INTERNAL", "timing_ms": {"network": 1834}},
        {"query_id": "srv-2", "operating_mode": "INTERNAL", "timing_ms": {"network": 1}},
    ]
    assert b"\r\n" not in path.read_bytes()


def test_file_name_follows_local_day(tmp_path):
    days = iter([date(2026, 11, 14), date(2026, 11, 15)])
    log = QuerySummaryLog(tmp_path, today=lambda: next(days))
    log.write("a", "INTERNAL", 1)
    log.write("b", "INTERNAL", 1)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["query-20261114.jsonl", "query-20261115.jsonl"]


def test_appends_to_existing_file_written_by_others(tmp_path):
    path = tmp_path / "query-20261114.jsonl"
    path.write_text('{"query_id": "dev-1"}\n', encoding="utf-8")       # 공통 코어의 전체 형식 줄
    QuerySummaryLog(tmp_path, today=lambda: DAY).write("srv-9", "INTERNAL", 5)
    assert [json.loads(x)["query_id"] for x in path.read_text(encoding="utf-8").splitlines()] == ["dev-1", "srv-9"]


@pytest.mark.parametrize("query_id, ms", [("", 1), (None, 1), ("q", -1), ("q", math.nan), ("q", math.inf),
                                           ("q", True), ("q", "12")])
def test_bad_values_are_not_written_and_do_not_raise(tmp_path, query_id, ms):
    log = QuerySummaryLog(tmp_path, today=lambda: DAY)
    assert log.write(query_id, "INTERNAL", ms) is False
    assert not (tmp_path / "query-20261114.jsonl").exists()


def test_write_failure_is_logged_loudly_once_then_quietly(tmp_path, caplog):
    blocker = tmp_path / "logs"
    blocker.write_text("파일", encoding="utf-8")
    log = QuerySummaryLog(blocker, today=lambda: DAY)
    with caplog.at_level(logging.DEBUG, logger="ondevice_rag.device.query.query_summary_log"):
        assert log.write("a", "INTERNAL", 1) is False
        assert log.write("b", "INTERNAL", 1) is False
    levels = [r.levelno for r in caplog.records]
    assert levels == [logging.ERROR, logging.DEBUG]


def test_success_after_failure_resets_loud_logging(tmp_path, caplog):
    target = tmp_path / "logs"
    target.write_text("파일", encoding="utf-8")
    log = QuerySummaryLog(target, today=lambda: DAY)
    with caplog.at_level(logging.DEBUG, logger="ondevice_rag.device.query.query_summary_log"):
        log.write("a", "INTERNAL", 1)
        target.unlink()
        assert log.write("b", "INTERNAL", 1) is True
        target_file = target / "query-20261114.jsonl"
        target_file.unlink()
        target.rmdir()
        target.write_text("파일", encoding="utf-8")
        log.write("c", "INTERNAL", 1)
    assert [r.levelno for r in caplog.records] == [logging.ERROR, logging.ERROR]
