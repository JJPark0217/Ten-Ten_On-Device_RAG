"""ServerApiClient 사후 검증 확장 API(P-02) 테스트: upload_offline_records·fetch_verification_results."""
from __future__ import annotations

import json

import httpx
import pytest
from pydantic import ValidationError

from ondevice_rag.device.models import DeviceRejected, ServerTimeout
from ondevice_rag.ragcore.domain import api_paths
from ondevice_rag.ragcore.domain.api_schemas import OfflineRecordsResponse, PostVerificationPage
from ondevice_rag.ragcore.domain.enums import Verdict

from .post_verification_helpers import history, verdict
from .test_server_api_client import make_client

PAGE_JSON = json.loads(PostVerificationPage(results=[verdict("r1", Verdict.MISMATCH)], next_cursor="c2")
                       .model_dump_json())


def test_upload_offline_records는_POST로_묶음을_보내고_응답을_돌려준다():
    seen = {}

    def handler(req):
        seen["method"], seen["path"] = req.method, req.url.path
        seen["auth"] = req.headers.get("Authorization")
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={"accepted": ["r1"], "duplicates": ["r2"]})

    records = [history("r1").to_offline_record(), history("r2", minutes=1).to_offline_record()]
    reply = make_client(handler).upload_offline_records(records)
    assert reply == OfflineRecordsResponse(accepted=["r1"], duplicates=["r2"])
    assert seen["method"] == "POST" and seen["path"] == api_paths.OFFLINE_RECORDS and seen["auth"] == "Bearer tok"
    assert [r["record_id"] for r in seen["body"]["records"]] == ["r1", "r2"]


def test_upload_offline_records는_50건을_넘기면_보내기_전에_ValidationError():
    calls = []
    client = make_client(lambda req: calls.append(req) or httpx.Response(200, json={"accepted": [], "duplicates": []}))
    records = [history(f"r{i}", minutes=i).to_offline_record() for i in range(51)]
    with pytest.raises(ValidationError):
        client.upload_offline_records(records)
    assert calls == []


def test_upload_offline_records는_RETRY_UPLOAD로_재시도한다():
    calls, sleeps = [], []

    def handler(req):
        calls.append(req)
        raise httpx.ReadTimeout("slow")

    with pytest.raises(ServerTimeout):
        make_client(handler, sleeps=sleeps).upload_offline_records([history("r1").to_offline_record()])
    assert len(calls) == 3 and sleeps == [2.0, 4.0]


def test_fetch_verification_results는_커서가_없으면_쿼리를_붙이지_않는다():
    seen = {}

    def handler(req):
        seen["method"], seen["path"], seen["query"] = req.method, req.url.path, dict(req.url.params)
        return httpx.Response(200, json=PAGE_JSON)

    page = make_client(handler).fetch_verification_results(None)
    assert seen == {"method": "GET", "path": api_paths.POST_VERIFICATIONS, "query": {}}
    assert page.next_cursor == "c2" and page.results[0].verdict is Verdict.MISMATCH


def test_fetch_verification_results는_커서를_보낸다():
    seen = {}

    def handler(req):
        seen["query"] = dict(req.url.params)
        return httpx.Response(200, json={"results": [], "next_cursor": None})

    page = make_client(handler).fetch_verification_results("c1")
    assert seen["query"] == {"cursor": "c1"} and page.results == [] and page.next_cursor is None


def test_fetch_verification_results는_멱등_재시도():
    calls, sleeps = [], []

    def handler(req):
        calls.append(req)
        if len(calls) < 3:
            raise httpx.ReadError("cut")
        return httpx.Response(200, json=PAGE_JSON)

    page = make_client(handler, sleeps=sleeps).fetch_verification_results("c1")
    assert len(calls) == 3 and sleeps == [1.0, 2.0] and page.next_cursor == "c2"


@pytest.mark.parametrize("call", [
    lambda c: c.upload_offline_records([history("r1").to_offline_record()]),
    lambda c: c.fetch_verification_results(None),
])
def test_사용_중지면_DeviceRejected(call):
    client = make_client(lambda req: httpx.Response(403, json={"code": "DEVICE_SUSPENDED", "message": "중지"}))
    with pytest.raises(DeviceRejected):
        call(client)
