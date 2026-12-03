"""서버에서 질문셋을 기준선 RAG 또는 적응형 파이프라인으로 돌려 결과를 jsonl로 남긴다 (기준선 비교 실험).

--pipeline baseline : BaselineRag (고정 k=6, 분기·위험 검사·충돌 검사·답변 검사 없음)
--pipeline adaptive : 서버 QueryPipeline. 답변 검사는 끔(answer_check NONE), 위험도 분류기는 있으면 씀
                      = 12-01 측정의 D 조건(서버 · 앙상블 끔 · 분류기 있음)

두 경로는 서버 조립(ondevice_rag/server/run.py)과 같은 부품·설정을 쓴다: 같은 임베딩 모델, 같은 Chroma
컬렉션, 같은 주 모델(ensemble.primary 또는 models.server_llm), 같은 num_ctx·EvidencePromptBuilder·모드별
최대 토큰, 같은 최신 규칙 파일. 생성은 temperature 0, seed 42로 둘이 같다. 기준선은 적응형의 NORMAL 모드와
같은 프롬프트·k·토큰 한도로 생성한다.

서버 프로세스를 거치지 않고 같은 부품을 이 프로세스에서 직접 부른다. 그래서 시간은 서버 처리 시간이며 단말기 체감
시간(12-01 표의 '단말기 체감')과는 다르다. 서버가 켜져 있어도 되게 Chroma 폴더는 임시 사본을 열고, 질의 로그도
임시 폴더에 쓴다(서버 로그를 더럽히지 않음). DB는 문서 목록(검색 범위)만 읽는다.

실행마다 결과 옆에 <out>.meta.json을 남긴다(E-18: 코드 커밋, config 해시, 모델, 질문셋 해시, 문서 목록).

사용 예 (pod, 저장소 루트에서):
    python dev/eval/run_server_eval.py --pipeline baseline q.jsonl dev/eval/runs/N1/raw/baseline_r1.jsonl
    python dev/eval/run_server_eval.py --pipeline adaptive q.jsonl dev/eval/runs/N1/raw/adaptive_r1.jsonl --limit 5
"""
from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import asdict, is_dataclass
from enum import Enum
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from baseline_rag import BaselineRag  # noqa: E402
from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore  # noqa: E402
from ondevice_rag.ragcore.adapters.ollama_engine import OllamaEngine  # noqa: E402
from ondevice_rag.ragcore.adapters.sentence_transformer_embedder import SentenceTransformerEmbedder  # noqa: E402
from ondevice_rag.ragcore.adapters.sklearn_risk_classifier import SklearnRiskClassifier  # noqa: E402
from ondevice_rag.ragcore.analysis.rule_loader import load_rules  # noqa: E402
from ondevice_rag.ragcore.config import load_config  # noqa: E402
from ondevice_rag.ragcore.database import connect_database  # noqa: E402
from ondevice_rag.ragcore.domain.enums import ProcessedBy  # noqa: E402
from ondevice_rag.ragcore.generation.answer_generator import AnswerGenerator  # noqa: E402
from ondevice_rag.ragcore.generation.evidence_prompt_builder import EvidencePromptBuilder  # noqa: E402
from ondevice_rag.ragcore.pipeline.query_pipeline import QueryPipeline  # noqa: E402
from ondevice_rag.ragcore.verification.pass_through_answer_checker import PassThroughAnswerChecker  # noqa: E402
from ondevice_rag.server.documents.document_catalog_service import DocumentCatalogService  # noqa: E402
from ondevice_rag.server.run import (  # noqa: E402
    _cuda_available,
    _latest_rule_source,
    _load_tokenizer,
    _resolve,
)


def _sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _plain(value):
    if isinstance(value, Enum):
        return value.value
    if is_dataclass(value):
        return {k: _plain(v) for k, v in asdict(value).items()}
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def build(args, config, chroma_dir: Path, log_root: Path):
    models = config.get("models") or {}
    server_config = config.get("server") or {}
    ensemble_config = config.get("ensemble") or {}
    model_id = str(ensemble_config.get("primary") or models.get("server_llm") or "qwen2.5:7b")
    embedding_id = models.get("embedding", "multilingual-e5-small")
    embedding_path = models.get("embedding_path")
    if not embedding_path:
        raise RuntimeError("models.embedding_path must be set in config/config.local.yaml")
    embedder = SentenceTransformerEmbedder(
        model_id=embedding_id,
        model_path=_resolve(ROOT, embedding_path),
        device="cuda" if _cuda_available() else "cpu",
    )
    num_ctx = int(server_config.get("num_ctx", 4096))
    engine = OllamaEngine(
        model_id=model_id,
        base_url=server_config.get("ollama_url", "http://127.0.0.1:11434"),
        timeout_s=float(server_config.get("ollama_timeout_s", 60)),
        tokenizer=_load_tokenizer(ROOT, config),
        num_ctx=num_ctx,
    )
    engine.ensure_ready()
    store = ChromaVectorStore(chroma_dir, collection_name="manual_chunks")
    rules_path = _latest_rule_source(ROOT)
    mode_config = config.get("mode") or {}
    info = {"model": model_id, "embedding": embedding_id, "num_ctx": num_ctx, "rules": rules_path.name,
            "rules_sha256": _sha256(rules_path), "k": mode_config.get("k"),
            "max_tokens": mode_config.get("max_tokens")}

    if args.pipeline == "baseline":
        rag = BaselineRag(embedder, store, engine, rules_path=rules_path)
        tokens = mode_config.get("max_tokens") or {}
        rag.generator = AnswerGenerator(
            prompt_builder=EvidencePromptBuilder(n_ctx=num_ctx),
            k_by_mode={"NORMAL": 6},
            tokens_by_mode={"NORMAL": tokens["NORMAL"]} if "NORMAL" in tokens else None,
        )
        info["classifier"] = None
        return (lambda question, scope: rag.run(question, scope)), info

    clf_value = models.get("risk_classifier_path")
    clf_path = _resolve(ROOT, clf_value) if clf_value else None
    clf_files = sorted(clf_path.glob("*.joblib")) if clf_path and clf_path.is_dir() else (
        [clf_path] if clf_path and clf_path.is_file() else [])
    if args.no_classifier:
        classifier = None
    else:
        if not clf_files:
            raise RuntimeError(f"위험도 분류기 파일이 없습니다: {clf_path} (--no-classifier로 키워드만 쓸 수 있음)")
        classifier = SklearnRiskClassifier(
            clf_path,
            expected_dimension=getattr(embedder, "dimension", None),
            expected_embedding_model_id=embedding_id,
        )
    info["classifier"] = None if classifier is None else {f.name: _sha256(f) for f in clf_files}
    pipeline = QueryPipeline(
        embedder=embedder,
        vector_store=store,
        engine=engine,
        answer_checker=PassThroughAnswerChecker(),
        answer_generator=AnswerGenerator(
            prompt_builder=EvidencePromptBuilder(n_ctx=num_ctx),
            k_by_mode=mode_config.get("k"),
            tokens_by_mode=mode_config.get("max_tokens"),
        ),
        classifier=classifier,
        rule_bundle=load_rules(rules_path),
        config=config,
        processed_by=ProcessedBy.SERVER,
        data_root=log_root,
    )

    def run(question, scope):
        r = pipeline.run(question, scope, None)
        return {"status": _plain(r.status), "answer": r.answer,
                "processing_mode": _plain(r.processing_mode), "risk_level": _plain(r.risk_level),
                "abstain_reason": _plain(r.abstain.reason) if r.abstain else None,
                "sources": [{"doc_name": s.doc_name, "version": s.version, "page": s.page,
                             "chunk_id": s.chunk_id} for s in r.sources]}

    return run, info


def _git(*cmd) -> str | None:
    try:
        return subprocess.run(["git", *cmd], cwd=ROOT, capture_output=True, text=True, check=True).stdout.strip()
    except Exception:
        return None


def _ollama_digest(model_id: str, base_url: str) -> str | None:
    import urllib.request
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/api/tags", timeout=10) as resp:
            for m in json.loads(resp.read().decode()).get("models", []):
                if m.get("name") == model_id or m.get("model") == model_id:
                    return m.get("digest")
    except Exception:
        return None
    return None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("questions", type=Path, help="질문셋 jsonl (dev/eval/questions/questions_v5.jsonl 형식)")
    ap.add_argument("out", type=Path, help="결과 jsonl (있으면 이어 씀, 이미 있는 id는 건너뜀)")
    ap.add_argument("--pipeline", choices=("baseline", "adaptive"), required=True)
    ap.add_argument("--no-classifier", action="store_true", help="adaptive에서 분류기 없이 키워드만 (C 조건)")
    ap.add_argument("--config-dir", default=None)
    ap.add_argument("--access-level", type=int, default=3,
                    help="검색 권한 등급. 12-01 측정과 같게 기본 3 (그때 등급 2·3 문항도 답함)")
    ap.add_argument("--limit", type=int, default=0, help="앞에서 N문항만 (시험용)")
    ap.add_argument("--no-copy", action="store_true", help="Chroma 폴더를 복사하지 않고 그대로 연다")
    args = ap.parse_args()

    qs = [json.loads(line) for line in args.questions.open(encoding="utf-8") if line.strip()]
    if args.limit:
        qs = qs[: args.limit]
    done = set()
    if args.out.exists():
        done = {json.loads(line)["id"] for line in args.out.open(encoding="utf-8") if line.strip()}
    args.out.parent.mkdir(parents=True, exist_ok=True)

    config = load_config(args.config_dir)
    data_root = _resolve(ROOT, (config.get("paths") or {}).get("data_root", "var"))
    tmp = Path(tempfile.mkdtemp(prefix="server_eval_"))
    chroma_dir = data_root / "chroma"
    if not args.no_copy:
        shutil.copytree(chroma_dir, tmp / "chroma")
        chroma_dir = tmp / "chroma"
    try:
        run, info = build(args, config, chroma_dir, tmp / "logs")
        conn = connect_database(data_root / "db" / "server.sqlite3")
        scope = DocumentCatalogService(conn).current_scope(args.access_level)
        docs = [dict(r) for r in conn.execute(
            "SELECT doc_id, doc_name, version, access_level, chunk_count FROM documents "
            "WHERE status = 'REGISTERED' ORDER BY doc_id")]
        conn.close()
        label = args.pipeline + ("" if args.pipeline == "baseline" else
                                 ("_no_classifier" if args.no_classifier else "_classifier"))
        server_config = config.get("server") or {}
        meta = {"pipeline": label, "started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "git_commit": _git("rev-parse", "HEAD"), "git_dirty": bool(_git("status", "--porcelain")),
                "config_yaml_sha256": _sha256(ROOT / "config" / "config.yaml"),
                "config_local_yaml_sha256": _sha256(ROOT / "config" / "config.local.yaml"),
                "model_digest": _ollama_digest(info["model"], server_config.get("ollama_url",
                                                                                   "http://127.0.0.1:11434")),
                "questions": args.questions.name, "questions_sha256": _sha256(args.questions),
                "question_count": len(qs), "access_level": args.access_level,
                "db_version": scope.db_version, "documents": docs,
                "chunk_total": sum(int(d["chunk_count"] or 0) for d in docs), **info}
        Path(str(args.out) + ".meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                                      encoding="utf-8")
        print(f"pipeline={label} model={info['model']} access_level={args.access_level} docs={len(docs)} "
              f"chunks={meta['chunk_total']} db_version={scope.db_version} questions={len(qs)} skip={len(done)}",
              flush=True)
        with args.out.open("a", encoding="utf-8") as out:
            for q in qs:
                if q["id"] in done:
                    continue
                t0 = time.time()
                try:
                    res, err = run(q["question"], scope), None
                except Exception as exc:  # 한 문항 실패로 전체를 멈추지 않는다
                    res, err = {"status": "ERROR", "answer": None, "sources": []}, repr(exc)
                rec = {"id": q["id"], "category": q["category"], "decision": q["expected"]["decision"],
                       "question": q["question"], "wall_s": round(time.time() - t0, 2), "pipeline": label,
                       "error": err, **res}
                out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                out.flush()
                print(q["id"], rec["wall_s"], rec["status"], rec.get("abstain_reason") or "", flush=True)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print("ALL_DONE", flush=True)


if __name__ == "__main__":
    main()
