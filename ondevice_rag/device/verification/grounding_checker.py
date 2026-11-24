"""V-09 GroundingChecker: 답변이 근거에 얼마나 기대고 있는지 비율 g를 계산한다 (상세설계서 6.4절).

    g = (근거에서 찾은 답변 수치·장비명 수 + 근거 번호가 붙은 문장 수) ÷ (답변 수치·장비명 수 + 답변 문장 수)

분모가 0이면 0.0, 결과는 0~1이다.

- 수치: 기존 KeyFactExtractor(수치 추출기 포함)가 답변에서 뽑은 NumericFact를 쓴다. 추출기가 단위를 이미 같은 단위로
  환산해 두므로(bar→kPa 등) 값과 단위가 같으면 근거에서 찾은 것으로 본다. 부동소수 오차만 상대 1e-6으로 허용한다.
  근거 쪽 수치는 답변에서 발견한 측정 항목 이름으로 뽑는다(항목 이름이 근거에도 있어야 찾아진다).
- 장비명: 장비 사전(공식명과 별칭)으로 답변에서 뽑고, 근거 본문에 같은 공식명이 있으면 찾은 것으로 본다.
- 근거 번호: 프롬프트가 요구하는 "[n]" 표기를 인식한다. 번호는 answer.sources에 있는 번호여야 인정한다.
- 문장: 줄바꿈, 문장 부호(. ! ?) 뒤 공백으로 나누고, 목록 머리표("1. ", "- ")는 떼며, 인용만 남은 조각은 앞 문장에 붙인다.

수치 모순(contradictions): g는 근거 번호가 붙은 문장을 '근거에 기댄 것'으로 세므로 수치가 틀려도 점수가 오른다
(PR #90 리뷰 1번). 그래서 점수와 따로, 답변의 수치가 근거의 같은 측정 항목 값과 어긋나는지를 본다.
- 답변의 수치마다 근거에서 같은 항목·단위의 값을 모은다. 맥락(운전값·한계 등)이 같은 값이 있으면 그것들과만, 없으면
  같은 항목·단위의 모든 값과 비교한다. 근거에 같은 항목·단위가 없으면 비교할 수 없으므로 모순으로 보지 않는다
  (근거에 없는 항목의 수치까지 막을지는 팀이 정한다).
- 근거의 범위('100~150 kPa', '이상…이하')는 양 끝 사이의 값이면 일치로 본다.
- 허용 오차는 상대 1%다(4.7·4.9절의 수치 비교와 같은 기준). 질문에 나온 값은 모순에서 뺀다("350 kPa인데 괜찮나요?"에
  "350 kPa는 한계를 넘습니다"라고 답하는 것은 정당하다).
- 이름 없는 수치('30초 기다린 뒤')와 추출기가 단위로 모르는 수치('500시간마다')는 추출되지 않아 잡지 못한다.
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from ondevice_rag.ragcore.verification.key_fact_extractor import KeyFactExtractor

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, RetrievedChunk

_CITATION = re.compile(r"\[(\d+)\]")
_LIST_MARKER = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*•●▪])\s+")
_SENTENCE_END = re.compile(r"(?<=[.!?。])\s+")
_LEADING_CITATIONS = re.compile(r"^(?:\s*\[\d+\])+")
_REL_TOL = 1e-6
CONTRADICTION_TOL = 0.01      # 수치 모순의 상대 허용 오차(4.7·4.9절과 같은 1%)


@dataclass(frozen=True)
class NumericContradiction:
    """답변의 수치가 근거의 같은 측정 항목 값과 어긋난 것 하나."""

    term: str
    unit: str
    answer_value: float
    evidence_values: tuple[float, ...]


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

    def contradictions(self, answer: GeneratedAnswer, evidence: Sequence[RetrievedChunk],
                       question: str = "") -> tuple[NumericContradiction, ...]:
        """답변의 수치 가운데 근거의 같은 항목·단위 값과 어긋나는 것(모듈 머리말의 규칙). 없으면 빈 튜플."""
        text = unicodedata.normalize("NFC", answer.text or "")
        facts = self._extractor.extract(text)
        if not facts.numeric_facts or not evidence:
            return ()
        extract = self._extractor.numeric_extractor.extract_facts
        evidence_facts = []
        for chunk in evidence:
            evidence_facts.extend(extract(unicodedata.normalize("NFC", chunk.text or ""), facts.measurement_targets))
        if not evidence_facts:
            return ()
        asked = [(fact.value, fact.unit) for fact in
                 extract(unicodedata.normalize("NFC", question or ""), facts.measurement_targets)] if question else []
        found: list[NumericContradiction] = []
        for fact in facts.numeric_facts:
            if any(unit == fact.unit and math.isclose(value, fact.value, rel_tol=_REL_TOL, abs_tol=1e-9)
                   for value, unit in asked):
                continue                      # 질문이 말한 값을 되짚는 답
            same = [e for e in evidence_facts if e.term == fact.term and e.unit == fact.unit]
            same_context = [e for e in same if e.context == fact.context]
            candidates = same_context or same
            if not candidates:
                continue                      # 비교할 근거 수치가 없다
            if not any(lo <= fact.value <= hi for lo, hi in _intervals(candidates)):
                found.append(NumericContradiction(
                    term=fact.term, unit=fact.unit, answer_value=fact.value,
                    evidence_values=tuple(sorted({e.value for e in candidates}))))
        return tuple(found)


def _intervals(candidates) -> list[tuple[float, float]]:
    """근거 수치를 [하한, 상한] 구간으로. 같은 범위(range_id)의 두 끝은 한 구간이고, 오차 1%를 양쪽에 둔다."""
    ranges: dict[int, list[float]] = {}
    singles: list[float] = []
    for item in candidates:
        if item.range_id is None:
            singles.append(item.value)
        else:
            ranges.setdefault(item.range_id, []).append(item.value)
    spans = [(min(values), max(values)) for values in ranges.values()] + [(v, v) for v in singles]
    return [(lo - abs(lo) * CONTRADICTION_TOL, hi + abs(hi) * CONTRADICTION_TOL) for lo, hi in spans]
