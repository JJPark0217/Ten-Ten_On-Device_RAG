"""단말기 로컬 인덱스 전환기 LocalIndexSwitcher (상세설계서 4.2절·6.3절·6.5절, 체크리스트 D-24~32).

지금 구현된 것: 검색 범위 제공 current_scope(D-30), 인덱스 읽기·쓰기 잠금 index_lock(D-31, sync/index_lock.py),
무결성 검사 check_integrity(D-28).
문서 스테이징(D-24), 커밋 전환(D-25), 제거 문서·이전 컬렉션 정리(D-26), 미완료 정리(D-27),
전체 삭제(D-29), 전체 재동기화 컬렉션(D-32)은 이후 항목이며 같은 클래스에 이어 붙인다.
"""
from __future__ import annotations

import logging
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
from ondevice_rag.ragcore.domain.versions import version_key
from ondevice_rag.ragcore.ports.vector_store import VectorStore

logger = logging.getLogger(__name__)

# 버전 형식과 비교 규칙은 ragcore/domain/versions.py(서버·검색과 공용). ' 2', '1_0', '+3'처럼 int()는 받아 주지만
# 서버 정규식은 거절하는 값, BLOB 같은 직접 손상 값은 깨진 값(None)이다.
_version_key = version_key


class LocalIndexSwitcher:
    """단말기 로컬 인덱스. 지금은 검색 범위 제공(SearchScopeProvider, 4.2절), index_lock, 무결성 검사만 있다.

    connect     DB 연결을 여는 함수. `with connect() as conn:`으로 쓰며, 정상 종료면 commit, 예외면 rollback하고
                닫는 컨텍스트 매니저를 돌려줘야 한다(DeviceIdentityStore, DeviceSettingsView와 같다).
    catalog, settings  저장소. 비우면 새로 만든다.
    index_lock  인덱스 읽기·쓰기 잠금(D-31). 질문 처리(DeviceQueryCoordinator)와 동기화가 같은 인스턴스를 써야
                하므로, 시작 조립 코드(D-40)가 하나를 만들어 넘기거나 이 속성을 꺼내 쓴다. 비우면 새로 만든다.
    vector_store  단말기 Vector DB(키워드 전용). 무결성 검사(D-28)와 이후 스테이징·정리(D-24~29)가 쓴다.
                선택 인자로 둔다: 검색 범위(current_scope)만 쓰는 곳과 D-30 테스트는 없이 만들 수 있고, 없이 만든
                인스턴스에서 Vector DB가 필요한 메서드를 부르면 조용히 넘어가지 않고 RuntimeError를 낸다.
                실제 앱(D-40 조립)은 항상 넘긴다.
    """

    def __init__(
        self,
        connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
        catalog: LocalCatalogRepository | None = None,
        settings: DeviceSettingsRepository | None = None,
        index_lock: IndexLock | None = None,
        *,
        vector_store: VectorStore | None = None,
    ) -> None:
        self._connect = connect
        self._catalog = catalog or LocalCatalogRepository()
        self._settings = settings or DeviceSettingsRepository()
        self.index_lock = index_lock or IndexLock()
        self._vector_store = vector_store
        self._catalog_damaged: bool | None = None
        self._warned: set[tuple[int, str, str, str]] = set()
        self._warned_lock = threading.Lock()

    @property
    def catalog_damaged(self) -> bool | None:
        """마지막 check_integrity() 결과(True=손상). 아직 검사하지 않았으면 None.

        동기화 계획 요청(D-22)이 이 값을 catalog_damaged로 보낸다(2.3절, 6.5절 4단계). 메모리에만 둔다:
        손상은 데이터(local_documents와 Vector DB) 자체에 남아 있으므로 프로세스가 다시 시작되면 시작 순서
        3단계(2.3절)의 검사가 같은 결과를 다시 낸다. 설정에 저장하면 고쳐진 뒤 지우는 일을 빠뜨렸을 때
        전체 재동기화가 끝없이 반복되고, 재시작 뒤에도 그 잘못된 값이 남는다."""
        return self._catalog_damaged

    def check_integrity(self) -> bool:
        """활성 컬렉션의 ACTIVE 문서마다 local_documents.chunk_count와 Vector DB의 chunk 수를 대조한다(2.3절 3단계).

        돌려주는 값은 손상 여부(catalog_damaged)다. True = 손상(전체 재동기화 필요), False = 정상.
        체크리스트 D-28이 "결과는 catalog_damaged"라고 하고, 서버(5.7절 plan_for)가 이 값이 참이면 전체
        재동기화를 하므로, 뒤집지 않고 그대로 계획 요청에 실을 수 있게 같은 뜻으로 둔다.
        결과는 catalog_damaged 속성에도 남긴다(설정에 저장하지 않는 이유는 그 속성 설명).

        손상으로 보는 것:
            - chunk 수 != chunk_count인 ACTIVE 문서가 하나라도 있음. 부족(chunk가 사라짐)과 남음(지워지지 않은
              chunk·중복)을 구분해 WARNING을 남기지만 판정은 같다. 모든 문서를 끝까지 대조해 각각 로그를 남긴다.
              Vector DB에 컬렉션이 없으면 포트 약속대로 0개로 세므로 부족으로 잡힌다.
            - chunk_count가 정수가 아닌 행(직접 손상). 전체 재동기화가 서버 값으로 다시 쓴다.
            - 활성 컬렉션에는 ACTIVE 행이 없고 다른 컬렉션에만 ACTIVE 행이 있음. 검색 범위가 비는데 문서는 있는
              상태(활성 컬렉션 이름이 어긋남)이며, 아래 "활성 컬렉션이 없는데"와 같은 성격이다. 전체 재동기화가
              새 활성 컬렉션에 ACTIVE 행을 만들면 남은 행은 경고만 남아 반복되지 않는다.
            - 활성 컬렉션이 없는데 ACTIVE 행이 있음(설정 손상). commit_switch는 ACTIVE 전환과 활성 컬렉션
              설정을 한 트랜잭션에서 쓰므로 정상 흐름에서는 생기지 않는다. 이때 계획 요청의 doc_ids는 비어
              서버가 어차피 전체 재동기화를 하지만(5.7절), 원인이 드러나도록 손상으로 보고한다.
            - Vector DB 조회가 예외를 냄(예외 종류와 무관). 활성 컬렉션을 읽지 못하면 질문도 실패하므로 정상으로
              볼 수 없고, 새 컬렉션으로 받는 전체 재동기화가 고칠 수 있는 길이다. 조용히 넘기지 않도록 ERROR와
              traceback을 남기고, 판정이 이미 정해졌으므로 남은 문서는 세지 않는다(같은 원인의 시간 초과를 문서 수만큼
              기다리지 않게). 일시적 오류였다면 비용은 불필요한 전체 재동기화 한 번이다(설계서 10.7절 기준 chunk 2만
              개에서 전송 30.6MB, 반영 24.9초). Chroma 자체가 죽었다면 전체 재동기화도 같은 곳에 쓰다 실패하므로
              동기화를 시도할 때마다 실패만 되풀이될 수 있다(재시도 후 판정은 팀 확인 사항).
        손상으로 보지 않는 것:
            - ACTIVE 문서가 0개(처음 실행, 활성 컬렉션만 있고 문서 없음 포함).
            - STAGED·REMOVING 행. 미완료 정리(D-27)와 정리(D-26)가 맡는다.
            - 활성 컬렉션이 아닌 컬렉션의 ACTIVE 행(전환 잔여). 검색되지 않으며(current_scope), 전체 재동기화의
              전환은 이전 활성 컬렉션의 ACTIVE만 REMOVING으로 내리므로 이 행을 고치지 못한다. 손상으로 보고하면
              매 동기화가 전체 재동기화가 되는 반복이 생긴다. 그래서 WARNING만 남기고 대조하지 않는다.
            - 버전 형식이 깨진 행. 서버에서 온 값일 수 있어 재동기화로 고쳐지지 않으므로 이번에는 다루지 않는다
              (스테이징(D-24)의 형식 검사와 함께 팀 결정).
        local_documents·device_settings를 읽지 못하는 SQLite 오류는 그대로 올린다(catalog_damaged는 바뀌지
        않는다). 단말기 자체 DB의 문제는 전체 재동기화로 고쳐지지 않으므로 손상 보고로 가리지 않는다.
        vector_store 없이 만든 인스턴스면 RuntimeError.

        읽는 방법:
            활성 컬렉션과 ACTIVE 목록은 한 연결, 한 읽기 트랜잭션(BEGIN)에서 읽어 같은 시점의 값이다(current_scope와
            같다). chunk 수는 그 연결을 닫은 뒤 센다. 문서 수만큼 Vector DB를 조회하는 동안 읽기 트랜잭션을
            잡고 있으면 롤백 저널 모드에서 다른 연결의 commit(동기화 전환 등)이 busy_timeout까지 막히기 때문이다.

        잠금:
            처음부터 끝까지 index_lock.reading()을 잡는다. 시작 순서(2.3절)에서는 질의·동기화 워커가 아직 없어
            겹칠 일이 없지만, 목록을 읽은 뒤 chunk를 세기 전에 동기화가 끼면 오판할 수 있다: 전체 재동기화의
            7단계 전환(잠금 없음)으로 이전 컬렉션이 REMOVING이 된 뒤 8단계 정리(쓰기 잠금)가 이전 컬렉션을
            지우면, 읽어 둔 목록의 정상 문서가 0개로 세어진다. 읽기 잠금이 있으면 정리·전체 삭제(D-26·D-29)는
            검사가 끝날 때까지 기다리고, 전환(7단계)은 chunk를 지우지 않으므로 읽어 둔 목록과 chunk가 어긋나지
            않는다. 질문끼리는 읽기 잠금이라 서로 막지 않는다. 따라서 시작 시가 아니어도(예: 동기화 뒤 재검사)
            부를 수 있다. 단, 쓰기 우선 잠금이라 purge·wipe가 기다리는 동안에는 새 질문도 검사가 끝날 때까지
            기다린다(검사 시간은 문서 수 × Vector DB 문서별 조회 시간). index_lock을 쥔 채 부르면 IndexLockError
            (재진입 불가, D-31).
        """
        if self._vector_store is None:
            raise RuntimeError("vector_store 없이 만든 LocalIndexSwitcher에서는 무결성 검사를 할 수 없습니다")
        with self.index_lock.reading():
            with self._connect() as conn:
                if not conn.in_transaction:
                    conn.execute("BEGIN")   # 설정과 목록을 같은 시점에 읽는다
                collection = self._settings.get_many(conn, ["active_collection"]).get("active_collection") or ""
                active_rows = self._catalog.list_docs(conn, None, LocalDocStatus.ACTIVE)
            # 여기서부터 DB 연결은 닫혀 있다
            damaged = self._check_rows(collection, active_rows)
        self._catalog_damaged = damaged
        if damaged:
            logger.warning("무결성 검사: 손상을 찾았습니다. 다음 동기화 계획 요청에 catalog_damaged=true로 보냅니다.")
        else:
            logger.info("무결성 검사: 정상(활성 컬렉션 %r).", collection)
        return damaged

    def _check_rows(self, collection: str, active_rows: list[LocalDocument]) -> bool:
        """읽어 둔 ACTIVE 행을 Vector DB와 대조해 손상 여부를 돌려준다(DB 연결 없이)."""
        mine = [d for d in active_rows if d.collection == collection] if collection else []
        stray = [d for d in active_rows if not collection or d.collection != collection]
        damaged = False
        if stray:
            stray_collections = sorted({d.collection for d in stray})
            if not collection:
                damaged = True
                logger.warning(
                    "무결성 검사: 활성 컬렉션이 없는데 ACTIVE 행 %d개가 있습니다(컬렉션 %s). 설정 손상으로 봅니다.",
                    len(stray), stray_collections,
                )
            elif not mine:
                # 활성 컬렉션에는 ACTIVE 행이 없고 다른 컬렉션에만 있다: 검색 범위가 비는데 문서는 있는 상태다
                # (활성 컬렉션 이름이 어긋남). 전체 재동기화가 새 활성 컬렉션에 ACTIVE 행을 만들면 이 경고만 남는다.
                damaged = True
                logger.warning(
                    "무결성 검사: 활성 컬렉션 %r에는 ACTIVE 행이 없고 다른 컬렉션 %s에만 ACTIVE 행 %d개(doc_id %s)가 "
                    "있습니다. 검색 범위가 비므로 손상으로 봅니다.",
                    collection, stray_collections, len(stray), [d.doc_id for d in stray],
                )
            else:
                logger.warning(
                    "무결성 검사: 활성 컬렉션 %r이 아닌 컬렉션 %s에 ACTIVE 행 %d개가 있습니다(doc_id %s). "
                    "검색되지 않으므로 대조하지 않습니다(손상으로 보지 않음).",
                    collection, stray_collections, len(stray), [d.doc_id for d in stray],
                )
        store = self._vector_store
        assert store is not None
        for doc in mine:
            expected = doc.chunk_count
            try:
                actual = store.count_chunks_of_document(doc.doc_id, collection)
            except Exception:
                logger.exception(
                    "무결성 검사: Vector DB에서 doc_id=%s(컬렉션 %r)의 chunk 수를 세지 못했습니다. 손상으로 봅니다.",
                    doc.doc_id, collection,
                )
                return True
            if isinstance(expected, bool) or not isinstance(expected, int):
                damaged = True
                logger.warning(
                    "무결성 검사: doc_id=%s(컬렉션 %r)의 chunk_count %r를 읽을 수 없습니다(실제 %s개). 손상으로 봅니다.",
                    doc.doc_id, collection, expected, actual,
                )
            elif actual != expected:
                damaged = True
                kind = "부족" if actual < expected else "남음"
                logger.warning(
                    "무결성 검사: doc_id=%s(컬렉션 %r)의 chunk %s: 기대 %d개, 실제 %d개.",
                    doc.doc_id, collection, kind, expected, actual,
                )
        return damaged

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
                        가장 큰 버전이 여럿이면(같은 버전의 doc_id 2개, '01'과 '1', '1.2'와 '1.2.0') 모두 넣는다.
                        비교 규칙은 ragcore/domain/versions.py.
                        버전이 형식(숫자(.숫자)*)에 맞지 않는 행은 doc_ids에는 남기고, 같은 문서명에 정상 버전이 있으면
                        최신 판정에서 뺀다. 정상 버전이 하나도 없는 문서명이면 그 깨진 행들을 모두 최신으로 둔다(비교할
                        상대가 없는데 빼면 그 문서가 버전 없는 질문에서 사라진다). 같은 행·같은 값은 이 인스턴스에서
                        WARNING을 한 번만 남긴다(앱에는 인스턴스가 하나다). 예외로 올리면 그 행 하나 때문에 모든 오프라인
                        질문이 실패하고, 그 행은 ACTIVE로 보고되어 동기화로도 고쳐지지 않기 때문이다. 무결성
                        검사(D-28)는 아직 이 행을 손상으로 보지 않는다(서버에서 온 값이면 재동기화로 고쳐지지 않아
                        전체 재동기화가 반복될 수 있음. 스테이징(D-24)의 형식 검사와 함께 정할 일).
                        문서 등급이 정수가 아닌 행(직접 손상)은 권한을 확인할 수 없으므로 doc_ids에서도 뺀다.
        doc_versions    doc_ids 문서의 버전 문자열 그대로(깨진 값 포함). C-07이 질문 버전 일치에 쓴다
                        (SearchScope.doc_ids_with_version. 깨진 버전은 어떤 질문 버전과도 일치하지 않는다).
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
            doc_versions={d.doc_id: d.version for d in allowed},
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
