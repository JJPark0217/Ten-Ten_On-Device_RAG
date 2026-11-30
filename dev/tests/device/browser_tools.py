"""헤드리스 Chromium 계열 브라우저로 단말기 화면(JavaScript)을 시험하는 도구.

- find_browser(): 시험에 쓸 브라우저를 찾는다. 환경 변수 ONDEVICE_RAG_TEST_BROWSER로 정할 수 있고(Pi:
  chromium-browser, Windows: msedge.exe), 정했는데 없으면 실패한다. 못 찾으면 None(시험은 건너뛴다).
- run_page(): 시험 페이지를 --dump-dom으로 열고 #vk-test-result의 JSON을 읽는다(가상 시간이라 결정적이다).
- CdpPage: DevTools 프로토콜로 페이지를 조작한다. 터치 에뮬레이션에서 마우스 입력을 보내면 브라우저가
  실제 손가락 터치(GestureTap)처럼 처리한다. websocket-client 패키지가 필요하다.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import subprocess
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

BROWSER_ENV = "ONDEVICE_RAG_TEST_BROWSER"
BROWSER_NAMES = ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "microsoft-edge", "msedge")
WINDOWS_PATHS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
)
COMMON_FLAGS = ("--headless=new", "--disable-gpu", "--no-first-run", "--no-default-browser-check")


def find_browser() -> str | None:
    """시험에 쓸 Chromium 계열 브라우저. 환경 변수로 정했는데 찾지 못하면 실패한다(조용히 건너뛰지 않게)."""
    configured = os.environ.get(BROWSER_ENV)
    if configured:
        found = configured if Path(configured).exists() else shutil.which(configured)
        if not found:
            pytest.fail(f"{BROWSER_ENV}={configured!r} 브라우저를 찾지 못했습니다")
        return found
    for name in BROWSER_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return next((path for path in WINDOWS_PATHS if Path(path).exists()), None)


def run_page(browser: str, page: Path, profile: Path) -> dict:
    """시험 페이지를 가상 시간으로 끝까지 돌리고 결과 JSON을 돌려준다."""
    command = [
        browser, *COMMON_FLAGS, f"--user-data-dir={profile}", "--window-size=600,1024",
        "--virtual-time-budget=60000", "--dump-dom", page.as_uri(),
    ]
    completed = subprocess.run(command, capture_output=True, timeout=180)
    dom = completed.stdout.decode("utf-8", errors="replace")
    found = re.search(r'<pre id="vk-test-result">(.*?)</pre>', dom, flags=re.S)
    assert found, f"시험 결과를 찾지 못했습니다(종료 코드 {completed.returncode}): {completed.stderr[-500:]!r}"
    text = html.unescape(found.group(1))
    assert text != "running", "시험이 끝나기 전에 브라우저가 멈췄습니다(--virtual-time-budget을 늘려 보세요)"
    return json.loads(text)


def _read_port_file(path: Path) -> str:
    """DevToolsActivePort 내용. 아직 없거나 브라우저가 쓰는 중이라 열 수 없으면(Windows PermissionError) 빈 문자열.
    시험을 여러 개 동시에 돌리면 쓰는 도중에 읽어 시험 준비가 실패했다(ISS-214). 포트와 경로 두 줄이 다 쓰였을 때만
    내용을 돌려준다(첫 줄 일부만 읽으면 잘못된 포트로 접속한다)."""
    try:
        text = path.read_text().strip()
    except OSError:
        return ""
    return text if len(text.splitlines()) >= 2 else ""


class CdpPage:
    """DevTools 프로토콜로 조작하는 헤드리스 브라우저 탭 하나. with 문으로 쓴다."""

    def __init__(self, browser: str, profile: Path, width: int = 600, height: int = 1024) -> None:
        import websocket  # websocket-client. 없으면 시험 모듈이 importorskip으로 건너뛴다

        self._proc = subprocess.Popen(
            [browser, *COMMON_FLAGS, f"--user-data-dir={profile}", f"--window-size={width},{height}",
             "--remote-debugging-port=0", "about:blank"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self._id = 0
        self._touch = False
        try:  # 준비 중 어떤 예외가 나도 브라우저를 닫는다(안 닫으면 고아 프로세스가 프로필을 잡고 남는다, ISS-214)
            port_file = profile / "DevToolsActivePort"
            deadline = time.monotonic() + 30
            while not (text := _read_port_file(port_file)):
                if time.monotonic() > deadline or self._proc.poll() is not None:
                    raise RuntimeError("브라우저의 DevTools 포트를 찾지 못했습니다")
                time.sleep(0.05)
            port = int(text.split()[0])
            targets = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=10))
            page = next(target for target in targets if target["type"] == "page")
            self._ws = websocket.create_connection(page["webSocketDebuggerUrl"], suppress_origin=True, timeout=60)
            self.send("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1, mobile=False)
        except BaseException:
            self.close()
            raise

    def __enter__(self) -> CdpPage:
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def post(self, method: str, **params: Any) -> int:
        """응답을 기다리지 않고 보낸다(터치 에뮬레이션의 마우스 입력은 응답이 늦게 온다)."""
        self._id += 1
        self._ws.send(json.dumps({"id": self._id, "method": method, "params": params}))
        return self._id

    def send(self, method: str, **params: Any) -> dict:
        wanted = self.post(method, **params)
        while True:
            message = json.loads(self._ws.recv())
            if message.get("id") == wanted:
                if "error" in message:
                    raise RuntimeError(f"{method}: {message['error']}")
                return message.get("result", {})

    def js(self, expression: str) -> Any:
        result = self.send("Runtime.evaluate", expression=expression, returnByValue=True, awaitPromise=True)
        if "exceptionDetails" in result:
            raise RuntimeError(json.dumps(result["exceptionDetails"], ensure_ascii=False)[:1000])
        return result["result"].get("value")

    def goto(self, page: Path) -> None:
        self.send("Page.enable")
        self.send("Page.navigate", url=page.as_uri())
        deadline = time.monotonic() + 30
        while self.js("document.readyState") != "complete":
            if time.monotonic() > deadline:
                raise RuntimeError(f"페이지를 열지 못했습니다: {page}")
            time.sleep(0.05)
        if self._touch:  # 페이지를 새로 열면 터치 에뮬레이션이 풀리므로 다시 건다
            self.emulate_touch()

    def wait_for(self, expression: str, timeout: float = 3.0) -> Any:
        """JS 식이 참이 될 때까지 기다린다(고정 대기 대신: CPU가 바쁜 Pi에서도 흔들리지 않게). 마지막 값을 돌려준다."""
        deadline = time.monotonic() + timeout
        value = self.js(expression)
        while not value and time.monotonic() < deadline:
            time.sleep(0.05)
            value = self.js(expression)
        return value

    def emulate_touch(self) -> None:
        """이후의 마우스 입력을 손가락 터치로 바꿔 보낸다(Pi의 터치스크린처럼 desktop 설정). 두 손가락까지."""
        self._touch = True
        self.send("Emulation.setTouchEmulationEnabled", enabled=True, maxTouchPoints=2)
        self.send("Emulation.setEmitTouchEventsForMouse", enabled=True, configuration="desktop")

    def touch_points(self, kind: str, points: list[tuple[int, float, float]]) -> None:
        """여러 손가락 터치. points는 (id, x, y) 목록이다. touchStart·touchMove는 닿아 있는 손가락 전부,
        touchEnd는 이번에 떼는 손가락이다. 손가락은 하나씩 명시해서 뗀다(빈 목록으로는 다 떼지지 않았다)."""
        self.send("Input.dispatchTouchEvent", type=kind,
                  touchPoints=[{"id": pid, "x": x, "y": y} for pid, x, y in points])

    def touch(self, x: float, y: float, hold: float = 0.05, move_to: tuple[float, float] | None = None) -> None:
        """한 번 눌렀다 뗀다. move_to를 주면 누른 채 그곳까지 끌고 가서 뗀다."""
        self.post("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
        self.post("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
        time.sleep(hold)
        if move_to:
            for step in range(1, 9):
                mx = x + (move_to[0] - x) * step / 8
                my = y + (move_to[1] - y) * step / 8
                self.post("Input.dispatchMouseEvent", type="mouseMoved", x=mx, y=my, button="left", buttons=1)
                time.sleep(0.02)
            x, y = move_to
        self.post("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)

    def center(self, selector: str) -> tuple[float, float]:
        box = self.js(f"(() => {{ const r = document.querySelector({json.dumps(selector)}).getBoundingClientRect();"
                      " return [r.left + r.width / 2, r.top + r.height / 2]; })()")
        return box[0], box[1]

    def close(self) -> None:
        ws = getattr(self, "_ws", None)  # 생성 중에 실패하면 아직 없다
        try:
            if ws is not None:
                ws.send(json.dumps({"id": self._id + 1, "method": "Browser.close"}))
        except Exception:
            pass
        try:
            self._proc.wait(10)
        except Exception:
            self._proc.kill()
