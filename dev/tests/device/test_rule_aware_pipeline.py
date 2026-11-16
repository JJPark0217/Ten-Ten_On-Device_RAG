"""RuleAwarePipeline·RulesVersionSetting 시험(D-21 규칙 적재). 질문 앞에서 rules_version을 읽어 규칙을 바꿔 끼우는지, 파일이 없거나 깨졌을 때
기본 규칙으로 계속 답하고 깨진 값을 조건부로 지우는지, 실제 QueryPipeline에 규칙이 반영되는지 본다. 설계: docs/D-21_규칙_적재_구현_설계.md."""
from __future__ import annotations

import inspect
import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from ondevice_rag.device.query.rule_aware_pipeline import (
    SOURCE_BUILTIN,
    SOURCE_PACKAGED,
    SOURCE_SYNCED,
    RuleAwarePipeline,
    RulesVersionSetting,
)
from ondevice_rag.device.storage.device_settings_repository import DeviceSettingsRepository
from ondevice_rag.device.sync.device_rule_store import DeviceRuleStore
from ondevice_rag.ragcore.domain.enums import RiskLevel
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline

LOG = "ondevice_rag.device.query.rule_aware_pipeline"
WORDS = ("화재", "폭발", "누수", "비밀단어")


def flat(version: int, high=("화재", "폭발"), **over) -> dict:
    data = {"version": version, "risk_keywords": {"HIGH": list(high), "MEDIUM": ["누수"]}, "synonyms": {"압력": ["PRESSURE"]},
            "equipment": {"MEP-803A": ["803A"]}, "measured_terms": ["압력"], "numeric_qualifier_groups": {"경보값": ["경보"]}}
    data.update(over)
    return data


def wrapped(data: dict) -> dict:
    return {"version": data["version"], "dictionaries": {k: v for k, v in data.items() if k != "version"}}


class FakeSetting:
    """RulesVersionSetting의 가짜: read·clear_if 호출을 기록하고, 값을 바꾸거나 실패시킬 수 있다."""

    def __init__(self, raw=None):
        self.raw, self.reads, self.clears = raw, 0, []
        self.read_error: Exception | None = None
        self.clear_error: Exception | None = None
        self.clear_wins = True            # False면 그 사이 값이 바뀐 것처럼 지우지 않는다

    def read(self):
        self.reads += 1
        if self.read_error is not None:
            raise self.read_error
        return self.raw

    def clear_if(self, raw):
        self.clears.append(raw)
        if self.clear_error is not None:
            raise self.clear_error
        if self.clear_wins and self.raw == raw:
            self.raw = None
            return True
        return False


class FakeBuild:
    def __init__(self):
        self.calls: list[dict | None] = []
        self.fail_for: set = set()        # 이 규칙 버전(또는 None=내장)으로 만들 때 예외
        self.fail_always = False

    def __call__(self, bundle):
        self.calls.append(bundle)
        key = None if bundle is None else bundle["version"]
        if self.fail_always or key in self.fail_for:
            raise RuntimeError(f"build 실패 {key}")
        return SimpleNamespace(tag=key, run=lambda question, scope, resource, _k=key: (_k, question))

    @property
    def versions(self):
        return [None if b is None else b["version"] for b in self.calls]


@pytest.fixture
def rules_dir(tmp_path) -> Path:
    path = tmp_path / "rules"
    path.mkdir()
    return path


@pytest.fixture
def packaged(tmp_path) -> Path:
    path = tmp_path / "packaged_v1.json"
    path.write_text(json.dumps(flat(1, high=("기본단어",)), ensure_ascii=False), encoding="utf-8")
    return path


def deploy(rules_dir: Path, data: dict) -> None:
    (rules_dir / f"{data['version']}.json").write_text(json.dumps(wrapped(data), ensure_ascii=False), encoding="utf-8")


def make(rules_dir, packaged_path, raw=None):
    setting, build = FakeSetting(raw), FakeBuild()
    store = DeviceRuleStore(rules_dir, packaged_path=packaged_path)
    return RuleAwarePipeline(build, store, setting), setting, build


def ask(pipeline):
    return pipeline.run("질문", None, None)


# ---- 규칙 고르기
def test_no_synced_rules_uses_the_packaged_file(rules_dir, packaged):
    pipeline, _, build = make(rules_dir, packaged)
    assert (pipeline.current_source, pipeline.current_version) == (SOURCE_PACKAGED, None)
    assert build.calls == [flat(1, high=("기본단어",))] and ask(pipeline) == (1, "질문")


def test_no_synced_rules_and_no_packaged_file_uses_builtin_with_a_warning(rules_dir, tmp_path, caplog):
    with caplog.at_level(logging.INFO, logger=LOG):
        pipeline, _, build = make(rules_dir, tmp_path / "없음.json")
    assert (pipeline.current_source, pipeline.current_version) == (SOURCE_BUILTIN, None)
    assert build.calls == [None]
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_synced_rules_are_passed_as_the_flat_dict(rules_dir, packaged):
    deploy(rules_dir, flat(3))
    pipeline, _, build = make(rules_dir, packaged, "3")
    assert (pipeline.current_source, pipeline.current_version) == (SOURCE_SYNCED, 3)
    assert build.calls == [flat(3)]                       # {**dictionaries, "version": 3}
    assert ask(pipeline) == (3, "질문")


def test_a_new_rules_version_is_applied_from_the_next_question(rules_dir, packaged):
    deploy(rules_dir, flat(3))
    deploy(rules_dir, flat(4, high=("새단어",)))
    pipeline, setting, build = make(rules_dir, packaged, "3")
    assert ask(pipeline) == (3, "질문")
    setting.raw = "4"                                     # 동기화가 전환을 커밋함
    assert ask(pipeline) == (4, "질문") and pipeline.current_version == 4
    assert ask(pipeline) == (4, "질문")
    assert build.versions == [3, 4]                       # 값당 한 번만 만든다
    assert setting.reads == 4                             # 만들 때 1 + 질문마다 1


def test_an_unchanged_value_never_rebuilds(rules_dir, packaged):
    deploy(rules_dir, flat(3))
    pipeline, setting, build = make(rules_dir, packaged, "3")
    for _ in range(5):
        ask(pipeline)
    assert build.versions == [3] and setting.reads == 6


# ---- 실패와 복구
@pytest.mark.parametrize("how", ["missing", "invalid"])
def test_an_unusable_file_falls_back_and_clears_the_value_once(rules_dir, packaged, caplog, how):
    if how == "invalid":
        (rules_dir / "3.json").write_text('{"version":3,"dictionaries":{"risk_keywords":{"HIGH":[""]', encoding="utf-8")
    with caplog.at_level(logging.INFO, logger=LOG):
        pipeline, setting, build = make(rules_dir, packaged, "3")
        for _ in range(3):
            assert ask(pipeline) == (1, "질문")           # 기본 규칙으로 계속 답한다
    assert setting.clears == ["3"] and setting.raw is None
    assert build.versions == [1]                          # 지운 뒤 값(None)으로 다시 만들지 않는다
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 2 and not any(w in r.getMessage() for r in caplog.records for w in WORDS)


def test_an_oserror_is_not_repaired(rules_dir, packaged, caplog):
    (rules_dir / "3.json").mkdir()                        # 읽기가 FileNotFoundError가 아닌 OSError
    with caplog.at_level(logging.WARNING, logger=LOG):
        pipeline, setting, build = make(rules_dir, packaged, "3")
        for _ in range(3):
            assert ask(pipeline) == (1, "질문")
    assert setting.clears == [] and setting.raw == "3"
    assert build.versions == [1]                          # 같은 값에서 질문마다 다시 시도하지 않는다
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 1


@pytest.mark.parametrize("raw", [" 3", "abc", "0", "007", "+3", str(2**63)])
def test_a_broken_value_is_cleared_and_packaged_rules_are_used(rules_dir, packaged, raw):
    pipeline, setting, build = make(rules_dir, packaged, raw)
    assert setting.clears == [raw] and setting.raw is None
    assert pipeline.current_source == SOURCE_PACKAGED and build.versions == [1]


def test_the_clear_is_skipped_when_the_value_changed_in_between(rules_dir, packaged):
    setting = FakeSetting("3")
    setting.clear_wins = False                            # 읽은 뒤 동기화가 다른 값을 커밋한 것처럼
    build = FakeBuild()
    pipeline = RuleAwarePipeline(build, DeviceRuleStore(rules_dir, packaged_path=packaged), setting)
    assert setting.clears == ["3"] and setting.raw == "3"
    for _ in range(3):
        ask(pipeline)
    assert build.versions == [1]                          # 같은 값에서는 다시 시도하지 않는다
    deploy(rules_dir, flat(4))
    setting.raw = "4"
    assert ask(pipeline) == (4, "질문") and build.versions == [1, 4]


def test_a_failing_clear_does_not_break_questions(rules_dir, packaged, caplog):
    setting = FakeSetting("3")
    setting.clear_error = RuntimeError("database is locked")
    with caplog.at_level(logging.WARNING, logger=LOG):
        pipeline = RuleAwarePipeline(FakeBuild(), DeviceRuleStore(rules_dir, packaged_path=packaged), setting)
    assert ask(pipeline) == (1, "질문") and setting.raw == "3"


def test_a_new_value_after_a_failure_is_tried_again(rules_dir, packaged):
    pipeline, setting, build = make(rules_dir, packaged, "3")       # 3.json 없음 → 지움
    deploy(rules_dir, flat(5))
    setting.raw = "5"
    assert ask(pipeline) == (5, "질문") and pipeline.current_source == SOURCE_SYNCED


# ---- build 예외 계약
def test_a_failing_synced_build_falls_back_to_packaged_without_clearing(rules_dir, packaged):
    deploy(rules_dir, flat(3))
    setting, build = FakeSetting("3"), FakeBuild()
    build.fail_for = {3}
    pipeline = RuleAwarePipeline(build, DeviceRuleStore(rules_dir, packaged_path=packaged), setting)
    assert pipeline.current_source == SOURCE_PACKAGED and ask(pipeline) == (1, "질문")
    assert setting.clears == []                           # 파일 문제가 아니라 조립 결함이라 값은 그대로


def test_construction_fails_loudly_when_even_the_builtin_cannot_be_built(rules_dir, tmp_path):
    setting, build = FakeSetting(None), FakeBuild()
    build.fail_always = True
    with pytest.raises(RuntimeError, match="build 실패"):
        RuleAwarePipeline(build, DeviceRuleStore(rules_dir, packaged_path=tmp_path / "없음.json"), setting)


def test_a_failing_reload_keeps_the_previous_pipeline(rules_dir, packaged, caplog):
    deploy(rules_dir, flat(3))
    deploy(rules_dir, flat(4))
    pipeline, setting, build = make(rules_dir, packaged, "3")
    build.fail_always = True
    setting.raw = "4"
    with caplog.at_level(logging.WARNING, logger=LOG):
        for _ in range(3):
            assert ask(pipeline) == (3, "질문")           # 직전 정상 파이프라인을 유지한다
    assert pipeline.current_version == 3
    assert len([c for c in build.calls if c is None]) == 1   # 4로의 시도는 한 번(내장까지 내려가 실패)


# ---- 설정 읽기 실패
def test_a_failing_read_at_construction_starts_without_synced_rules_and_reads_again(rules_dir, packaged):
    deploy(rules_dir, flat(3))
    setting, build = FakeSetting("3"), FakeBuild()
    setting.read_error = RuntimeError("database is locked")
    pipeline = RuleAwarePipeline(build, DeviceRuleStore(rules_dir, packaged_path=packaged), setting)
    assert pipeline.current_source == SOURCE_PACKAGED
    setting.read_error = None
    assert ask(pipeline) == (3, "질문") and pipeline.current_source == SOURCE_SYNCED


def test_a_failing_read_during_a_question_keeps_the_current_rules(rules_dir, packaged):
    deploy(rules_dir, flat(3))
    pipeline, setting, build = make(rules_dir, packaged, "3")
    setting.read_error = RuntimeError("database is locked")
    for _ in range(3):
        assert ask(pipeline) == (3, "질문")
    assert build.versions == [3]


# ---- 동시성·로그
def test_concurrent_questions_build_once_per_value(rules_dir, packaged):
    deploy(rules_dir, flat(3))
    deploy(rules_dir, flat(4))
    pipeline, setting, build = make(rules_dir, packaged, "3")
    setting.raw = "4"
    barrier, results = threading.Barrier(8), []

    def worker():
        barrier.wait()
        results.append(ask(pipeline))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert results == [(4, "질문")] * 8 and build.versions == [3, 4]


def test_logs_never_contain_dictionary_words(rules_dir, packaged, caplog):
    deploy(rules_dir, flat(3, high=("비밀단어", "화재")))
    (rules_dir / "4.json").write_text('{"version":4,"dictionaries":{"risk_keywords":{"HIGH":["비밀단어",""]', encoding="utf-8")
    with caplog.at_level(logging.DEBUG, logger=LOG):
        pipeline, setting, _ = make(rules_dir, packaged, "3")
        setting.raw = "4"
        ask(pipeline)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert "규칙 적재" in text and not any(w in text for w in WORDS)
    assert any(r.levelno == logging.INFO and "synced v3" in r.getMessage() for r in caplog.records)


# ---- RulesVersionSetting(실제 단말기 DB)
@pytest.fixture
def setting_db(connect):
    repo = DeviceSettingsRepository()

    def put(raw):
        with connect() as conn:
            repo.set(conn, "rules_version", raw)

    return RulesVersionSetting(connect, repo), put, connect


def test_read_returns_the_raw_text(setting_db):
    setting, put, _ = setting_db
    assert setting.read() is None
    put(" 3")
    assert setting.read() == " 3"
    put(4)                                                # 동기화가 정수를 쓰면 10진 문자열로 저장된다
    assert setting.read() == "4"


def test_clear_if_deletes_only_a_matching_value(setting_db):
    setting, put, connect = setting_db
    assert setting.clear_if(None) is False and setting.clear_if("3") is False
    put("3")
    assert setting.clear_if("4") is False and setting.read() == "3"      # 그 사이 값이 바뀐 경우
    assert setting.clear_if("3") is True and setting.read() is None
    assert setting.clear_if("3") is False


def test_clear_if_leaves_other_settings_alone(setting_db):
    setting, put, connect = setting_db
    repo = DeviceSettingsRepository()
    with connect() as conn:
        repo.set_many(conn, {"rules_version": "3", "db_version": 9, "applied_level": 2})
    assert setting.clear_if("3") is True
    with connect() as conn:
        assert repo.get_many(conn, ["db_version", "applied_level", "rules_version"]) == {"db_version": "9", "applied_level": "2"}


def test_a_value_committed_during_the_repair_survives(rules_dir, packaged, setting_db):
    # 깨진 3을 읽은 직후 동기화가 정상 4를 커밋하면 조건부 삭제가 4를 지우지 않는다
    setting, put, _ = setting_db
    put("3")
    seen = {}
    real_clear = setting.clear_if

    def clear_after_commit(raw):
        put("4")                                          # 읽은 뒤·지우기 전에 커밋
        seen["result"] = real_clear(raw)
        return seen["result"]

    setting.clear_if = clear_after_commit                 # type: ignore[method-assign]
    pipeline = RuleAwarePipeline(FakeBuild(), DeviceRuleStore(rules_dir, packaged_path=packaged), setting)
    assert seen["result"] is False and setting.read() == "4"
    deploy(rules_dir, flat(4))
    assert ask(pipeline) == (4, "질문") and pipeline.current_source == SOURCE_SYNCED


# ---- 실제 QueryPipeline 연결
def _real_build(built):
    def build(bundle):
        pipeline = QueryPipeline(embedder=object(), vector_store=object(), engine=object(), log_writer=SimpleNamespace(),
                                 rule_bundle=bundle)
        built.append(pipeline)
        return SimpleNamespace(run=lambda q, s, r, _p=pipeline: _p)
    return build


def test_loaded_keywords_really_drive_the_risk_level_and_changes_apply_next_question(rules_dir, packaged):
    deploy(rules_dir, flat(3, high=("사전에만있는단어",)))
    deploy(rules_dir, flat(4, high=("다른단어",)))
    setting, built = FakeSetting("3"), []
    pipeline = RuleAwarePipeline(_real_build(built), DeviceRuleStore(rules_dir, packaged_path=packaged), setting)
    first = ask(pipeline)
    assert first.risk_assessor.keyword_rule.match_level("사전에만있는단어 점검") is RiskLevel.HIGH
    assert first.risk_assessor.keyword_rule.match_level("다른단어 점검") is RiskLevel.LOW
    setting.raw = "4"
    second = ask(pipeline)
    assert second is not first
    assert second.risk_assessor.keyword_rule.match_level("다른단어 점검") is RiskLevel.HIGH
    assert second.risk_assessor.keyword_rule.match_level("사전에만있는단어 점검") is RiskLevel.LOW


def test_a_blank_keyword_file_never_reaches_the_pipeline(rules_dir, packaged):
    # 검증이 없었다면 빈 키워드 하나가 모든 질문을 HIGH로 만든다. 지금은 거절되어 기본 규칙을 쓴다
    (rules_dir / "3.json").write_text(json.dumps(wrapped(flat(3, high=("",))), ensure_ascii=False), encoding="utf-8")
    setting, built = FakeSetting("3"), []
    pipeline = RuleAwarePipeline(_real_build(built), DeviceRuleStore(rules_dir, packaged_path=packaged), setting)
    rule = ask(pipeline).risk_assessor.keyword_rule
    assert rule.match_level("오늘 점심 뭐지") is RiskLevel.LOW and rule.match_level("기본단어") is RiskLevel.HIGH
    assert pipeline.current_source == SOURCE_PACKAGED


# ---- 변이 시험으로 보강
@pytest.mark.parametrize("how", ["missing", "invalid"])
def test_a_packaged_fallback_reports_no_version(rules_dir, packaged, how):
    if how == "invalid":
        (rules_dir / "3.json").write_text("{", encoding="utf-8")
    pipeline, _, _ = make(rules_dir, packaged, "3")
    assert (pipeline.current_source, pipeline.current_version) == (SOURCE_PACKAGED, None)


@pytest.mark.parametrize("error", [PermissionError("denied"), None])
@pytest.mark.parametrize("synced", [False, True])
def test_an_unusable_packaged_file_falls_back_to_builtin(rules_dir, packaged, caplog, error, synced):
    from ondevice_rag.device.sync.device_rule_store import RuleFileInvalid
    if synced:
        deploy(rules_dir, flat(3))
        (rules_dir / "3.json").unlink()                  # 동기화 규칙도 못 쓰게 한다
    setting, build = FakeSetting("3" if synced else None), FakeBuild()
    store = DeviceRuleStore(rules_dir, packaged_path=packaged)
    failure = error or RuleFileInvalid(f"깨짐")

    def broken():
        raise failure
    store.load_packaged = broken
    with caplog.at_level(logging.INFO, logger=LOG):
        pipeline = RuleAwarePipeline(build, store, setting)
    assert pipeline.current_source == SOURCE_BUILTIN and build.calls == [None]
    assert ask(pipeline) == (None, "질문")



# ---- 선택 인자 전달: DeviceQueryCoordinator가 run의 서명을 보고 넘기는 값(운용 모드·전환 여부·질문 시각·진행 단계·취소 확인)
RUN_ARGS = ("operating_mode", "switched_to_offline", "asked_at", "on_stage", "cancel_requested")


class RecordingBuild:
    """run이 받은 위치·키워드 인자를 그대로 적어 두는 파이프라인을 만든다."""

    def __init__(self):
        self.received: list[tuple] = []

    def __call__(self, bundle):
        key = None if bundle is None else bundle["version"]

        def run(*args, **kwargs):
            self.received.append((key, args, kwargs))
            return key
        return SimpleNamespace(run=run)


def _sent():
    return {"operating_mode": "OFFLINE", "switched_to_offline": True, "asked_at": object(),
            "on_stage": lambda stage: None, "cancel_requested": lambda: False}


def test_keyword_arguments_reach_the_inner_run_unchanged(rules_dir, packaged):
    # 포장이 받지 않으면 단말기에서 처리한 질문이 로그에 INTERNAL·전환 아님으로 남고 진행 단계·취소 확인이 끊긴다
    build, sent = RecordingBuild(), _sent()
    pipeline = RuleAwarePipeline(build, DeviceRuleStore(rules_dir, packaged_path=packaged), FakeSetting())
    assert pipeline.run("질문", "범위", "자원", **sent) == 1
    (key, args, kwargs), = build.received
    assert (key, args) == (1, ("질문", "범위", "자원"))
    assert set(kwargs) == set(RUN_ARGS) and all(kwargs[name] is sent[name] for name in RUN_ARGS)


def test_without_keyword_arguments_the_inner_run_gets_only_the_three_positionals(rules_dir, packaged):
    build = RecordingBuild()
    pipeline = RuleAwarePipeline(build, DeviceRuleStore(rules_dir, packaged_path=packaged), FakeSetting())
    pipeline.run("질문", "범위", "자원")
    assert build.received == [(1, ("질문", "범위", "자원"), {})]


def test_keyword_arguments_go_to_the_pipeline_built_for_the_new_rules(rules_dir, packaged):
    deploy(rules_dir, flat(3))
    build, setting, sent = RecordingBuild(), FakeSetting(), _sent()
    pipeline = RuleAwarePipeline(build, DeviceRuleStore(rules_dir, packaged_path=packaged), setting)
    pipeline.run("첫 질문", None, None, **sent)
    setting.raw = "3"
    pipeline.run("둘째 질문", None, None, **sent)
    assert [(key, args[0]) for key, args, _ in build.received] == [(1, "첫 질문"), (3, "둘째 질문")]
    assert all(kwargs[name] is sent[name] for _, _, kwargs in build.received for name in RUN_ARGS)


def test_a_name_the_inner_run_does_not_take_is_not_hidden(rules_dir, packaged):
    # 포장이 인자를 걸러 버리면 조립이 어긋난 것을 아무도 모른다. 안쪽 run의 TypeError가 그대로 올라와야 한다
    pipeline, _, _ = make(rules_dir, packaged)             # FakeBuild의 run은 세 자리만 받는다
    with pytest.raises(TypeError):
        pipeline.run("질문", None, None, operating_mode="OFFLINE")


def test_run_signature_lets_the_coordinator_pass_every_optional_argument(rules_dir, packaged):
    # coordinator는 run이 **kwargs를 받으면 선택 인자를 모두 넘기고, 앞의 세 자리에 놓인 이름은 넘기지 않는다
    pipeline, _, _ = make(rules_dir, packaged)
    params = list(inspect.signature(pipeline.run).parameters.values())
    assert [p.name for p in params[:3]] == ["question", "scope", "resource"]
    assert [p.kind for p in params[3:]] == [inspect.Parameter.VAR_KEYWORD]
    # 그렇게 넘어온 값을 실제 QueryPipeline.run이 모두 받는다(이름이 바뀌면 이 시험이 알려 준다)
    inspect.signature(QueryPipeline.run).bind(object(), "질문", None, None, **dict.fromkeys(RUN_ARGS))


def test_the_real_pipeline_logs_a_switched_question_as_offline_through_the_wrapper(rules_dir, packaged):
    # 실제 QueryPipeline을 포장해 끝까지 본다. 포장이 인자를 버리면 run의 기본값(INTERNAL·서버 처리·전환 아님)으로 로그가 남는다
    from datetime import datetime, timezone

    from ondevice_rag.ragcore.domain.enums import OperatingMode, ProcessedBy
    logged, stages = [], []

    def build(bundle):          # 임베더가 가짜라 embed 단계에서 실패하지만, 그 실패도 처리 로그 한 줄로 남는다
        return QueryPipeline(embedder=object(), vector_store=object(), engine=object(),
                             log_writer=SimpleNamespace(write=logged.append), rule_bundle=bundle)
    pipeline = RuleAwarePipeline(build, DeviceRuleStore(rules_dir, packaged_path=packaged), FakeSetting())
    scope = SimpleNamespace(access_level=1, db_version=7, collection="chunks_x", doc_ids=frozenset({1}))
    asked_at = datetime(2026, 11, 16, 9, 0, tzinfo=timezone.utc)
    result = pipeline.run("질문", scope, None, operating_mode=OperatingMode.OFFLINE, switched_to_offline=True,
                          asked_at=asked_at, on_stage=stages.append, cancel_requested=lambda: False)
    ctx, = logged
    assert (ctx.operating_mode, ctx.switched_to_offline, ctx.asked_at) == (OperatingMode.OFFLINE, True, asked_at)
    assert (result.operating_mode, result.processed_by) == (OperatingMode.OFFLINE, ProcessedBy.DEVICE)
    assert result.query_id.startswith("dev-") and stages[:1] == ["analyze"]
