"""V-09 GroundingChecker: 답변이 근거에 얼마나 기대고 있는지 비율 g를 계산한다 (상세설계서 6.4절).

    g = (근거에서 찾은 답변 수치·장비명 수 + 근거 번호가 붙은 문장 수) ÷ (답변 수치·장비명 수 + 답변 문장 수)

분모가 0이면 0.0, 결과는 0~1이다.

- 수치: 기존 KeyFactExtractor(수치 추출기 포함)가 답변에서 뽑은 NumericFact를 쓴다. 추출기가 단위를 이미 같은 단위로
  환산해 두므로(bar→kPa 등) 값과 단위가 같으면 근거에서 찾은 것으로 본다. 부동소수 오차만 상대 1e-6으로 허용한다.
  근거 쪽 수치는 답변에서 발견한 측정 항목 이름으로 뽑는다(항목 이름이 근거에도 있어야 찾아진다).
- 장비명: 장비 사전(공식명과 별칭)으로 답변에서 뽑고, 근거 본문에 같은 공식명이 있으면 찾은 것으로 본다.
- 근거 번호: 프롬프트가 요구하는 "[n]" 표기를 인식한다. 번호는 answer.sources에 있는 번호여야 인정한다.
- 문장: 줄바꿈, 문장 부호(. ! ?) 뒤 공백으로 나누고, 목록 머리표("1. ", "- ")는 떼며, 인용만 남은 조각은 앞 문장에 붙인다.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING

from ondevice_rag.ragcore.verification.key_fact_extractor import KeyFactExtractor

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, RetrievedChunk

_CITATION = re.compile(r"\[(\d+)\]")
_LIST_MARKER = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*•●▪])\s+")
_SENTENCE_END = re.compile(r"(?<=[.!?。])\s+")
_LEADING_CITATIONS = re.compile(r"^(?:\s*\[\d+\])+")
_REL_TOL = 1e-6


class GroundingChecker:
    """GroundingEvaluator 계약의 구현. 장비 사전이 없으면 장비명은 세지 않는다."""

    def __init__(self, *, equipment_dictionary: Mapping[str, object] | None = None,
                 measured_terms=None, qualifier_groups=None) -> None:
        self._extractor = KeyFactExtractor(equipment_dictionary=equipment_dictionary,
                                           measured_terms=measured_terms,
                                           qualifier_groups=qualifier_groups)

    @staticmethod
    def split_sentences(text: str) -> list[str]:
        """답변을 문장으로 나눈다. 목록 머리표는 떼고, 인용 번호만 남은 조각은 앞 문장에 붙인다."""
        sentences: list[str] = []
        for line in text.splitlines():
            line = _LIST_MARKER.sub("", line).strip()
            if not line:
                continue
            first = True
            for piece in _SENTENCE_END.split(line):
                piece = piece.strip()
                if not piece:
                    continue
                if not first:
                    # 문장 부호 뒤에 붙어 나온 인용("입니다. [1] 다음 문장")은 앞 문장의 것이다.
                    lead = _LEADING_CITATIONS.match(piece)
                    if lead and sentences:   # 앞 문장이 없으면(인용만으로 시작한 답) 붙일 곳이 없다
                        sentences[-1] += " " + lead.group(0).strip()
                        piece = piece[lead.end():].strip()
                if re.search(r"[0-9A-Za-z가-힣]", _CITATION.sub("", piece)):
                    sentences.append(piece)
                elif first and sentences and _CITATION.search(piece):
                    # 인용 번호만 있는 줄("…정지합니다.\n[1]")은 바로 앞 문장의 것이다
                    sentences[-1] += " " + piece
                first = False
        return sentences

    def grounding_ratio(self, answer: GeneratedAnswer, evidence: Sequence[RetrievedChunk]) -> float:
        text = unicodedata.normalize("NFC", answer.text or "")
        facts = self._extractor.extract(text)
        sentences = self.split_sentences(text)
        denominator = len(facts.numeric_facts) + len(facts.equipment_names) + len(sentences)
        if denominator == 0:
            return 0.0

        evidence_texts = [unicodedata.normalize("NFC", chunk.text or "") for chunk in evidence]
        found = 0
        if facts.numeric_facts and evidence_texts:
            evidence_values = []
            for evidence_text in evidence_texts:
                evidence_values.extend((fact.value, fact.unit) for fact in
                                       self._extractor.numeric_extractor.extract_facts(
                                           evidence_text, facts.measurement_targets))
            for fact in facts.numeric_facts:
                if any(unit == fact.unit and math.isclose(value, fact.value, rel_tol=_REL_TOL, abs_tol=1e-9)
                       for value, unit in evidence_values):
                    found += 1
        if facts.equipment_names and evidence_texts:
            evidence_equipment: set[str] = set()
            for evidence_text in evidence_texts:
                evidence_equipment.update(self._extractor.extract(evidence_text).equipment_names)
            found += sum(1 for name in facts.equipment_names if name in evidence_equipment)

        valid_numbers = {source.no for source in answer.sources}
        cited = sum(1 for sentence in sentences
                    if any(int(number) in valid_numbers for number in _CITATION.findall(sentence)))
        return max(0.0, min(1.0, (found + cited) / denominator))

