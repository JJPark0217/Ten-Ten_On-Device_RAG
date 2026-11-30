"""Extract the key facts used by answer-agreement checks (design §4.9)."""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from collections.abc import Mapping

from ondevice_rag.ragcore.safe.numeric_fact_extractor import NumericFact, NumericFactExtractor


_NO_ANSWER = (
    # Match only the design document's explicit abstention wording.
    re.compile(r"찾을\s*수\s*없습니다", re.IGNORECASE),
    # 지정 문구 대신 근거를 들어 거절한 경우(Pi 5 실측 '죄송합니다, 근거에 해당하는 내용이 없습니다.', ISS-198).
    # 답 전체가 이 거절문 한 문장일 때만 본다. '정격 전류는 근거에 관련된 정보가 없습니다.'처럼 부분 답 안의 문장까지 잡으면
    # 판정기 Rule 1이 수치 비교 전에 일치로 끝내, 수치가 다른 부분 답 둘을 일치로 보게 된다(PR #102 검토).
    # 앞에는 [답]·[답변] 표시, '죄송합니다'·'죄송하지만'·'죄송합니다만', '제공된'만, 끝에는 근거 번호([1]·[1, 2])와
    # 마침표·느낌표('!'·'！'·'。')만 허용한다(ISS-223). 뒤에 다른 문장이 붙은 꼴은 잡지 않는다.
    # 주어('질문하신 정격 유량은 근거에 …')는 받지 않는다. 주어를 받으면 '정격 전압은 높고 정격 전류는 근거에 …'처럼
    # 앞 내용이 연결어미·구분자로 이어진 부분 답까지 잡혀, 수치가 다른 부분 답 둘이 Rule 1에서 일치가 된다
    # (#102 이후 깐깐 리뷰). 놓친 거절문은 Rule 1이 적용되지 않는다. 임베딩 모델이 없는 판정기(사후 검증, ISS-225)는
    # 뒤 규칙이 불일치로 보고(근거 번호·공백만 다른 같은 문장은 일치), 임베딩 모델이 있는 판정기(앙상블·RECHECK)는 의미 유사도로
    # 판정한다(e5는 부정·반대 뜻을 못 가려 일치가 될 수 있다). 꼬리는 반복 하나로 써서 긴 공백·[n] 입력에서 백트래킹이 늘지 않게 한다.
    re.compile(r"^\s*(?:\[답(?:변)?\]\s*)?(?:죄송(?:합니다만|합니다|하지만)[.,!]?\s*)?"
               r"(?:제공된\s*)?근거에\s*(?:해당하는|관련된|대한)?\s*"
               r"(?:내용|정보)[이가은는]?\s*없습니다(?:\s*(?:\[\d+(?:\s*,\s*\d+)*\]|[.!。！]))*\s*$"),
)


def is_no_answer(text: str) -> bool:
    """답변 불가 문구가 있는지. 판정기(KeyFacts.cannot_answer)와 처리 로그(llm_no_answer)가 같은 기준을 쓴다."""
    return any(pattern.search(unicodedata.normalize("NFC", text)) for pattern in _NO_ANSWER)
_STEP_LINE = re.compile(
    r"^\s*(?:(?P<number>\d{1,2}[.)、])|(?P<bullet>[-*•●▪]))\s+(?P<body>.+?)\s*$",
    re.MULTILINE,
)
_STEP_VERBS = (
    "정지", "차단", "확인", "분리", "교체", "점검", "잠금", "해제", "개방", "폐쇄",
    "조정", "측정", "기록", "연결", "분해", "설치", "제거", "청소", "보정", "재시작",
    "가동", "중지", "시동", "정비", "검사", "배출", "충전", "윤활", "조립",
    "stop", "isolate", "verify", "check", "disconnect", "replace", "inspect", "lock",
    "unlock", "open", "close", "adjust", "measure", "record", "connect", "remove",
    "clean", "calibrate", "restart", "start", "shutdown", "drain", "fill", "lubricate",
    "install", "assemble",
)


@dataclass(frozen=True)
class KeyFacts:
    numeric_facts: tuple[NumericFact, ...]
    step_numbers: tuple[str, ...]
    equipment_names: tuple[str, ...]
    procedure_verbs: tuple[str, ...]
    cannot_answer: bool
    measurement_targets: tuple[str, ...]


class KeyFactExtractor:
    """Extract measurements, equipment names, procedure order and refusal state."""

    def __init__(
        self,
        *,
        equipment_dictionary: Mapping[str, object] | None = None,
        measured_terms=None,
        qualifier_groups=None,
    ) -> None:
        self.numeric_extractor = NumericFactExtractor(
            known_terms=measured_terms,
            qualifier_groups=qualifier_groups,
        )
        self._equipment_patterns: list[tuple[str, re.Pattern[str]]] = []
        for official, entry in (equipment_dictionary or {}).items():
            aliases = entry.get("aliases", []) if isinstance(entry, dict) else entry
            if aliases is None:
                aliases = []
            if isinstance(aliases, str):
                aliases = [aliases]
            for alias in (str(official), *(str(item) for item in aliases)):
                if not alias:
                    continue
                if re.search(r"[A-Za-z0-9]", alias):
                    expression = (
                        r"(?<![A-Za-z0-9_-])" + re.escape(alias) +
                        r"(?![A-Za-z0-9_-])"
                    )
                else:
                    expression = re.escape(alias)
                self._equipment_patterns.append(
                    (str(official), re.compile(expression, re.IGNORECASE))
                )

    @staticmethod
    def _step_verb(step: str) -> str | None:
        lowered = step.casefold()
        matches = []
        for verb in _STEP_VERBS:
            position = lowered.find(verb.casefold())
            if position >= 0:
                matches.append((position, -len(verb), verb.casefold()))
        return min(matches)[2] if matches else None

    def extract(self, answer_text: str) -> KeyFacts:
        if not isinstance(answer_text, str):
            raise TypeError("answer_text must be a string")
        text = unicodedata.normalize("NFC", answer_text)

        targets = self.numeric_extractor.discover_evidence_terms([text])
        numeric = tuple(self.numeric_extractor.extract_facts(text, targets))
        equipment = {
            official
            for official, pattern in self._equipment_patterns
            if pattern.search(text)
        }

        numbered_steps: list[str] = []
        procedure_verbs: list[str] = []
        for match in _STEP_LINE.finditer(text):
            number = match.group("number")
            numbered_steps.append(number[:-1] if number else match.group("bullet") or "")
            verb = self._step_verb(match.group("body"))
            if verb is not None:
                procedure_verbs.append(verb)

        cannot_answer = is_no_answer(text)
        return KeyFacts(
            numeric_facts=numeric,
            step_numbers=tuple(numbered_steps),
            equipment_names=tuple(sorted(equipment)),
            procedure_verbs=tuple(procedure_verbs),
            cannot_answer=cannot_answer,
            measurement_targets=tuple(targets),
        )
