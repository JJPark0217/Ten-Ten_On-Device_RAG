"""단말기 로컬 인덱스 전환기 LocalIndexSwitcher (상세설계서 4.2절·6.3절·6.5절, 체크리스트 D-24~32).

지금 구현된 것: 검색 범위 제공 current_scope(D-30), 인덱스 읽기·쓰기 잠금 index_lock(D-31, sync/index_lock.py),
무결성 검사 check_integrity(D-28),
문서 스테이징 stage_document(D-24), 미완료 정리 discard_staged_changes(D-27), 커밋 전환 commit_switch(D-25),
제거 문서·이전 컬렉션 정리 purge_removed(D-26), 전체 삭제 wipe_all(D-29),
전체 재동기화의 새 컬렉션 이름 new_collection_name(D-32).
"""
from __future__ import annotations

import base64
import binascii
import logging
import sqlite3
import threading
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import numpy as np

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.storage.local_catalog_repository import (
    LocalCatalogRepository,
    LocalDocStatus,
    LocalDocument,
)
from ondevice_rag.device.sync.index_lock import IndexLock
from ondevice_rag.ragcore.domain.api_schemas import ChunkPage, SyncDocEntry, SyncPlan
from ondevice_rag.ragcore.domain.objects import ChunkRecord, SearchScope
from ondevice_rag.ragcore.domain.versions import version_key
from ondevice_rag.ragcore.ports.vector_store import VectorStore

logger = logging.getLogger(__name__)

# 버전 형식과 비교 규칙은 ragcore/domain/versions.py(서버·검색과 공용). ' 2', '1_0', '+3'처럼 int()는 받아 주지만
# 서버 정규식은 거절하는 값, BLOB 같은 직접 손상 값은 깨진 값(None)이다.
_version_key = version_key


_COMMON_EQUIPMENT = "공통"   # chunk가 없는 문서의 장비명(7.3절)

# 단말기가 만드는 컬렉션 이름의 접두어(chunks_<DB 버전>_<생성 시각>, 6.5절). 전체 재동기화의 새 컬렉션(D-32)이 이 접두어로
# 이름을 만들고, 정리(D-26·D-27)는 이 접두어를 가진 컬렉션만 통째로 지운다. 접두어가 없는 컬렉션(어댑터의 기본 컬렉션 등)은
# 앱이 만든 것이 아니므로 행이 없어도 지우지 않는다. 컬렉션 삭제는 되돌릴 수 없다.
# 형식(new_collection_name, D-32): chunks_<계획의 목표 DB 버전>_<UTC 시각 YYYYMMDDTHHMMSSmmmZ, 밀리초는 버림>
# 예 chunks_57_20261112T063012123Z. 이름을 검사하는 곳(commit_switch, 정리)은 접두어만 본다(형식은 강제하지 않는다).
COLLECTION_PREFIX = "chunks_"
_MAX_COLLECTION_NAME = 63      # Chroma 컬렉션 이름 길이 상한(3~63자). 문자 규칙은 C-26 어댑터가 다시 확인한다
_NAME_ATTEMPTS = 100           # new_collection_name이 시각을 1 ms씩 밀며 시도하는 후보 수(now + 0..99 ms)


class SwitchError(RuntimeError):
    """commit_switch가 DB 상태와 계획이 맞지 않아 전환하지 않았다(아무것도 바뀌지 않았다).

    STAGED 행이 계획과 다르거나, 내리라는 문서가 ACTIVE가 아니거나, 전환 뒤 권한 밖 문서가 남게 되는 경우다.
    호출 쪽(D-22)은 이번 동기화를 실패로 끝내고 discard_staged_changes로 정리한 뒤 다음 주기에 새 계획을 받는다."""


@dataclass(frozen=True)
class SwitchResult:
    """commit_switch의 결과. 호출 쪽(D-22)이 9단계 완료 보고와 안내에 쓴다(6.5절).

    added_doc_ids, removed_doc_ids  이번 전환으로 검색 범위에 새로 들어온/빠진 doc_id. 일반 동기화는 계획의 add·remove이고,
                    전체 재동기화는 이전 활성 컬렉션의 ACTIVE 집합과 새 집합의 차이다(같은 문서를 다시 받은 것은 세지 않는다).
    rows_demoted    이번 전환에서 REMOVING으로 내린 행 수(전체 재동기화면 새 컬렉션이 아닌 모든 컬렉션의 ACTIVE 행으로,
                    비활성 컬렉션의 잔여 행도 센다. 정리(D-26) 대상의 크기)
    doc_count       전환 뒤 활성 컬렉션의 ACTIVE 문서 수(SyncCompleteRequest.doc_count)
    collection, previous_collection  전환 뒤 활성 컬렉션과 이전 활성 컬렉션(없었으면 None)
    previous_applied_level  이전 반영 등급. 저장된 값이 없거나 깨졌으면 None(이 전환이 새 값으로 덮는다)
    """

    added_doc_ids: frozenset[int]
    removed_doc_ids: frozenset[int]
    rows_demoted: int
    doc_count: int
    full_resync: bool
    collection: str
    previous_collection: str | None
    previous_applied_level: int | None
    applied_level: int
    db_version: int


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _format_collection_name(db_version: int, t: datetime) -> str:
    """컬렉션 이름 chunks_<db_version>_<UTC YYYYMMDDTHHMMSSmmmZ>를 만든다(D-32, 순수 함수).

    t는 시간대가 있는 datetime이어야 하고 UTC로 바꿔 쓴다. 밀리초 아래(마이크로초)는 버린다(반올림하지 않는다:
    .123999 → 123). 연도는 strftime 대신 0을 채운 정수로 쓴다(플랫폼마다 %Y의 0 채움이 다르다).
    이름이 63자(Chroma 상한)를 넘으면 ValueError(버전이 37자리 이상일 때). 입력의 형식 검사는 호출 쪽이 한다."""
    u = t.astimezone(timezone.utc)
    name = (
        f"{COLLECTION_PREFIX}{db_version}_"
        f"{u.year:04d}{u.month:02d}{u.day:02d}T{u.hour:02d}{u.minute:02d}{u.second:02d}{u.microsecond // 1000:03d}Z"
    )
    if len(name) > _MAX_COLLECTION_NAME:
        raise ValueError(f"컬렉션 이름이 {len(name)}자로 {_MAX_COLLECTION_NAME}자를 넘습니다(DB 버전 {db_version}): {name!r}")
    return name


def _decode_vector(text: str, chunk_id: str) -> np.ndarray:
    """ChunkItem.embedding(float32 리틀엔디언 배열의 Base64)을 벡터로 바꾼다. 깨졌으면 ValueError."""
    try:
        raw = base64.b64decode(text, validate=True)
    except (binascii.Error, ValueError) as e:
        raise ValueError(f"chunk {chunk_id}의 벡터가 Base64가 아닙니다") from e
    if not raw or len(raw) % 4:
        raise ValueError(f"chunk {chunk_id}의 벡터 길이 {len(raw)}바이트가 float32 배열이 아닙니다")
    vector = np.frombuffer(raw, dtype="<f4").astype(np.float32)
    if not np.all(np.isfinite(vector)):
        raise ValueError(f"chunk {chunk_id}의 벡터에 nan 또는 inf가 있습니다")
    return vector


class LocalIndexSwitcher:
    """단말기 로컬 인덱스. 검색 범위 제공(SearchScopeProvider, 4.2절), index_lock, 무결성 검사, 문서 스테이징, 미완료 정리,
    커밋 전환, 제거 문서 정리, 전체 삭제, 전체 재동기화의 새 컬렉션 이름이 있다.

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

    def new_collection_name(self, db_version: int, *, now: datetime | None = None) -> str:
        """전체 재동기화가 chunk를 받을 새 컬렉션 이름을 정해 돌려준다(6.5절, D-32). 아무것도 만들지 않는다.

        db_version  계획의 목표 DB 버전(plan.target_db_version). 컬렉션 내용이 그 버전이고 전환 뒤 db_version 설정과
                    이름의 숫자가 같아진다(처음 받는 동기화·wipe 뒤에는 단말기 DB 버전이 없다). bool이 아닌 0 이상의
                    정수가 아니면 ValueError(commit_switch와 같은 조건).
        now         생성 시각. None이면 datetime.now(timezone.utc). 시간대가 있는 datetime이어야 한다: 시간대가 없으면
                    ValueError(로컬 시각으로 볼지 UTC로 볼지 기계마다 달라진다), datetime이 아니면 TypeError.

        형식은 COLLECTION_PREFIX 주석과 같다: chunks_<db_version>_<UTC YYYYMMDDTHHMMSSmmmZ>(밀리초 아래는 버림).
        UTC라 시간대·서머타임이 바뀌어도 이름만으로 순서를 비교할 수 있다. 이름이 63자(Chroma 상한)를 넘으면 ValueError.

        "쓰이지 않은 이름" = 아래 세 출처 어디에도 없는 이름. 출처마다 그것에만 이름이 남는 경로가 있다.
            - Vector DB의 list_collections(): drop이 실패해 행 없이 남은 컬렉션(겹치면 남의 chunk가 섞인다).
            - local_documents 모든 행의 collection(상태 무관): 수신 중 행만 커밋되고 컬렉션은 아직 없는 이름(스테이징은
              행을 먼저 쓰고 컬렉션은 첫 add 때 생긴다), chunk 0개 문서만 있는 컬렉션. discard_staged_changes(D-27)가
              실패해 잔여가 남아도 그 이름을 다시 내지 않으므로, "discard 실패 시 같은 이름 재사용 금지"를 호출 순서에
              기대지 않고 여기서 보장한다.
            - 설정 active_collection: 문서 0개 전체 재동기화의 활성 컬렉션은 Vector DB에도 행에도 없다.
        흔적이 남은 이름은 이 메서드가 제외하고, 흔적이 없는 이름(시계를 뒤로 돌려 옛 이름과 같아진 경우 등)은 다시 써도
        무해하다(C-26 약속: 지운 컬렉션의 핸들을 캐시하지 않는다).

        충돌하면 후보 시각을 now + k ms(k = 0..99)로 1 ms씩 밀어 처음 비어 있는 이름을 돌려준다(접미어를 붙이지 않아
        형식이 하나로 유지되고, 미는 양이 최대 0.1초라 "생성 시각"의 뜻이 거의 안 변한다). 100개가 모두 차 있으면
        RuntimeError(정상적으로는 일어나지 않는다. 무한 루프 방지).

        읽는 순서: 입력 검사(DB·Vector DB를 건드리기 전) → Vector DB 목록 한 번 → 한 연결·한 읽기 트랜잭션(BEGIN)에서
        active_collection과 전체 행 한 번. 목록을 먼저 읽는 이유는 _purge_targets와 같다(목록에 보이는 컬렉션의 행은 그 뒤
        스냅샷에 이미 있다). Vector DB를 읽는 동안 SQLite 연결을 쥐지 않는다. 후보 시도는 메모리 집합으로 한다.
        list_collections·SQLite 예외는 그대로 올린다.

        잠금: 잡지 않는다(읽기만 한다. 읽기·쓰기 잠금 안팎 어디서 불러도 IndexLockError가 나지 않는다).
        전제·한계: 이름을 만든 뒤 첫 stage_document 전까지는 이름이 어디에도 기록되지 않는다. 그 사이 다시 부르면 같은
        밀리초면 같은 이름이 나올 수 있으므로 동기화 스레드 하나에서 차례로 부른다(같은 데이터 폴더를 쓰는 프로세스도
        하나). 스테이징 없이 끝나면(문서 0개) 흔적이 없어 정리할 것도 없다. 코드로 강제하는 것은 "만들 때 겹치지 않음"
        까지이며, 호출 쪽이 이 메서드 대신 임의 이름을 넘기는 것은 막지 않는다(commit_switch는 접두어만 검사한다).

        호출 쪽(D-22): plan.full_resync일 때만 한 번 부르고, 같은 이름을 모든 stage_document(..., collection=name)와
        commit_switch(plan, new_collection=name)에 넘긴다. now는 보통 넘기지 않는다. 스테이징이 실패하면 discard 뒤 다음
        시도에서 다시 부른다(이름을 저장·재사용하지 않는다). 이 메서드의 예외는 계획을 받은 뒤의 실패라
        sync_fail_count +1(단 SQLite busy 같은 일시적 실패는 세지 않는다. 분류는 device_sync_agent.is_counted_failure).
        vector_store 없이 만든 인스턴스면 DB를 건드리기 전에 RuntimeError.
        """
        if self._vector_store is None:
            raise RuntimeError("vector_store 없이 만든 LocalIndexSwitcher에서는 컬렉션 이름을 정할 수 없습니다")
        if not _is_int(db_version) or db_version < 0:
            raise ValueError(f"db_version은 0 이상의 정수여야 합니다: {db_version!r}")
        if now is None:
            now = datetime.now(timezone.utc)
        elif not isinstance(now, datetime):
            raise TypeError(f"now는 datetime이어야 합니다: {now!r} ({type(now).__name__})")
        elif now.utcoffset() is None:
            raise ValueError(f"now에 시간대가 없습니다(시간대가 있는 datetime이어야 합니다): {now!r}")
        _format_collection_name(db_version, now)   # 길이 검사(버전 자리만 길이가 바뀐다)를 DB를 열기 전에 한다
        store = self._vector_store

        # Vector DB 목록을 행보다 먼저 읽는다(_purge_targets와 같은 순서)
        used = set(store.list_collections())
        with self._connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")   # 활성 컬렉션과 행 목록을 같은 시점에 읽는다
            active = self._settings.get_many(conn, ["active_collection"]).get("active_collection") or ""
            rows = self._catalog.list_docs(conn)
        # 여기서부터 DB 연결은 닫혀 있다
        used.update(d.collection for d in rows)
        if active:
            used.add(active)

        for k in range(_NAME_ATTEMPTS):
            name = _format_collection_name(db_version, now + timedelta(milliseconds=k))
            if name not in used:
                return name
        raise RuntimeError(
            f"컬렉션 이름 후보 {_NAME_ATTEMPTS}개({_format_collection_name(db_version, now)}부터 1 ms씩)가 모두 쓰이고 있습니다"
        )

    def stage_document(
        self,
        doc: SyncDocEntry,
        pages: Iterable[ChunkPage],
        *,
        collection: str | None = None,
    ) -> None:
        """문서 하나의 STAGED 행을 먼저 쓰고 chunk를 Vector DB에 넣은 뒤 행을 완료한다(6.5절 5단계, D-24).

        doc         동기화 계획의 add 항목. pages는 그 문서의 chunk 페이지들(받는 대로 하나씩 넘겨도 된다).
        collection  chunk를 넣을 컬렉션. None이면 활성 컬렉션(일반 동기화). 전체 재동기화는 새 컬렉션 이름(D-32.
                    new_collection_name으로 만든 이름)을 넘긴다. 활성 컬렉션이 없는데 None이면 ValueError(처음 받는 동기화는 새 컬렉션을 넘겨야 한다).

        순서: 검사 → "수신 중" STAGED 행(staged_at=NULL) insert·commit → Vector DB에 chunk 추가 → 개수 확인 →
        행 완료(staged_at·equipment 채움). 행을 먼저 쓰는 이유: chunk를 넣다 죽어도 행이 할 일 목록이 되어
        discard_staged_changes(D-27)가 그 행의 컬렉션에서 chunk를 지우기 때문이다(활성 컬렉션에 행 없는 chunk가 남아
        아무도 못 지우는 일이 없다). 수신 중 행은 검색·무결성 검사(D-28)에 보이지 않고, commit_switch(D-25)는 수신 중
        행이 있으면 전환하지 않는다.
        실패하면(예외) 이 호출이 넣은 chunk를 지우고, 지우는 데 성공했을 때만 수신 중 행을 지운 뒤 예외를 그대로 올린다.
        행이 이미 완료였으면(커밋 직후 중단) 아무것도 지우지 않는다. 행을 읽지 못하거나 chunk 삭제가 실패하면 아무것도
        지우지 않고 행을 남긴다(D-27이 정리).

        검사(실패하면 Vector DB를 건드리지 않고 ValueError):
            - 버전이 형식(숫자(.숫자)*, 서버 5.3절과 같음)이 아니면 거절한다. 서버가 보낸 값이어도 단말기에 들이지
              않는다: 들이면 최신 판정(current_scope)이 흐려지고 D-28 손상 보고도 재동기화로 고쳐지지 않는다.
            - chunk_count가 음수. 같은 (doc_id, collection) 행이 이미 있음(ACTIVE·REMOVING·STAGED 무관. 정리(D-26·D-27)가
              빠졌다는 뜻이며 같은 chunk id의 add는 Chroma가 조용히 무시하므로 덮어쓰지 않는다).
        페이지 계약(api_schemas.ChunkPage): page.doc_id = doc.doc_id, page.total = doc.chunk_count, page.offset = 앞서 받은 chunk 수.
        어긋나면 ValueError. 서버가 줄 수 없는 문서(계획 뒤 삭제·등급 하향)는 404이며, pages에서 올라온 예외
        (ServerApiError 등)도 같은 정리를 거쳐 그대로 올라간다. 계획이 낡았다는 뜻이므로 호출 쪽(D-22)은 이번 동기화를
        실패로 끝내고 다음 주기에 새 계획을 받는다.
        받은 chunk를 검사해 ValueError(그 전에 넣은 chunk는 지운다): 다른 doc_id의 chunk, 문서명·버전·등급이 계획
        항목과 다른 chunk(행과 chunk 메타데이터가 어긋나지 않게. 깨진 버전이 chunk로 들어오는 길도 막음), 같은 chunk_id 중복, 벡터가 깨졌거나
        차원이 다름(Base64가 아님, float32 길이가 아님, nan·inf, 빈 벡터), 받은 개수가 doc.chunk_count와 다름.
        넣은 뒤 Vector DB가 센 개수가 chunk_count와 다르면 RuntimeError(chunk가 조용히 무시됨).

        장비명(equipment)은 첫 chunk(chunk_seq가 가장 작은 것)에서 꺼낸다(계획 항목에 없음). chunk가 0개인 문서
        (chunk_count==0)는 '공통'이다. chunk_count>0인데 0개를 받으면 오류다.

        잠금: 잡지 않는다. 활성 컬렉션에는 새 doc_id만 넣으므로 읽기(질문·D-28 검사)와 겹치지 않는다(검사는 ACTIVE
        행만 대조하고, 수신 중·STAGED 행은 보지 않는다). 동기화 스레드 하나에서 부르는 것이 전제다.
        """
        if self._vector_store is None:
            raise RuntimeError("vector_store 없이 만든 LocalIndexSwitcher에서는 문서를 스테이징할 수 없습니다")
        if _version_key(doc.version) is None:
            raise ValueError(f"doc_id={doc.doc_id}의 버전 {doc.version!r}이(가) 형식(숫자(.숫자)*)이 아닙니다")
        if doc.chunk_count < 0:
            raise ValueError(f"doc_id={doc.doc_id}의 chunk_count가 음수입니다: {doc.chunk_count}")
        store = self._vector_store

        with self._connect() as conn:
            if collection is None:
                collection = self._settings.get_many(conn, ["active_collection"]).get("active_collection") or ""
                if not collection:
                    raise ValueError("활성 컬렉션이 없습니다. 처음 받는 동기화는 새 컬렉션 이름을 넘겨야 합니다")
            clash = self._catalog.find(conn, doc.doc_id, collection)
            if clash is not None:
                raise ValueError(
                    f"doc_id={doc.doc_id}는 컬렉션 {collection!r}에 이미 {clash.status} 행이 있습니다. "
                    "정리(purge_removed·discard_staged_changes)가 먼저 필요합니다"
                )
            # chunk를 넣기 전에 "수신 중" 행(STAGED, staged_at=NULL)을 먼저 커밋한다(충돌 검사 직후. 그 사이 끼어든 행은 PK가 막는다).
            # 이 뒤 어디서 죽어도 행이 할 일 목록이 되어 discard_staged_changes(D-27)가 chunk를 지운다
            self._catalog.insert_receiving(conn, doc, collection)

        try:
            # 행이 없는데 chunk가 있으면 이전 스테이징이 죽은 잔여다. 같은 id의 add는 무시되므로 먼저 지운다
            leftover = store.delete_chunks_of_document(doc.doc_id, collection)
            if leftover:
                logger.warning("스테이징: doc_id=%s(컬렉션 %r)의 행 없는 chunk %d개를 지우고 다시 받습니다.",
                               doc.doc_id, collection, leftover)
            equipment = self._add_pages(doc, pages, collection)
            actual = store.count_chunks_of_document(doc.doc_id, collection)
            if actual != doc.chunk_count:
                raise RuntimeError(
                    f"doc_id={doc.doc_id}(컬렉션 {collection!r}): chunk {doc.chunk_count}개를 넣었는데 Vector DB에는 {actual}개입니다"
                )
            with self._connect() as conn:
                self._catalog.complete_staged(conn, doc.doc_id, collection, datetime.now().astimezone(), equipment)
        except BaseException:
            self._abort_receiving(doc.doc_id, collection)
            raise

    def _abort_receiving(self, doc_id: int, collection: str) -> None:
        """스테이징 실패 정리. 행이 할 일 목록이므로 chunk 삭제가 끝난 뒤에만 수신 중 행을 지운다. 예외는 올리지 않는다.

        - 행이 완료(staged_at이 있음)이거나 STAGED가 아니면 아무것도 지우지 않는다(커밋 직후 KeyboardInterrupt 등. chunk가 온전하다).
        - 행을 읽지 못하면 아무것도 지우지 않는다. 남은 수신 중 행을 D-27이 chunk와 함께 지운다.
        - 수신 중이면 chunk를 지우고, 성공했을 때만 행을 지운다. chunk 삭제가 실패하면 행을 남겨 D-27에 맡긴다.
        - 행이 없으면(누군가 지움) chunk만 지운다."""
        store = self._vector_store
        assert store is not None
        try:
            with self._connect() as conn:
                row = self._catalog.find(conn, doc_id, collection)
        except Exception:
            logger.exception("스테이징 실패 뒤 doc_id=%s(컬렉션 %r)의 행을 읽지 못해 아무것도 지우지 않았습니다. 다음 정리(D-27)가 지웁니다.",
                             doc_id, collection)
            return
        if row is not None and (row.status != LocalDocStatus.STAGED or row.staged_at is not None):
            return   # 완료됐거나 이미 다른 상태가 된 행(ACTIVE·REMOVING)의 chunk는 건드리지 않는다
        try:
            store.delete_chunks_of_document(doc_id, collection)
            if row is not None:
                with self._connect() as conn:
                    self._catalog.delete_receiving(conn, doc_id, collection)
        except Exception:
            logger.exception("스테이징 실패 뒤 doc_id=%s(컬렉션 %r)의 정리에 실패했습니다. 수신 중 행이 남아 다음 정리(D-27)가 지웁니다.",
                             doc_id, collection)

    def _add_pages(self, doc: SyncDocEntry, pages: Iterable[ChunkPage], collection: str) -> str:
        """페이지의 chunk를 검사해 Vector DB에 넣고 장비명을 돌려준다. 받은 개수가 chunk_count와 다르면 ValueError."""
        store = self._vector_store
        assert store is not None
        seen: set[str] = set()
        dim: int | None = None
        first: tuple[int, str] | None = None   # (chunk_seq, equipment)
        for page in pages:
            # 페이지 계약(api_schemas.ChunkPage): doc_id는 요청한 문서, total은 계획의 chunk_count, offset은 이미 받은 개수
            if page.doc_id != doc.doc_id:
                raise ValueError(f"doc_id={doc.doc_id}를 요청했는데 doc_id={page.doc_id}의 페이지가 왔습니다")
            if page.total != doc.chunk_count:
                raise ValueError(
                    f"doc_id={doc.doc_id}: 페이지의 total {page.total}이(가) 계획의 chunk_count {doc.chunk_count}와 다릅니다"
                )
            if page.offset != len(seen):
                raise ValueError(f"doc_id={doc.doc_id}: 페이지 offset {page.offset}이(가) 받은 개수 {len(seen)}와 다릅니다")
            if not page.items and len(seen) < doc.chunk_count:
                # 끝나기 전의 빈 페이지. 받아들이면 같은 offset을 다시 요청하는 호출 쪽 루프가 끝나지 않는다
                raise ValueError(f"doc_id={doc.doc_id}: chunk {len(seen)}/{doc.chunk_count}개에서 빈 페이지가 왔습니다")
            records, vectors = [], []
            for item in page.items:
                if item.doc_id != doc.doc_id:
                    raise ValueError(f"doc_id={doc.doc_id}의 chunk 페이지에 doc_id={item.doc_id}의 chunk {item.chunk_id}가 있습니다")
                if (item.doc_name, item.version, item.access_level) != (doc.doc_name, doc.version, doc.access_level):
                    # 행과 chunk의 메타데이터가 어긋나면 인용·버전 필터·등급 필터가 행과 다른 값을 보게 된다.
                    # 계획 항목의 버전은 위에서 형식 검사를 했으므로 같으면 chunk 버전도 정상이다
                    raise ValueError(
                        f"chunk {item.chunk_id}의 (문서명, 버전, 등급) {(item.doc_name, item.version, item.access_level)!r}이(가) "
                        f"계획의 {(doc.doc_name, doc.version, doc.access_level)!r}과 다릅니다"
                    )
                if item.chunk_id in seen:
                    raise ValueError(f"chunk_id {item.chunk_id}가 중복됩니다")
                vector = _decode_vector(item.embedding, item.chunk_id)
                if dim is not None and len(vector) != dim:
                    raise ValueError(f"chunk {item.chunk_id}의 벡터 차원 {len(vector)}이(가) 앞의 {dim}과 다릅니다")
                dim = len(vector)
                seen.add(item.chunk_id)
                if first is None or item.chunk_seq < first[0]:
                    first = (item.chunk_seq, item.equipment)
                records.append(ChunkRecord(
                    chunk_id=item.chunk_id, doc_id=item.doc_id, doc_name=item.doc_name, version=item.version,
                    page=item.page, section=item.section, access_level=item.access_level,
                    equipment=item.equipment, text=item.text, chunk_seq=item.chunk_seq,
                ))
                vectors.append(vector)
            if len(seen) > doc.chunk_count:
                raise ValueError(f"doc_id={doc.doc_id}: chunk가 계획의 {doc.chunk_count}개보다 많습니다")
            if records:
                store.add_chunks(records, np.stack(vectors), collection)
        if len(seen) != doc.chunk_count:
            raise ValueError(f"doc_id={doc.doc_id}: 받은 chunk {len(seen)}개가 계획의 {doc.chunk_count}개와 다릅니다")
        return first[1] if first is not None else _COMMON_EQUIPMENT

    def discard_staged_changes(self) -> None:
        """끊긴 동기화의 흔적을 지운다(6.5절 "5~7단계 커밋 전" 행, D-27): STAGED 행과 그 chunk, 그리고 이제 쓸모없는 새 컬렉션.

        시작 때(2.3절 3단계: discard → purge_removed → check_integrity)와 동기화를 시작하기 전(계획 요청 전)에 부른다.
        없애는 것이 없으면 아무 일도 하지 않으므로 몇 번을 불러도 결과가 같다. 돌려주는 값은 없고(체크리스트 시그니처),
        지운 것이 있을 때만 INFO 로그를 남긴다(시작 때 지운 것이 있으면 직전 비정상 종료의 잔여물이다).

        지우는 것:
            - STAGED 행과 그 행의 chunk(행의 컬렉션에서). 컬렉션째 지울 것이면 chunk는 따로 지우지 않는다.
            - 컬렉션째 지울 것: 이름이 COLLECTION_PREFIX로 시작하고, 활성 컬렉션이 아니며, STAGED 외의 행이 하나도 없는
              Vector DB 컬렉션(_collections_to_drop). 전체 재동기화가 중간에 끊긴 새 컬렉션과, 행이 생기기 전에
              끊겨 chunk만 든 새 컬렉션이 여기에 든다.
        지우지 않는 것:
            - 활성 컬렉션(이름으로 제외). 그 안의 ACTIVE 문서와 chunk는 그대로다. 단, 스테이징이 죽어 남은 STAGED
              행(수신 중 포함)의 chunk는 위 2번대로 지운다(stage_document가 행을 먼저 쓰므로 행 없는 잔여 chunk는 없다).
            - ACTIVE나 REMOVING 행이 있는 컬렉션. REMOVING은 전환 뒤 정리 대기 중인 이전 컬렉션이라 purge_removed(D-26)가
              맡는다. 활성이 아닌 컬렉션에 남은 ACTIVE 행은 D-25의 전체 재동기화 전환이 REMOVING으로 내려야 정리된다
              (D-28 메모 5번. D-27의 일이 아니다).
            - 접두어가 없는 컬렉션(어댑터의 기본 컬렉션 등. 앱이 만든 것이 아니다).

        순서와 중단: (1) 한 연결·한 읽기 트랜잭션에서 활성 컬렉션과 전체 행을 읽고 닫은 뒤 Vector DB 컬렉션 목록을 읽어
        지울 컬렉션을 정한다. 이때 STAGED 행이 있으면 모두 수신 중(staged_at=NULL)으로 되돌려 커밋한다(지우다 멈춰도
        commit_switch가 거절하도록). (2) 컬렉션째 지우지 않는 STAGED 행의 chunk를 지운다(행의 컬렉션을 넘긴다. None을 넘기면 기본
        컬렉션이 있는 어댑터에서는 그 컬렉션을 지우게 되고, 단말기 조립(기본 컬렉션 없음, ISS-084 ①)에서는 ValueError가
        난다). Vector DB에 없는 컬렉션은 조회하지 않는다. (3) STAGED 행을 지우고 커밋한다. (4) 지울 컬렉션을
        drop한다. 어느 단계에서 죽거나 예외가 나도 다시 부르면 이어서 지워진다: 2단계 중이면 STAGED 행이 남아 있고,
        3단계 뒤 4단계 전이면 행 없는 비활성 접두어 컬렉션이 남아 다음 호출이 지운다. chunk 없는 STAGED 행이 남아도
        검색과 무결성 검사(D-28, ACTIVE만 대조)에는 영향이 없다. 지우기에 쓰는 것은 행의 존재(할 일 목록)와 컬렉션
        목록뿐이라 활성 컬렉션을 다시 읽어 확인하는 단계는 없다(전제가 지켜지면 늘 아무 일도 하지 않고, 지켜지지 않을
        때의 경쟁은 다시 읽어도 못 잡는다). 예외는 삼키지 않고 그대로 올린다.

        잠금: index_lock을 잡지 않는다. 읽기·쓰기 잠금 안팎 어디서 불러도 IndexLockError가 나지 않는다. 진행 중인 질문은
        활성 컬렉션이나 REMOVING 행이 남은 이전 컬렉션(purge가 질문이 모두 끝난 뒤 쓰기 잠금으로 지운다)만 읽으므로
        여기서 지우는 것과 겹치지 않는다. 전제(문서화하는 유일한 보장): 같은 인스턴스의 stage_document,
        commit_switch(D-25), purge_removed(D-26), wipe_all(D-29)과 겹쳐 부르지 않고 동기화 스레드 안에서 차례로 부른다.
        특히 스테이징과 commit_switch 사이에는 부르지 않는다(전환할 STAGED 행이 사라진다). 스테이징 중에 부르면 행이
        쓰이기 전의 새 컬렉션이 지워질 수 있다.

        호출 쪽: 동기화 전에 실패하면 D-22는 그 동기화를 중단한다(지저분한 상태에서 스테이징하지 않는다. 계획 요청부터
        전환까지(4~9단계)만 건너뛰고 이력 업로드·결과 수신은 그대로 한다). 실패 횟수(sync_fail_count)에는 세지 않는다
        (계획을 받기 전의 실패다. +1은 계획을 받은 뒤의 스테이징·전환 실패만 센다).
        시작 때(D-40)는 purge_removed·check_integrity와 각각 따로 예외를 처리해, 이것이 실패해도 나머지가 돌게 한다.
        vector_store 없이 만든 인스턴스면 DB를 건드리기 전에 RuntimeError.
        """
        if self._vector_store is None:
            raise RuntimeError("vector_store 없이 만든 LocalIndexSwitcher에서는 미완료 정리를 할 수 없습니다")
        store = self._vector_store
        with self._connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")   # 활성 컬렉션과 행 목록을 같은 시점에 읽는다
            active = self._settings.get_many(conn, ["active_collection"]).get("active_collection") or ""
            rows = self._catalog.list_docs(conn)
            if any(d.status == LocalDocStatus.STAGED for d in rows):
                # chunk를 지우기 전에 STAGED 행을 수신 중으로 되돌려 커밋한다. 지우다 멈춰도 chunk가 모자란 행이
                # 완료로 남아 commit_switch(D-25)에 전환되는 일이 없다(수신 중 행은 거절된다)
                self._catalog.mark_staged_receiving(conn)
        # 여기서부터 DB 연결은 닫혀 있다
        staged = [d for d in rows if d.status == LocalDocStatus.STAGED]
        kept = {d.collection for d in rows if d.status != LocalDocStatus.STAGED}
        existing = set(store.list_collections())
        to_drop = self._collections_to_drop(existing, active, kept)

        chunks = 0
        for d in staged:
            if d.collection in to_drop or d.collection not in existing:
                continue   # 컬렉션째 지우거나 Vector DB에 없다(chunk가 없는 문서만 있던 컬렉션)
            chunks += store.delete_chunks_of_document(d.doc_id, d.collection)
        if staged:
            with self._connect() as conn:
                self._catalog.delete_staged(conn)
        for name in to_drop:
            store.drop_collection(name)

        if staged or to_drop:
            logger.info(
                "미완료 정리: STAGED 행 %d개(chunk %d개)와 컬렉션 %s을(를) 지웠습니다.", len(staged), chunks, to_drop,
            )

    def commit_switch(
        self,
        plan: SyncPlan,
        *,
        new_collection: str | None = None,
        now: datetime | None = None,
    ) -> SwitchResult:
        """스테이징한 문서를 한 트랜잭션으로 전환한다(6.5절 7단계, D-25, NFR-13).

        add 문서를 STAGED → ACTIVE로, remove 문서를 ACTIVE → REMOVING으로 바꾸고 device_settings의 db_version,
        applied_level, synced_at, sync_fail_count(0), rules_version(plan.rules가 있을 때만), 전체 재동기화면
        active_collection까지 같은 커밋에 쓴다. 질문은 이 커밋 전이나 후 한쪽만 본다. 실패하면(예외) 아무것도 바뀌지
        않는다. 이 메서드는 STAGED 행을 지우지 않으며, 정리는 호출 쪽이 discard_staged_changes로 한다.

        plan         동기화 계획(SyncPlan). 전체 재동기화(plan.full_resync)면 remove는 비어 있어야 하고, 모든 add 문서의
                     등급은 plan.applied_level 이하여야 한다(서버가 지킬 계약, 5.7절).
        new_collection  전체 재동기화가 chunk를 넣은 새 컬렉션 이름(D-32. new_collection_name으로 만든 이름). 전체 재동기화면 필수이고 COLLECTION_PREFIX로
                     시작해야 하며(접두어가 없으면 정리가 지우지 못한다), 일반 동기화면 None이어야 한다. 일반 동기화는 활성
                     컬렉션에 스테이징했으므로 거기서 전환한다.
        now          전환·동기화 시각. None이면 현재 시각(시간대 포함). datetime이 아니면 TypeError, 시간대가 없으면 ValueError
                     (synced_at에 그대로 저장되고, 시간대가 없으면 DeviceStatusPresenter가 깨진 값으로 읽는다).

        계획이나 인자가 잘못되면 DB를 열기 전에 ValueError(TypeError). DB 상태가 계획과 맞지 않으면 쓰기 전에 SwitchError:
            - 대상 컬렉션에 수신이 끝나지 않은 STAGED 행(staged_at이 NULL. 스테이징이 죽은 잔여)이 있음.
            - 대상 컬렉션의 STAGED doc_id 집합이 add의 doc_id 집합과 같지 않음(모자라면 스테이징이 빠졌고, 남으면 정리
              (discard_staged_changes)가 빠졌다). 행의 (문서명, 버전, 등급, chunk_count)가 계획 항목과 다름(다른 계획의 잔여).
            - 전체 재동기화: 새 컬렉션이 활성 컬렉션과 같거나 STAGED가 아닌 행이 이미 있음.
            - 일반 동기화: 활성 컬렉션이 없음, remove의 doc_id가 활성 컬렉션의 ACTIVE 행이 아님(계획 요청의 doc_ids는
              활성 컬렉션의 ACTIVE doc_id여야 한다. REMOVING·STAGED·다른 컬렉션의 행을 보고하면 이 오류가 반복된다).
            - 전환 뒤 활성 컬렉션에 등급이 정수가 아니거나 plan.applied_level보다 높은 ACTIVE 행이 남음(NFR-12.
              current_scope는 commit_switch가 상위 문서를 내린다고 전제한다). 서버 계획이 틀렸다는 뜻이므로 가리지 않고
              실패시킨다. 반복되면 실패 횟수가 쌓여 catalog_damaged → 전체 재동기화가 고친다.
        써 둔 뒤 바뀐 행 수가 기대와 다르면 SwitchError로 rollback한다(사전 검사를 통과한 뒤 일어날 수 없는 방어선).
        sqlite3 오류(busy 포함)는 그대로 올라가며 이 경우에도 바뀐 것이 없다. 호출 쪽은 Exception 전체를 같은 실패로 본다.

        전체 재동기화는 새 컬렉션이 아닌 모든 컬렉션의 ACTIVE 행을 REMOVING으로 내린다. 활성이 아니던 컬렉션에 남은 ACTIVE
        잔여 행(D-28 메모 5번)도 함께 정리 대상이 되어 purge_removed(D-26)가 지운다. 이름만 바뀌고 문서가 0개인 새 컬렉션도
        허용한다(서버에 문서가 없는 경우. Vector DB에는 첫 add 때 생긴다).

        Vector DB는 건드리지 않는다(vector_store 없이 만든 인스턴스에서도 부를 수 있다). 개수는 스테이징이 이미 대조했고
        Vector DB는 이 트랜잭션에 묶이지 않으므로 여기서 다시 세도 원자적이지 않다. 틀어지면 D-28 무결성 검사가 잡는다.

        잠금: index_lock을 잡지 않는다(6.5절 "7단계 커밋은 잠금 없이"). 읽기·쓰기 잠금 안팎 어디서 불러도 IndexLockError가
        나지 않는다. 시작은 BEGIN IMMEDIATE라 읽은 값 위에 쓰는 사이에 다른 연결이 끼지 않는다. 이미 트랜잭션이 열려 있는
        연결이면 RuntimeError. 전제는 D-27과 같다: 같은 인스턴스의 stage_document·discard_staged_changes·purge_removed(D-26)·
        wipe_all(D-29)과 겹쳐 부르지 않고 동기화 스레드 안에서 차례로 부른다.

        호출 쪽(D-22): 규칙 파일 저장(6단계)이 끝난 뒤에만 부른다(rules_version이 파일보다 앞서면 안 된다). 성공하면
        sync_fail_count가 0이 된다. 실패하면 건드리지 않으므로 호출 쪽이 정리 뒤 +1한다(+1은 계획을 받은 뒤의 스테이징·
        전환 실패 중 단말기 상태·계약 문제만 센다. 연결·인증·서버 5xx·SQLite busy는 세지 않는다.
        device_sync_agent.is_counted_failure). 전체 재동기화가 성공하면 check_integrity()를 다시 부른다(writing() 밖에서).
        커밋 뒤 호출 쪽이 예외로
        실패로 보더라도(KeyboardInterrupt 등) 다음 discard는 STAGED가 없어 무동작이고, 새 활성 컬렉션은 지워지지 않으며,
        다음 계획은 빈 계획이라 안전하다.
        """
        # --- DB를 열기 전 입력 검사
        if not _is_int(plan.target_db_version) or plan.target_db_version < 0:
            raise ValueError(f"target_db_version은 0 이상의 정수여야 합니다: {plan.target_db_version!r}")
        if not _is_int(plan.applied_level):
            raise ValueError(f"applied_level은 정수여야 합니다: {plan.applied_level!r}")
        if now is None:
            now = datetime.now().astimezone()
        elif not isinstance(now, datetime):
            raise TypeError(f"now는 datetime이어야 합니다: {now!r} ({type(now).__name__})")
        elif now.utcoffset() is None:   # synced_at은 시간대가 있어야 읽힌다(DeviceStatusPresenter). 없으면 오래된 DB 경고가 계속 켜진다
            raise ValueError(f"now에 시간대가 없습니다(시간대가 있는 datetime이어야 합니다): {now!r}")
        full = plan.full_resync
        if full:
            if not isinstance(new_collection, str) or len(new_collection) <= len(COLLECTION_PREFIX) \
                    or not new_collection.startswith(COLLECTION_PREFIX):
                raise ValueError(
                    f"전체 재동기화의 new_collection은 {COLLECTION_PREFIX!r}로 시작하는 이름이어야 합니다: {new_collection!r}"
                )
            if plan.remove:
                raise ValueError("전체 재동기화 계획의 remove는 비어 있어야 합니다(이전 컬렉션 전체를 내립니다)")
        elif new_collection is not None:
            raise ValueError("일반 동기화에서는 new_collection을 주지 않습니다(활성 컬렉션에서 전환합니다)")
        add = {d.doc_id: d for d in plan.add}
        remove = set(plan.remove)
        if len(add) != len(plan.add):
            raise ValueError("계획의 add에 같은 doc_id가 중복됩니다")
        if len(remove) != len(plan.remove):
            raise ValueError("계획의 remove에 같은 doc_id가 중복됩니다")
        if add.keys() & remove:
            raise ValueError(f"계획의 add와 remove에 같은 doc_id가 있습니다: {sorted(add.keys() & remove)}")
        too_high = sorted(d.doc_id for d in add.values() if d.access_level > plan.applied_level)
        if too_high:
            raise ValueError(f"등급이 계획의 applied_level {plan.applied_level}보다 높은 문서를 추가하라고 합니다: {too_high}")

        # --- 한 트랜잭션
        with self._connect() as conn:
            if conn.in_transaction:
                raise RuntimeError("commit_switch는 트랜잭션이 열려 있지 않은 연결이 필요합니다")
            conn.execute("BEGIN IMMEDIATE")   # 읽은 값 위에 쓰므로 먼저 쓰기 잠금을 잡는다
            raw = self._settings.get_many(conn, ["active_collection", "applied_level"])
            active = raw.get("active_collection") or ""
            rows = self._catalog.list_docs(conn)
            try:
                previous_level: int | None = int(raw["applied_level"]) if "applied_level" in raw else None
            except ValueError:
                previous_level = None

            if full:
                assert new_collection is not None
                target = new_collection
                if target == active:
                    raise SwitchError(f"새 컬렉션 {target!r}이(가) 현재 활성 컬렉션과 같습니다")
            else:
                target = active
                if not target:
                    raise SwitchError("활성 컬렉션이 없습니다. 처음 받는 동기화는 전체 재동기화여야 합니다")

            target_rows = [r for r in rows if r.collection == target]
            if full:
                others = [r for r in target_rows if r.status != LocalDocStatus.STAGED]
                if others:
                    raise SwitchError(
                        f"새 컬렉션 {target!r}에 STAGED가 아닌 행이 이미 있습니다(doc_id {sorted(r.doc_id for r in others)})"
                    )
            staged = {r.doc_id: r for r in target_rows if r.status == LocalDocStatus.STAGED}
            receiving = sorted(d for d, r in staged.items() if r.staged_at is None)
            if receiving:
                raise SwitchError(
                    f"컬렉션 {target!r}에 수신이 끝나지 않은 STAGED 행(staged_at 없음)이 있습니다(doc_id {receiving}). "
                    "정리(discard_staged_changes)가 먼저 필요합니다"
                )
            if staged.keys() != add.keys():
                raise SwitchError(
                    f"컬렉션 {target!r}의 STAGED 문서가 계획의 add와 다릅니다: 스테이징 안 됨 {sorted(add.keys() - staged.keys())}, "
                    f"계획에 없는 STAGED {sorted(staged.keys() - add.keys())}"
                )
            for doc_id, entry in add.items():
                row = staged[doc_id]
                if (row.doc_name, row.version, row.access_level, row.chunk_count) != (
                    entry.doc_name, entry.version, entry.access_level, entry.chunk_count
                ):
                    raise SwitchError(
                        f"doc_id={doc_id}의 STAGED 행 {(row.doc_name, row.version, row.access_level, row.chunk_count)!r}이(가) "
                        f"계획 항목 {(entry.doc_name, entry.version, entry.access_level, entry.chunk_count)!r}과 다릅니다"
                    )
            previous_active_ids = frozenset(
                r.doc_id for r in rows if r.collection == active and r.status == LocalDocStatus.ACTIVE
            ) if active else frozenset()
            if full:
                demote: dict[str, list[int]] = {}
                for r in rows:
                    if r.collection != target and r.status == LocalDocStatus.ACTIVE:
                        demote.setdefault(r.collection, []).append(r.doc_id)
                survivors: list[LocalDocument] = []
            else:
                active_rows = {r.doc_id: r for r in target_rows if r.status == LocalDocStatus.ACTIVE}
                missing = sorted(remove - active_rows.keys())
                if missing:
                    raise SwitchError(f"remove의 doc_id {missing}이(가) 활성 컬렉션 {target!r}의 ACTIVE 행이 아닙니다")
                demote = {target: sorted(remove)} if remove else {}
                survivors = [r for doc_id, r in active_rows.items() if doc_id not in remove]
            # 전환 뒤 남는 ACTIVE 행(기존 − remove)의 등급. add의 등급은 위에서 확인했고 행이 계획과 같음도 확인했다
            for r in survivors:
                if not _is_int(r.access_level) or r.access_level > plan.applied_level:
                    raise SwitchError(
                        f"doc_id={r.doc_id}의 등급 {r.access_level!r}이(가) 계획의 applied_level {plan.applied_level}보다 높거나 "
                        "정수가 아닌데 계획이 내리라고 하지 않았습니다"
                    )

            # --- 쓰기(위 검사를 모두 통과한 뒤)
            activated = self._catalog.activate_staged(conn, add.keys(), target, now)
            if activated != len(add):
                raise SwitchError(f"{len(add)}개를 ACTIVE로 바꾸려 했는데 {activated}개가 바뀌었습니다")
            demoted = 0
            for name, ids in demote.items():
                changed = self._catalog.mark_removing(conn, ids, name)
                if changed != len(ids):
                    raise SwitchError(f"컬렉션 {name!r}의 {len(ids)}개를 REMOVING으로 바꾸려 했는데 {changed}개가 바뀌었습니다")
                demoted += changed
            settings: dict[str, str | int] = {
                "db_version": plan.target_db_version,
                "applied_level": plan.applied_level,
                "synced_at": now.isoformat(),
                "sync_fail_count": 0,
            }
            if plan.rules is not None:
                settings["rules_version"] = plan.rules.version
            if full:
                settings["active_collection"] = target
            self._settings.set_many(conn, settings)
            doc_count = len(self._catalog.list_docs(conn, target, LocalDocStatus.ACTIVE))

            new_ids = frozenset(add)
            result = SwitchResult(
                added_doc_ids=new_ids - previous_active_ids if full else new_ids,
                removed_doc_ids=previous_active_ids - new_ids if full else frozenset(remove),
                rows_demoted=demoted,
                doc_count=doc_count,
                full_resync=full,
                collection=target,
                previous_collection=active or None,
                previous_applied_level=previous_level,
                applied_level=plan.applied_level,
                db_version=plan.target_db_version,
            )
        # with를 나오면서 커밋됐다
        logger.info(
            "전환 완료: 컬렉션 %r, 추가 %d건·삭제 %d건(행 %d개를 REMOVING으로), 활성 문서 %d개, DB 버전 %d, 등급 %s → %d%s.",
            result.collection, len(result.added_doc_ids), len(result.removed_doc_ids), result.rows_demoted,
            result.doc_count, result.db_version, result.previous_applied_level, result.applied_level,
            " (전체 재동기화)" if full else "",
        )
        return result

    def purge_removed(self) -> None:
        """전환 뒤 검색에서 빠진 흔적을 지운다(6.5절 8단계, 2.3절 3단계, D-26): REMOVING 행과 그 chunk, 그리고 이제
        쓸모없는 비활성 컬렉션.

        부르는 곳: 시작 때(2.3절 3단계: discard_staged_changes → purge → check_integrity), 동기화를 시작하기 전
        (discard → purge → 계획 요청), 전환(commit_switch) 직후(8단계). 지울 것이 없으면 아무 일도 하지 않으므로 몇 번을
        불러도 결과가 같다. 돌려주는 값은 없고(체크리스트 시그니처), 지운 것이 있을 때만 INFO 로그를 한 줄 남긴다.

        지우는 것:
            - REMOVING 행 전부(컬렉션 무관): 일반 동기화가 활성 컬렉션에서 내린 remove 문서, 전체 재동기화가 내린 이전
              컬렉션의 문서, 비활성 컬렉션에 남아 있다가 전체 재동기화가 내린 잔여 행. 그 chunk는 행의 컬렉션에서 문서별로
              지운다(늘 행의 컬렉션을 넘긴다. None을 넘기면 기본 컬렉션이 있는 어댑터에서는 그 컬렉션을 지우게 되고,
              단말기 조립(기본 컬렉션 없음, ISS-084 ①)에서는 ValueError가 난다). 컬렉션째 지울 컬렉션과
              Vector DB에 없는 컬렉션의 행은 문서별로 지우지 않고 행만 지운다(전체 재동기화 뒤 이전 컬렉션의 chunk를
              문서 수만큼 지우지 않고 drop 한 번으로 끝낸다).
            - 컬렉션째 지울 것: 이름이 COLLECTION_PREFIX로 시작하고, 활성 컬렉션이 아니며, REMOVING이 아닌 행(ACTIVE·
              STAGED·수신 중)이 하나도 없는 Vector DB 컬렉션(_collections_to_drop). 전체 재동기화 뒤의 이전 컬렉션, 그리고
              drop이 실패했거나 비정상 종료로 남은 행 없는 접두어 컬렉션이 여기에 든다.
        지우지 않는 것:
            - ACTIVE·STAGED(수신 중 포함) 행과 그 chunk. 같은 doc_id가 다른 컬렉션에 REMOVING으로 있어도 이 행의 chunk는
              그대로다(chunk 삭제는 늘 REMOVING 행의 컬렉션에만 한다).
            - 활성 컬렉션(행이 없어도), 접두어가 없는 컬렉션(어댑터 기본 컬렉션 등, 앱이 만든 것이 아니다).
            - REMOVING이 아닌 행이 남은 비활성 컬렉션. STAGED가 남았으면 discard_staged_changes(D-27)의 몫이고, ACTIVE
              잔여 행은 전체 재동기화의 전환이 REMOVING으로 내린 뒤에야 대상이 된다.

        순서와 중단(원칙: Vector DB를 먼저, 행은 나중에 지운다. 행이 할 일 목록이다):
            (0) 잠금 없이: 한 연결·한 읽기 트랜잭션에서 활성 컬렉션과 전체 행을 읽고 닫은 뒤 Vector DB 컬렉션 목록을 읽어
                지울 행(REMOVING)과 지울 컬렉션을 정한다. 둘 다 없으면 잠금을 잡지 않고 돌아온다.
            (1) index_lock.writing() 안에서 같은 방법으로 다시 읽고 다시 정한다(쓰기 잠금을 기다린 사이를 믿지 않는다).
            (2) 컬렉션째 지우지 않고 Vector DB에 있는 컬렉션의 REMOVING 행마다 그 컬렉션에서 chunk를 지운다.
            (3) 한 연결에서 컬렉션별로 REMOVING 행을 지우고 커밋한다. 지운 수가 기대보다 적으면 WARNING만 남긴다(이미 없는
                행은 수렴한 상태다).
            (4) 지울 컬렉션을 drop한다.
        어느 단계에서 죽거나 예외가 나도 다시 부르면 이어서 지워진다: (2) 중이면 REMOVING 행이 남아 있고, (3) 뒤 (4) 전이면
        행 없는 비활성 접두어 컬렉션이 남아 다음 purge(또는 discard)가 지운다. drop을 행 삭제 뒤에 두므로 drop 실패가
        되풀이돼도 REMOVING 행은 사라져 동기화를 막지 않는다(남는 것은 디스크뿐). discard와 달리 지우기 전에 상태를 바꿔
        커밋하지 않는다: REMOVING은 다른 상태로 돌아가지 않고 검색·무결성 검사(D-28)·commit_switch 어디에도 쓰이지 않아,
        chunk가 반쯤 지워진 REMOVING 행이 완료로 보일 길이 없다. Vector DB를 다루는 동안에는 SQLite 연결·트랜잭션을 쥐지
        않는다(롤백 저널 모드에서 다른 연결의 commit이 막히지 않게). 예외는 삼키지 않고 그대로 올린다.

        잠금: 지울 것(REMOVING 행이나 지울 컬렉션)이 있을 때만 index_lock.writing()을 잡는다. 진행 중인 질문(읽기 잠금)이
        모두 끝난 뒤 지우므로, 질문이 읽던 이전 컬렉션이 도중에 사라지지 않는다. 쓰기 우선이라 기다리는 동안 새 질문도
        기다린다. timeout은 두지 않는다(D-31). 쓰기 잠금을 쥐는 시간은 REMOVING 문서 수 × 문서별 chunk 삭제 + drop 수에
        비례한다(등급 하향으로 remove가 수천 건이면 그동안 질문이 막힌다. 실제 Chroma 측정 뒤 판단). drop만 할 때는 엄밀히는
        잠금이 필요 없지만(행 없는 비활성 컬렉션을 읽는 질문은 없다. 범위가 빈 질문은 검색하지 않는다(EmptyLocalIndex,
        6.3절)) "지울 것이 있으면 쓰기 잠금" 한 규칙으로 둔다. 잠금 순서는 index_lock → SQLite이며, 쓰기 잠금 안에서도
        SQLite는 짧게만 연다. 같은 스레드가 index_lock(읽기·쓰기)을 쥔 채 부르면 지울 것이 없어도 아무것도 하지 않고
        IndexLockError(IndexLock.ensure_not_held. 쓰기 우선 잠금의 재진입은 교착이다).

        전제(D-27·D-25와 같다): 같은 인스턴스의 stage_document·discard_staged_changes·commit_switch·wipe_all(D-29)과 겹쳐
        부르지 않고 동기화 스레드 안에서 차례로 부른다. 수신 중 행을 먼저 쓰는 스테이징 뒤로는 겹쳐도 STAGED 행이 있는
        컬렉션은 kept에 들고 이 메서드는 REMOVING만 지우므로 STAGED는 안전하지만, 그에 기대지 않고 전제로 둔다.

        호출 쪽(D-22·D-40):
            - 동기화 전 purge가 실패하면 로그만 남기고 계속 진행한다(중단하지 않는다). discard 실패만 중단한다. 남은
              REMOVING 행이 문제 되는 것은 같은 doc_id가 같은 컬렉션에 add로 올 때뿐이고, stage_document의 충돌 검사가
              ValueError로 막는다. 그 실패는 계획을 받은 뒤라 sync_fail_count +1 → 3회면 catalog_damaged → 전체
              재동기화(새 컬렉션)로 빠져나간다. 중단하면 계획 요청 전이라 +1도 catalog_damaged도 없어 영원히 멈춘다.
            - 전환(7단계) 뒤 purge 실패는 동기화 성공으로 보고한다(전환은 커밋됐고 검색은 이미 새 상태다). 실패 횟수에
              세지 않으며 다음 시작·동기화 전 purge가 다시 지운다.
            - index_lock 밖에서 부른다. 전체 재동기화 뒤 check_integrity와는 순서 무관하다.
            - 시작 때(D-40)는 discard·check_integrity와 각각 따로 예외를 처리해 하나가 실패해도 나머지가 돌게 한다.
        vector_store 없이 만든 인스턴스면 DB를 건드리기 전에 RuntimeError.
        """
        if self._vector_store is None:
            raise RuntimeError("vector_store 없이 만든 LocalIndexSwitcher에서는 제거 문서 정리를 할 수 없습니다")
        store = self._vector_store
        self.index_lock.ensure_not_held()
        removing, to_drop, _ = self._purge_targets(store)
        if not removing and not to_drop:
            return   # 지울 것이 없으면 쓰기 잠금을 잡지 않는다(진행 중인 질문을 기다리지 않는다)

        with self.index_lock.writing():
            # 쓰기 잠금을 얻을 때까지 기다린 사이를 믿지 않고 다시 읽는다
            removing, to_drop, existing = self._purge_targets(store)
            chunks = 0
            for d in removing:
                if d.collection in to_drop or d.collection not in existing:
                    continue   # 컬렉션째 지우거나 Vector DB에 없다(chunk가 없는 문서만 있던 컬렉션)
                chunks += store.delete_chunks_of_document(d.doc_id, d.collection)
            short: list[tuple[str, int, int]] = []
            if removing:
                by_collection: dict[str, list[int]] = {}
                for d in removing:
                    by_collection.setdefault(d.collection, []).append(d.doc_id)
                with self._connect() as conn:
                    for name, ids in by_collection.items():
                        deleted = self._catalog.delete_removing(conn, ids, name)
                        if deleted != len(ids):
                            short.append((name, len(ids), deleted))
                # with를 나오면서 커밋됐다
            for name, expected, deleted in short:
                logger.warning(
                    "정리: 컬렉션 %r의 REMOVING 행 %d개를 지우려 했는데 %d개만 지웠습니다(이미 없는 행은 정리된 것으로 봅니다).",
                    name, expected, deleted,
                )
            for name in to_drop:
                store.drop_collection(name)

        if removing or to_drop:
            logger.info(
                "제거 문서 정리: REMOVING 행 %d개(chunk %d개)와 컬렉션 %s을(를) 지웠습니다.", len(removing), chunks, to_drop,
            )

    def _purge_targets(self, store: VectorStore) -> tuple[list[LocalDocument], list[str], set[str]]:
        """purge_removed가 지울 것: (REMOVING 행, 컬렉션째 지울 이름, Vector DB의 컬렉션 이름).

        활성 컬렉션과 전체 행은 한 연결·한 읽기 트랜잭션에서 읽고, 연결을 닫은 뒤 Vector DB 목록을 읽는다."""
        # Vector DB 컬렉션 목록을 행보다 먼저 읽는다: 스테이징은 행을 커밋한 뒤 chunk를 넣어 컬렉션을 만들므로,
        # 목록에 보이는 컬렉션의 행은 그 뒤에 읽는 스냅샷에 이미 들어 있다(겹쳐 불러도 새 컬렉션이 kept에서 빠지지 않는다).
        existing = set(store.list_collections())
        with self._connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")   # 활성 컬렉션과 행 목록을 같은 시점에 읽는다
            active = self._settings.get_many(conn, ["active_collection"]).get("active_collection") or ""
            rows = self._catalog.list_docs(conn)
        # 여기서부터 DB 연결은 닫혀 있다
        removing = [d for d in rows if d.status == LocalDocStatus.REMOVING]
        kept = {d.collection for d in rows if d.status != LocalDocStatus.REMOVING}
        return removing, self._collections_to_drop(existing, active, kept), existing

    @staticmethod
    def _collections_to_drop(existing: Iterable[str], active: str, kept: set[str]) -> list[str]:
        """컬렉션째 지울 이름(정렬). 접두어(COLLECTION_PREFIX)로 시작하고, 활성 컬렉션이 아니며, kept에 없는 것.

        kept는 지우면 안 되는 행이 있는 컬렉션 이름이다. discard_staged_changes(D-27)는 STAGED 외의 행이 있는 컬렉션을,
        purge_removed(D-26)는 REMOVING이 아닌 행(ACTIVE·STAGED·수신 중)이 있는 컬렉션을 넘긴다. 컬렉션 삭제는 되돌릴 수 없으므로 앱이 만든
        이름만 대상으로 한다."""
        return sorted(
            name for name in existing
            if name.startswith(COLLECTION_PREFIX) and name != active and name not in kept
        )

    # D-29 wipe_all이 지우는 설정 키. 지우면 읽을 때 None이라 재승인 뒤 DB 버전 0으로 전체 재동기화가 된다.
    # verification_cursor는 남긴다: 지우면 재승인 뒤 이미 받은 판정을 처음부터 다시 받아, 지운 offline_history를
    # 가리키는 verification_inbox 행이 FK 위반이 된다(커서에는 문서 본문이 없다). 남겨도 wipe 전에 올린 기록의 판정이
    # 정지 중·정지 뒤에 나오면 커서 뒤에 붙어 같은 문제가 남는다 → 수신 쪽(PostVerificationInbox)이 offline_history에
    # 없는 record_id를 건너뛰어야 한다.
    # device_token·device_status·offline_locked·rules_version 등은 남긴다(완료 보고와 재승인에 필요하거나 문서가 아니다).
    _WIPE_SETTING_KEYS = ("active_collection", "db_version", "applied_level", "synced_at", "sync_fail_count")

    def wipe_all(self) -> None:
        """단말기의 문서·chunk·컬렉션을 모두 지운다(사용 중지 단말기의 전체 삭제, 6.5절 2단계, D-29, NFR-12).

        지우는 것: local_documents 행 전부(상태 무관), 이름이 COLLECTION_PREFIX로 시작하는 Vector DB 컬렉션 전부(활성·
        비활성·수신 중 모두), offline_history·verification_inbox 전부(질문·답변·근거에 문서 본문이 들어 있고 사용 중지
        단말기는 업로드가 403이라 올릴 수도 없다. NFR-12), device_settings의 active_collection·db_version·applied_level·
        synced_at·sync_fail_count.
        설정을 지우므로 재승인되면 DB 버전 0으로 전체 재동기화가 돈다(안 지우면 서버와 버전이 같아 보여 빈 DB가 최신이 된다).
        남기는 것: device_token·device_status·offline_locked·rules_version·verification_cursor 등(wiped 보고와
        재승인에 필요하거나 문서가 아니다. 커서를 지우면 재승인 뒤 지운 이력을 가리키는 판정을 다시 받아 FK 위반이 난다).

        접두어 없는 컬렉션(어댑터 기본 컬렉션 등)은 지우지 않고 이름만 WARNING으로 남긴다. 앱은 chunk를 늘 행의 컬렉션
        (chunks_...)에 넣고, 개발 환경처럼 서버와 Chroma 경로를 나눠 쓰면 기본 컬렉션(manual_chunks)이 서버 인덱스일 수
        있어 되돌릴 수 없기 때문이다(D-26·D-27과 같은 규칙).

        순서(Vector DB 먼저, 행·설정은 나중에. 할 일 목록은 list_collections()라 어디서 죽어도 다시 부르면 수렴):
            (1) index_lock.writing()을 잡는다(지울 것이 없어도. 진행 중인 질문이 끝난 뒤 지우고, 이후 질문은 빈 범위를 본다).
            (2) list_collections()의 접두어 컬렉션을 모두 drop한다. 하나가 실패해도 나머지를 시도하고 첫 예외를 올린다.
            (3) 목록을 다시 읽어 접두어 컬렉션이 남았으면 RuntimeError(조용한 drop 실패나 사이에 생긴 컬렉션. 호출 쪽이
                이 메서드가 정상 반환한 뒤에만 wiped=true를 보고해야 한다).
            (4) 한 연결·한 트랜잭션에서 delete_all·이력 삭제·설정 키 삭제를 커밋한다(Vector DB 작업 중에는 SQLite를 쥐지 않는다).
        예외가 나면 행·이력·설정은 그대로라 다시 부르면 이어서 지운다(서버의 wipe_required는 번호(wipe_seq)가 맞는 wiped 보고 때까지 유지된다).
        돌려주는 값은 없고, INFO 로그를 한 줄 남긴다. 끝나면 catalog_damaged는 None(아직 검사 안 함)으로 돌아간다.

        잠금·전제: wipe_all이 쓰기 잠금을 직접 잡는다(호출 쪽은 잡지 않는다. 비재진입이라 쥔 채 부르면 아무것도 지우기
        전에 IndexLockError, IndexLock.ensure_not_held). 같은 인스턴스의 stage_document·discard_staged_changes·
        commit_switch·purge_removed와 겹쳐 부르지 않고 동기화 스레드에서 차례로 부른다.
        vector_store 없이 만든 인스턴스면 DB를 건드리기 전에 RuntimeError.
        """
        if self._vector_store is None:
            raise RuntimeError("vector_store 없이 만든 LocalIndexSwitcher에서는 전체 삭제를 할 수 없습니다")
        store = self._vector_store
        self.index_lock.ensure_not_held()
        with self.index_lock.writing():
            existing = list(store.list_collections())
            foreign = sorted(n for n in existing if not n.startswith(COLLECTION_PREFIX))
            targets = sorted(n for n in existing if n.startswith(COLLECTION_PREFIX))
            first_error: BaseException | None = None
            for name in targets:
                try:
                    store.drop_collection(name)
                except Exception as e:   # noqa: BLE001 - 나머지도 지워 본 뒤 첫 예외를 올린다
                    logger.error("전체 삭제: 컬렉션 %r 삭제에 실패했습니다: %s", name, e)
                    if first_error is None:
                        first_error = e
            if first_error is not None:
                raise first_error
            left = sorted(n for n in store.list_collections() if n.startswith(COLLECTION_PREFIX))
            if left:
                raise RuntimeError(f"전체 삭제 뒤에도 컬렉션이 남아 있습니다: {left}")
            with self._connect() as conn:
                rows = self._catalog.delete_all(conn)
                conn.execute("DELETE FROM verification_inbox")   # offline_history를 참조하므로 먼저 지운다
                conn.execute("DELETE FROM offline_history")
                self._settings.delete_many(conn, self._WIPE_SETTING_KEYS)
            # with를 나오면서 커밋됐다
        self._catalog_damaged = None
        if foreign:
            logger.warning("전체 삭제: 접두어(%s)가 없는 컬렉션 %s은(는) 앱이 만든 것이 아니라 지우지 않았습니다.", COLLECTION_PREFIX, foreign)
        logger.info("전체 삭제: 행 %d개와 컬렉션 %s을(를) 지웠습니다.", rows, targets)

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
            - 버전이 형식(숫자(.숫자)*, versions.py)이 아니거나 등급이 정수가 아닌 행. 스테이징(D-24)이 깨진 버전을
              거절하므로 이런 행은 서버에서 올 수 없고 단말기 쪽 손상이다. 따라서 전체 재동기화가 서버 값으로 고치며,
              같은 값을 다시 받아 재동기화가 반복되는 일은 없다(서버가 5.3절 정규식을 지킬 때. 어기면 스테이징이
              매번 ValueError로 실패해 손상 표시가 남고 동기화가 실패를 되풀이한다. 서버 버그이며 SyncDocEntry에 서버 책임으로 적혀 있다). 검색 범위(current_scope)는 이런 행을 손상으로 다루지
              않고 버티기만 하므로(버전: 최신 판정에서 조정, 등급: 범위에서 뺌) 여기서 보고해야 고쳐진다.
            - 활성 컬렉션에는 ACTIVE 행이 없고 다른 컬렉션에만 ACTIVE 행이 있음. 검색 범위가 비는데 문서는 있는
              상태(활성 컬렉션 이름이 어긋남)이며, 아래 "활성 컬렉션이 없는데"와 같은 성격이다. 전체 재동기화가
              새 활성 컬렉션에 ACTIVE 행을 만들면 남은 행은 경고만 남아 반복되지 않는다.
            - device_settings의 db_version·applied_level이 있는데 정수가 아님(ISS-112). 값이 없는 것은 정상이다.
              current_scope는 이 값으로 버티므로(db_version은 0, applied_level은 '반영된 등급 없음') 여기서 보고해야 고쳐진다.
            - 활성 컬렉션이 없는데 ACTIVE 행이 있음(설정 손상). commit_switch는 ACTIVE 전환과 활성 컬렉션
              설정을 한 트랜잭션에서 쓰므로 정상 흐름에서는 생기지 않는다. 이때 계획 요청의 doc_ids는 비어
              서버가 어차피 전체 재동기화를 하지만(5.7절), 원인이 드러나도록 손상으로 보고한다.
            - Vector DB 조회가 예외를 냄(예외 종류와 무관). 활성 컬렉션을 읽지 못하면 질문도 실패하므로 정상으로
              볼 수 없고, 새 컬렉션으로 받는 전체 재동기화가 고칠 수 있는 길이다. 조용히 넘기지 않도록 ERROR와
              traceback을 남기고, 판정이 이미 정해졌으므로 남은 문서는 세지 않는다(같은 원인의 시간 초과를 문서 수만큼
              기다리지 않게). 일시적 오류였다면 비용은 불필요한 전체 재동기화 한 번이다(설계서 10.7절 기준 chunk 2만
              개에서 전송 30.6MB, 반영 24.9초). Chroma 자체가 죽었다면 전체 재동기화도 같은 곳에 쓰다 실패하므로
              동기화를 시도할 때마다 실패만 되풀이될 수 있다(D-22에서 재시도 없이 유지하기로 함. 실제 Chroma 측정 뒤
              다시 판단). 쓰기는 되고 세기만 실패하면 전체 재동기화가 성공해도 다시 한 검사가 손상이므로, D-22는 이를
              SyncSummary.integrity_damaged_after=True로 알리고 D-21은 고쳐지지 않은 손상으로 보고 백오프한다(곧바로 다시
              돌면 전체 재동기화가 끝없이 반복된다).
        손상으로 보지 않는 것:
            - ACTIVE 문서가 0개(처음 실행, 활성 컬렉션만 있고 문서 없음 포함).
            - STAGED·REMOVING 행. 미완료 정리(D-27)와 정리(D-26)가 맡는다.
            - 활성 컬렉션이 아닌 컬렉션의 ACTIVE 행(전환 잔여). 검색되지 않으며(current_scope), 전체 재동기화의
              전환(commit_switch)이 새 컬렉션이 아닌 모든 컬렉션의 ACTIVE를 REMOVING으로 내려 purge_removed(D-26)가 지우므로
              다음 전체 재동기화가 정리한다(일반 동기화는 건드리지 않는다). 검색되지 않는 행이라 WARNING만 남기고
              대조하지 않는다(그 행의 버전·등급도 보지 않는다).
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
                raw = self._settings.get_many(conn, ["active_collection", "db_version", "applied_level"])
                collection = raw.get("active_collection") or ""
                active_rows = self._catalog.list_docs(conn, None, LocalDocStatus.ACTIVE)
            # 여기서부터 DB 연결은 닫혀 있다
            # 문서 대조(_check_rows)를 먼저 끝까지 하고 설정 손상을 합친다(or의 단락 평가로 대조를 건너뛰지 않는다)
            damaged = self._check_rows(collection, active_rows)
            damaged = self._settings_damaged(raw) or damaged
        self._catalog_damaged = damaged
        if damaged:
            logger.warning("무결성 검사: 손상을 찾았습니다. 다음 동기화 계획 요청에 catalog_damaged=true로 보냅니다.")
        else:
            logger.info("무결성 검사: 정상(활성 컬렉션 %r).", collection)
        return damaged

    @staticmethod
    def _settings_damaged(raw: dict[str, str | None]) -> bool:
        """db_version·applied_level이 있는데 정수가 아니면 손상(ISS-112). 없음은 정상(첫 동기화 전·wipe_all 뒤).
        질문은 이 값으로 버티고(current_scope), 전체 재동기화(commit_switch)가 두 값을 모두 다시 쓰므로 반복되지 않는다."""
        bad = False
        for key in ("db_version", "applied_level"):
            text = raw.get(key)
            if text is None:
                continue
            try:
                int(text)
            except ValueError:
                bad = True
                logger.warning(
                    "무결성 검사: device_settings[%r]=%r는 정수가 아닙니다. 손상으로 봅니다(전체 재동기화가 다시 씁니다).",
                    key, text,
                )
        return bad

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
            if _version_key(doc.version) is None:
                damaged = True
                logger.warning(
                    "무결성 검사: doc_id=%s(컬렉션 %r)의 버전 %r이(가) 형식(숫자(.숫자)*)이 아닙니다. 손상으로 봅니다.",
                    doc.doc_id, collection, doc.version,
                )
            if isinstance(doc.access_level, bool) or not isinstance(doc.access_level, int):
                damaged = True
                logger.warning(
                    "무결성 검사: doc_id=%s(컬렉션 %r)의 등급 %r이(가) 정수가 아닙니다. 손상으로 봅니다.",
                    doc.doc_id, collection, doc.access_level,
                )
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

        access_level    호출 쪽이 넘기는 등급(int). int가 아니면(None, bool 포함) TypeError. 서버 쪽 포트와 같은
                        모양이다. 단말기의 질문 처리(D-17)는 등급을 따로 읽어 넘기지 않고 current_scope_at_applied_level()을
                        쓴다(등급과 범위를 한 번에 읽는다, ISS-122). 여기서 빈 범위나 0으로 바꾸면 "문서 없음" 안내나
                        권한 하향으로 원인이 가려진다.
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
                        질문이 실패하고, 일반 동기화로는 고쳐지지 않기 때문이다. 대신 무결성
                        검사(D-28)가 이 행을 손상으로 보고해 전체 재동기화로 고친다.
                        문서 등급이 정수가 아닌 행(직접 손상)은 권한을 확인할 수 없으므로 doc_ids에서도 뺀다
                        (이것도 D-28이 손상으로 보고한다).
        doc_versions    doc_ids 문서의 버전 문자열 그대로(깨진 값 포함). C-07이 질문 버전 일치에 쓴다
                        (SearchScope.doc_ids_with_version. 깨진 버전은 어떤 질문 버전과도 일치하지 않는다).
        collection, db_version  활성 컬렉션이 없으면(한 번도 동기화하지 않음) 빈 집합, collection ''을 돌려준다.
                        db_version이 없으면 0. 비었을 때의 EmptyLocalIndex는 호출 쪽(6.3절)이 올린다.
        db_version이 정수가 아니면(직접 손상) WARNING을 한 번 남기고 0(없는 것과 같은 값)으로 본다(ISS-112). db_version은
        검색 범위(doc_ids·등급 필터)에 쓰이지 않고 로그·이력에만 남으므로, 깨진 값 하나 때문에 모든 오프라인 질문이 실패하지
        않게 한다(깨진 문서 버전·등급 행과 같은 정책). 일반 동기화로는 고쳐지지 않으므로 무결성 검사(check_integrity)가
        손상으로 보고해 전체 재동기화가 값을 다시 쓴다.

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
            db_version = self._db_version_setting(raw.get("db_version"))
            docs = (
                self._catalog.list_docs(conn, collection, LocalDocStatus.ACTIVE) if collection else []
            )
        return self._build_scope(access_level, collection, db_version, docs)

    def current_scope_at_applied_level(self) -> SearchScope | None:
        """저장된 applied_level로 검색 범위를 만든다(ISS-122). 등급과 범위를 한 번에 읽는다.

        current_scope(applied_level)를 부르려고 등급을 따로 읽으면, 두 읽기 사이에 commit_switch(D-25)가 끼어
        (이전 등급 + 새 컬렉션 문서) 같은 조합이 나올 수 있다(commit_switch는 index_lock을 잡지 않는다). 이 메서드는
        active_collection·db_version·applied_level과 문서 목록을 한 연결, 한 읽기 트랜잭션에서 읽어 모두 같은 커밋
        시점의 값이다. 돌려주는 SearchScope.access_level은 그 트랜잭션에서 읽은 applied_level이다(이력의
        access_level_at_query가 이 값이다). index_lock은 current_scope와 같이 잡지 않는다.

        applied_level부터 해석한다. 없거나(첫 동기화 전·wipe_all 뒤) 정수가 아니면(DeviceSettingsView와 같이 WARNING
        한 번 뒤 없는 것으로 본다) db_version을 보기 전에 None을 돌려준다. 호출 쪽(6.3절)이 EmptyLocalIndex로 바꾼다
        (ISS-107). 그 밖의 동작(db_version이 깨지면 WARNING 뒤 0, 활성 컬렉션이 없으면 빈 범위)은 current_scope와 같다.
        """
        with self._connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN")
            raw = self._settings.get_many(conn, ["active_collection", "db_version", "applied_level"])
            access_level = self._applied_level_setting(raw.get("applied_level"))
            if access_level is None:
                return None
            collection = raw.get("active_collection") or ""
            db_version = self._db_version_setting(raw.get("db_version"))
            docs = (
                self._catalog.list_docs(conn, collection, LocalDocStatus.ACTIVE) if collection else []
            )
        return self._build_scope(access_level, collection, db_version, docs)

    def _applied_level_setting(self, text: str | None) -> int | None:
        """저장된 applied_level 해석. 없으면 None, 정수가 아니면 WARNING(같은 값은 한 번만) 뒤 None.
        db_version과 달리 없음과 깨짐 모두 '반영된 등급 없음'이다(0으로 바꾸지 않는다)."""
        if text is None:
            return None
        try:
            return int(text)
        except ValueError:
            mark = ("device_settings", "applied_level", repr(text))
            with self._warned_lock:
                first = mark not in self._warned
                self._warned.add(mark)
            if first:
                logger.warning(
                    "device_settings['applied_level']=%r는 읽을 수 없는 값입니다. 반영된 등급이 없는 것으로 봅니다. "
                    "값을 확인해 주세요.", text,
                )
            return None

    def _build_scope(
        self, access_level: int, collection: str, db_version: int, docs: list[LocalDocument]
    ) -> SearchScope:
        """읽어 온 값으로 SearchScope를 조립한다(DB를 읽지 않는다)."""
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

    def _db_version_setting(self, text: str | None) -> int:
        """저장된 db_version 해석. 없으면 0, 정수가 아니면 WARNING(같은 값은 한 번만) 뒤 0(ISS-112).
        DeviceSettingsView·연결 모니터·동기화 계획 요청의 '없음 = 0' 규칙과 같다."""
        if text is None:
            return 0
        try:
            return int(text)
        except ValueError:
            mark = ("device_settings", "db_version", repr(text))
            with self._warned_lock:
                first = mark not in self._warned
                self._warned.add(mark)
            if first:
                logger.warning(
                    "device_settings['db_version']=%r는 읽을 수 없는 값입니다. 0으로 봅니다. 무결성 검사가 손상으로 "
                    "보고해 다음 전체 재동기화가 값을 다시 씁니다.", text,
                )
            return 0
