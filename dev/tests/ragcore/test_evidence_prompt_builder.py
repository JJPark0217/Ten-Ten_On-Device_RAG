"""EvidencePromptBuilder: 한 덩어리 프롬프트(단말기)와 시스템·사용자 분리 프롬프트(서버, ISS-014)."""
from __future__ import annotations

from types import SimpleNamespace

from ondevice_rag.ragcore.generation.evidence_prompt_builder import EvidencePromptBuilder

# 설계서 4.8절의 지시문. 단말기 프롬프트와 평가 기준선이 이 글자 그대로를 쓴다.
DEVICE_HEADER = ("[시스템] 너는 장비 매뉴얼 안내 도우미다. 아래 [근거]에 있는 내용만으로 한국어로 답하라.\n"
                 "근거에 없으면 '제공된 문서에서 찾을 수 없습니다'라고 답하라.\n"
                 "수치와 단위는 근거대로 쓰고, 절차는 순서대로 번호를 붙여라. 각 문장 끝에 근거 번호 [n]을 붙여라.\n"
                 "[근거]\n")


def _hits():
    return [SimpleNamespace(doc_name="매뉴얼", version="1.0", page=i, section="점검", text=f"근거 {i}")
            for i in (1, 2)]


def test_one_block_header_is_unchanged():
    assert EvidencePromptBuilder.HEADER == DEVICE_HEADER


def test_joined_chat_prompt_has_the_one_block_shape_for_the_same_evidence():
    builder = EvidencePromptBuilder(n_ctx=100000)
    one_block, one_hits = builder.build_with_evidence("압력은?", _hits())
    system, user, chat_hits = builder.build_chat_with_evidence("압력은?", _hits())
    assert one_hits == chat_hits
    assert system == EvidencePromptBuilder.SYSTEM_PROMPT
    assert EvidencePromptBuilder.join_system_prompt(system, user) == one_block
