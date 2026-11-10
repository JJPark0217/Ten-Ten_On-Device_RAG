"""단말기 로컬 인덱스 전환기 LocalIndexSwitcher (상세설계서 4.2절·6.3절·6.5절, 체크리스트 D-24~32).

지금 구현된 것: 검색 범위 제공 current_scope(D-30), 인덱스 읽기·쓰기 잠금 index_lock(D-31, sync/index_lock.py).
문서 스테이징(D-24), 커밋 전환(D-25), 제거 문서·이전 컬렉션 정리(D-26), 미완료 정리(D-27), 무결성 검사(D-28),
전체 삭제(D-29), 전체 재동기화 컬렉션(D-32)은 이후 항목이며 같은 클래스에 이어 붙인다.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.local_catalog_repository import (
    LocalCatalogRepository,
    LocalDocStatus,
    LocalDocument,
)
from ondevice_rag.device.sync.index_lock import IndexLock
from ondevice_rag.ragcore.domain.objects import SearchScope

logger = logging.getLogger(__name__)

# 서버가 파일명에서 버전을 뽑는 규칙(5.3절 `\d+(?:\.\d+)*`)과 같게 둔다. 서버가 받는 값은 받고, 거절하는 값
# (' 2', '1_0', '+3' 등 int()는 받아 주는 값)은 깨진 값으로 본다.
_VERSION = re.compile(r"\d+(?:\.\d+)*")


def _version_key(version: object) -> tuple[int, ...] | None:
    """'3', '1.2' 같은 버전 문자열을 숫자 튜플로 바꾼다('10' > '9', '1.10' > '1.2'). 형식이 아니면 None.

    '01'과 '1'은 같은 버전, '1.2'와 '1.2.0'은 다른 버전('1.2.0'이 더 최신)으로 본다(튜플 비교)."""
    if not isinstance(version, str) or not _VERSION.fullmatch(version):   # BLOB 등 직접 손상된 값도 깨진 값
        return None
    return tuple(int(part) for part in version.split("."))


class LocalIndexSwitcher:
    """단말기 로컬 인덱스. 지금은 검색 범위 제공(SearchScopeProvider, 4.2절)과 index_lock만 있다.

    connect     DB 연결을 여는 함수. `with connect() as conn:`으로 쓰며, 정상 종료면 commit, 예외면 rollback하고
                닫는 컨텍스트 매니저를 돌려줘야 한다(DeviceIdentityStore, DeviceSettingsView와 같다).
    catalog, settings  저장소. 비우면 새로 만든다.
    index_lock  인덱스 읽기·쓰기 잠금(D-31). 질문 처리(DeviceQueryCoordinator)와 동기화가 같은 인스턴스를 써야
                하므로, 시작 조립 코드(D-40)가 하나를 만들어 넘기거나 이 속성을 꺼내 쓴다. 비우면 새로 만든다.
    """

    def __init__(
        self,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        catalog: LocalCatalogRepository | None = None,
        settings: DeviceSettingsRepository | None = None,
        index_lock: IndexLock | None = None,
    ) -> None:
        self._connect = connect
        self._catalog = catalog or LocalCatalogRepository()
        self._settings = settings or DeviceSettingsRepository()
        self.index_lock = index_lock or IndexLock()
        self._warned: set[tuple[int, str, str, str]] = set()
        self._warned_lock = threading.Lock()

    def current_scope(self, access_level: int) -> SearchScope:
        """활성 컬렉션의 ACTIVE 문서로 검색 범위를 만든다(6.3절, 7.3절).

        index_lock은 잡지 않는다. 6.3절대로 호출하는 DeviceQueryCoordinator가 index_lock.reading() 안에서
        부른다(검색 범위 계산부터 답변까지가 하나의 읽기 잠금).

        access_level    호출 쪽이 넘기는 단말기의 applied_level(int). int가 아니면(None, bool 포함) TypeError.
                        applied_level이 깨졌거나 없을 때 어떻게 할지는 호출 쪽(D-17)이 정한다. 여기서 빈 범위나
                        0으로 바꾸면 "문서 없음" 안내나 권한 하향으로 원인이 가려진다.
        doc_ids         활성 컬렉션에 속한 ACTIVE 문서 중 문서 등급이 access_level 이하인 것. 서버
                        registered_docs_up_to(등급 이하, 5.7절)와 같은 의미이며, 정상 흐름에서는 권한 하향 시
                        commit_switch가 상위 문서를 REMOVING으로 바꾸므로 걸러지는 것이 없는 방어 검사다(NFR-12).
        latest_doc_ids  doc_ids 안에서 문서명별로 버전이 가장 큰 문서(4.6절 3단계). 등급으로 거른 뒤 판정한다
                        (거르기 전에 판정하면 상위 등급의 새 버전 때문에 그 문서명의 최신이 비어 버린다).
                        가장 큰 버전이 여럿이면(같은 버전의 doc_id 2개, '01'과 '1') 모두 넣는다.
                        버전이 형식(숫자(.숫자)*)에 맞지 않는 행은 doc_ids에는 남기고, 같은 문서명에 정상 버전이 있으면
                        최신 판정에서 뺀다. 정상 버전이 하나도 없는 문서명이면 그 깨진 행들을 모두 최신으로 둔다(비교할
                        상대가 없는데 빼면 그 문서가 버전 없는 질문에서 사라진다). 같은 행·같은 값은 이 인스턴스에서 WARNING을 한 번만 남긴다(앱에는 인스턴스가 하나다). 예외로 올리면 그 행 하나 때문에 모든 오프라인
                        질문이 실패하고, 그 행은 ACTIVE로 보고되어 동기화로도 고쳐지지 않기 때문이다. 고치는 일은
                        무결성 검사(D-28)가 손상으로 보고해 전체 재동기화가 맡을 예정이다(D-28 미구현).
                        문서 등급이 정수가 아닌 행(직접 손상)은 권한을 확인할 수 없으므로 doc_ids에서도 뺀다.
        collection, db_version  활성 컬렉션이 없으면(한 번도 동기화하지 않음) 빈 집합, collection ''을 돌려준다.
                        db_version이 없으면 0. 비었을 때의 EmptyLocalIndex는 호출 쪽(6.3절)이 올린다.
        db_version이 정수가 아니면 ValueError를 그대로 올린다(검색 범위를 지어내지 않는다).

        설정과 문서 목록은 한 연결, 한 읽기 트랜잭션에서 읽어 같은 시점의 값이다. 읽는 사이에 commit_switch가
        끼어들어도 (이전 컬렉션 + 새 db_version) 같은 조합을 보지 않는다. 읽기 트랜잭션은 이 메서드 안에서만 열려
        있다(롤백 저널 모드에서는 그동안 다른 연결의 commit이 busy_timeout까지 기다린다).
        """
        if isinstance(access_level, bool) or not isinstance(access_level, int):
            raise TypeError(f"access_level은 int여야 합니다: {access_level!r} ({type(access_level).__name__})")
        with self._connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")   # sqlite3는 SELECT 앞에서 트랜잭션을 열지 않으므로 직접 연다
            raw = self._settings.get_many(conn, ["active_collection", "db_version"])
            collection = raw.get("active_collection") or ""
            db_version = self._int_setting(raw.get("db_version"), "db_version")
            docs = (
                self._catalog.list_docs(conn, collection, LocalDocStatus.ACTIVE) if collection else []
            )
        allowed = []
        for d in docs:
            if isinstance(d.access_level, bool) or not isinstance(d.access_level, int):
                # 권한을 확인할 수 없는 행(직접 손상)은 검색 범위에서 뺀다. 넣으면 권한 밖 문서가 검색될 수 있다
                self._warn_once(d, "등급", d.access_level, "검색 범위에서 뺍니다")
            elif d.access_level <= access_level:
                allowed.append(d)
        return SearchScope(
            access_level=access_level,
            doc_ids=frozenset(d.doc_id for d in allowed),
            latest_doc_ids=self._latest(allowed),
            collection=collection,
            db_version=db_version,
        )

    def _latest(self, docs: list[LocalDocument]) -> frozenset[int]:
        """문서명별로 버전이 가장 큰 doc_id(동점이면 모두).

        버전이 깨진 행은 경고하고, 같은 문서명에 정상 버전이 있으면 최신 판정에서 뺀다(깨진 행이 옛 버전인지
        새 버전인지 알 수 없어, 넣으면 옛 버전이 최신처럼 섞일 수 있다). 같은 문서명에 정상 버전이 하나도 없으면
        비교할 상대가 없으므로 깨진 행을 모두 최신으로 둔다(latest는 같은 문서명의 옛 버전을 거르는 장치라, 그대로 빼면
        그 문서가 버전 없는 질문에서 조용히 사라진다)."""
        keys: dict[int, tuple[int, ...]] = {}
        for d in docs:
            key = _version_key(d.version)
            if key is None:
                self._warn_once(d, "버전", d.version, "검색 대상에는 두고 최신 버전 판정에서 다룹니다(정상 버전이 있으면 뺍니다)")
            else:
                keys[d.doc_id] = key
        newest: dict[str, tuple[int, ...]] = {}
        for d in docs:
            key = keys.get(d.doc_id)
            if key is not None and (d.doc_name not in newest or key > newest[d.doc_name]):
                newest[d.doc_name] = key
        no_valid_version = {d.doc_name for d in docs} - set(newest)   # 정상 버전이 하나도 없는 문서명
        return frozenset(
            d.doc_id for d in docs
            if d.doc_name in no_valid_version or (d.doc_id in keys and keys[d.doc_id] == newest[d.doc_name])
        )

    def _warn_once(self, doc: LocalDocument, field: str, value: object, action: str) -> None:
        """깨진 값 경고. 같은 (doc_id, collection, 항목, 값)은 이 인스턴스에서 한 번만 남긴다."""
        mark = (doc.doc_id, doc.collection, field, repr(value))
        with self._warned_lock:
            first = mark not in self._warned
            self._warned.add(mark)
        if first:
            logger.warning(
                "local_documents(doc_id=%s, collection=%r)의 %s %r를 읽을 수 없습니다. %s.",
                doc.doc_id, doc.collection, field, value, action,
            )

    @staticmethod
    def _int_setting(text: str | None, key: str) -> int:
        """없으면 0, 정수가 아니면 ValueError(DeviceSettingsRepository.get_int와 같은 규칙)."""
        if text is None:
            return 0
        try:
            return int(text)
        except ValueError as e:
            raise ValueError(f"device_settings[{key!r}]={text!r}는 정수가 아닙니다") from e
