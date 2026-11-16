"""질문 앞에서 동기화로 받은 규칙의 버전이 바뀌었는지 확인해 질의 파이프라인의 규칙을 바꿔 끼우는 포장 (D-21 규칙 적재).
설계: docs/D-21_규칙_적재_구현_설계.md.

DeviceQueryCoordinator가 쓰는 파이프라인(run(question, scope, resource, **선택 인자))을 그대로 만족한다. 선택 인자는 안쪽
파이프라인에 그대로 넘긴다. 규칙을 고르는 우선순위:
    ① device_settings.rules_version이 정상이고 그 파일(rules/<버전>.json)이 정상 → 동기화로 받은 규칙(source "synced")
    ② 그 밖(없음·깨짐·파일 없음·검증 실패) → 같이 설치된 기본 규칙 파일(rules/v1.json, "packaged")
    ③ 그것도 없거나 깨졌으면 build(None) = QueryPipeline의 내장 기본 키워드("builtin", warning)
질문과 시작은 규칙 오류로 멈추지 않는다. 같은 rules_version 값에서 한 번 실패하면 그 값을 기억해 질문마다 다시 읽거나 경고하지 않고, 값이 바뀌면(새 동기화) 다시 시도한다.
규칙이 바뀌어도 진행 중이던 질문은 옛 규칙으로 끝난다(다음 질문부터 새 규칙). 로그에는 사전 내용이 없다.

복구: rules_version이 정상인데 파일이 없거나 깨졌으면(서버는 같은 버전의 규칙을 다시 주지 않는다) 읽은 값과 같을 때만 rules_version을 지운다
(clear_if). 다음 계획 요청이 rules_version=None을 실어 서버가 규칙을 다시 준다. 동기화를 깨우지는 않는다(트리거는 백오프·가드에서 조용히 사라진다):
다음 동기화가 돌 때(서버 DB 버전이 오를 때, '지금 동기화') 복구된다. 그동안은 ②·③을 쓴다. OSError(권한·입출력)는 일시적일 수 있어 지우지 않는다.
"""
from __future__ import annotations

import logging
import sqlite3
import threading
from collections.abc import Callable
from contextlib import AbstractContextManager
from typing import Any

from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.sync.device_rule_store import DeviceRuleStore, RuleFileInvalid, RuleFileMissing
from ondevice_rag.ragcore.domain.versions import parse_rules_version

logger = logging.getLogger(__name__)

RULES_VERSION_KEY = "rules_version"
SOURCE_SYNCED, SOURCE_PACKAGED, SOURCE_BUILTIN = "synced", "packaged", "builtin"


class _Unset:
    def __repr__(self) -> str:
        return "<unset>"


_UNSET = _Unset()


class RulesVersionSetting:
    """device_settings.rules_version의 읽기와 조건부 지우기. 호출마다 짧은 연결을 쓰고 index_lock을 잡지 않는다
    (전환 커밋 중에도 질문이 막히지 않는다)."""

    def __init__(self, connect: Callable[[], AbstractContextManager[sqlite3.Connection]],
                 repository: DeviceSettingsRepository | None = None) -> None:
        self._connect = connect
        self._repository = repository or DeviceSettingsRepository()

    def read(self) -> str | None:
        """값의 원문. 없으면 None. 읽기가 실패하면(DB 잠금 등) 예외를 그대로 올린다."""
        with self._connect() as conn:
            return self._repository.get(conn, RULES_VERSION_KEY)

    def clear_if(self, raw: str | None) -> bool:
        """현재 값이 raw와 같을 때만 지운다. 지웠으면 True. 그 사이 동기화가 정상 값을 커밋했으면 지우지 않는다(False)."""
        if raw is None:
            return False
        with self._connect() as conn:
            deleted = conn.execute("DELETE FROM device_settings WHERE key = ? AND value = ?",
                                   (RULES_VERSION_KEY, raw)).rowcount
        return deleted > 0


class RuleAwarePipeline:
    def __init__(self, build: Callable[[dict | None], Any], store: DeviceRuleStore,
                 version_setting: RulesVersionSetting) -> None:
        """build(rule_bundle)는 규칙을 넣어 파이프라인을 만든다(None이면 QueryPipeline의 내장 기본 키워드).
        처음 만들 때 모든 후보가 실패하면 마지막 build(None)의 예외를 그대로 올린다(조립 결함)."""
        self._build = build
        self._store = store
        self._setting = version_setting
        self._lock = threading.Lock()
        self._pipeline: Any = None
        self._attempted: Any = _UNSET
        self._source = SOURCE_BUILTIN
        self._version: int | None = None
        read_failed = False
        try:
            raw = self._setting.read()
        except Exception:
            logger.warning("규칙 버전을 읽지 못해 이번에는 동기화 규칙 없이 시작합니다. 다음 질문에서 다시 읽습니다", exc_info=True)
            raw, read_failed = None, True
        self._reload(raw, initial=True)
        if read_failed:
            self._attempted = _UNSET      # 다음 run()이 설정을 다시 읽는다

    @property
    def current_source(self) -> str:
        return self._source

    @property
    def current_version(self) -> int | None:
        return self._version

    def run(self, question: str, scope: Any, resource: Any, **kwargs: Any) -> Any:
        """지금 규칙의 파이프라인으로 질문을 처리한다. 키워드 인자는 고르거나 바꾸지 않고 안쪽 run에 그대로 넘긴다.

        DeviceQueryCoordinator는 run의 서명을 보고 선택 인자(operating_mode·switched_to_offline·asked_at·on_stage·
        cancel_requested)를 넘길지 정한다. 이 포장이 받지 않으면 그 값이 조용히 버려져, 단말기에서 처리한 질문이 처리 로그에
        INTERNAL·전환 아님으로 남고(4.10절, M11) 진행 단계 표시와 단계 사이 취소가 끊긴다. 안쪽 run이 받지 않는 이름이면
        TypeError가 그대로 올라온다(조립 결함을 숨기지 않는다)."""
        pipeline = self._current_pipeline()
        return pipeline.run(question, scope, resource, **kwargs)

    # ------------------------------------------------------------ 내부

    def _current_pipeline(self) -> Any:
        try:
            raw = self._setting.read()
        except Exception:      # 설정 읽기 때문에 질문이 실패하지 않는다: 바뀌지 않았다고 보고 지금 규칙을 쓴다
            logger.debug("규칙 버전을 읽지 못해 현재 규칙을 그대로 씁니다", exc_info=True)
            with self._lock:
                return self._pipeline
        with self._lock:
            if raw != self._attempted:
                self._reload(raw, initial=False)
            return self._pipeline

    def _reload(self, raw: str | None, *, initial: bool) -> None:
        """raw(rules_version 원문)에 맞는 규칙으로 파이프라인을 다시 만든다. 락 안에서 부른다."""
        candidates: list[tuple[str, dict | None, int | None]] = []
        version = parse_rules_version(raw)
        repair = False
        if raw is not None:
            if version is None:
                logger.warning("device_settings.rules_version이 규칙 버전 형식이 아닙니다")
                repair = True
            else:
                try:
                    candidates.append((SOURCE_SYNCED, self._store.load(version), version))
                except (RuleFileMissing, RuleFileInvalid) as error:
                    logger.warning("동기화로 받은 규칙 v%d을(를) 쓸 수 없습니다: %s", version, error)
                    repair = True
                except OSError as error:      # 일시적일 수 있어 지우지 않는다
                    logger.warning("동기화로 받은 규칙 v%d을(를) 읽지 못했습니다: %s", version, error)
        try:
            packaged = self._store.load_packaged()
        except RuleFileInvalid as error:
            logger.warning("기본 규칙 파일을 쓸 수 없습니다: %s", error)
            packaged = None
        except OSError as error:
            logger.warning("기본 규칙 파일을 읽지 못했습니다: %s", error)
            packaged = None
        if packaged is not None:
            candidates.append((SOURCE_PACKAGED, packaged, None))
        candidates.append((SOURCE_BUILTIN, None, None))

        pipeline = None
        chosen: tuple[str, dict | None, int | None] | None = None
        last_error: Exception | None = None
        for candidate in candidates:
            try:
                pipeline = self._build(candidate[1])
            except Exception as error:      # build(bundle)이 실패하면 다음 후보로 내려간다
                last_error = error
                logger.warning("규칙(%s)으로 질의 파이프라인을 만들지 못했습니다: %s", candidate[0], error)
                continue
            chosen = candidate
            break
        self._attempted = raw
        if chosen is None:
            if initial:
                assert last_error is not None
                raise last_error           # 내장 기본값으로도 만들지 못했다: 조립 결함
            logger.warning("새 규칙으로 질의 파이프라인을 만들지 못해 지금 규칙을 계속 씁니다")
            return
        self._pipeline = pipeline
        self._source, self._version = chosen[0], chosen[2]
        self._log_adopted(chosen)
        if repair and self._clear(raw):
            self._attempted = None      # 지운 뒤의 값. 다른 값이 들어와 있으면 다음 질문의 read()가 다시 적재한다

    def _clear(self, raw: str | None) -> bool:
        try:
            cleared = self._setting.clear_if(raw)
        except Exception:
            logger.warning("깨진 rules_version을 지우지 못했습니다. 다음 동기화가 값을 바꾸면 다시 적재합니다", exc_info=True)
            return False
        if cleared:
            logger.warning("쓸 수 없는 rules_version을 지웠습니다. 다음 동기화가 규칙을 다시 받습니다")
        return cleared

    def _log_adopted(self, chosen: tuple[str, dict | None, int | None]) -> None:
        source, bundle, version = chosen
        if bundle is None:
            logger.warning("내장 기본 키워드로 위험도를 판정합니다(동기화 규칙·기본 규칙 파일 없음)")
            return
        risk = bundle.get("risk_keywords", {})
        label = f"v{version}" if version is not None else "기본 파일"
        logger.info("규칙 적재: 출처 %s %s, 위험 키워드 HIGH %d·MEDIUM %d", source, label,
                    len(risk.get("HIGH", [])), len(risk.get("MEDIUM", [])))
