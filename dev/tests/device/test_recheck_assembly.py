"""V-16: answer_check.device=RECHECK 조립(DeviceConfig·DefaultDeviceCore·QueryPipeline 연결) 시험."""
from __future__ import annotations

import dataclasses
import json

import pytest

from ondevice_rag.device import main as m
from ondevice_rag.device.main import (
    CoreParts,
    DefaultDeviceCore,
    DeviceConfig,
    DeviceConfigError,
    MissingComponent,
)
from ondevice_rag.device.query.query_progress import QueryProgress
from ondevice_rag.device.verification.offline_answer_rechecker import OfflineAnswerRechecker
from ondevice_rag.device.verification.recheck_config import RecheckConfig
from ondevice_rag.ragcore.adapters.llama_cpp_engine import LlamaCppEngine
from ondevice_rag.ragcore.generation.answer_generator import AnswerGenerator
from ondevice_rag.ragcore.verification.answer_agreement_judge import AnswerAgreementJudge


class Engine:
    model_id = "test-llm"
    supports_logprobs = True


class Embedder:
    model_id = "e5"


def _mapping(tmp_path, *, check="RECHECK", **extra):
    base = {"device": {"server_url": "http://s"}, "models": {"device_llm": "q", "embedding": "e"},
            "answer_check": {"device": check}}
    base.update(extra)   # device를 넘기면 통째로 바뀐다
    return DeviceConfig.from_mapping(base, base_dir=tmp_path)


def _checker(cfg, *, engine=None, embedder=None, progress=None):
    return DefaultDeviceCore().answer_checker(cfg, engine or Engine(), embedder=embedder or Embedder(),
                                              progress=progress)


# ---------------------------------------------------------------- 설정

def test_recheck_config_is_read_only_for_recheck(tmp_path):
    cfg = _mapping(tmp_path, recheck={"answer_confidence_min": 0.5, "seeds": [3, 4]})
    assert cfg.recheck == RecheckConfig(answer_confidence_min=0.5, seeds=(3, 4))
    assert _mapping(tmp_path).recheck == RecheckConfig()   # recheck 섹션이 없으면 설계서 초기값


def test_bad_recheck_stops_start_with_device_config_error(tmp_path):
    with pytest.raises(DeviceConfigError, match="weights"):
        _mapping(tmp_path, recheck={"weights": [0.5, 0.5, 0.5]})


def test_bad_recheck_is_ignored_when_check_is_none(tmp_path):
    cfg = _mapping(tmp_path, check="NONE", recheck={"weights": "깨짐", "알수없음": 1})
    assert cfg.recheck is None and cfg.answer_check == "NONE"


# ---------------------------------------------------------------- 검증기 조립

def test_real_llama_engine_class_declares_logprob_support():
    assert LlamaCppEngine.supports_logprobs is True


@pytest.mark.parametrize("engine", [object(), type("E", (), {"supports_logprobs": False})(),
                                    type("E", (), {"supports_logprobs": "yes"})(), None])
def test_recheck_refused_when_engine_cannot_give_logprobs(tmp_path, engine):
    with pytest.raises(MissingComponent, match="로그확률"):
        DefaultDeviceCore().answer_checker(_mapping(tmp_path), engine, embedder=Embedder())


def test_recheck_refused_without_embedder(tmp_path):
    with pytest.raises(MissingComponent, match="임베딩"):
        DefaultDeviceCore().answer_checker(_mapping(tmp_path), Engine(), embedder=None)


def test_none_mode_does_not_read_engine_capability(tmp_path):
    checker = DefaultDeviceCore().answer_checker(_mapping(tmp_path, check="NONE"), object())
    assert type(checker).__name__ == "PassThroughAnswerChecker" and not hasattr(checker, "with_rules")


def test_recheck_checker_wiring(tmp_path):
    progress = QueryProgress()
    engine = Engine()
    cfg = _mapping(tmp_path, recheck={"seeds": [5, 6], "temperature": 0.9},
                   mode={"k": {"NORMAL": 4}, "max_tokens": {"NORMAL": 100}},
                   agreement={"numeric_tolerance": 0.05, "step_order_min": 0.7, "semantic_min": 0.9})
    checker = _checker(cfg, engine=engine, embedder=(embedder := Embedder()), progress=progress)
    assert isinstance(checker, OfflineAnswerRechecker)
    assert checker.engine is engine and checker.progress is progress
    assert checker.config == RecheckConfig(temperature=0.9, seeds=(5, 6))
    generator = checker.regenerator
    assert isinstance(generator, AnswerGenerator) and generator.want_logprobs is True
    assert generator.k_by_mode["NORMAL"] == 4 and generator.tokens_by_mode["NORMAL"] == 100
    judge = checker._judge
    assert isinstance(judge, AnswerAgreementJudge) and judge.embedder is embedder
    assert (judge.numeric_tolerance, judge.step_order_min, judge.semantic_min) == (0.05, 0.7, 0.9)


def test_with_rules_rebuilds_scorer_and_judge_with_the_rule_dictionaries(tmp_path):
    checker = _checker(_mapping(tmp_path))
    bundle = {"equipment": {"펌프A": ["P-A"]}, "measured_terms": ["압력"], "numeric_qualifier_groups": None}
    bound = checker.with_rules(bundle)
    assert bound is not checker and bound.rule_bundle == bundle
    assert bound.regenerator is checker.regenerator          # 생성기는 하나를 함께 쓴다
    assert bound.scorer is not checker.scorer                 # 근거 일치율 검사기도 규칙으로 다시 만든다
    assert bound._judge is not checker._judge
    assert bound._judge.extractor is not checker._judge.extractor
    assert bound.with_rules(None).rule_bundle is None




def test_recheck_checker_shares_grounding_checker_for_numeric_contradictions(tmp_path):
    """점수기의 근거 일치율 검사기가 수치 모순 검사에도 쓰이고, 규칙을 바꾼 검사기도 새 규칙의 검사기를 쓴다(PR #90 리뷰 1번)."""
    checker = _checker(_mapping(tmp_path))
    assert checker.contradiction_checker is not None
    assert checker.contradiction_checker is checker.scorer._grounding
    bound = checker.with_rules({"equipment": {}, "measured_terms": ["압력"], "numeric_qualifier_groups": None})
    assert bound.contradiction_checker is bound.scorer._grounding
    assert bound.contradiction_checker is not checker.contradiction_checker
# ---------------------------------------------------------------- 파이프라인 연결

class _Store:
    def search_similar(self, vector, k, where, collection=None):
        return []


def _parts(cfg, checker, *, connect=None, generator=None):
    return CoreParts(cfg, Engine(), Embedder(), _Store(), checker, None, connect=connect, answer_generator=generator)


def test_pipeline_receives_the_shared_generator_without_rule_awareness(tmp_path):
    cfg = _mapping(tmp_path)
    checker = _checker(cfg)
    pipeline = DefaultDeviceCore().pipeline(_parts(cfg, checker, generator=checker.regenerator))
    assert pipeline.answer_generator is checker.regenerator and pipeline.answer_generator.want_logprobs is True
    assert pipeline.answer_checker is checker


def test_pipeline_default_generator_when_none_given(tmp_path):
    cfg = _mapping(tmp_path, check="NONE")
    pipeline = DefaultDeviceCore().pipeline(_parts(cfg, object()))
    assert pipeline.answer_generator.want_logprobs is False


def test_rule_aware_pipeline_binds_checker_to_each_rule_version(tmp_path):
    cfg = _mapping(tmp_path)
    m.open_device_database(cfg.paths)
    connect = m.SqliteConnector(cfg.paths.db)
    flat = json.loads((m.PROJECT_ROOT / "rules" / "v1.json").read_text(encoding="utf-8"))
    dictionaries = {key: value for key, value in flat.items() if key != "version"}
    (cfg.paths.rules / "7.json").write_text(json.dumps({"version": 7, "dictionaries": dictionaries}, ensure_ascii=False),
                                            encoding="utf-8")
    with connect() as conn:
        conn.execute("INSERT INTO device_settings (key, value) VALUES ('rules_version', '7')")
    checker = _checker(cfg)
    pipeline = DefaultDeviceCore().pipeline(_parts(cfg, checker, connect=connect, generator=checker.regenerator))
    current = pipeline._pipeline
    assert current.answer_checker is not checker                       # 규칙 판에 묶인 새 검사기
    assert isinstance(current.answer_checker, OfflineAnswerRechecker)
    assert current.answer_checker.rule_bundle is not None              # 규칙 묶음이 넘어갔다
    assert current.answer_checker.regenerator is checker.regenerator
    assert current.answer_generator is checker.regenerator


def test_rule_aware_pipeline_leaves_checkers_without_with_rules_alone(tmp_path):
    cfg = _mapping(tmp_path, check="NONE")
    m.open_device_database(cfg.paths)
    connect = m.SqliteConnector(cfg.paths.db)

    class Plain:
        def check(self, ctx, answer):
            raise AssertionError("부르지 않는다")

    plain = Plain()
    pipeline = DefaultDeviceCore().pipeline(_parts(cfg, plain, connect=connect))
    assert pipeline._pipeline.answer_checker is plain


# ---------------------------------------------------------------- 앱 조립 순서

def _start(tmp_path, core, check):
    import httpx

    from dev.tests.device.test_device_app import FakeSensor, unreachable   # noqa: PLC0415 (시험 보조 재사용)
    cfg = _mapping(tmp_path, check=check, paths={"data_root": "var"})
    app = m.DeviceApp(cfg, core=core, sensor=FakeSensor(), transport=httpx.MockTransport(unreachable),
                      allow_insecure_http=True)
    try:
        app.start()
    finally:
        app.stop()
    return app


def test_app_passes_embedder_and_the_apps_progress_to_a_core_that_accepts_them(tmp_path):
    from dev.tests.device.test_device_app import FakeCore

    seen = {}

    class NewCore(FakeCore):
        def answer_checker(self, config, engine, *, embedder=None, progress=None):
            seen.update(embedder=embedder, progress=progress, engine=engine)
            return super().answer_checker(config, engine)

    core = NewCore()
    app = _start(tmp_path, core, "NONE")
    assert seen["embedder"] is app.embedder and seen["progress"] is app.progress
    assert seen["engine"] is core.engine_obj
    assert app.coordinator.progress is app.progress if hasattr(app.coordinator, "progress") else True


def test_app_does_not_pass_new_keywords_to_a_core_without_them(tmp_path):
    from dev.tests.device.test_device_app import FakeCore

    core = FakeCore()   # answer_checker(config, engine): 기존 코어 모양
    app = _start(tmp_path, core, "NONE")
    assert core.checker_engine is core.engine_obj and app.answer_checker is not None


def test_app_hands_the_recheck_generator_to_the_pipeline_only_for_recheck(tmp_path):
    from dev.tests.device.test_device_app import FakeCore

    marker = type("Checker", (), {"regenerator": object()})()

    class Core(FakeCore):
        def answer_checker(self, config, engine, *, embedder=None, progress=None):
            return marker

    recheck_app = _start(tmp_path / "a", Core(), "RECHECK")
    assert recheck_app.pipeline.parts.answer_generator is marker.regenerator
    none_app = _start(tmp_path / "b", Core(), "NONE")
    assert none_app.pipeline.parts.answer_generator is None


# ---------------------------------------------------------------- 규칙 묶음 전달(독립 변이 시험 #22~27·35·39·40·43)

RULES = {"equipment": {"펌프 P-101": ["P-101"]}, "measured_terms": ["압력"],
         "numeric_qualifier_groups": {"운전": ["운전"]}}


class _Capture:
    """생성자 인자를 남기는 가짜 클래스."""

    made: list = []

    def __init__(self, *args, **kwargs):
        self.args, self.kwargs = args, kwargs
        type(self).made.append(self)

    def find_majority(self, answers):
        raise AssertionError("부르지 않는다")


def _capture_class():
    return type("Capture", (_Capture,), {"made": []})


def test_rule_bundle_reaches_both_grounding_checker_and_judge(tmp_path, monkeypatch):
    from ondevice_rag.device.verification import grounding_checker as grounding_module
    from ondevice_rag.ragcore.verification import answer_agreement_judge as judge_module

    grounding_cls, judge_cls = _capture_class(), _capture_class()
    monkeypatch.setattr(grounding_module, "GroundingChecker", grounding_cls)
    monkeypatch.setattr(judge_module, "AnswerAgreementJudge", judge_cls)
    checker = _checker(_mapping(tmp_path))
    expected = dict(equipment_dictionary=RULES["equipment"], measured_terms=RULES["measured_terms"],
                    qualifier_groups=RULES["numeric_qualifier_groups"])
    none = dict(equipment_dictionary=None, measured_terms=None, qualifier_groups=None)

    assert grounding_cls.made[-1].kwargs == none                       # 규칙 묶음 없음
    assert {k: judge_cls.made[-1].kwargs[k] for k in none} == none
    checker.with_rules(RULES)
    assert grounding_cls.made[-1].kwargs == expected                   # 점수기의 근거 일치율 검사기도 새 규칙으로
    assert {k: judge_cls.made[-1].kwargs[k] for k in none} == expected
    assert judge_cls.made[-1].kwargs["embedder"] is not None


def test_pipeline_passes_the_loaded_rule_bundle_to_with_rules_and_to_query_pipeline(tmp_path):
    cfg = _mapping(tmp_path)
    m.open_device_database(cfg.paths)
    connect = m.SqliteConnector(cfg.paths.db)
    flat = json.loads((m.PROJECT_ROOT / "rules" / "v1.json").read_text(encoding="utf-8"))
    dictionaries = {key: value for key, value in flat.items() if key != "version"}
    dictionaries["risk_keywords"] = {**dictionaries["risk_keywords"],
                                     "HIGH": [*dictionaries["risk_keywords"]["HIGH"], "시험전용위험어"]}

    class Recording:
        calls: list = []

        def check(self, ctx, answer):
            raise AssertionError("부르지 않는다")

        def with_rules(self, rule_bundle):
            self.calls.append(rule_bundle)
            return Recording()

    # ① 동기화 규칙이 없으면 함께 설치된 규칙 파일의 묶음이 넘어간다
    Recording.calls = []
    DefaultDeviceCore().pipeline(_parts(cfg, Recording(), connect=connect))
    assert Recording.calls and "risk_keywords" in Recording.calls[-1] and Recording.calls[-1] != m.builtin_rule_bundle()

    # ② 동기화 규칙이 있으면 그 묶음이 검사기와 QueryPipeline 양쪽에 간다
    (cfg.paths.rules / "7.json").write_text(json.dumps({"version": 7, "dictionaries": dictionaries}, ensure_ascii=False),
                                            encoding="utf-8")
    with connect() as conn:
        conn.execute("INSERT INTO device_settings (key, value) VALUES ('rules_version', '7')")
    Recording.calls = []
    pipeline = DefaultDeviceCore().pipeline(_parts(cfg, Recording(), connect=connect))
    assert Recording.calls and Recording.calls[-1] != m.builtin_rule_bundle()
    assert pipeline._pipeline.risk_assessor.keyword_rule.match_level("시험전용위험어 조치").name == "HIGH"


def test_app_passes_only_the_keywords_the_core_accepts(tmp_path):
    from dev.tests.device.test_device_app import FakeCore

    seen = {}

    class EmbedderOnlyCore(FakeCore):
        def answer_checker(self, config, engine, *, embedder=None):
            seen["embedder"] = embedder
            return super().answer_checker(config, engine)

    app = _start(tmp_path, EmbedderOnlyCore(), "NONE")
    assert seen["embedder"] is app.embedder


def test_builtin_rule_bundle_is_passed_when_no_rule_file_is_usable(tmp_path, monkeypatch):
    from ondevice_rag.device.sync import device_rule_store
    from ondevice_rag.ragcore.pipeline import query_pipeline

    broken = tmp_path / "broken_v1.json"
    broken.write_text("{깨진 JSON", encoding="utf-8")
    monkeypatch.setattr(device_rule_store, "default_rules_path", lambda: broken)
    monkeypatch.setattr(query_pipeline, "default_rules_path", lambda: broken)
    cfg = _mapping(tmp_path)
    m.open_device_database(cfg.paths)

    class Recording:
        calls: list = []

        def check(self, ctx, answer):
            raise AssertionError("부르지 않는다")

        def with_rules(self, rule_bundle):
            self.calls.append(rule_bundle)
            return Recording()

    pipeline = DefaultDeviceCore().pipeline(_parts(cfg, Recording(), connect=m.SqliteConnector(cfg.paths.db)))
    assert pipeline.current_source == "builtin"
    assert Recording.calls and Recording.calls[-1] == m.builtin_rule_bundle()   # None이 아니라 내장 묶음


def test_app_passes_progress_only_to_a_core_that_accepts_it(tmp_path):
    from dev.tests.device.test_device_app import FakeCore

    seen = {}

    class ProgressOnlyCore(FakeCore):
        def answer_checker(self, config, engine, *, progress=None):
            seen["progress"] = progress
            return super().answer_checker(config, engine)

    app = _start(tmp_path, ProgressOnlyCore(), "NONE")
    assert seen["progress"] is app.progress
