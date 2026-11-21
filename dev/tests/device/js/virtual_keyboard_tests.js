/*
 * 가상 키보드 시험(hangul.js·keyboard.js). test_virtual_keyboard.py가 헤드리스 브라우저로 이 페이지를 열고
 * #vk-test-result의 JSON({passed, failed, sections})을 읽는다. 브라우저에서 직접 열어도 결과가 보인다.
 *
 * 화면 시험의 이벤트는 실제 순서를 흉내 낸다: 입력창은 pointerdown → focus → pointerup → click,
 * 키는 키 가운데 좌표의 pointerdown → pointerup, 바깥은 pointerdown → (포커스 이동) → pointerup → click.
 * 손가락 터치(GestureTap) 순서는 합성 이벤트로 만들 수 없어서 test_virtual_keyboard_touch.py가 따로 본다.
 * 시간 관련 시험(지우기 반복, 예비 닫기)은 --virtual-time-budget에서 정확하다. 느린 기기에서 실제 시간으로
 * 열면 틀릴 수 있다.
 */
(function () {
  "use strict";

  const H = window.OndeviceHangul;
  const results = { passed: 0, failed: [], sections: {} };
  let section = "";
  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  let readyEvents = 0;
  document.addEventListener("vk-ready", () => { readyEvents += 1; });

  function eq(actual, expected, label) {
    if (JSON.stringify(actual) !== JSON.stringify(expected)) {
      throw new Error(`${label || ""} 기대 ${JSON.stringify(expected)}, 실제 ${JSON.stringify(actual)}`);
    }
  }
  function ok(cond, label) {
    if (!cond) throw new Error(label || "조건이 거짓");
  }
  async function check(name, fn) {
    try {
      await fn();
      results.passed += 1;
      results.sections[section] = (results.sections[section] || 0) + 1;
    } catch (error) {
      results.failed.push(`[${section}] ${name}: ${error.message}`);
    }
  }

  // ------------------------------------------------------------------ 조합 규칙

  const COMPOSE_CASES = [
    ["ㄱㅏ", "가"], ["ㄴㅐㅇㄱㅏㄱ", "냉각"], ["ㄷㅏㄹㄱ", "닭"], ["ㄷㅏㄹㄱㅏ", "달가"], ["ㄷㅏㄹㄱㅇㅡㄴ", "닭은"],
    ["ㄱㅏㅂㅅ", "값"], ["ㄱㅏㅂㅅㅣ", "갑시"], ["ㅂㅏㄹㅂㅇㅏ", "밟아"], ["ㅂㅏㄹㅂㅏ", "발바"], ["ㅇㅏㄴㅎ", "않"],
    ["ㅇㅏㄴㅎㅇㅏ", "않아"], ["ㅇㅏㄴㅈㅏ", "안자"], ["ㄴㅓㄹㅂㄷㅏ", "넓다"], ["ㅇㅣㄹㄱㄱㅣ", "읽기"], ["ㅇㅣㄹㄱㅇㅓ", "읽어"],
    ["ㅇㅗㅏ", "와"], ["ㅇㅗㅏㄴ", "완"], ["ㅁㅜㅓ", "뭐"], ["ㄱㅜㅔ", "궤"], ["ㅇㅡㅣ", "의"], ["ㅎㅗㅣ", "회"], ["ㅇㅗㅐ", "왜"],
    ["ㄱㅜㅣ", "귀"], ["ㅅㅗㅏ", "솨"], ["ㅇㅣㅆㅇㅓ", "있어"], ["ㄲㅗㅊ", "꽃"], ["ㅆㅏㅇ", "쌍"], ["ㄱㅏㄲㅏ", "가까"],
    ["ㅂㅏㄲ", "밖"], ["ㅂㅏㄲㅇㅔ", "밖에"], ["ㄸㅏㄸ", "따ㄸ"], ["ㅃㅏㅃ", "빠ㅃ"], ["ㅉㅏㅉㅏ", "짜짜"], ["ㄱㅏㅇㅏ", "가아"],
    ["ㅎㅏㄴㄱㅡㄹ", "한글"], ["ㄴㅐㅇㄱㅏㄱㅍㅐㄴ", "냉각팬"], ["ㅈㅓㅇㅈㅣ", "정지"], ["ㅊㅏㄷㅏㄴㄱㅣ", "차단기"],
    ["ㅋㅋ", "ㅋㅋ"], ["ㅏㄱ", "ㅏㄱ"], ["ㅏㅏ", "ㅏㅏ"], ["ㅗㅏ", "ㅘ"], ["ㄱㄱ", "ㄱㄱ"], ["ㄱ", "ㄱ"], ["ㅏ", "ㅏ"], ["", ""],
    ["ㅇㅖ", "예"], ["ㅇㅒ", "얘"], ["ㄷㅗㄹㅇㅏ", "돌아"], ["ㅁㅏㄴㅎㅇㅡㄴ", "많은"], ["ㅇㅣㄹㅎㅇㅓ", "잃어"], ["ㅁㅏㄹㅎ", "맗"],
    ["ㅁㅗㄱㅅ", "몫"], ["ㅇㅏㄴㅈㄷㅏ", "앉다"], ["ㄴㅓㄱㅅㅏ", "넉사"], ["ㅂㅏㄲㅏ", "바까"], ["ㅇㅣㅆㅓ", "이써"], ["ㄷㅏㄹㄱㅁㅏ", "닭마"],
    ["ㅗㅏㅏ", "ㅘㅏ"], ["ㄱㅗㅏㅏ", "과ㅏ"],
    // 모음 없는 겹자음은 하나로 합치고, 모음이 오면 나눈다(Windows·macOS 두벌식과 같음)
    ["ㄱㅅ", "ㄳ"], ["ㄹㄱ", "ㄺ"], ["ㄴㅎㅇㅏ", "ㄶ아"], ["ㄱㅅㅏ", "ㄱ사"], ["ㅂㅅㅂ", "ㅄㅂ"], ["ㄱㅅㄱ", "ㄳㄱ"],
  ];
  const split = (s) => Array.from(s);

  async function composeTests() {
    section = "compose";
    for (const [jamos, expected] of COMPOSE_CASES) {
      await check(`조합 ${jamos}`, () => eq(H.compose(split(jamos)), expected));
    }
    // 겹받침 11개(가 + 받침)와 겹모음 7개(ㄱ + 모음)를 하나씩 확인한다. 기대값은 유니코드 표에서 직접 적었다
    const COMPOUND_JONG = [
      ["ㄱㅅ", "갃"], ["ㄴㅈ", "갅"], ["ㄴㅎ", "갆"], ["ㄹㄱ", "갉"], ["ㄹㅁ", "갊"], ["ㄹㅂ", "갋"],
      ["ㄹㅅ", "갌"], ["ㄹㅌ", "갍"], ["ㄹㅍ", "갎"], ["ㄹㅎ", "갏"], ["ㅂㅅ", "값"],
    ];
    for (const [pair, expected] of COMPOUND_JONG) {
      await check(`겹받침 ${pair}`, () => eq(H.compose(split(`ㄱㅏ${pair}`)), expected));
    }
    const COMPOUND_JUNG = [["ㅗㅏ", "과"], ["ㅗㅐ", "괘"], ["ㅗㅣ", "괴"], ["ㅜㅓ", "궈"], ["ㅜㅔ", "궤"], ["ㅜㅣ", "귀"], ["ㅡㅣ", "긔"]];
    for (const [pair, expected] of COMPOUND_JUNG) {
      await check(`겹모음 ${pair}`, () => eq(H.compose(split(`ㄱ${pair}`)), expected));
    }
    await check("마지막 글자 시작 위치", () => {
      eq(H.composeDetailed(split("ㄷㅏㄹㄱㅏ")).lastStart, 3, "달가");
      eq(H.composeDetailed(split("ㄴㅐㅇㄱㅏㄱ")).lastStart, 3, "냉각");
      eq(H.composeDetailed(split("ㄱㅏㅇㅏ")).lastStart, 2, "가아");
      eq(H.composeDetailed(split("ㅏㅏ")).lastStart, 1, "ㅏㅏ");
      eq(H.composeDetailed(split("ㅇㅗㅏ")).lastStart, 0, "와");
      eq(H.composeDetailed(split("ㄱㅅ")).lastStart, 0, "ㄳ");
      eq(H.composeDetailed(split("ㄱㅅㅏ")).lastStart, 1, "ㄱ사");
    });
    await check("자모가 아니면 오류", () => {
      let thrown = false;
      try { H.compose(["a"]); } catch (error) { thrown = true; }
      ok(thrown, "영문 a를 받았는데 오류가 없다");
    });
    // 무작위 자모열: 앞부분과 마지막 글자를 따로 합쳐도 같고, 마지막 글자는 한 칸이며, 한 자씩 입력해도 같다
    await check("무작위 자모열 2,000개", () => {
      const pool = H.CHO.concat(H.JUNG);
      let seed = 20261111;
      const rand = (n) => { seed = (seed * 1103515245 + 12345) % 2147483648; return seed % n; };
      for (let t = 0; t < 2000; t += 1) {
        const jamos = Array.from({ length: 1 + rand(8) }, () => pool[rand(pool.length)]);
        const { text, lastStart } = H.composeDetailed(jamos);
        const head = H.compose(jamos.slice(0, lastStart));
        const tail = H.compose(jamos.slice(lastStart));
        eq(head + tail, text, `앞뒤 나눔 ${jamos.join("")}`);
        eq(tail.length, 1, `마지막 글자 길이 ${jamos.join("")}`);
        const composer = new H.Composer();
        let state = { value: "", start: 0, end: 0 };
        jamos.forEach((ch) => { state = composer.typeJamo(state, ch); });
        eq(state.value, text, `한 자씩 입력 ${jamos.join("")}`);
      }
    });
  }

  // ------------------------------------------------------------------ 편집 규칙

  function typeAll(composer, state, jamos) {
    return split(jamos).reduce((s, ch) => composer.typeJamo(s, ch), state);
  }
  const empty = () => ({ value: "", start: 0, end: 0 });

  async function composerTests() {
    section = "composer";
    for (const [jamos, expected] of COMPOSE_CASES) {
      await check(`한 자씩 입력 ${jamos}`, () => eq(typeAll(new H.Composer(), empty(), jamos).value, expected));
    }
    await check("가운데에 넣기", () => {
      eq(typeAll(new H.Composer(), { value: "AB", start: 1, end: 1 }, "ㄱㅏ"), { value: "A가B", start: 2, end: 2 });
    });
    await check("선택 범위를 바꿔 넣기", () => {
      eq(new H.Composer().typeJamo({ value: "abc", start: 0, end: 3 }, "ㄱ"), { value: "ㄱ", start: 1, end: 1 });
    });
    await check("조합 중 지우기는 자모 하나씩", () => {
      const c = new H.Composer();
      let s = typeAll(c, empty(), "ㅎㅏㄴ");
      eq(s.value, "한");
      s = c.backspace(s); eq(s.value, "하");
      s = c.backspace(s); eq(s.value, "ㅎ");
      s = c.backspace(s); eq(s, { value: "", start: 0, end: 0 });
      ok(!c.composing, "다 지운 뒤에도 조합 중");
    });
    await check("확정된 앞 글자는 통째로 지움", () => {
      const c = new H.Composer();
      let s = typeAll(c, empty(), "ㄴㅐㅇㄱㅏㄱ");
      s = c.backspace(s); eq(s.value, "냉가");
      s = c.backspace(s); eq(s.value, "냉ㄱ");
      s = c.backspace(s); eq(s.value, "냉");
      s = c.backspace(s); eq(s.value, "", "냉을 ㄴㅐ로 쪼개지 않는다");
    });
    await check("겹모음·겹받침·겹자음 지우기", () => {
      const c = new H.Composer();
      let s = typeAll(c, empty(), "ㅇㅗㅏ");
      s = c.backspace(s); eq(s.value, "오");
      const d = new H.Composer();
      let t = typeAll(d, empty(), "ㄷㅏㄹㄱ");
      t = d.backspace(t); eq(t.value, "달");
      t = typeAll(d, t, "ㄱㅏ"); eq(t.value, "달가");
      t = d.backspace(t); eq(t.value, "달ㄱ");
      const e = new H.Composer();
      let u = typeAll(e, empty(), "ㄱㅅ"); eq(u.value, "ㄳ");
      u = e.backspace(u); eq(u.value, "ㄱ");
    });
    await check("지운 뒤 이어서 조합", () => {
      const c = new H.Composer();
      let s = typeAll(c, empty(), "ㄴㅐㅇ");
      s = c.backspace(s); eq(s.value, "내");
      s = typeAll(c, s, "ㅁ"); eq(s.value, "냄", "지운 글자에 다시 받침");
      s = typeAll(c, s, "ㅏ"); eq(s.value, "내마", "그 받침이 다음 글자로 옮겨 감");
    });
    await check("글자 입력은 조합을 끝냄", () => {
      const c = new H.Composer();
      let s = typeAll(c, empty(), "ㅎㅏㄴ");
      s = c.typeText(s, " "); eq(s.value, "한 ");
      s = c.backspace(s); eq(s.value, "한");
      s = c.backspace(s); eq(s.value, "", "띄어쓰기로 확정된 글자는 통째로 지운다");
    });
    await check("바깥에서 값이 바뀌면 새로 조합", () => {
      const c = new H.Composer();
      typeAll(c, empty(), "ㄱ");
      eq(c.typeJamo(empty(), "ㅏ").value, "ㅏ", "화면이 입력창을 비운 뒤");
    });
    await check("커서를 옮기면 새로 조합", () => {
      const c = new H.Composer();
      const s = typeAll(c, empty(), "ㄱㅏ");
      eq(c.typeJamo({ value: s.value, start: 0, end: 0 }, "ㄴ"), { value: "ㄴ가", start: 1, end: 1 });
    });
    await check("커서 앞 글자 지우기·맨 앞·선택 지우기", () => {
      const c = new H.Composer();
      eq(c.backspace({ value: "ab", start: 2, end: 2 }), { value: "a", start: 1, end: 1 });
      eq(c.backspace({ value: "ab", start: 0, end: 0 }), { value: "ab", start: 0, end: 0 });
      eq(c.backspace({ value: "abcd", start: 1, end: 3 }), { value: "ad", start: 1, end: 1 });
      eq(c.backspace({ value: "a😀", start: 3, end: 3 }), { value: "a", start: 1, end: 1 }, "이모지");
    });
    await check("되돌리기(글자 수 제한용)", () => {
      const c = new H.Composer();
      const s = typeAll(c, empty(), "ㄱ");
      const before = c.snapshot();
      c.typeJamo(s, "ㅏ");
      c.restore(before);
      eq(c.typeJamo(s, "ㅗ").value, "고", "되돌린 상태에서 이어서 조합");
    });
  }

  // ------------------------------------------------------------------ 화면(키 버튼·열고 닫기)

  const vk = () => window.OndeviceKeyboard.instance;
  const $ = (sel) => document.querySelector(sel);

  function center(el) {
    const box = el.getBoundingClientRect();
    return { x: box.left + box.width / 2, y: box.top + box.height / 2 };
  }
  function pointer(type, el, at, id = 1) {
    const { x, y } = at || center(el);
    const event = new PointerEvent(type, {
      bubbles: true, cancelable: true, clientX: x, clientY: y, pointerId: id, isPrimary: id === 1,
    });
    el.dispatchEvent(event);
    return event;
  }
  function keyFor(action, value) {
    const sel = value === undefined
      ? `.vk-key[data-action="${action}"]`
      : `.vk-key[data-action="${action}"][data-value="${CSS.escape(value)}"]`;
    const key = document.querySelector(sel);
    if (!key) throw new Error(`키가 없습니다: ${action} ${value === undefined ? "" : value}`);
    return key;
  }
  function pressKey(key) { // 키 가운데를 눌렀다 뗀다
    pointer("pointerdown", key);
    pointer("pointerup", key);
  }
  function tapChars(text) {
    split(text).forEach((ch) => pressKey(keyFor("char", ch)));
  }
  function touchInput(el) { // 입력창을 누름: 누르면 포커스가 들어오고, 떼면 click
    pointer("pointerdown", el);
    el.focus();
    pointer("pointerup", el);
    el.click();
  }
  function tapOutside(el, { click = true } = {}) { // 키보드 밖을 누름: 포커스는 누른 곳으로 옮겨 간다
    pointer("pointerdown", el);
    if (el.matches("button, input, textarea, [tabindex]")) el.focus();
    else if (document.activeElement) document.activeElement.blur();
    pointer("pointerup", el);
    if (click) el.click();
  }
  async function reset() {
    if (vk().isOpen) vk().close();
    await sleep(5);
    document.querySelectorAll("#q, #t, #tel, #pw").forEach((el) => {
      el.value = ""; el.disabled = false; el.readOnly = false; el.required = false;
    });
    $("#q").removeAttribute("maxlength");
    if (document.activeElement) document.activeElement.blur();
    if (vk().letters !== "ko") vk().press("lang");
  }

  async function domTests() {
    section = "dom";
    await check("화면을 .vk-page로 감싸고 키보드를 맨 아래·맨 위층에 붙임", () => {
      const page = document.body.querySelector(":scope > .vk-page");
      ok(page && page.contains($("#q")), "입력창이 .vk-page 안에 없다");
      ok(document.body.lastElementChild === vk().panel, "키보드가 body 맨 아래가 아니다");
      const style = getComputedStyle(vk().panel);
      eq([style.order, style.zIndex, style.position, style.touchAction], ["1", "10000", "relative", "none"]);
      eq(getComputedStyle(document.documentElement).overscrollBehaviorX, "none", "쓸어서 뒤로 가기를 막지 않았다");
      ok(!vk().isOpen, "처음부터 열려 있다");
      eq(vk().panel.getAttribute("aria-hidden"), "true");
      eq(readyEvents, 1, "vk-ready 이벤트");
    });
    await check("모든 키가 48px 이상", () => {
      touchInput($("#q"));
      const small = Array.from(document.querySelectorAll(".vk-key")).filter((key) => {
        const box = key.getBoundingClientRect();
        return box.width < 48 || box.height < 48;
      });
      eq(small.map((key) => key.textContent), [], "48px보다 작은 키");
    });
    await reset();

    await check("입력창을 누르면 열리고 OS 키보드·맞춤법 밑줄·자동완성을 끔", () => {
      touchInput($("#q"));
      ok(vk().isOpen, "열리지 않았다");
      eq(vk().target, $("#q"));
      eq(vk().panel.getAttribute("aria-hidden"), "false");
      eq($("#q").getAttribute("inputmode"), "none");
      eq([$("#q").spellcheck, $("#q").getAttribute("autocomplete")], [false, "off"], "맞춤법 밑줄·자동완성");
      ok(document.body.classList.contains("vk-shown"), "body에 vk-shown이 없다");
    });
    await reset();
    await check("누르기만 해서는 열지 않고, 손을 뗀 뒤 포커스가 들어오면 엶(터치 순서)", () => {
      pointer("pointerdown", $("#q"));
      ok(!vk().isOpen, "pointerdown에서 열렸다");
      pointer("pointerup", $("#q"));
      ok(!vk().isOpen, "포커스 전에 열렸다");
      $("#q").focus();
      ok(vk().isOpen, "포커스가 들어왔는데 열리지 않았다");
    });
    await reset();
    await check("코드로 포커스만 주면 열지 않음", () => {
      $("#q").focus();
      ok(!vk().isOpen, "autofocus 같은 코드 포커스에서 열렸다");
    });
    await check("이미 포커스된 입력창을 누르면 click에서 열림", () => {
      ok(document.activeElement === $("#q"), "앞 시험에서 포커스가 없다");
      pointer("pointerdown", $("#q"));
      pointer("pointerup", $("#q"));
      $("#q").click();
      ok(vk().isOpen, "열리지 않았다");
    });
    await check("화면이 정한 inputmode·spellcheck·autocomplete는 그대로", () => {
      const el = $("#t");
      el.setAttribute("inputmode", "text");
      el.setAttribute("spellcheck", "true");
      el.setAttribute("autocomplete", "on");
      touchInput(el);
      eq([el.getAttribute("inputmode"), el.spellcheck, el.getAttribute("autocomplete")], ["text", true, "on"]);
      ["inputmode", "spellcheck", "autocomplete"].forEach((name) => el.removeAttribute(name));
    });
    await reset();

    await check("키를 눌러도 포커스가 빠지지 않고 브라우저 메뉴도 막음", () => {
      touchInput($("#q"));
      const key = keyFor("char", "ㅎ");
      ok(pointer("pointerdown", key).defaultPrevented, "키 pointerdown의 기본 동작을 막지 않았다");
      pointer("pointerup", key);
      const menu = new MouseEvent("contextmenu", { bubbles: true, cancelable: true });
      key.dispatchEvent(menu);
      ok(menu.defaultPrevented, "contextmenu를 막지 않았다");
      eq($("#q").value, "ㅎ");
    });
    await reset();

    await check("한글 입력", () => {
      touchInput($("#q"));
      tapChars("ㅎㅏㄴㄱㅡㄹ");
      eq($("#q").value, "한글");
      pressKey(keyFor("space"));
      tapChars("ㄴㅐㅇㄱㅏㄱㅍㅐㄴ");
      eq($("#q").value, "한글 냉각팬");
      pressKey(keyFor("backspace"));
      eq($("#q").value, "한글 냉각패");
    });
    await check("click만으로는 입력하지 않음(같은 키 위에서 손을 뗄 때만)", () => {
      $("#q").value = "";
      keyFor("char", "ㄱ").click();
      eq($("#q").value, "");
      pointer("pointerdown", keyFor("char", "ㄱ"));
      pointer("pointerup", keyFor("char", "ㄱ"), center(keyFor("char", "ㄴ"))); // 끌어서 옆 키(약 60px)에서 뗌
      eq($("#q").value, "", "다른 키 위에서 뗐는데 입력됐다");
    });
    await check("길게 눌러도 그 키가 입력됨", async () => {
      $("#q").value = "";
      const key = keyFor("char", "ㅇ");
      pointer("pointerdown", key);
      await sleep(800);
      pointer("pointerup", key);
      eq($("#q").value, "ㅇ");
    });
    await check("input 이벤트의 inputType", () => {
      $("#q").value = "";
      const types = [];
      const listener = (e) => types.push(e.inputType);
      $("#q").addEventListener("input", listener);
      tapChars("ㄱ");
      pressKey(keyFor("space"));
      pressKey(keyFor("backspace"));
      $("#q").removeEventListener("input", listener);
      eq(types, ["insertCompositionText", "insertText", "deleteContentBackward"]);
    });
    await reset();

    await check("한글 Shift는 한 번(두 번 눌러도 고정하지 않음)", () => {
      touchInput($("#q"));
      pressKey(keyFor("shift"));
      pressKey(keyFor("char", "ㅃ"));
      eq(vk().shift, "off", "한 글자 뒤에 풀리지 않았다");
      pressKey(keyFor("char", "ㅏ"));
      eq($("#q").value, "빠");
      pressKey(keyFor("shift"));
      pressKey(keyFor("shift"));
      eq(vk().shift, "off", "한글에서 고정됐다");
      pressKey(keyFor("shift"));
      pressKey(keyFor("char", "ㅖ"));
      eq($("#q").value, "빠ㅖ");
    });
    await reset();

    await check("장비명 MEP-803A 입력(영문·숫자·기호)", () => {
      touchInput($("#q"));
      pressKey(keyFor("lang"));
      eq(vk().mode, "en");
      ["M", "E", "P"].forEach((ch) => { pressKey(keyFor("shift")); pressKey(keyFor("char", ch)); });
      pressKey(keyFor("mode", "sym1"));
      tapChars("-803");
      pressKey(keyFor("mode", "letters"));
      eq(vk().mode, "en", "글자 배열로 돌아가지 않았다");
      pressKey(keyFor("shift"));
      pressKey(keyFor("char", "A"));
      eq($("#q").value, "MEP-803A");
    });
    await check("영문 Shift 두 번은 대문자 고정", () => {
      $("#q").value = "";
      pressKey(keyFor("shift"));
      pressKey(keyFor("shift"));
      eq(vk().shift, "lock");
      tapChars("AB");
      eq(vk().shift, "lock", "고정이 풀렸다");
      pressKey(keyFor("shift"));
      tapChars("c");
      eq($("#q").value, "ABc");
    });
    await check("기호 두 번째 화면(§ 있음, 역슬래시 없음)", () => {
      $("#q").value = "";
      pressKey(keyFor("mode", "sym1"));
      pressKey(keyFor("mode", "sym2"));
      tapChars("℃±[§");
      eq($("#q").value, "℃±[§");
      ok(!document.querySelector('.vk-key[data-value="\\\\"]'), "역슬래시 키가 있다(한국어 글꼴에서 ₩로 보인다)");
      pressKey(keyFor("mode", "sym1"));
      eq(vk().mode, "sym1");
    });
    await reset();

    await check("확인은 폼을 제출하고 키보드를 내림", () => {
      let submitted = 0;
      let keydown = 0;
      const onSubmit = (e) => { e.preventDefault(); submitted += 1; };
      const onKey = (e) => { if (e.key === "Enter") keydown += 1; };
      $("#f").addEventListener("submit", onSubmit);
      $("#q").addEventListener("keydown", onKey);
      touchInput($("#q"));
      tapChars("ㄱㅏ");
      pressKey(keyFor("enter"));
      $("#f").removeEventListener("submit", onSubmit);
      $("#q").removeEventListener("keydown", onKey);
      eq([submitted, keydown], [1, 1]);
      ok(!vk().isOpen, "키보드가 내려가지 않았다");
      eq($("#q").value, "가");
    });
    await check("화면이 Enter를 막으면 제출하지 않음", () => {
      let submitted = 0;
      const onSubmit = (e) => { e.preventDefault(); submitted += 1; };
      const onKey = (e) => e.preventDefault();
      $("#f").addEventListener("submit", onSubmit);
      $("#q").addEventListener("keydown", onKey);
      touchInput($("#q"));
      pressKey(keyFor("enter"));
      $("#f").removeEventListener("submit", onSubmit);
      $("#q").removeEventListener("keydown", onKey);
      eq(submitted, 0);
    });
    await check("textarea에서 확인은 줄바꿈", () => {
      touchInput($("#t"));
      tapChars("ㄱ");
      pressKey(keyFor("enter"));
      tapChars("ㄴ");
      eq($("#t").value, "ㄱ\nㄴ");
      ok(vk().isOpen, "textarea에서 키보드가 내려갔다");
    });
    await reset();

    await check("값을 바꾸고 내리면 change 이벤트", async () => {
      let changes = 0;
      const listener = () => { changes += 1; };
      $("#q").addEventListener("change", listener);
      touchInput($("#q"));
      tapChars("ㄱ");
      tapOutside($("#blank"));
      await sleep(5);
      touchInput($("#q"));
      tapOutside($("#blank"));
      await sleep(5);
      $("#q").removeEventListener("change", listener);
      eq(changes, 1, "바꾼 한 번만");
    });
    await reset();

    await check("다른 입력창을 누르면 그대로 열린 채 옮겨 감", () => {
      touchInput($("#q"));
      pressKey(keyFor("mode", "sym1"));
      touchInput($("#t"));
      ok(vk().isOpen, "내려갔다");
      eq(vk().target, $("#t"));
      eq(vk().mode, "ko", "새 입력창에서 글자 배열로 돌아가지 않았다");
    });
    await check("화면 코드가 포커스를 옮기면 따라감", () => {
      $("#q").focus();
      eq(vk().target, $("#q"));
      ok(vk().isOpen);
    });
    await reset();
    await check("tel은 숫자 배열, password는 영문 배열로 엶", () => {
      touchInput($("#tel"));
      eq(vk().mode, "sym1");
      touchInput($("#pw"));
      eq(vk().mode, "en");
      eq(vk().letters, "ko", "글자 배열 기본값을 바꾸면 안 된다");
    });
    await reset();

    await check("바깥 버튼을 누르면 그 버튼 동작 뒤에 내려감", async () => {
      let openWhenClicked = null;
      const onClick = () => { openWhenClicked = vk().isOpen; };
      $("#other").addEventListener("click", onClick);
      touchInput($("#q"));
      tapOutside($("#other"));
      $("#other").removeEventListener("click", onClick);
      eq(openWhenClicked, true, "버튼 click 때 이미 내려가 있었다(화면이 움직여 다른 곳이 눌릴 수 있다)");
      await sleep(5);
      ok(!vk().isOpen, "내려가지 않았다");
      eq(vk().panel.getAttribute("aria-hidden"), "true");
      ok(!document.body.classList.contains("vk-shown"), "body에 vk-shown이 남았다");
    });
    await check("바깥 버튼이 click 전파를 막아도 내려감", async () => {
      const stop = (e) => e.stopPropagation();
      $("#stopper").addEventListener("click", stop);
      touchInput($("#q"));
      tapOutside($("#stopper"));
      $("#stopper").removeEventListener("click", stop);
      await sleep(5);
      ok(!vk().isOpen, "내려가지 않았다");
    });
    await check("빈 곳을 눌러도 내려감", async () => {
      touchInput($("#q"));
      tapOutside($("#blank"));
      await sleep(5);
      ok(!vk().isOpen, "내려가지 않았다");
      ok(document.activeElement !== $("#q"), "입력창 포커스가 남았다");
    });
    await check("click이 오지 않는 곳(비활성 버튼 등)을 눌러도 잠시 뒤 내려감", async () => {
      touchInput($("#q"));
      tapOutside($("#blank"), { click: false });
      await sleep(100);
      ok(vk().isOpen, "click을 기다리지 않고 바로 내려갔다");
      await sleep(300);
      ok(!vk().isOpen, "내려가지 않았다");
    });
    await check("누르고 끌어서 스크롤하면(pointercancel) 그대로", async () => {
      touchInput($("#q"));
      pointer("pointerdown", $("#blank"));
      pointer("pointercancel", $("#blank"));
      await sleep(400);
      ok(vk().isOpen, "스크롤하려고 끌었는데 내려갔다");
      $("#blank").click(); // 취소된 누르기 뒤에 오는 엉뚱한 click(코드에서 부름 등)
      await sleep(5);
      ok(vk().isOpen, "취소된 누르기가 남아 있다가 나중 click에 내려갔다");
    });
    await reset();
    await check("바깥 버튼이 다른 입력창에 포커스를 주면 그 입력창에 붙어 있음", async () => {
      const focusT = () => $("#t").focus();
      $("#other").addEventListener("click", focusT);
      touchInput($("#q"));
      tapOutside($("#other"));
      $("#other").removeEventListener("click", focusT);
      await sleep(5);
      ok(vk().isOpen, "내려갔다");
      eq(vk().target, $("#t"));
      eq(document.activeElement, $("#t"), "새 입력창의 포커스를 뺐었다");
    });
    await reset();
    await check("라벨을 누르면(입력창에 포커스) 내려가지 않음", async () => {
      touchInput($("#q"));
      pointer("pointerdown", $("#qlabel"));
      pointer("pointerup", $("#qlabel"));
      $("#qlabel").click(); // 라벨 click은 입력창에 포커스를 준다
      await sleep(5);
      ok(vk().isOpen, "내려갔다");
      eq(document.activeElement, $("#q"));
    });
    await reset();
    await check("화면 코드가 입력창 포커스를 빼면 내려감", async () => {
      touchInput($("#q"));
      $("#q").blur();
      await sleep(5);
      ok(!vk().isOpen, "내려가지 않았다");
    });
    await reset();

    await check("숫자 입력창·data-vk=off는 키보드를 쓰지 않음", () => {
      touchInput($("#n"));
      ok(!vk().isOpen, "type=number에서 열렸다");
      touchInput($("#off"));
      ok(!vk().isOpen, "data-vk=off에서 열렸다");
    });
    await reset();
    await check("입력창이 비활성이 되면 키를 눌렀을 때 내려감", () => {
      touchInput($("#q"));
      $("#q").disabled = true;
      pressKey(keyFor("char", "ㄱ"));
      ok(!vk().isOpen, "내려가지 않았다");
      eq($("#q").value, "");
    });
    await reset();
    await check("입력창이 읽기 전용이 되면 키를 눌렀을 때 내려감", () => {
      touchInput($("#q"));
      $("#q").readOnly = true;
      pressKey(keyFor("char", "ㄱ"));
      ok(!vk().isOpen, "내려가지 않았다");
      eq($("#q").value, "");
    });
    await reset();

    await check("글자 수 제한(maxlength): 넘게 넣지 않고, 지우기는 막지 않음", () => {
      $("#q").setAttribute("maxlength", "3");
      touchInput($("#q"));
      pressKey(keyFor("lang"));
      tapChars("abcd");
      eq($("#q").value, "abc");
      pressKey(keyFor("lang"));
      $("#q").value = "ab";
      tapChars("ㄱㅏㄴ");
      eq($("#q").value, "ab간", "조합으로 같은 칸에서 바뀌는 것은 막지 않는다");
      $("#q").value = "abcdef"; // 화면이 제한보다 긴 값을 넣었다
      pressKey(keyFor("backspace"));
      eq($("#q").value, "abcde");
    });
    await reset();

    await check("지우기 반복: 450ms 전에는 안 지우고, 누르고 있으면 반복, 손을 떼도 한 번 더 지우지 않음", async () => {
      touchInput($("#q"));
      $("#q").value = "abcdefghij";
      $("#q").setSelectionRange(10, 10);
      const key = keyFor("backspace");
      pointer("pointerdown", key);
      await sleep(300);
      eq($("#q").value.length, 10, "반복이 너무 빨리 시작했다");
      await sleep(300);
      const afterHold = $("#q").value.length;
      ok(afterHold <= 8, `누르고 있는 동안 두 번 이상 지우지 않았다(남은 길이 ${afterHold})`);
      pointer("pointerup", key);
      eq($("#q").value.length, afterHold, "손을 뗄 때 한 번 더 지웠다");
      await sleep(200);
      eq($("#q").value.length, afterHold, "손을 뗀 뒤에도 지웠다");
      pressKey(key);
      eq($("#q").value.length, afterHold - 1, "보통 누르기");
    });
    await check("지우기 반복 중 손가락이 키 밖으로 나가면(pointercancel) 멈춤", async () => {
      $("#q").value = "abcdefghij";
      $("#q").setSelectionRange(10, 10);
      const key = keyFor("backspace");
      pointer("pointerdown", key);
      await sleep(500);
      pointer("pointercancel", key);
      const afterCancel = $("#q").value.length;
      await sleep(300);
      eq($("#q").value.length, afterCancel, "취소한 뒤에도 계속 지웠다");
    });
    await reset();

    await check("열면 입력창이 보이게 스크롤", () => {
      let scrolled = 0;
      $("#q").scrollIntoView = () => { scrolled += 1; };
      touchInput($("#q"));
      delete $("#q").scrollIntoView;
      eq(scrolled, 1, "전환 효과가 없으면 바로 스크롤해야 한다");
    });
    await reset();

    await check("두 손가락으로 겹쳐 눌러도 둘 다 입력", () => {
      touchInput($("#q"));
      const g = keyFor("char", "ㄱ");
      const a = keyFor("char", "ㅏ");
      pointer("pointerdown", g, null, 1);
      pointer("pointerdown", a, null, 2);
      pointer("pointerup", g, null, 1);
      pointer("pointerup", a, null, 2);
      eq($("#q").value, "가", "먼저 누른 손가락을 먼저 뗌");
      $("#q").value = "";
      pointer("pointerdown", g, null, 1);
      pointer("pointerdown", a, null, 2);
      pointer("pointerup", a, null, 2);
      pointer("pointerup", g, null, 1);
      eq($("#q").value, "ㅏㄱ", "나중에 누른 손가락을 먼저 뗌");
    });
    await check("손가락이 그대로인데 키가 밑에서 움직였으면(올라오는 중) 누른 키로 봄", () => {
      $("#q").value = "";
      const key = keyFor("char", "ㅂ");
      const at = center(key);
      pointer("pointerdown", key, at);
      key.style.visibility = "hidden"; // 손을 뗄 때는 그 자리에 다른 것이 있다
      pointer("pointerup", key, at);
      key.style.visibility = "";
      eq($("#q").value, "ㅂ");
    });
    await check("Shift 한 번을 켠 채 두 손가락으로 겹쳐 눌러도 둘 다 입력", () => {
      $("#q").value = "";
      pressKey(keyFor("shift"));
      const pp = keyFor("char", "ㅃ");
      const aOld = keyFor("char", "ㅏ");
      const aAt = center(aOld);
      pointer("pointerdown", pp, null, 1);
      pointer("pointerdown", aOld, aAt, 2);
      pointer("pointerup", pp, null, 1); // Shift가 풀리며 키를 다시 그린다: 누르고 있던 ㅏ 요소가 사라진다
      ok(!aOld.isConnected, "다시 그리지 않아 이 시험이 뜻이 없다");
      aOld.dispatchEvent(new PointerEvent("lostpointercapture", { bubbles: true, pointerId: 2 }));
      document.dispatchEvent(new PointerEvent("lostpointercapture", { bubbles: true, pointerId: 2 }));
      pointer("pointerup", keyFor("char", "ㅏ"), aAt, 2); // pointerup은 그 자리의 새 키로 온다
      eq($("#q").value, "빠");
    });
    await check("지우기를 누른 채 손가락이 키 밖으로 나가면 반복을 멈춤", async () => {
      $("#q").value = "abcdefghij";
      $("#q").setSelectionRange(10, 10);
      const key = keyFor("backspace");
      pointer("pointerdown", key, null, 3);
      await sleep(500);
      const box = key.getBoundingClientRect();
      document.dispatchEvent(new PointerEvent("pointermove", { bubbles: true, pointerId: 3, clientX: box.left, clientY: box.top - 300 }));
      const afterMove = $("#q").value.length;
      await sleep(300);
      eq($("#q").value.length, afterMove, "키 밖으로 나간 뒤에도 계속 지웠다");
      const c = center(key);
      document.dispatchEvent(new PointerEvent("pointermove", { bubbles: true, pointerId: 3, clientX: c.x, clientY: c.y }));
      pointer("pointerup", key, c, 3); // 다시 키 위로 돌아와 뗌
      eq($("#q").value.length, afterMove, "밖으로 밀었다가 돌아와 떼자 한 번 더 지웠다");
    });
    await check("손 떼는 신호를 끝내 못 받은 키는 5초 뒤 버림(지우기 반복도 멈춤)", async () => {
      $("#q").value = "x".repeat(200);
      $("#q").setSelectionRange(200, 200);
      pointer("pointerdown", keyFor("backspace"), null, 8); // pointerup이 오지 않는다
      await sleep(5600);
      const afterCap = $("#q").value.length;
      ok(afterCap >= 100, `5초가 지나도 계속 지웠다(남은 길이 ${afterCap})`);
      await sleep(500);
      eq($("#q").value.length, afterCap, "반복이 멈추지 않았다");
      $("#q").blur();
      await sleep(5);
      ok(!vk().isOpen, "오래된 키 때문에 코드 blur에 내려가지 않았다");
    });
    await reset();
    await check("손 떼는 신호를 놓치면(lostpointercapture) 그 손가락의 키를 버림", async () => {
      touchInput($("#q"));
      $("#q").value = "abcdefghij";
      $("#q").setSelectionRange(10, 10);
      const key = keyFor("backspace");
      pointer("pointerdown", key, null, 7);
      document.dispatchEvent(new PointerEvent("lostpointercapture", { bubbles: true, pointerId: 7 }));
      await sleep(600);
      eq($("#q").value.length, 10, "손을 뗀 신호 없이 계속 지웠다");
      ok(!key.classList.contains("vk-pressed"), "눌림 표시가 남았다");
      $("#q").blur();
      await sleep(5);
      ok(!vk().isOpen, "남은 키 때문에 코드 blur에 내려가지 않았다");
    });
    await reset();
    await check("연 직후 원래 입력창 자리를 다시 누르면(두 번 누르기) 키로 받지 않음", async () => {
      touchInput($("#q"));
      const old = $("#q").getBoundingClientRect(); // 키보드가 올라오기 전 자리(시험 페이지는 위쪽)
      const at = { x: old.left + 5, y: old.top + 5 };
      const key = keyFor("char", "ㄱ");
      pointer("pointerdown", key, at);
      pointer("pointerup", key, at);
      eq($("#q").value, "", "두 번째 누르기가 키로 입력됐다");
      await sleep(400);
      pressKey(key);
      eq($("#q").value, "ㄱ", "시간이 지난 뒤의 키 입력을 막았다");
    });
    await reset();
    await check("다른 입력창에서 시작한 스크롤(pointercancel)은 대상을 옮기지 않음", () => {
      touchInput($("#q"));
      pointer("pointerdown", $("#t"));
      pointer("pointercancel", $("#t"));
      eq(vk().target, $("#q"), "포커스는 그대로인데 대상이 옮겨 갔다");
      tapChars("ㄱ");
      eq([$("#q").value, $("#t").value], ["ㄱ", ""]);
    });
    await reset();
    await check("확인은 change를 submit보다 먼저 보냄(브라우저와 같은 순서)", () => {
      const order = [];
      const onChange = () => order.push(`change:${$("#q").value}`);
      const onSubmit = (e) => { e.preventDefault(); order.push(`submit:${$("#q").value}`); $("#q").value = ""; };
      $("#q").addEventListener("change", onChange);
      $("#f").addEventListener("submit", onSubmit);
      touchInput($("#q"));
      tapChars("ㄱㅏ");
      pressKey(keyFor("enter"));
      $("#q").removeEventListener("change", onChange);
      $("#f").removeEventListener("submit", onSubmit);
      eq(order, ["change:가", "submit:가"]);
    });
    await reset();
    await check("누르는 동안 눌림 표시, 키는 포커스를 받지 않음", () => {
      touchInput($("#q"));
      const key = keyFor("char", "ㅈ");
      pointer("pointerdown", key);
      ok(key.classList.contains("vk-pressed"), "눌림 표시가 없다");
      pointer("pointerup", key);
      ok(!key.classList.contains("vk-pressed"), "눌림 표시가 남았다");
      eq([key.tagName, key.getAttribute("role"), key.tabIndex], ["DIV", "button", -1]);
      key.focus();
      eq(document.activeElement, $("#q"), "키가 포커스를 가져갔다");
    });
    await reset();

    await check("입력창을 길게 눌러 포커스가 먼저 들어와도 손을 뗀 뒤에 엶", async () => {
      pointer("pointerdown", $("#q"));
      $("#q").focus(); // 길게 누르면 누르는 동안 포커스가 들어온다
      ok(!vk().isOpen, "누르고 있는데 열렸다(키보드가 손가락 밑으로 올라온다)");
      pointer("pointerup", $("#q"));
      await sleep(30);
      ok(!vk().isOpen, "손을 떼자마자 열렸다(뒤따르는 길게 누르기 처리와 겹친다)");
      await sleep(100);
      ok(vk().isOpen, "손을 뗐는데 열리지 않았다");
    });
    await reset();
    await check("스크롤로 취소된 누르기로는 열지 않음", () => {
      pointer("pointerdown", $("#q"));
      pointer("pointercancel", $("#q"));
      $("#q").focus();
      ok(!vk().isOpen, "취소된 누르기 뒤의 코드 포커스로 열렸다");
    });
    await reset();
    await check("오래된 누르기로는 열지 않음", async () => {
      pointer("pointerdown", $("#q"));
      pointer("pointerup", $("#q"));
      await sleep(1100);
      $("#q").focus();
      ok(!vk().isOpen, "1초 넘게 지난 누르기로 열렸다");
    });
    await reset();
    await check("닫힌 상태에서 라벨을 눌러도 엶", () => {
      pointer("pointerdown", $("#qlabel"));
      pointer("pointerup", $("#qlabel"));
      $("#qlabel").click(); // 라벨 click이 입력창에 포커스를 준다
      ok(vk().isOpen, "열리지 않았다");
      eq(vk().target, $("#q"));
    });
    await reset();
    await check("change 처리 코드가 포커스를 옮겨도 change는 한 번", async () => {
      let changes = 0;
      const onChange = () => { changes += 1; $("#tel").focus(); };
      $("#q").addEventListener("change", onChange);
      touchInput($("#q"));
      tapChars("ㄱ");
      touchInput($("#t"));
      await sleep(5);
      $("#q").removeEventListener("change", onChange);
      eq(changes, 1);
    });
    await reset();
    await check("필수 칸이 비었으면 확인을 눌러도 키보드를 내리지 않음", () => {
      let submitted = 0;
      const onSubmit = (e) => { e.preventDefault(); submitted += 1; };
      $("#f").addEventListener("submit", onSubmit);
      $("#q").required = true;
      touchInput($("#q"));
      pressKey(keyFor("enter"));
      $("#f").removeEventListener("submit", onSubmit);
      eq(submitted, 0);
      ok(vk().isOpen, "검사에 실패했는데 키보드가 내려갔다");
    });
    await reset();
    await check("스크롤 취소 뒤 화면 코드가 포커스를 빼면 내려감", async () => {
      touchInput($("#q"));
      pointer("pointerdown", $("#blank"));
      pointer("pointercancel", $("#blank"));
      $("#q").blur();
      await sleep(5);
      ok(!vk().isOpen, "취소된 누르기가 남아 내려가지 않았다");
    });
    await reset();

    await check("화면 코드에서 열고 닫기", () => {
      vk().open($("#q"));
      ok(vk().isOpen);
      vk().close();
      ok(!vk().isOpen);
      vk().open();
      ok(!vk().isOpen, "대상 입력창 없이 열렸다");
    });
  }

  async function run() {
    await composeTests();
    await composerTests();
    await domTests();
    const box = document.getElementById("vk-test-result");
    box.textContent = JSON.stringify(results);
    document.title = results.failed.length ? "FAILED" : "PASSED";
  }

  window.addEventListener("load", () => {
    run().catch((error) => {
      results.failed.push(`시험 실행 오류: ${error.stack || error}`);
      document.getElementById("vk-test-result").textContent = JSON.stringify(results);
    });
  });
})();
