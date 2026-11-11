"""문서 버전 비교 규칙 (상세설계서 4.6절 3단계, 5.3절). 서버·단말기·검색(C-07)이 같은 규칙을 쓰도록 한곳에 둔다.

버전 형식은 서버가 파일명에서 뽑는 정규식(5.3절 `\\d+(?:\\.\\d+)*`)과 같다. 비교는 점으로 나눈 숫자로 한다:
    '10' > '9', '1.10' > '1.2'     문자열이 아니라 숫자로 비교
    '01' = '1'                    앞자리 0 무시
    '1.2' = '1.2.0' = '1.2.0.0'   뒤에 붙은 .0 무시(사용자가 'v1.2'라고 물으면 1.2.0 문서를 찾아야 하므로)
같은 키를 최신 판정(latest_doc_ids)과 질문 버전 일치(SearchScope.doc_ids_with_version)에 함께 쓴다. 두 곳의 규칙이
다르면 '같은 버전'이 최신 판정과 질문에서 다르게 갈린다.
"""
from __future__ import annotations

import re

# 서버 5.3절과 같은 파이썬 `\d`다(유니코드 숫자도 받는다). ASCII로 좁히려면 서버 파일명 정규식과 함께 바꿀 것
VERSION_PATTERN = re.compile(r"\d+(?:\.\d+)*")


def version_key(version: object) -> tuple[int, ...] | None:
    """버전 문자열을 비교용 숫자 튜플로 바꾼다. 형식이 아니면 None(예외를 내지 않는다).

    문자열이 아니거나(None, BLOB 등) 형식에 맞지 않으면 None. 숫자가 너무 길어 int로 바꿀 수 없는 값
    (파이썬 기본 한도 4300자리)도 None이다. 검색 범위 계산에서 깨진 행 하나가 예외로 모든 질문을 막지 않게 한다.
    뒤에 붙은 0은 떼되 한 자리는 남긴다('0' → (0,), '0.0' → (0,)).
    """
    if not isinstance(version, str) or not VERSION_PATTERN.fullmatch(version):
        return None
    try:
        parts = [int(part) for part in version.split(".")]
    except ValueError:
        return None
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)
