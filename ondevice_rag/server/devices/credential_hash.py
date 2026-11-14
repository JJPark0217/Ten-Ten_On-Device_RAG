"""등록 비밀값(reg_secret)·단말기 토큰(device_token)의 해시 (상세설계서 v3 7.2절, 부록 용어 규칙).

두 값은 같은 형식의 해시를 쓴다. 토큰 인증은 해시 일치 검색(get_by_token_hash)이므로 솔트 없는
결정적 해시여야 한다. 값이 충분히 무작위라는 전제(32바이트 secrets 출력)에서만 안전하므로,
짧은 값은 호출하는 쪽(서비스)이 먼저 거부한다.
"""
from __future__ import annotations

import hashlib


def hash_credential(value: str) -> str:
    """소문자 16진수 64자 SHA-256 해시. 값을 가공(strip 등)하지 않고 UTF-8 원문 그대로 해시한다."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()
