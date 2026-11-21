/*
 * 단말기 가상 키보드(ISS-101). 한글(두벌식)·영문·숫자·특수문자를 입력한다.
 *
 * 동작
 * - 어느 화면에서든 입력창(text·search·url·tel·password, textarea)을 누르면 키보드가 아래에서 올라오며
 *   화면을 밀어 올린다. 키보드를 덮어씌우지 않고 화면 높이를 줄이므로, 아래쪽 입력창이 키보드 위로 올라온다.
 * - 키보드가 나온 상태에서 키보드 밖을 누르면 키보드가 내려가고 화면이 원래대로 돌아온다. 다른 입력창을
 *   누르면 내려가지 않고 그 입력창으로 옮겨 간다. 눌린 버튼의 동작(예: 질문 보내기)이 끝난 뒤에 내린다.
 * - '확인'은 한 줄 입력창이면 폼을 제출하고 키보드를 내린다. textarea면 줄을 바꾼다.
 *
 * 터치에서 지킬 순서(마우스와 다르다)
 * - 손가락이 닿을 때(pointerdown) 키보드를 열면, 손을 떼는 순간에는 그 자리에 키보드가 올라와 있어서
 *   엉뚱한 키가 눌리고 입력창에 포커스도 가지 않는다. 그래서 포커스가 들어온 뒤(focusin)나, 이미 포커스된
 *   입력창을 다시 누른 click에서 연다.
 * - 키는 click이 아니라 같은 키 위에서 손을 뗄 때(pointerup) 입력한다. 길게 누르면 click 대신
 *   contextmenu가 와서 키를 놓치기 때문이다. 키보드 위의 contextmenu(브라우저 메뉴)는 막는다.
 * - 비활성 버튼처럼 click이 오지 않는 곳을 눌러도 내려가도록, 손을 뗀 뒤 FALLBACK_CLOSE_MS가 지나면 내린다.
 * - 입력창을 길게 누르면 누르는 동안 포커스가 들어온다. 그때 열면 키보드가 손가락 밑으로 올라오므로 손을 뗀 뒤 연다.
 * - 누른 키는 손가락(pointerId)마다 따로 기억한다. 두 손가락으로 겹쳐 눌러도 둘 다 입력된다.
 * - 키보드가 올라오는 동안 키가 손가락 밑에서 움직일 수 있어서, 손가락이 TAP_SLOP_PX보다 덜 움직였으면
 *   누른 키로 본다. 키는 포커스를 받지 않도록 div(role="button")로 만든다.
 * - 입력창을 빠르게 두 번 누르면 두 번째는 이미 올라온 키 위에 떨어진다. 연 직후 DOUBLE_TAP_GUARD_MS 안에 원래
 *   입력창 자리를 누른 것은 키로 받지 않는다.
 * - 키보드 위에서는 스크롤·쓸기 동작을 막는다(빠르게 쓸면 브라우저가 '뒤로 가기'를 해서 화면을 벗어났다).
 *
 * 화면 구조: base.html이 <html class="vk-host"><body class="vk-host"><div class="vk-page">…</div>로 감싼다.
 * 감싸지 않은 화면이면 이 스크립트가 body의 내용을 .vk-page로 옮긴다. 키보드는 맨 아래·맨 위층에 둔다
 * (나중에 body에 붙는 요소가 키보드 아래로 가거나, position: fixed 요소가 키를 가리지 않게).
 * 화면 위에 띄우는 팝업은 .vk-page 안에 position: absolute로 두면 키보드가 올라올 때 함께 밀린다.
 *
 * 쓰지 않으려면 입력창에 data-vk="off"를 붙인다. type=number·email은 커서 위치를 다룰 수 없어 붙지 않으므로,
 * 숫자만 받는 칸은 type="text"에 inputmode·pattern을 쓴다. 화면이 따로 정하지 않았으면 inputmode="none"
 * (OS 화상 키보드를 띄우지 않음), spellcheck=false, autocomplete="off"를 넣는다. tel은 숫자 배열,
 * password는 영문 배열로 연다.
 * 화면 코드는 window.OndeviceKeyboard.instance의 open(입력창)·close()·isOpen을 쓸 수 있다. base.html 구조면
 * 스크립트를 읽자마자 만들어지고, 아니면 DOMContentLoaded 뒤에 만들어진다. 만들어지면 document에
 * "vk-ready" 이벤트를 보낸다.
 */
(function () {
  "use strict";

  const Hangul = window.OndeviceHangul;
  const EDITABLE_TYPES = new Set(["text", "search", "url", "tel", "password"]);
  const SHIFT_LOCK_MS = 350; // 영문에서 이 안에 Shift를 두 번 누르면 대문자 고정
  const REPEAT_DELAY_MS = 450; // 지우기를 누르고 있으면 이 뒤부터 반복
  const REPEAT_EVERY_MS = 70;
  const FALLBACK_CLOSE_MS = 300; // 바깥을 누르고 손을 뗐는데 click이 오지 않으면(비활성 버튼 등) 이 뒤에 내린다
  const TAP_SLOP_PX = 20; // 손가락이 이보다 덜 움직였으면, 그 사이 키가 밀려 와도(키보드가 올라오는 중) 누른 키로 본다
  const POINTER_FRESH_MS = 1000; // 입력창을 누르고 손을 뗀 뒤 이 안에 포커스가 들어와야 연다(오래된 누르기로 열지 않게)
  const LONG_PRESS_OPEN_DELAY_MS = 80; // 길게 누른 입력창은 손을 떼고 이만큼 뒤에 연다(손을 뗀 뒤 오는 길게 누르기 처리와 겹치지 않게)
  const DOUBLE_TAP_GUARD_MS = 350; // 연 직후 이 안에 원래 입력창 자리를 다시 누르면(두 번 누르기) 키로 받지 않는다
  const STALE_PRESS_MS = 5000; // 손 떼는 신호를 끝내 못 받은 키는 이만큼 지나면 버린다(지우기 반복도 멈춘다)
  const SCROLL_FALLBACK_MS = 320; // 키보드가 다 올라왔다는 transitionend가 오지 않을 때를 대비한다(CSS 전환 220ms)

  const LETTERS = {
    ko: [
      ["ㅂ", "ㅈ", "ㄷ", "ㄱ", "ㅅ", "ㅛ", "ㅕ", "ㅑ", "ㅐ", "ㅔ"],
      ["ㅁ", "ㄴ", "ㅇ", "ㄹ", "ㅎ", "ㅗ", "ㅓ", "ㅏ", "ㅣ"],
      ["ㅋ", "ㅌ", "ㅊ", "ㅍ", "ㅠ", "ㅜ", "ㅡ"],
    ],
    en: [
      ["q", "w", "e", "r", "t", "y", "u", "i", "o", "p"],
      ["a", "s", "d", "f", "g", "h", "j", "k", "l"],
      ["z", "x", "c", "v", "b", "n", "m"],
    ],
  };
  const KO_SHIFT = { "ㅂ": "ㅃ", "ㅈ": "ㅉ", "ㄷ": "ㄸ", "ㄱ": "ㄲ", "ㅅ": "ㅆ", "ㅐ": "ㅒ", "ㅔ": "ㅖ" };
  // 역슬래시(\)는 한국어 글꼴이 ₩로 그려서 ₩ 키와 헷갈리므로 넣지 않았다. 대신 출처 표기에 쓰는 §를 둔다
  const SYMBOLS = {
    sym1: [
      ["1", "2", "3", "4", "5", "6", "7", "8", "9", "0"],
      ["-", "/", ":", ";", "(", ")", "°", "%", "@", "\""],
      [".", ",", "?", "!", "'", "~"],
    ],
    sym2: [
      ["[", "]", "{", "}", "#", "$", "&", "*", "+", "="],
      ["_", "§", "|", "<", ">", "^", "`", "±", "×", "÷"],
      ["₩", "℃", "·", "²", "μ", "※"],
    ],
  };

  /** 누른 곳이 입력창이거나 입력창의 라벨이면 그 입력창을, 아니면 null을 돌려준다. */
  function editableAt(node) {
    const label = node && node.closest ? node.closest("label") : null;
    return editableFrom(node) || (label ? editableFrom(label.control) : null);
  }

  /** 가상 키보드를 쓸 수 있는 입력창이면 그 요소를, 아니면 null을 돌려준다. */
  function editableFrom(node) {
    const el = node && node.closest ? node.closest("input, textarea") : null;
    if (!el || el.disabled || el.readOnly || el.dataset.vk === "off") return null;
    if (el.tagName === "TEXTAREA") return el;
    return EDITABLE_TYPES.has(inputType(el)) ? el : null;
  }

  function inputType(el) {
    return (el.getAttribute("type") || "text").toLowerCase();
  }

  class VirtualKeyboard {
    constructor(doc) {
      this.doc = doc;
      this.composer = new Hangul.Composer();
      this.target = null;
      this.mode = "ko"; // ko · en · sym1 · sym2
      this.letters = "ko"; // 숫자·기호 화면에서 돌아갈 글자 배열
      this.shift = "off"; // off · once · lock
      this._lastShiftAt = 0;
      this._pointerTarget = null; // 방금 손가락(포인터)이 닿은 입력창. 이 입력창에 포커스가 들어오면 연다
      this._pointerIsDown = false; // 그 입력창을 아직 누르고 있는지
      this._pointerUpAt = 0;
      this._openOnRelease = false; // 누르고 있는 동안 포커스가 들어옴(길게 누르기): 손을 뗀 뒤 연다
      this._pendingClose = false; // 키보드 밖을 누르는 중
      this._fallbackTimer = null;
      this._downKeys = new Map(); // pointerId → {key, x, y}: 손가락마다 누르고 있는 키(두 손가락으로 겹쳐 눌러도 된다)
      this._repeatTimer = null;
      this._repeatPointer = null; // 지우기를 누르고 있는 손가락과 그 키
      this._repeatKey = null;
      this._repeated = false;
      this._scrollTimer = null;
      this._valueAtAttach = null;
      this._openedAt = 0; // 키보드를 연 시각과, 열기 전 입력창 자리(두 번 누르기 막기)
      this._openedFrom = null;
      this._mount();
      this._render();
      this._listen();
    }

    get isOpen() {
      return this.panel.classList.contains("vk-open");
    }

    /** 입력창에 붙여 키보드를 올린다. */
    open(el) {
      if (el) this._attach(el);
      if (!this.target) return;
      const wasOpen = this.isOpen;
      if (!wasOpen) { // 키보드가 올라오기 전 입력창 자리. 곧바로 한 번 더 누르면 그 자리에 키가 와 있다
        this._openedAt = Date.now();
        this._openedFrom = this.target.getBoundingClientRect();
      }
      this.panel.classList.add("vk-open");
      this.panel.setAttribute("aria-hidden", "false");
      this.doc.body.classList.add("vk-shown");
      if (!wasOpen) this._scrollTargetWhenShown();
    }

    /** 키보드를 내린다. 조합 중인 글자는 그대로 확정한다. */
    close() {
      this._stopRepeat();
      this._clearFallback();
      this.composer.commit();
      this._pendingClose = false;
      this._downKeys.clear();
      this.panel.classList.remove("vk-open");
      this.panel.setAttribute("aria-hidden", "true");
      this.doc.body.classList.remove("vk-shown");
      const el = this.target;
      this._detach();
      if (el && this.doc.activeElement === el) el.blur();
    }

    /**
     * 키 하나를 누른다(화면의 키 버튼과 같은 동작). action: char · shift · backspace · space · enter · lang ·
     * mode(value=sym1·sym2·letters). char는 value에 글자를 준다.
     */
    press(action, value) {
      switch (action) {
        case "char": return this._typeChar(value);
        case "space": return this._edit((s) => this.composer.typeText(s, " "), "insertText", " ");
        case "backspace": return this._edit((s) => this.composer.backspace(s), "deleteContentBackward", null);
        case "enter": return this._enter();
        case "shift": return this._toggleShift();
        case "lang": return this._switchLetters(this.letters === "ko" ? "en" : "ko");
        case "mode": return this._switchMode(value);
        default: throw new Error(`모르는 키입니다: ${action}`);
      }
    }

    // ------------------------------------------------------------------ 화면 구성

    _mount() {
      const body = this.doc.body;
      body.classList.add("vk-host");
      this.doc.documentElement.classList.add("vk-host");
      let page = body.querySelector(":scope > .vk-page");
      if (!page) { // base.html을 쓰지 않은 화면: body 내용을 .vk-page로 옮긴다
        page = this.doc.createElement("div");
        page.className = "vk-page";
        while (body.firstChild) page.appendChild(body.firstChild);
        body.appendChild(page);
      }
      this.page = page;
      this.panel = this.doc.createElement("div");
      this.panel.className = "vk-panel";
      this.panel.setAttribute("role", "group");
      this.panel.setAttribute("aria-label", "가상 키보드");
      this.panel.setAttribute("aria-hidden", "true");
      this.keys = this.doc.createElement("div");
      this.keys.className = "vk-keys";
      this.panel.appendChild(this.keys);
      body.appendChild(this.panel);
    }

    _render() {
      const rows = [];
      const letterMode = this.mode === "ko" || this.mode === "en";
      const table = letterMode ? LETTERS[this.mode] : SYMBOLS[this.mode];
      const upper = this.shift !== "off";
      const label = (ch) => {
        if (this.mode === "ko" && upper) return KO_SHIFT[ch] || ch;
        if (this.mode === "en" && upper) return ch.toUpperCase();
        return ch;
      };
      rows.push(table[0].map((ch) => this._key("char", label(ch))));
      rows.push(table[1].map((ch) => this._key("char", label(ch))));
      const third = table[2].map((ch) => this._key("char", label(ch)));
      if (letterMode) {
        const shiftKey = this._key("shift", "⇧", { fn: true, aria: "Shift", on: this.shift !== "off" });
        if (this.shift === "lock") shiftKey.classList.add("vk-lock");
        rows.push([shiftKey].concat(third, [this._key("backspace", "⌫", { fn: true, aria: "지우기" })]));
        rows.push([
          this._key("mode", "123", { fn: true, value: "sym1", aria: "숫자·기호" }),
          this._key("lang", this.mode === "ko" ? "한/영" : "영/한", { fn: true, aria: "한글·영문 전환" }),
          this._key("space", "", { space: true, aria: "띄어쓰기" }),
          this._key("char", "."),
          this._key("enter", "확인", { fn: true, aria: "확인" }),
        ]);
      } else {
        const other = this.mode === "sym1"
          ? this._key("mode", "#+=", { fn: true, value: "sym2", aria: "기호 더 보기" })
          : this._key("mode", "123", { fn: true, value: "sym1", aria: "숫자" });
        rows.push([other].concat(third, [this._key("backspace", "⌫", { fn: true, aria: "지우기" })]));
        rows.push([
          this._key("mode", this.letters === "ko" ? "가" : "ABC", { fn: true, value: "letters", aria: "글자 배열로" }),
          this._key("space", "", { space: true, aria: "띄어쓰기" }),
          this._key("char", ","),
          this._key("enter", "확인", { fn: true, aria: "확인" }),
        ]);
      }
      this.keys.replaceChildren(...rows.map((keys) => {
        const row = this.doc.createElement("div");
        row.className = "vk-row";
        row.append(...keys);
        return row;
      }));
    }

    _key(action, text, opts = {}) {
      // <button>은 tabIndex=-1이어도 누르면 포커스를 가져갈 수 있어서, 포커스를 받지 않는 div로 만든다
      const key = this.doc.createElement("div");
      key.setAttribute("role", "button");
      key.className = "vk-key";
      if (opts.fn) key.classList.add("vk-fn");
      if (opts.space) key.classList.add("vk-space");
      if (opts.on) key.classList.add("vk-on");
      key.dataset.action = action;
      if (action === "char") key.dataset.value = text;
      if (opts.value) key.dataset.value = opts.value;
      if (opts.aria) key.setAttribute("aria-label", opts.aria);
      key.textContent = text;
      return key;
    }

    // ------------------------------------------------------------------ 이벤트

    _listen() {
      const doc = this.doc;
      // 키: 누를 때는 포커스가 빠지지 않게만 하고, 같은 키 위에서 손을 뗄 때 입력한다. 손가락마다 따로 본다
      this.panel.addEventListener("pointerdown", (e) => {
        e.preventDefault();
        const key = e.target.closest(".vk-key");
        if (!key || this._isSecondTapOnInput(e)) return;
        key.classList.add("vk-pressed"); // :active는 기본 동작을 막으면 브라우저마다 다르게 보여서 직접 표시한다
        this._downKeys.set(e.pointerId, { key, x: e.clientX, y: e.clientY, at: Date.now() });
        if (key.dataset.action === "backspace") this._startRepeat(e.pointerId, key);
      });
      this.panel.addEventListener("mousedown", (e) => e.preventDefault());
      this.panel.addEventListener("contextmenu", (e) => e.preventDefault()); // 길게 누를 때 브라우저 메뉴
      this.panel.addEventListener("pointerleave", (e) => {
        if (e.pointerId === this._repeatPointer) this._stopRepeat();
      });

      doc.addEventListener("pointerdown", (e) => {
        if (this.panel.contains(e.target)) return;
        this._clearFallback();
        const el = editableAt(e.target);
        if (el) { // 여기서 열지 않는다(터치에서는 손을 뗄 때 포커스가 들어온다)
          // 열려 있어도 여기서 대상을 옮기지 않는다. 다른 입력창에서 시작한 스크롤이면 포커스는 그대로이므로,
          // 실제로 포커스가 옮겨 갈 때(focusin) 따라간다
          this._pendingClose = false;
          this.composer.commit();
          this._pointerTarget = el;
          this._pointerIsDown = true;
          this._openOnRelease = false;
          return;
        }
        this._forgetPointerTarget();
        this._pendingClose = this.isOpen;
      }, true);
      doc.addEventListener("pointerup", (e) => {
        const down = this._downKeys.get(e.pointerId);
        if (down) {
          this._downKeys.delete(e.pointerId);
          this._releaseKey(down, e);
          return;
        }
        if (this._pointerIsDown) {
          this._pointerIsDown = false;
          this._pointerUpAt = Date.now();
          if (this._openOnRelease) { // 길게 누르는 동안 포커스가 들어왔다: 손을 뗀 다음에 연다
            this._openOnRelease = false;
            const el = this._pointerTarget;
            setTimeout(() => {
              if (el && this.doc.activeElement === el && !this.isOpen) this.open(el);
            }, LONG_PRESS_OPEN_DELAY_MS);
          }
        }
        if (this._pendingClose) { // click이 오지 않는 곳(비활성 버튼 등)을 눌렀을 때를 대비한다
          this._clearFallback();
          this._fallbackTimer = setTimeout(() => this._closeAfterOutsideTap(), FALLBACK_CLOSE_MS);
        }
      }, true);
      doc.addEventListener("pointercancel", (e) => { // 스크롤 등으로 누르기가 취소됨: 키보드는 그대로 둔다
        const down = this._downKeys.get(e.pointerId);
        if (down) down.key.classList.remove("vk-pressed");
        this._downKeys.delete(e.pointerId);
        if (e.pointerId === this._repeatPointer) this._stopRepeat();
        this._forgetPointerTarget();
        this._pendingClose = false;
        this._clearFallback();
      }, true);
      // 누른 키가 화면에 그대로 있는데 포인터를 잃음(pointerup이 오지 않음): 그 손가락의 키를 버린다.
      // 누르는 중에 키를 다시 그려(Shift 한 번 풀림 등) 키가 사라진 경우는 pointerup이 정상으로 오므로 두고 본다
      doc.addEventListener("lostpointercapture", (e) => {
        const down = this._downKeys.get(e.pointerId);
        if (!down || !down.key.isConnected) return;
        down.key.classList.remove("vk-pressed");
        this._downKeys.delete(e.pointerId);
        if (e.pointerId === this._repeatPointer) this._stopRepeat();
      }, true);
      // 지우기를 누른 채 손가락이 키 밖으로 나가면 반복을 멈춘다(키보드 위는 touch-action: none이라 취소 신호가 없다)
      doc.addEventListener("pointermove", (e) => {
        if (e.pointerId !== this._repeatPointer || !this._repeatKey) return;
        const box = this._repeatKey.getBoundingClientRect();
        if (e.clientX < box.left || e.clientX > box.right || e.clientY < box.top || e.clientY > box.bottom) {
          const down = this._downKeys.get(e.pointerId);
          if (down && this._repeated) down.repeated = true; // 다시 키로 돌아와 떼도 한 번 더 지우지 않게
          this._stopRepeat();
        }
      }, true);
      doc.addEventListener("click", (e) => {
        if (this.panel.contains(e.target)) return;
        const el = editableAt(e.target);
        if (el) { // 이미 포커스된 입력창을 다시 누르면 focusin이 없으므로 여기서 연다
          if (!this.isOpen && this._pointerIsFresh(el) && this.doc.activeElement === el) this.open(el);
          // 누르기가 끝났다. 라벨이면 click이 끝난 뒤에 입력창에 포커스를 주므로 그다음에 잊는다
          const pressed = this._pointerTarget;
          setTimeout(() => { if (this._pointerTarget === pressed && !this._pointerIsDown) this._forgetPointerTarget(); }, 0);
          return;
        }
        if (!this._pendingClose) return;
        // 바깥을 누른 동작(예: 질문 보내기)이 끝난 뒤 내린다. 캡처 단계라 버튼이 전파를 막아도 받는다
        this._clearFallback();
        setTimeout(() => this._closeAfterOutsideTap(), 0);
      }, true);
      doc.addEventListener("focusin", (e) => {
        const el = editableFrom(e.target);
        if (!el) return;
        if (this.isOpen) {
          if (el !== this.target) this._attach(el); // 화면 코드가 포커스를 옮기면 따라간다
        } else if (this._pointerIsFresh(el)) {
          if (this._pointerIsDown) {
            this._openOnRelease = true; // 아직 누르고 있다: 지금 열면 키보드가 손가락 밑으로 올라온다
          } else {
            this.open(el); // 손가락으로 누른 입력창에 포커스가 들어왔다
          }
        }
      });
      // 화면 코드가 입력창의 포커스를 뺐거나 비활성으로 바꿈(누르는 중이 아닐 때): 키보드를 내린다
      doc.addEventListener("focusout", (e) => {
        if (!this.isOpen || e.target !== this.target || this._pendingClose || this._pressingKey()) return;
        setTimeout(() => {
          if (this.isOpen && !this._pendingClose && !editableFrom(this.doc.activeElement)) this.close();
        }, 0);
      }, true);
    }

    /** 지금 누르고 있는 키가 있는지. 손 떼는 신호를 끝내 못 받은 오래된 키(STALE_PRESS_MS)는 버린다. */
    _pressingKey() {
      const now = Date.now();
      for (const [pointerId, down] of this._downKeys) {
        if (now - down.at > STALE_PRESS_MS) {
          down.key.classList.remove("vk-pressed");
          this._downKeys.delete(pointerId);
          if (pointerId === this._repeatPointer) this._stopRepeat();
        }
      }
      return this._downKeys.size > 0;
    }

    /** 연 직후 원래 입력창 자리를 다시 누른 것(두 번 누르기)인지. 그 자리에 키가 밀려 와 있어도 키로 받지 않는다. */
    _isSecondTapOnInput(e) {
      const from = this._openedFrom;
      if (!from || Date.now() - this._openedAt > DOUBLE_TAP_GUARD_MS) return false;
      return e.clientX >= from.left && e.clientX <= from.right && e.clientY >= from.top && e.clientY <= from.bottom;
    }

    /** 방금 손가락으로 누른(누르고 있거나 막 뗀) 입력창인지. 오래된 누르기로 키보드를 열지 않는다. */
    _pointerIsFresh(el) {
      return el === this._pointerTarget && (this._pointerIsDown || Date.now() - this._pointerUpAt <= POINTER_FRESH_MS);
    }

    _forgetPointerTarget() {
      this._pointerTarget = null;
      this._pointerIsDown = false;
      this._openOnRelease = false;
    }

    /** 키보드 밖을 누른 뒤 내린다. 그 사이 포커스가 다른 입력창(라벨 등)으로 갔으면 그 입력창에 붙어 있는다. */
    _closeAfterOutsideTap() {
      this._clearFallback();
      if (!this._pendingClose) return;
      this._pendingClose = false;
      const focused = editableFrom(this.doc.activeElement);
      if (focused) {
        this._attach(focused);
        return;
      }
      this.close();
    }

    _releaseKey(down, e) {
      const { key } = down;
      key.classList.remove("vk-pressed");
      const repeated = down.repeated || (e.pointerId === this._repeatPointer && this._repeated);
      if (e.pointerId === this._repeatPointer) this._stopRepeat();
      const under = this.doc.elementFromPoint(e.clientX, e.clientY);
      const moved = Math.hypot(e.clientX - down.x, e.clientY - down.y);
      // 키 밖으로 끌고 가서 뗐으면 입력하지 않는다. 손가락이 거의 그대로면, 키보드가 올라오는 중이라 키가
      // 손가락 밑에서 움직였더라도 누른 키로 본다
      if ((!under || under.closest(".vk-key") !== key) && moved > TAP_SLOP_PX) return;
      if (key.dataset.action === "backspace" && repeated) return; // 누르고 있는 동안 이미 지웠다
      this.press(key.dataset.action, key.dataset.value);
    }

    _attach(el) {
      if (el !== this.target) {
        this._fireChangeIfEdited();
        this.composer.commit();
        const type = inputType(el);
        this.mode = type === "tel" ? "sym1" : type === "password" ? "en" : this.letters;
        this.shift = "off";
        this._render();
        this._valueAtAttach = el.value;
      }
      this.target = el;
      // 화면이 따로 정하지 않았으면 OS 화상 키보드·맞춤법 밑줄(한글 사전이 없어 모두 틀림 표시)·자동완성 목록을 끈다
      if (!el.hasAttribute("inputmode")) el.setAttribute("inputmode", "none");
      if (!el.hasAttribute("spellcheck")) el.spellcheck = false;
      if (!el.hasAttribute("autocomplete")) el.setAttribute("autocomplete", "off");
    }

    _detach() {
      this._fireChangeIfEdited();
      this.target = null;
      this._valueAtAttach = null;
      this._forgetPointerTarget();
    }

    /**
     * 키보드로 값을 바꿨으면 손으로 입력한 것처럼 change를 보낸다(값을 코드로 넣으면 브라우저가 보내지 않는다).
     * 보통은 키보드 상태를 다 바꾼 뒤에(microtask) 보내서, change 처리 코드가 포커스를 옮겨도 두 번 보내지 않게
     * 한다. '확인'은 브라우저처럼 제출(submit)보다 먼저 보내야 하므로 바로 보낸다(now=true).
     */
    _fireChangeIfEdited(now = false) {
      const el = this.target;
      const before = this._valueAtAttach;
      this._valueAtAttach = null;
      if (!el || before === null || el.value === before) return;
      const fire = () => el.dispatchEvent(new Event("change", { bubbles: true }));
      if (now) fire();
      else queueMicrotask(fire);
    }

    _scrollTargetWhenShown() {
      clearTimeout(this._scrollTimer);
      const scroll = () => {
        clearTimeout(this._scrollTimer);
        this.panel.removeEventListener("transitionend", onEnd);
        if (this.target && this.target.scrollIntoView) this.target.scrollIntoView({ block: "nearest" });
      };
      const onEnd = (e) => { if (e.target === this.panel && e.propertyName === "height") scroll(); };
      const duration = parseFloat(getComputedStyle(this.panel).transitionDuration) || 0;
      if (duration === 0) { // 전환 효과가 없으면(prefers-reduced-motion 등) 바로 보이게 한다
        scroll();
        return;
      }
      this.panel.addEventListener("transitionend", onEnd);
      this._scrollTimer = setTimeout(scroll, SCROLL_FALLBACK_MS);
    }

    _clearFallback() {
      clearTimeout(this._fallbackTimer);
      this._fallbackTimer = null;
    }

    _startRepeat(pointerId, key) {
      this._stopRepeat();
      this._repeatPointer = pointerId;
      this._repeatKey = key;
      const tick = () => {
        // 손 떼는 신호를 끝내 못 받았으면(STALE_PRESS_MS) 멈춘다. 그대로 두면 입력창을 다 지운다
        if (!this._pressingKey() || !this._downKeys.has(pointerId)) {
          this._stopRepeat();
          return;
        }
        this.press("backspace");
      };
      this._repeatTimer = setTimeout(() => {
        this._repeated = true;
        tick();
        if (this._repeatPointer === pointerId) this._repeatTimer = setInterval(tick, REPEAT_EVERY_MS);
      }, REPEAT_DELAY_MS);
    }

    _stopRepeat() {
      clearTimeout(this._repeatTimer);
      clearInterval(this._repeatTimer);
      this._repeatTimer = null;
      this._repeatPointer = null;
      this._repeatKey = null;
      this._repeated = false;
    }

    // ------------------------------------------------------------------ 입력

    /** 대상 입력창이 아직 쓸 수 있는지. 쓸 수 없으면(지워짐·비활성·읽기 전용) 키보드를 내린다. */
    _usableTarget() {
      const el = this.target;
      if (el && el.isConnected && !el.disabled && !el.readOnly) return el;
      this.close();
      return null;
    }

    _edit(change, inputTypeName, data) {
      const el = this._usableTarget();
      if (!el) return;
      const before = this.composer.snapshot();
      const next = change({ value: el.value, start: el.selectionStart, end: el.selectionEnd });
      // 글자 수 제한을 넘으면 넣지 않는다. 이미 넘은 값(화면이 넣은 값)을 줄이는 지우기는 막지 않는다
      if (el.maxLength >= 0 && next.value.length > el.maxLength && next.value.length > el.value.length) {
        this.composer.restore(before);
        return;
      }
      if (next.value !== el.value) {
        el.value = next.value;
        el.setSelectionRange(next.start, next.end);
        el.dispatchEvent(new InputEvent("input", { bubbles: true, inputType: inputTypeName, data }));
      } else {
        el.setSelectionRange(next.start, next.end);
      }
    }

    _typeChar(ch) {
      if (Hangul.isJamo(ch)) {
        this._edit((s) => this.composer.typeJamo(s, ch), "insertCompositionText", ch);
      } else {
        this._edit((s) => this.composer.typeText(s, ch), "insertText", ch);
      }
      if (this.shift === "once") { // 한 번 누른 Shift는 글자 하나 뒤에 풀린다
        this.shift = "off";
        this._render();
      }
    }

    _enter() {
      const el = this._usableTarget();
      if (!el) return;
      this.composer.commit();
      if (el.tagName === "TEXTAREA") {
        this._edit((s) => this.composer.typeText(s, "\n"), "insertLineBreak", null);
        return;
      }
      const notCancelled = el.dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true, cancelable: true }));
      if (notCancelled && el.form && !el.form.checkValidity()) { // 빈 필수 칸 등: 브라우저 안내를 띄우고 키보드는 둔다
        el.form.reportValidity();
        return;
      }
      this._fireChangeIfEdited(true); // 브라우저 순서: change → submit
      this.close();
      if (notCancelled && el.form) el.form.requestSubmit();
    }

    _toggleShift() {
      const now = Date.now();
      if (this.shift === "off") {
        this.shift = "once";
      } else if (this.shift === "once" && this.mode === "en" && now - this._lastShiftAt <= SHIFT_LOCK_MS) {
        this.shift = "lock";
      } else {
        this.shift = "off";
      }
      this._lastShiftAt = now;
      this._render();
    }

    _switchLetters(to) {
      this.composer.commit();
      this.letters = to;
      this.mode = to;
      this.shift = "off";
      this._render();
    }

    _switchMode(to) {
      this.composer.commit();
      this.mode = to === "letters" ? this.letters : to;
      this.shift = "off";
      this._render();
    }
  }

  function init() {
    if (window.OndeviceKeyboard.instance || document.documentElement.dataset.vkAuto === "off") return;
    window.OndeviceKeyboard.instance = new VirtualKeyboard(document);
    document.dispatchEvent(new CustomEvent("vk-ready"));
  }

  window.OndeviceKeyboard = { VirtualKeyboard, editableFrom, instance: null };
  // base.html 구조(.vk-page가 이미 있음)면 바로 만들어, 뒤에 오는 화면 스크립트가 instance를 쓸 수 있게 한다
  if (document.readyState !== "loading" || (document.body && document.body.querySelector(":scope > .vk-page"))) {
    init();
  } else {
    document.addEventListener("DOMContentLoaded", init);
  }
})();
