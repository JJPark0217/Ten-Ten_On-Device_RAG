"""ISS-182: 운영 청크(서버 Qwen 256/32 + e5-small, Pi 동기화본)로 검색 재현율을 잰다.

Pi Chroma 복사본과 local_documents 내용(JSON)을 받아, 단말기·서버 첫 검색과 같은 방식
(규칙 사전으로 장비·버전 추출 → PermissionAwareRetriever, 질문 원문 임베딩)으로 질문마다 top-K를 뽑고
정답 근거 문장 포함 여부로 라벨을 붙인다. SAFE 2차 검색(동의어 확장, k=10)도 같이 잰다.

사용(Pi, 서비스·/opt는 건드리지 않고 복사본으로): 같은 폴더 README.md 참고
  python measure_retrieval.py --src SRC --chroma CHROMA --docs docs.json --questions questions.jsonl \
      --rules RULES.json --embed MODEL_DIR --out OUT.jsonl
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

ap = argparse.ArgumentParser()
ap.add_argument("--src", required=True)
ap.add_argument("--chroma", required=True)
ap.add_argument("--docs", required=True)
ap.add_argument("--questions", required=True)
ap.add_argument("--rules", required=True)
ap.add_argument("--embed", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--kmax", type=int, default=30)
args = ap.parse_args()
sys.path.insert(0, args.src)

from ondevice_rag.ragcore.adapters.chroma_vector_store import ChromaVectorStore  # noqa: E402
from ondevice_rag.ragcore.adapters.sentence_transformer_embedder import SentenceTransformerEmbedder  # noqa: E402
from ondevice_rag.ragcore.analysis.rule_loader import load_rules, make_rule_components  # noqa: E402
from ondevice_rag.ragcore.domain.objects import SearchScope  # noqa: E402
from ondevice_rag.ragcore.retrieval.permission_aware_retriever import PermissionAwareRetriever  # noqa: E402

_WS = re.compile(r"\s+")


def norm(t):
    return _WS.sub("", t or "")


def label(q, c):
    # RELEVANT: 장비·버전이 맞고 정답 근거 문장(gold_any 중 하나, 공백 무시)을 담은 청크
    exp = q["expected"]
    equipment, _, kind = c["doc_name"].partition("_")
    text = norm(c["text"])
    if c["access_level"] > q["scope_level"]:
        return "FORBIDDEN"
    kw = norm(exp.get("keyword") or "")
    has_kw = bool(kw) and kw in text
    has_gold = any(norm(g) in text for g in exp["gold_any"])
    if exp["equipment"] is not None and equipment != exp["equipment"]:
        return "WRONG_EQUIPMENT" if has_kw else "IRRELEVANT"
    if exp["version"] is not None and exp["doc_kind"] == kind and c["version"] != exp["version"]:
        return "WRONG_VERSION" if has_kw else "IRRELEVANT"
    if has_gold:
        return "RELEVANT"
    return "PARTIAL" if has_kw else "IRRELEVANT"


def vkey(v):
    return tuple(int(p) for p in v.split("."))


meta_docs = json.loads(Path(args.docs).read_text(encoding="utf-8"))
collection = meta_docs["collection"]
docs = meta_docs["documents"]
latest = {}
for d in docs:
    if d["doc_name"] not in latest or vkey(d["version"]) > vkey(latest[d["doc_name"]]["version"]):
        latest[d["doc_name"]] = d
latest_ids = frozenset(d["doc_id"] for d in latest.values())
scopes = {}
for level in (1, 2, 3):
    vis = [d for d in docs if d["access_level"] <= level]
    scopes[level] = SearchScope(
        access_level=level, doc_ids=frozenset(d["doc_id"] for d in vis),
        latest_doc_ids=latest_ids & frozenset(d["doc_id"] for d in vis), collection=collection,
        db_version=meta_docs["db_version"], doc_versions={d["doc_id"]: d["version"] for d in vis})

t0 = time.time()
store = ChromaVectorStore(args.chroma, collection_name=collection)
embedder = SentenceTransformerEmbedder("multilingual-e5-small", args.embed)
_risk, extractor, expander = make_rule_components(load_rules(args.rules))
retriever = PermissionAwareRetriever(store)
print(f"collection {collection}, docs {len(docs)}, rules {args.rules}, 준비 {time.time() - t0:.0f}초", flush=True)

qs = [json.loads(l) for l in Path(args.questions).read_text(encoding="utf-8").splitlines() if l.strip()]

# 라벨 점검: ANSWER 질문마다 정답 근거 문장을 통째로 담은 청크가 컬렉션에 있는지(청크 경계에서 잘리지 않았는지)
got = store.client.get_collection(collection).get(include=["documents", "metadatas"])
by_doc = defaultdict(list)
for text, m in zip(got["documents"], got["metadatas"]):
    by_doc[(m["doc_name"], m["version"])].append(text)
print(f"컬렉션 청크 {len(got['documents'])}개: " + ", ".join(f"{n} v{v} {len(t)}" for (n, v), t in sorted(by_doc.items())))
no_gold, split = [], []
for q in qs:
    exp = q["expected"]
    if exp["decision"] != "ANSWER":
        continue
    whole = in_doc = False
    for (name, version), texts in by_doc.items():
        equipment, _, kind = name.partition("_")
        if exp["equipment"] is not None and equipment != exp["equipment"]:
            continue
        if exp["version"] is not None and exp["doc_kind"] == kind and version != exp["version"]:
            continue
        golds = [norm(g) for g in exp["gold_any"]]
        whole |= any(g in norm(t) for t in texts for g in golds)
        in_doc |= any(g in norm("".join(texts)) for g in golds)
    if not whole:
        (split if in_doc else no_gold).append(q["id"])
print(f"정답 문장을 통째로 담은 청크가 없는 ANSWER 질문: 경계에서 잘림 {split}, 문서에 없음 {no_gold}")

KS = (3, 6, 10, 20, 30)
rec = defaultdict(lambda: Counter())      # (category) -> Counter(k -> hit)
rec_kind = defaultdict(lambda: Counter())  # (doc_kind) -> Counter(k -> hit)
n_cat, n_kind = Counter(), Counter()
safe2 = Counter()
forbidden = 0
first_rank = []
with open(args.out, "w", encoding="utf-8", newline="\n") as fout:
    for q in qs:
        meta = extractor.extract(q["question"])
        vec = embedder.embed_query(q["question"])[0]
        res = retriever.retrieve(vec, meta, scopes[q["scope_level"]], k=args.kmax)
        rows = [{"rank": i + 1, "chunk_id": h.chunk_id, "doc_name": h.doc_name, "version": h.version,
                 "access_level": h.access_level, "similarity": round(h.similarity, 4), "text": h.text}
                for i, h in enumerate(res.hits)]
        labels = [label(q, r) for r in rows]
        forbidden += labels.count("FORBIDDEN")
        expanded = str(getattr(expander.expand(q["question"]), "text", expander.expand(q["question"])))
        res2 = retriever.retrieve(embedder.embed_query(expanded)[0], meta, scopes[q["scope_level"]], k=10)
        labels2 = [label(q, {"doc_name": h.doc_name, "version": h.version, "access_level": h.access_level,
                             "text": h.text}) for h in res2.hits]
        if q["expected"]["decision"] == "ANSWER":
            cat, kind = q["category"], q["expected"].get("doc_kind") or "-"
            n_cat[cat] += 1
            n_kind[kind] += 1
            r = next((i + 1 for i, lab in enumerate(labels) if lab == "RELEVANT"), None)
            first_rank.append(r)
            for k in KS:
                if r is not None and r <= k:
                    rec[cat][k] += 1
                    rec_kind[kind][k] += 1
            safe2["n"] += 1
            safe2["hit"] += int("RELEVANT" in labels2)
        fout.write(json.dumps({"id": q["id"], "category": q["category"], "question": q["question"],
                               "meta": {"equipment": meta.equipment, "version": meta.version},
                               "labels": labels, "safe2_labels": labels2, "expanded": expanded,
                               "chunks": rows}, ensure_ascii=False) + "\n")

print(f"\n질문 {len(qs)}개, 걸린 시간 {time.time() - t0:.0f}초")
print("\nANSWER 질문 중 top-k에 정답 청크(RELEVANT)가 든 질문 수 (첫 검색, 질문 원문)")
print(f"{'구분':18s} {'n':>3s} " + " ".join(f"@{k:<5d}" for k in KS))
tot = Counter()
for cat in sorted(n_cat):
    print(f"{cat:18s} {n_cat[cat]:3d} " + " ".join(f"{rec[cat][k]:<6d}" for k in KS))
    for k in KS:
        tot[k] += rec[cat][k]
print(f"{'합계':18s} {sum(n_cat.values()):3d} " + " ".join(f"{tot[k]:<6d}" for k in KS))
print("\n문서 종류별")
for kind in sorted(n_kind):
    print(f"{kind:18s} {n_kind[kind]:3d} " + " ".join(f"{rec_kind[kind][k]:<6d}" for k in KS))
print(f"\nSAFE 2차 검색(동의어 확장, k=10) 정답 포함: {safe2['hit']}/{safe2['n']}")
print(f"정답 청크가 top-{args.kmax} 밖: {sum(1 for r in first_rank if r is None)}")
print(f"FORBIDDEN(등급 밖 청크가 검색됨): {forbidden}")
