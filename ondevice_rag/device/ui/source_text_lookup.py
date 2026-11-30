"""원문 창의 본문 조회 (ISS-133). 조립(D-40)이 UiEndpoints(source_text=)에 넘긴다.

출처(SourceRef)에는 chunk 본문이 없다. 그래서 화면이 출처를 보일 때 chunk_id로 단말기 활성 컬렉션에서 본문을
읽는다(VectorStore.get_texts, C-26~C-29). UiEndpoints는 말풍선 하나의 출처를 many()로 한 번에 찾는다.

- 활성 컬렉션은 device_settings의 active_collection이다. 한 번도 동기화하지 않아 값이 없으면 아무것도 찾지 않는다(화면은
  '원문을 찾지 못했습니다'를 보인다). 그 컬렉션에 없는 chunk_id도 빠진다.
- 읽기 잠금(index_lock.reading) 안에서 컬렉션 이름과 본문을 읽는다. 정리(purge)·전체 삭제가 쓰기 잠금을 잡고
  컬렉션을 지우는 동안에는 읽지 않게 하려는 것이다. 잠금 순서는 질문 처리와 같다(index_lock 다음 SQLite, 6.3절).
  전환 커밋(D-25)은 잠금을 잡지 않지만, 이전 컬렉션은 쓰기 잠금을 잡는 정리 때 지워지므로 읽는 동안 사라지지 않는다.
- 잠금을 wait_s 안에 얻지 못하면 TimeoutError를 그대로 올린다. UiEndpoints가 받아 기록을 남기고 그 말풍선의 원문을
  모두 못 찾은 것으로 본다. 한 번 부를 때 잠금을 한 번만 기다리므로, 화면 요청 하나는 정리 작업을 wait_s 넘게
  기다리지 않는다.
- chunk_id는 이미 권한 범위 안에서 만든 결과(단말기 검색 범위나 서버 답변)의 출처에서 온다(UiEndpoints.result_payload).
  그래서 여기서 문서 등급을 다시 거르지 않는다. 한계: 화면 요청마다 다시 찾으므로, 등급을 낮추는 전환 커밋 뒤 정리
  전까지(정리가 실패하면 그동안 계속) 활성 컬렉션에 남은 REMOVING 문서의 본문도 돌려준다. 같은 응답에 그 문서로 만든
  답변이 이미 들어 있고 화면은 127.0.0.1 전용이라 새로 드러나는 것은 작다. 막으려면 local_documents의 상태·등급을
  봐야 하는데 get_texts가 doc_id를 주지 않아 포트를 바꿔야 한다.

같은 스레드가 이미 읽기 잠금을 쥔 채 부르면 IndexLock이 IndexLockError를 낸다(재진입 금지). 화면 요청 스레드는
잠금을 쥐지 않는다.
"""
from __future__ import annotations

import math
import sqlite3
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from typing import Any

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository

SOURCE_LOCK_WAIT_S = 2.0   # 읽기 잠금을 기다리는 상한(초). 넘기면 그 말풍선의 원문 창은 '찾지 못했습니다'


class SourceTextLookup:
    """chunk_id → 활성 컬렉션의 본문. 여러 요청 스레드에서 동시에 불러도 된다.

    store       VectorStore(get_texts를 쓴다).
    connect     단말기 DB 연결을 여는 함수(`with connect() as conn:`).
    index_lock  질문 처리·동기화와 같은 IndexLock(D-31).
    wait_s      읽기 잠금 대기 상한(초). 0보다 큰 유한한 값.
    """

    def __init__(
        self,
        store: Any,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        index_lock: Any,
        *,
        settings: DeviceSettingsRepository | None = None,
        wait_s: float = SOURCE_LOCK_WAIT_S,
    ) -> None:
        if isinstance(wait_s, bool) or not isinstance(wait_s, (int, float)) or not 0 < wait_s < math.inf:
            raise ValueError(f"wait_s는 0보다 큰 유한한 값이어야 합니다: {wait_s!r}")
        self._store = store
        self._connect = connect
        self._index_lock = index_lock
        self._settings = settings or DeviceSettingsRepository()
        self._wait_s = float(wait_s)

    def __call__(self, chunk_id: str) -> str | None:
        """한 건. 없으면 None."""
        return self.many([chunk_id]).get(chunk_id) if isinstance(chunk_id, str) else None

    def many(self, chunk_ids: Iterable[str]) -> dict[str, str]:
        """여러 건을 잠금 한 번, DB 연결 한 번, get_texts 한 번으로 찾는다. 찾은 것만 돌려준다(같은 컬렉션 시점)."""
        ids = [cid for cid in dict.fromkeys(chunk_ids) if isinstance(cid, str) and cid]
        if not ids:
            return {}
        with self._index_lock.reading(timeout=self._wait_s):
            with self._connect() as conn:
                collection = self._settings.get(conn, "active_collection") or ""
            if not collection:
                return {}
            texts = self._store.get_texts(ids, collection=collection)
        return {cid: texts[cid] for cid in ids if isinstance(texts.get(cid), str) and texts[cid]}
