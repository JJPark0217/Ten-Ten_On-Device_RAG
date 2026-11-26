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
- 허용 오차는 상대 1%다(4.7·4.9절의 수치 비교와 같은 기준).
- 질문에 나온 값을 되짚는 답(ISS-202): 되짚은 값이 근거로 뒷받침되면 맞는 답이다. 뒷받침되지 않는데도 질문 값을 그대로
  받아 주는 답('근거 500시간, 질문 1000시간마다 되나요?'에 '네, 1000시간마다 됩니다')은 모순이다. 다만 ① 근거에 비교할
  같은 단위 값이 없거나 ② 답에 같은 항목의 근거 값이 함께 있거나(항목 비교는 같은 항목·맥락, 규칙 T는 되짚은 값과 가장
  가까운 근거 값. 상관없는 같은 단위 값은 세지 않는다, ISS-208) ③ 되짚은 값이 있는 문장에 평가하는
  말(넘·초과·미만·벗어·보다 높/낮/긴/짧/큰/작은·다릅·아닙니다·아니라·틀립·안 되/됩/돼/된·않·아니요·아니오·너무 길/짧/높/낮/큰/
  작/많·부족·모자라·위험·금지·불가)이 있으면 질문 값
  되짚기로 보고 뺀다("350 kPa인데 괜찮나요?"에 "350 kPa는 한계를 넘습니다"라고 답하는 것은 정당하다). ③은 값 토큰 자리(뒤에
  붙은 경계 낱말 포함)와 값을 한계로 받아들이는 말('넘지 않게', '초과하지 말고', '넘으면 안 됩니다')을 지운 뒤 찾는다.
- 규칙 T(값 대조): 위 항목 비교는 이름 없는 수치('30초 기다린 뒤', '500시간마다')와 근거에 항목이 없는 수치를 보지 못한다.
  그래서 항목 비교 뒤에 '숫자+단위' 토큰(unit_value_tokens)으로 한 번 더 본다. 답변 토큰은 (i) 근거에 같은 통일 단위의 토큰이
  있고 값이 상대 1% 안이거나 근거 구간 안이면, (ii) 토큰의 원래 숫자가 근거에 단위 없이 나오면(표 머리에만 단위가 있는 경우)
  뒷받침된 것이고, 둘 다 아니면 모순이다. 항목 이름이 아니라 값으로 대조하므로 근거에 같은 단위 값이 없어도 값이 근거
  어디에도 없으면 모순이다. (ii)에서 근거의 단위 토큰에 속한 숫자는 세지 않는다('1시간 30분'의 1로 '1시간'을 통과시키지 않는다).
  질문에 나온 값은 위 규칙으로 뺀다. T의 모순은 term이 빈 문자열이다.
  근거의 말로 쓴 구간('30초 이상 60초 이하', '30초에서 60초 사이')은 구간 토큰 하나로 본다(ISS-201). 뒤가 문턱인 구간
  ('100~150 kPa이면 경보')은 허용 범위가 아니라 두 끝값만 뒷받침한다(항목 비교의 같은 범위도 같다, ISS-207). 근거의 한쪽 경계('최소
  30분 이상', '5분 이내')는 근거에 같은 단위의 점·구간 토큰이 하나도 없을 때만 그 경계 쪽 값을 뒷받침한다(있으면 경계가
  다른 항목의 값까지 덮어 틀린 값을 통과시키므로 점으로만 대조한다). 같은 단위의 경계가 여럿이면 모두 만족해야 한다('60 ℃
  이상'·'80 ℃ 이하'에 100 ℃는 모순. 서로 다른 항목의 경계가 섞이면 맞는 답도 모순이 될 수 있는 보수 방향). 열린 끝(초과·
  미만)도 포함으로 본다. 항목 비교에서는 같은 항목의 근거 값이 모두 한쪽 경계의 끝값일 때('운전 압력은 300 kPa 이하로
  유지한다') 답의 값이 그 경계들 모두의 안쪽이면 통과다. 항목 값과 경계는 값으로 짝지으므로 근거에 같은 값의 점도 있으면
  경계로 보지 않는다(ISS-210 ②).
- 숫자+단위 대조가 꺼지면(단위 목록 모양이 바뀜, ISS-205) 모순 검사 전체가 빈 결과다. 항목 비교도 그 토큰에 기대기 때문이다.
  꺼진 사실은 처음 검사할 때 App 로그에 오류로 한 번 남긴다(ISS-210 ④).
"""
from __future__ import annotations

import math
import re
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from ondevice_rag.ragcore.verification.key_fact_extractor import KeyFactExtractor
from ondevice_rag.ragcore.verification.unit_value_tokens import (bare_numbers, close, covers, extract_unit_tokens,
                                                                   rules_enabled)

if TYPE_CHECKING:
    from ondevice_rag.ragcore.domain.objects import GeneratedAnswer, RetrievedChunk

_CITATION = re.compile(r"\[(\d+)\]")
_LIST_MARKER = re.compile(r"^\s*(?:\d{1,2}[.)]|[-*•●▪])\s+")
_SENTENCE_END = re.compile(r"(?<=[.!?。])\s+")
_LEADING_CITATIONS = re.compile(r"^(?:\s*\[\d+\])+")
_SENTENCE_BREAK = re.compile(r"(?<=[.!?。])\s+|\n")
_JUDGING_WORDS = re.compile(
    r"넘|초과|미만|벗어|보다\s*(?:높|낮|길|깁|긴|짧|크|큽|큰|작|적|많)|다릅|아닙니다|아니라|틀립|안\s*(?:되|됩|돼|된)|않|아니요|아니오"
    r"|너무\s*(?:길|깁|긴|짧|높|낮|크|큽|큰|작|적|많)|부족|모자라|모자랍|위험|금지|불가")
# 값을 한계로 쓰는 말('350 kPa를 넘지 않게', '초과하지 말 것', '넘으면 안 됩니다')은 질문 값을 평가하는 말이 아니라 그 값을
# 받아들이는 말이다(ISS-208). 평가 낱말을 찾기 전에 지운다
_LIMIT_PHRASE = re.compile(r"(?:넘(?:기|으)?|초과하|벗어나)(?:지\s*(?:않|말|마)|면\s*안\s*(?:되|됩|돼))")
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
        if not evidence or not rules_enabled():
            # 숫자+단위 대조가 꺼지면(ISS-205) 항목 비교도 그 토큰(경계·문턱)에 기대므로 반쪽만 돌리지 않고 통째로 끈다(ISS-210 ④)
            return ()
        text = unicodedata.normalize("NFC", answer.text or "")
        found, checked = self._named_contradictions(text, evidence, question)
        found.extend(self._unit_value_contradictions(text, evidence, question, found, checked))
        return tuple(found)

    def _named_contradictions(self, text: str, evidence: Sequence[RetrievedChunk],
                              question: str) -> tuple[list[NumericContradiction], list[tuple[str, float]]]:
        """측정 항목 이름으로 같은 항목·단위의 근거 값과 비교한다(항목 비교). 모순과, 비교해 통과한 (단위, 값)을 돌려준다."""
        facts = self._extractor.extract(text)
        if not facts.numeric_facts:
            return [], []
        extract = self._extractor.numeric_extractor.extract_facts
        evidence_facts = []
        for chunk in evidence:
            evidence_facts.extend(extract(unicodedata.normalize("NFC", chunk.text or ""), facts.measurement_targets))
        if not evidence_facts:
            return [], []
        asked = [(fact.value, fact.unit) for fact in
                 extract(unicodedata.normalize("NFC", question or ""), facts.measurement_targets)] if question else []
        evidence_tokens = [token for chunk in evidence
                           for token in extract_unit_tokens(unicodedata.normalize("NFC", chunk.text or ""))]
        bounds = [(token.unit, token.low, token.bound) for token in evidence_tokens if token.bound]
        points = [(token.unit, value) for token in evidence_tokens if not token.bound for value in (token.low, token.high)]
        thresholds = [(token.unit, token.low, token.high) for token in evidence_tokens if token.threshold]
        found: list[NumericContradiction] = []
        passed: list[tuple[str, float]] = []
        passed_items: list[tuple[str, str, str, float]] = []   # (항목, 맥락, 단위, 값): 되짚기 구제 ②는 같은 항목·맥락의 값만 본다
        echoed: list[tuple[object, tuple[float, ...]]] = []     # 질문 값을 되짚었지만 근거와 어긋난 것(구제 여부는 뒤에서 가린다)
        for fact in facts.numeric_facts:
            same = [e for e in evidence_facts if e.term == fact.term and e.unit == fact.unit]
            same_context = [e for e in same if e.context == fact.context]
            candidates = same_context or same
            asked_it = any(unit == fact.unit and math.isclose(value, fact.value, rel_tol=_REL_TOL, abs_tol=1e-9)
                           for value, unit in asked)
            if not candidates:
                if asked_it:
                    passed.append((fact.unit, fact.value))
                continue                      # 비교할 근거 수치가 없다
            if (any(lo <= fact.value <= hi for lo, hi in _intervals(
                    candidates, [(lo, hi) for unit, lo, hi in thresholds if unit == fact.unit]))
                    or _bound_supports(fact, candidates, bounds, points)):
                passed.append((fact.unit, fact.value))
                passed_items.append((fact.term, fact.context, fact.unit, fact.value))
            elif asked_it:
                echoed.append((fact, tuple(sorted({e.value for e in candidates}))))
            else:
                found.append(NumericContradiction(
                    term=fact.term, unit=fact.unit, answer_value=fact.value,
                    evidence_values=tuple(sorted({e.value for e in candidates}))))
        for fact, values in echoed:
            if (any(term == fact.term and context == fact.context and unit == fact.unit
                    and not math.isclose(value, fact.value, rel_tol=_REL_TOL, abs_tol=1e-9)
                    for term, context, unit, value in passed_items)
                    or _judged_near(text, fact.unit, fact.value)):
                passed.append((fact.unit, fact.value))     # 같은 항목·맥락의 근거 값도 함께 말했거나 질문 값을 평가하는 말이 있다
            else:
                found.append(NumericContradiction(term=fact.term, unit=fact.unit, answer_value=fact.value,
                                                  evidence_values=values))
        return found, passed

    @staticmethod
    def _unit_value_contradictions(text: str, evidence: Sequence[RetrievedChunk], question: str,
                                   already: Sequence[NumericContradiction],
                                   checked: Sequence[tuple[str, float]]) -> list[NumericContradiction]:
        """규칙 T: 답변의 숫자+단위 토큰이 근거의 값으로 뒷받침되는지 본다(모듈 머리말)."""
        answer_tokens = extract_unit_tokens(text)
        if not answer_tokens or not any((chunk.text or "").strip() for chunk in evidence):
            return []
        evidence_tokens: list = []
        evidence_loose: list = []          # 영문자 바로 뒤의 값('PLC24V'). 뒷받침에만 쓰고 점·경계 분류에는 넣지 않는다
        evidence_bare: list[float] = []
        for chunk in evidence:
            chunk_text = unicodedata.normalize("NFC", chunk.text or "")
            tokens = extract_unit_tokens(chunk_text)
            # 문턱 구간('100~150 kPa이면 경고')은 허용 범위가 아니므로 두 끝값만 뒷받침한다(ISS-207)
            evidence_tokens.extend(form for t in tokens for form in _support_forms(t))
            # 엄격 추출이 이미 읽은 자리와 겹치는 것은 뺀다
            evidence_loose.extend(
                t for t in extract_unit_tokens(chunk_text, loose=True)
                if not any(t.start < s.end and s.start < t.end for s in tokens))
            evidence_bare.extend(bare_numbers(chunk_text, tokens))
        asked = extract_unit_tokens(unicodedata.normalize("NFC", question or "")) if question else ()
        found: list[NumericContradiction] = []
        seen = [(c.unit, c.answer_value) for c in already]

        def supported(candidate, same_unit) -> bool:
            # 근거의 점·구간과 한쪽 경계의 끝값('최대 30분'의 30분)은 값 그대로 뒷받침한다. 답이 근거의 경계 끝값을 되풀이하는
            # 경우가 흔하다('350 kPa 이상이면 정지한다' → '350 kPa 이상이면 정지합니다')
            # 영문자에 붙어 쓴 근거 값('PLC24V')은 답이 띄워 쓸 때 뒷받침만 하고, 아래의 점·경계 분류에는 들어가지 않는다
            loose_same = [e for e in evidence_loose if e.unit == candidate.unit]
            if any(covers(e, candidate, CONTRADICTION_TOL) for e in (*same_unit, *loose_same)):
                return True
            # 경계의 뜻은 근거에 같은 단위의 점·구간이 없을 때만 쓴다(경계가 다른 항목의 값까지 덮어 틀린 값을 통과시킨다). 점이
            # 하나라도 있으면 모두 만족해야 하는 아래 조건이 그 점을 덮는 값만 통과시키는데, 그런 값은 위에서 이미 돌아갔다.
            # 경계만 있으면 모두 만족해야 한다('60 ℃ 이상'·'80 ℃ 이하'에 100 ℃는 모순). 하나만 보면 범위 밖 값이 통과한다
            return bool(same_unit) and all(covers(e, candidate, CONTRADICTION_TOL, use_bound=True) for e in same_unit)

        for token in answer_tokens:
            if (any(unit == token.unit and close(value, token.low, _REL_TOL) for unit, value in checked)
                    and any(unit == token.unit and close(value, token.high, _REL_TOL) for unit, value in checked)):
                continue                      # 항목 비교가 이미 맞다고 본 값(근거의 '이상…이하' 범위 등. 구간이면 두 끝 모두)
            same_unit = [e for e in evidence_tokens if e.unit == token.unit]
            if supported(token, same_unit):
                continue                      # (i) 근거의 같은 단위 값·구간 안
            if all(any(close(number, bare, CONTRADICTION_TOL) for bare in evidence_bare)
                   for number in token.numbers):
                continue                      # (ii) 표 머리에만 단위가 있는 값
            if any(asked_token.unit == token.unit and covers(asked_token, token, CONTRADICTION_TOL)
                   and covers(token, asked_token, CONTRADICTION_TOL) for asked_token in asked):
                # 질문 값을 그대로 받아 준 답. 비교할 근거 값이 없거나, 근거로 뒷받침되는 다른 값을 함께 말했거나,
                # 그 문장이 값을 평가하면 되짚기로 보고 뺀다(모듈 머리말)
                if (not same_unit
                        or _corrected_alongside(text, token, answer_tokens, same_unit)
                        or _judged_near(text, token.unit, token.low, answer_tokens=answer_tokens)):
                    continue
            key = (token.unit, token.low)
            if any(unit == key[0] and close(value, key[1], CONTRADICTION_TOL) for unit, value in seen):
                continue                      # 같은 (단위, 값)은 한 번만
            seen.append(key)
            values = sorted({v for e in same_unit for v in (e.low, e.high)})
            found.append(NumericContradiction(term="", unit=token.unit, answer_value=token.low,
                                              evidence_values=tuple(values)))
        return found


def _bound_supports(fact, candidates, bounds, points=()) -> bool:
    """항목 비교: 같은 항목의 근거 값이 모두 한쪽 경계('300 kPa 이하', '최소 10분 이상')의 끝값이고, 답의 값이 그 경계
    쪽에 있으면 뒷받침된 것이다. 같은 항목에 점 값이 하나라도 섞여 있으면 경계로 보지 않는다(규칙 T와 같은 보수 방향).
    같은 항목의 경계가 여럿이면 모두 만족해야 한다('60 ℃ 이상'·'80 ℃ 이하'에 100 ℃는 모순).

    항목 값과 경계 토큰은 값으로 짝짓는다(수치 추출기가 위치를 주지 않는다). 그래서 근거에 같은 단위·같은 값의 점·구간
    토큰(points)도 있으면 그 항목 값이 경계인지 알 수 없어 경계로 보지 않는다('토출 압력은 300 kPa로 유지한다. 흡입 압력은
    300 kPa 이하로 한다'의 토출 300, ISS-210 ②)."""
    own = [b for b in bounds if b[0] == fact.unit]
    if not own:
        return False
    if any(unit == fact.unit and close(e.value, value, _REL_TOL) for e in candidates for unit, value in points):
        return False
    matched = [[b for b in own if close(e.value, b[1], _REL_TOL)] for e in candidates]
    if not all(matched):
        return False

    def inside(kind: str, low: float) -> bool:
        if kind == "ge":
            return fact.value >= low - abs(low) * CONTRADICTION_TOL - 1e-9
        return fact.value <= low + abs(low) * CONTRADICTION_TOL + 1e-9

    return all(any(inside(kind, low) for _, low, kind in group) for group in matched)


def _support_forms(token):
    """근거 토큰을 뒷받침에 쓰는 모양으로. 문턱 구간은 두 끝값의 점 둘이고, 나머지는 그대로다."""
    if not token.threshold:
        return (token,)
    return (replace(token, high=token.low, threshold=False), replace(token, low=token.high, threshold=False))


def _sentence_span(text: str, start: int, end: int) -> tuple[int, int]:
    """text[start:end]가 들어 있는 문장의 (시작, 끝)."""
    lo, hi = 0, len(text)
    for brk in _SENTENCE_BREAK.finditer(text):
        if brk.end() <= start:
            lo = brk.end()
        elif brk.start() >= end:
            hi = brk.start()
            break
    return lo, hi


def _rel_gap(a: float, b: float) -> float:
    return abs(a - b) / max(abs(a), abs(b), 1e-9)


def _corrected_alongside(text: str, token, answer_tokens, same_unit) -> bool:
    """규칙 T의 되짚기 구제 ②: 되짚은 질문 값과 가장 가까운 근거 값(같은 항목일 가능성이 가장 큰 값)을 답이 함께
    말했는가('1000시간이 아니라 500시간마다', '500시간마다 교체합니다. 1000시간마다는 해당 없습니다'). 이름이 없어 항목을
    모르므로, 같은 단위라도 상관없는 근거 값('교체 후 30초간 공회전'의 30초)을 함께 말한 것으로는 구제하지 않는다(ISS-208)."""
    gap = {id(e): min(_rel_gap(token.low, e.low), _rel_gap(token.low, e.high)) for e in same_unit}
    best = min(gap.values())
    nearest = [e for e in same_unit if gap[id(e)] == best]
    return any(other is not token and other.unit == token.unit
               and any(covers(e, other, CONTRADICTION_TOL) for e in nearest)
               for other in answer_tokens)


def _judged_near(text: str, unit: str, value: float, *, answer_tokens=None) -> bool:
    """답에서 (unit, value) 값이 나온 문장 가운데 하나라도 값을 평가하는 말(_JUDGING_WORDS)을 담고 있는가.

    값 토큰 자리(뒤에 붙은 '미만·초과' 같은 경계 낱말 포함)와 값을 한계로 쓰는 말(_LIMIT_PHRASE)은 지우고 찾는다."""
    tokens = answer_tokens if answer_tokens is not None else extract_unit_tokens(text)
    for token in tokens:
        if token.unit != unit or not close(token.low, value, _REL_TOL):
            continue
        lo, hi = _sentence_span(text, token.start, token.end)
        chars = list(text[lo:hi])
        for other in tokens:
            for i in range(max(other.start, lo), min(other.end, hi)):
                chars[i - lo] = " "
        if _JUDGING_WORDS.search(_LIMIT_PHRASE.sub(" ", "".join(chars))):
            return True
    return False


def _intervals(candidates, thresholds=()) -> list[tuple[float, float]]:
    """근거 수치를 [하한, 상한] 구간으로. 같은 범위(range_id)의 두 끝은 한 구간이고, 오차 1%를 양쪽에 둔다.

    범위가 같은 단위 숫자+단위 토큰의 문턱 구간(thresholds: (하한, 상한), '100~150 kPa이면 경보')과 같으면 허용 범위가 아니므로
    두 끝값의 점으로 둔다(ISS-207)."""
    ranges: dict[int, list[float]] = {}
    singles: list[float] = []
    for item in candidates:
        if item.range_id is None:
            singles.append(item.value)
        else:
            ranges.setdefault(item.range_id, []).append(item.value)
    spans = [(v, v) for v in singles]
    for values in ranges.values():
        lo, hi = min(values), max(values)
        if any(close(lo, t_lo, _REL_TOL) and close(hi, t_hi, _REL_TOL) for t_lo, t_hi in thresholds):
            spans.extend(((lo, lo), (hi, hi)))
        else:
            spans.append((lo, hi))
    return [(lo - abs(lo) * CONTRADICTION_TOL, hi + abs(hi) * CONTRADICTION_TOL) for lo, hi in spans]
