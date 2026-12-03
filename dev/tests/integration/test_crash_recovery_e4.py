"""E-13(E4 무결성): 등록·삭제·동기화 도중 프로세스를 강제 종료한 뒤 재시작하면 저장소 불일치(M9)가 0건이다.

설계서 10.3절 E4("5.4절·6.5절 복구 표의 각 시점마다 10회, M9"), 10.2절 M9(합격 0건), NFR-11·NFR-13.

한 번의 반복:
    1. crash 자식(e4_child.py)이 준비를 마친 뒤 대상 작업을 하다가 정해 둔 지점에서 멈춘다("E4_CRASH_POINT").
    2. 부모(이 시험)가 그 프로세스를 밖에서 죽인다(Windows는 프로세스 트리 강제 종료, POSIX는 SIGKILL). finally·atexit 없이
       끝나므로 커밋하지 않은 SQLite 트랜잭션과 프로세스 메모리는 사라지고, 이미 OS에 넘긴 쓰기만 남는다.
    3. restart 자식이 같은 데이터 폴더로 운영과 같은 시작 정리를 한다(서버: create_app lifespan의 복구 → 등록 워커,
       단말기: DeviceApp._step3_cleanup).
    4. 부모가 디스크에서 새로 읽어 M9를 센다(dev/scripts/check_store_consistency.py 엄격 모드, E-07).
    5. (단말기) resync 자식이 동기화를 다시 돌려 서버 목표로 수렴하는지 보고 M9를 다시 센다.
같은 프로세스 안에서 객체만 새로 만들면 chromadb가 같은 경로의 클라이언트를 공유해 디스크에서 다시 읽지 않으므로 반드시 자식
프로세스를 죽인다. 모델(임베딩·PDF 추출)만 가짜고 서버·단말기·ChromaDB는 실제 부품이다.

시점(12개). 서버는 5.4절 복구 표, 단말기는 6.5절 복구 표의 행을 나눈 것이다.
    S1  원본 저장 후, 레코드 생성 전          → 레코드 없는 원본을 다시 등록
    S2  chunk 저장 도중(변형 4: 첫 묶음 직전·뒤, 둘째 묶음 뒤, 모든 묶음 뒤 REGISTERED 커밋 전)
                                             → PROCESSING을 다시 처리해 REGISTERED. DOC_ADDED는 문서마다 한 번
    S3a 실패 정리 도중(chunk 삭제 뒤)        → 다시 실패해 정리됨(레코드·원본·chunk 없음)
    S3b 실패 정리 도중(레코드 삭제 뒤, 원본 삭제 전) → 레코드 없는 원본을 다시 등록 → 다시 실패해 정리됨
    S4a·S4b·S4c 삭제 도중(DELETING 커밋 뒤 / chunk 삭제 뒤 / 원본 삭제 뒤) → 남은 것을 지움. DOC_REMOVED는 한 번
    D1  일반 동기화 5~7단계 커밋 전(변형 7: chunk 페이지 1~6번째를 넣기 직전, 전환 직전) → 동기화 전 문서
    D2  일반 동기화 7단계 커밋 후, 8단계 전 → 동기화 후 문서, REMOVING은 시작 정리가 지움
    D3  9단계(완료 보고) 전                  → 다음 동기화가 빈 계획으로 바로 완료 보고
    F1·F2  전체 재동기화(새 컬렉션)의 D1·D2
설계서 5.4절 2행은 "chunk → 레코드 삭제 후 원본으로 다시 등록"이지만 코드(IngestionWorker.process_job)는 레코드를 두고 같은
doc_id로 부분 chunk를 지운 뒤 다시 넣는다. M9 결과는 같으므로 이 시험은 doc_id를 단언하지 않는다.

M9 판정의 강도(검사기가 불일치를 놓치지 않는 것)는 E-07의 단위 시험(dev/tests/scripts)이 보증한다. 이 시험은 건강한 제품을 돌려
복구 뒤 M9가 0건이고 기대한 상태가 되는지를 본다. 복구 도중 다시 죽는 경우(이중 강제 종료)와 재처리 때 chunk 개수가 달라지는
경우는 설계서 복구 표의 범위 밖이라 겨냥하지 않는다.

반복 횟수: 기본은 시점마다 1회(약 2분)다. 설계서의 10회는 E4_REPEAT=10으로 돌린다(약 20분, E4 실험 기록 E-18용).
M9 = 0의 근거로 내세울 기록은 10회 결과여야 한다. 기본 1회는 변형이 있는 시점(S2·D1·F1)에서 한 위치만 친다.
"""
from __future__ import annotations

import importlib.util
import os
import queue
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("chromadb")

from chromadb.api.shared_system_client import SharedSystemClient  # noqa: E402

REPO = Path(__file__).resolve().parents[3]
CHILD = Path(__file__).with_name("e4_child.py")
SCRIPT = REPO / "dev" / "scripts" / "check_store_consistency.py"
CRASH_MARK = "E4_CRASH_POINT"
RESULT_MARK = "E4_RESULT"
CRASH_TIMEOUT_S = 120
RUN_TIMEOUT_S = 180

_spec = importlib.util.spec_from_file_location("check_store_consistency_e4", SCRIPT)
csc = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = csc   # dataclass가 모듈을 sys.modules에서 찾는다
_spec.loader.exec_module(csc)

REPEAT = int(os.environ.get("E4_REPEAT", "1"))
# 실험 기록(E-18): 지정하면 반복마다 닿은 지점·단계별 M9·소요 시간을 e4_results.jsonl에 한 줄씩 남긴다(단언은 그대로)
RECORD_DIR = os.environ.get("E4_RECORD_DIR")


def _record(**entry) -> None:
    if not RECORD_DIR:
        return
    import json
    path = Path(RECORD_DIR)
    path.mkdir(parents=True, exist_ok=True)
    entry["at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    with open(path / "e4_results.jsonl", "a", encoding="utf-8") as out:
        out.write(json.dumps(entry, ensure_ascii=False) + "\n")

# 시점: (변형 수, 기본 1회에서 칠 변형). 반복 번호가 변형을 하나씩 옮긴다
SERVER_POINTS = {"S1": (1, 0), "S2": (4, 1), "S3a": (1, 0), "S3b": (1, 0), "S4a": (1, 0), "S4b": (1, 0), "S4c": (1, 0)}
DEVICE_POINTS = {"D1": (7, 2), "D2": (1, 0), "D3": (1, 0), "F1": (13, 5), "F2": (1, 0)}


def _cases(points: dict[str, tuple[int, int]]):
    return [pytest.param(point, (first + rep) % count, id=f"{point}-v{(first + rep) % count}-r{rep}")
            for point, (count, first) in points.items() for rep in range(REPEAT)]


# ---------------------------------------------------------------- 자식 프로세스

def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(REPO), env.get("PYTHONPATH")]))
    env["PYTHONIOENCODING"] = "utf-8"
    env["ANONYMIZED_TELEMETRY"] = "False"      # chromadb 사용 통계 전송 끄기
    env.pop("E4_REPEAT", None)
    return env


def _kill_tree(proc: subprocess.Popen) -> None:
    """그 프로세스와 자식만 강제 종료한다. Windows 가상환경의 python.exe는 실제 파이썬을 자식으로 띄우는 실행기라
    proc.kill()만으로는 실제 프로세스가 남는다."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
    else:
        proc.send_signal(signal.SIGKILL)
    proc.wait(timeout=30)


def _alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True,
                             check=False).stdout
        return str(pid) in out.split()
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def crash(point: str, variant: int, root: Path, case: str = "") -> str:
    """crash 자식을 띄워 지점에서 멈추면 밖에서 죽인다. 닿은 지점 이름을 돌려준다.

    자식은 지점에서 끝없이 기다리므로(e4_child.py) 부모가 죽이지 않으면 끝나지 않는다. 죽인 뒤 자식이 알린 실제 파이썬
    PID가 사라졌는지 확인해 기록하고, 남아 있으면 실패한다(종료를 흉내 내지 않았다는 증거)."""
    err_path = root.parent / f"{root.name}.crash.err"
    with open(err_path, "w", encoding="utf-8") as err:
        proc = subprocess.Popen([sys.executable, str(CHILD), "crash", point, str(root), "--variant", str(variant)],
                                cwd=REPO, env=_env(), stdout=subprocess.PIPE, stderr=err, text=True,
                                encoding="utf-8")
        lines: queue.Queue[str | None] = queue.Queue()

        def read() -> None:
            for line in proc.stdout:
                lines.put(line.rstrip("\n"))
            lines.put(None)

        threading.Thread(target=read, daemon=True).start()
        hit = None
        child_pid = None
        try:
            while True:
                line = lines.get(timeout=CRASH_TIMEOUT_S)
                if line is None:
                    break
                if line.startswith("E4_PID "):
                    child_pid = int(line.split()[1])
                if line.startswith(CRASH_MARK):
                    hit = line[len(CRASH_MARK):].strip()
                    break
        except queue.Empty:
            pass
        finally:
            _kill_tree(proc)
    if hit is not None:
        assert child_pid is not None, "자식이 PID를 알리지 않았습니다"
        still = _alive(child_pid)
        _record(case=case, stage="kill", child_pid=child_pid, launcher_exit=proc.returncode, child_alive_after_kill=still)
        assert not still, f"강제 종료 뒤에도 자식 프로세스 {child_pid}가 살아 있습니다"
    if hit is None:
        pytest.fail(f"{point}: 지점에 닿기 전에 끝났습니다(종료 코드 {proc.returncode})\n"
                    f"{err_path.read_text(encoding='utf-8')[-3000:]}")
    return hit


def run(phase: str, point: str, root: Path) -> dict:
    """restart·resync 자식을 끝까지 돌리고 마지막 E4_RESULT 줄의 상태를 돌려준다."""
    done = subprocess.run([sys.executable, str(CHILD), phase, point, str(root)], cwd=REPO, env=_env(),
                          capture_output=True, text=True, encoding="utf-8", timeout=RUN_TIMEOUT_S)
    assert done.returncode == 0, f"{phase} {point} 실패(종료 코드 {done.returncode})\n{done.stderr[-3000:]}"
    results = [line for line in done.stdout.splitlines() if line.startswith(RESULT_MARK)]
    assert results, f"{phase} {point}: 결과 줄이 없습니다\n{done.stdout[-2000:]}"
    import json
    return json.loads(results[-1][len(RESULT_MARK):])


def expected_hit(point: str, variant: int) -> str:
    """crash 자식이 멈춰야 하는 지점의 이름(e4_child.hook의 label). 다른 지점에서 멈춘 시험이 통과하지 못하게 단언한다."""
    chroma, store, switcher = "ChromaVectorStore", "OriginalFileStore", "LocalIndexSwitcher"
    if point == "S2":
        when, nth = (("before", 1), ("after", 1), ("after", 2), ("after", 3))[variant]
        return f"{when} {chroma}.add_chunks #{nth}"
    if point in ("D1", "F1"):
        adds = 6 if point == "D1" else 12
        return (f"before {chroma}.add_chunks #{variant + 1}" if variant < adds
                else f"before {switcher}.commit_switch #1")
    return {
        "S1": f"after {store}.save_original #1",
        "S3a": f"after {chroma}.delete_chunks_of_document #1",
        "S3b": f"before {store}.remove_original #1",
        "S4a": f"before {chroma}.delete_chunks_of_document #1",
        "S4b": f"before {store}.remove_original #1",
        "S4c": f"after {store}.remove_original #1",
        "D2": f"after {switcher}.commit_switch #1",
        "F2": f"after {switcher}.commit_switch #1",
        "D3": "before ServerApiClient.report_sync_complete #1",
    }[point]


def m9(check, data_root: Path, case: str = "", stage: str = ""):
    """디스크에서 새로 읽어 엄격 모드로 센다. chromadb는 같은 경로의 클라이언트를 프로세스 안에서 공유하므로 앞뒤로 비운다.

    같은 검사를 E-07 검사 스크립트 CLI로도 새 프로세스에서 돌려(엄격 모드 = 기본) 종료 코드를 기록한다.
    0 합격, 1 불일치, 2 읽기 오류. 0이 아니면 실패다(2는 합격으로 세지 않는다)."""
    SharedSystemClient.clear_system_cache()
    try:
        report = check(data_root, allow_inflight=False)
    finally:
        SharedSystemClient.clear_system_cache()
    role = "server" if check is csc.check_server else "device"
    cli = subprocess.run([sys.executable, str(SCRIPT), role, "--data-root", str(data_root), "--json"], cwd=REPO,
                         env=_env(), capture_output=True, text=True, encoding="utf-8", timeout=RUN_TIMEOUT_S)
    _record(case=case, stage=stage, role=role, m9=report.m9, cli_exit=cli.returncode,
            documents_checked=report.documents_checked)
    assert report.m9 == 0, csc.format_report(report)
    assert cli.returncode == 0, f"검사 스크립트 종료 코드 {cli.returncode}\n{cli.stdout[-2000:]}{cli.stderr[-2000:]}"
    return report


# ---------------------------------------------------------------- 서버 (5.4절)

BASE = "기준매뉴얼"


def _docs(state: dict) -> dict[str, tuple[str, int]]:
    return {d["doc_name"]: (d["status"], d["chunk_count"]) for d in state["documents"]}


def _changes(state: dict, kind: str) -> int:
    return sum(1 for c in state["changes"] if c["change_type"] == kind)


SERVER_EXPECT = {
    # 시점: (남는 문서, 남는 원본, DOC_ADDED 수, DOC_REMOVED 수, 복구 보고에서 확인할 항목)
    "S1": ({BASE: ("REGISTERED", 5), "새매뉴얼": ("REGISTERED", 5)}, ["1/기준매뉴얼_v1.pdf", "1/새매뉴얼_v1.pdf"],
           2, 0, ("orphan_files_queued", 1)),
    "S2": ({BASE: ("REGISTERED", 5), "긴매뉴얼": ("REGISTERED", 40)}, ["1/긴매뉴얼_v1.pdf", "1/기준매뉴얼_v1.pdf"],
           2, 0, ("queued_processing", 1)),
    "S3a": ({BASE: ("REGISTERED", 5)}, ["1/기준매뉴얼_v1.pdf"], 1, 0, ("queued_processing", 1)),
    "S3b": ({BASE: ("REGISTERED", 5)}, ["1/기준매뉴얼_v1.pdf"], 1, 0, ("orphan_files_queued", 1)),
    "S4a": ({BASE: ("REGISTERED", 5)}, ["1/기준매뉴얼_v1.pdf"], 2, 1, ("completed_deletions", 1)),
    "S4b": ({BASE: ("REGISTERED", 5)}, ["1/기준매뉴얼_v1.pdf"], 2, 1, ("completed_deletions", 1)),
    "S4c": ({BASE: ("REGISTERED", 5)}, ["1/기준매뉴얼_v1.pdf"], 2, 1, ("completed_deletions", 1)),
}


@pytest.mark.parametrize("point, variant", _cases(SERVER_POINTS))
def test_서버_등록_삭제_도중_강제_종료_뒤_재시작하면_M9가_0건이다(point, variant, tmp_path, request):
    case, started = request.node.callspec.id, time.monotonic()
    root = tmp_path / "server"
    hit = crash(point, variant, root, case)
    _record(case=case, stage="crash", hit=hit)
    assert hit == expected_hit(point, variant)
    state = run("restart", point, root)
    _record(case=case, stage="recovery", recovery=state["recovery"])

    m9(csc.check_server, root, case, "restart")
    docs, originals, added, removed, (field, count) = SERVER_EXPECT[point]
    assert _docs(state) == docs
    assert sorted(state["originals"]) == sorted(originals)
    assert _changes(state, "DOC_ADDED") == added          # 다시 처리해도 DB 버전은 문서마다 한 번만 오른다
    assert _changes(state, "DOC_REMOVED") == removed      # 삭제는 1단계에서 올렸으므로 복구가 다시 올리지 않는다
    assert state["recovery"][field] == count, state["recovery"]
    assert state["recovery"]["failed"] == 0, state["recovery"]
    _record(case=case, stage="passed", seconds=round(time.monotonic() - started, 1))


# ---------------------------------------------------------------- 단말기 (6.5절)

BEFORE = {"A매뉴얼", "B매뉴얼", "C매뉴얼"}     # 첫 동기화 뒤 (DB 버전 3)
AFTER = {"A매뉴얼", "C매뉴얼", "D매뉴얼", "E매뉴얼"}   # 서버에서 B 삭제, D·E 등록 뒤 (DB 버전 6)

DEVICE_EXPECT = {
    # 시점: (재시작 뒤 문서, 재시작 뒤 DB 버전, 다시 동기화한 결과의 추가·삭제 수)
    # 추가·삭제 수는 SyncSummary의 값으로, 직전 활성 문서와 비교한 수다(전체 재동기화라도 다시 받은 A·C는 세지 않는다)
    "D1": (BEFORE, "3", (2, 1)),
    "D2": (AFTER, "6", (0, 0)),
    "D3": (AFTER, "6", (0, 0)),
    "F1": (BEFORE, "3", (2, 1)),
    "F2": (AFTER, "6", (0, 0)),
}


def _active(device: dict) -> set[str]:
    rows = device["rows"]
    assert all(r["collection"] == device["active_collection"] for r in rows), rows
    return {r["doc_name"] for r in rows if r["status"] == "ACTIVE"}


@pytest.mark.parametrize("point, variant", _cases(DEVICE_POINTS))
def test_단말기_동기화_도중_강제_종료_뒤_재시작하면_M9가_0건이고_다시_받으면_서버와_같아진다(point, variant, tmp_path, request):
    case, started = request.node.callspec.id, time.monotonic()
    root = tmp_path / "world"
    hit = crash(point, variant, root, case)
    _record(case=case, stage="crash", hit=hit)
    assert hit == expected_hit(point, variant)

    restarted = run("restart", point, root)
    _record(case=case, stage="recovery", active=sorted(_active(restarted["device"])),
            db_version=restarted["device"]["db_version"], collections=len(restarted["collections"]))
    m9(csc.check_device, root / "device", case, "restart")
    docs, version, (added, removed) = DEVICE_EXPECT[point]
    assert _active(restarted["device"]) == docs
    assert restarted["device"]["db_version"] == version
    assert restarted["catalog_damaged"] is False
    # 시작 정리가 끝난 뒤에는 활성이 아닌 컬렉션이 없다(전환 전에 만든 새 컬렉션, 전환 뒤 이전 컬렉션을 모두 지웠다)
    assert restarted["collections"] == [restarted["device"]["active_collection"]], restarted["collections"]

    synced = run("resync", point, root)
    m9(csc.check_device, root / "device", case, "resync_device")
    m9(csc.check_server, root / "server", case, "resync_server")
    assert _active(synced["device"]) == AFTER
    assert synced["device"]["db_version"] == str(synced["server_db_version"]) == "6"
    assert (synced["summary"]["added"], synced["summary"]["removed"]) == (added, removed)
    # F 시점은 단말기가 다른 임베딩 모델 값을 보내 서버가 전체 재동기화로 답한다. D 시점은 일반 동기화다
    assert synced["summary"]["full_resync"] is point.startswith("F")
    assert synced["summary"]["reported"] is True
    assert synced["collections"] == [synced["device"]["active_collection"]], synced["collections"]
    assert synced["synced_db_version"] == synced["server_db_version"]   # 9단계 전에 죽었어도 완료 보고가 닿는다(D3)
    _record(case=case, stage="passed", seconds=round(time.monotonic() - started, 1))
