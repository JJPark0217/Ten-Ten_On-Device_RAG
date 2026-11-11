/*
 * 두벌식 한글 조합과 입력창 편집 규칙(단말기 가상 키보드용, ISS-101).
 *
 * Raspberry Pi OS 기본 화상 키보드(squeekboard)에는 한국어 배열이 없고, 폐쇄망이라 OS 입력기를 따로 깔기도
 * 어렵다. 그래서 단말기 화면은 keyboard.js의 가상 키보드로 입력하고, 자모를 글자로 합치는 일은
 * 이 파일이 맡는다. 화면(DOM)을 다루지 않는 순수 함수라 브라우저 없이도 같은 결과를 낸다.
 *
 * 조합 규칙(일반 두벌식 입력기와 같다)
 * - 자음 + 모음 → 글자, 이어지는 자음은 받침. 받침 뒤에 모음이 오면 받침이 다음 글자 첫소리로 옮겨 간다
 *   (닭 + ㅏ → 달가). 겹받침(ㄳ ㄵ ㄶ ㄺ ㄻ ㄼ ㄽ ㄾ ㄿ ㅀ ㅄ)과 겹모음(ㅘ ㅙ ㅚ ㅝ ㅞ ㅟ ㅢ)을 만든다.
 * - ㄸ ㅃ ㅉ은 받침이 될 수 없어서 새 글자를 시작한다. 모음이나 자음만 있으면 낱자모로 남긴다.
 *   모음 없이 겹받침이 되는 자음 둘을 치면 겹자음 하나로 합치고(ㄱ+ㅅ → ㄳ), 뒤에 모음이 오면 나눈다(ㄳ+ㅏ → ㄱ사).
 * - 지우기는 지금 조합 중인 글자에서 마지막 자모 하나를 뺀다(와 → 오). 조합이 끝난 글자는 통째로 지운다.
 */
(function (root) {
  "use strict";

  const CHO = ["ㄱ", "ㄲ", "ㄴ", "ㄷ", "ㄸ", "ㄹ", "ㅁ", "ㅂ", "ㅃ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅉ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"];
  const JUNG = ["ㅏ", "ㅐ", "ㅑ", "ㅒ", "ㅓ", "ㅔ", "ㅕ", "ㅖ", "ㅗ", "ㅘ", "ㅙ", "ㅚ", "ㅛ", "ㅜ", "ㅝ", "ㅞ", "ㅟ", "ㅠ", "ㅡ", "ㅢ", "ㅣ"];
  const JONG = ["", "ㄱ", "ㄲ", "ㄳ", "ㄴ", "ㄵ", "ㄶ", "ㄷ", "ㄹ", "ㄺ", "ㄻ", "ㄼ", "ㄽ", "ㄾ", "ㄿ", "ㅀ", "ㅁ", "ㅂ", "ㅄ", "ㅅ", "ㅆ", "ㅇ", "ㅈ", "ㅊ", "ㅋ", "ㅌ", "ㅍ", "ㅎ"];
  const JUNG_PAIRS = { "ㅗㅏ": "ㅘ", "ㅗㅐ": "ㅙ", "ㅗㅣ": "ㅚ", "ㅜㅓ": "ㅝ", "ㅜㅔ": "ㅞ", "ㅜㅣ": "ㅟ", "ㅡㅣ": "ㅢ" };
  const JONG_PAIRS = {
    "ㄱㅅ": "ㄳ", "ㄴㅈ": "ㄵ", "ㄴㅎ": "ㄶ", "ㄹㄱ": "ㄺ", "ㄹㅁ": "ㄻ", "ㄹㅂ": "ㄼ",
    "ㄹㅅ": "ㄽ", "ㄹㅌ": "ㄾ", "ㄹㅍ": "ㄿ", "ㄹㅎ": "ㅀ", "ㅂㅅ": "ㅄ",
  };
  const JONG_SPLIT = {};
  Object.keys(JONG_PAIRS).forEach((pair) => { JONG_SPLIT[JONG_PAIRS[pair]] = [pair[0], pair[1]]; });

  const isVowel = (ch) => JUNG.includes(ch);
  const isConsonant = (ch) => CHO.includes(ch);

  /** 키보드가 보내는 자모(첫소리 자음 19개, 모음 21개)인지. */
  function isJamo(ch) {
    return isVowel(ch) || isConsonant(ch);
  }

  function syllable(cho, jung, jong) {
    if (cho && jung) {
      const code = 0xac00 + (CHO.indexOf(cho) * 21 + JUNG.indexOf(jung)) * 28 + (jong ? JONG.indexOf(jong) : 0);
      return String.fromCharCode(code);
    }
    return (cho || "") + (jung || "") + (jong || ""); // 낱자모: 첫소리만, 모음만, 모음 없는 겹자음만 중 하나
  }

  /**
   * 자모 배열을 글자로 합친다. text와 함께, 마지막 글자(낱자모 포함)가 몇 번째 자모에서 시작하는지(lastStart)를
   * 돌려준다. 그 앞부분만 다시 합쳐도 text에서 마지막 글자를 뺀 것과 같다.
   */
  function composeDetailed(jamos) {
    let text = "";
    let cho = null;
    let jung = null;
    let jong = null;
    let lastStart = 0;
    const flush = () => {
      text += syllable(cho, jung, jong);
      cho = jung = jong = null;
    };
    jamos.forEach((ch, i) => {
      if (isVowel(ch)) {
        if (jong) { // 받침(겹받침이면 뒤쪽)이 다음 글자 첫소리로 옮겨 간다. 옮겨 가는 자모는 바로 앞 입력이다
          const split = JONG_SPLIT[jong];
          const moved = split ? split[1] : jong;
          jong = split ? split[0] : null;
          flush();
          cho = moved;
          jung = ch;
          lastStart = i - 1;
        } else if (jung) {
          const pair = JUNG_PAIRS[jung + ch];
          if (pair) {
            jung = pair;
          } else {
            flush();
            jung = ch;
            lastStart = i;
          }
        } else {
          if (!cho) lastStart = i; // 빈 상태에서 모음만
          jung = ch;
        }
      } else if (isConsonant(ch)) {
        if (cho && jung && !jong && JONG.indexOf(ch) > 0) {
          jong = ch;
        } else if (cho && jung && jong && JONG_PAIRS[jong + ch]) {
          jong = JONG_PAIRS[jong + ch];
        } else if (cho && !jung && !jong && JONG_PAIRS[cho + ch]) { // 모음 없는 겹자음(ㄳ 등)
          jong = JONG_PAIRS[cho + ch];
          cho = null;
        } else {
          flush(); // ㄸ·ㅃ·ㅉ, 겹받침이 안 되는 자음, 낱자모 뒤의 자음은 새 글자를 시작한다
          cho = ch;
          lastStart = i;
        }
      } else {
        throw new Error(`자모가 아닙니다: ${ch}`);
      }
    });
    flush();
    return { text, lastStart };
  }

  /** 자모 배열을 글자로 합친다(예: ㄴㅐㅇㄱㅏㄱ → 냉각). */
  function compose(jamos) {
    return composeDetailed(jamos).text;
  }

  /**
   * 입력창 하나의 조합 상태. 각 메서드는 {value, start, end}(값과 선택 범위)를 받아 새 상태를 돌려준다.
   *
   * 조합 중인 글자는 region({from, jamos, text})으로 기억한다. 입력창 값이나 커서가 바깥에서 바뀌면
   * (화면이 입력창을 비웠거나, 사용자가 커서를 옮겼거나) region을 버리고 새로 시작한다.
   */
  class Composer {
    constructor() {
      this.region = null;
    }

    /** 조합을 끝낸다(지금 글자를 그대로 둔다). */
    commit() {
      this.region = null;
    }

    get composing() {
      return this.region !== null;
    }

    snapshot() {
      return this.region && { from: this.region.from, jamos: this.region.jamos.slice(), text: this.region.text };
    }

    restore(region) {
      this.region = region;
    }

    _isValid(state) {
      const r = this.region;
      return Boolean(r) && state.start === state.end && state.start === r.from + r.text.length
        && state.value.slice(r.from, r.from + r.text.length) === r.text;
    }

    /** 자모 하나를 넣는다. 선택된 글자가 있으면 지우고 넣는다. */
    typeJamo(state, ch) {
      if (!isJamo(ch)) throw new Error(`자모가 아닙니다: ${ch}`);
      let { value, start, end } = state;
      if (!this._isValid(state)) this.region = null;
      if (start !== end) {
        value = value.slice(0, start) + value.slice(end);
        end = start;
        this.region = null;
      }
      if (!this.region) this.region = { from: start, jamos: [], text: "" };
      const r = this.region;
      const jamos = r.jamos.concat([ch]);
      const { text, lastStart } = composeDetailed(jamos);
      value = value.slice(0, r.from) + text + value.slice(r.from + r.text.length);
      const caret = r.from + text.length;
      // 앞 글자들은 확정하고 마지막 글자만 조합 중으로 남긴다(지우기가 확정된 글자 안으로 들어가지 않게)
      const lastText = compose(jamos.slice(lastStart));
      this.region = { from: caret - lastText.length, jamos: jamos.slice(lastStart), text: lastText };
      return { value, start: caret, end: caret };
    }

    /** 자모가 아닌 글자(영문·숫자·기호·띄어쓰기·줄바꿈)를 넣는다. 조합은 끝난다. */
    typeText(state, text) {
      this.region = null;
      const { value, start, end } = state;
      const caret = start + text.length;
      return { value: value.slice(0, start) + text + value.slice(end), start: caret, end: caret };
    }

    /** 지우기. 조합 중이면 마지막 자모를, 아니면 선택 범위나 커서 앞 글자 하나를 지운다. */
    backspace(state) {
      const { value, start, end } = state;
      if (this._isValid(state) && this.region.jamos.length > 0) {
        const r = this.region;
        const jamos = r.jamos.slice(0, -1);
        const text = compose(jamos);
        const newValue = value.slice(0, r.from) + text + value.slice(r.from + r.text.length);
        const caret = r.from + text.length;
        this.region = jamos.length ? { from: r.from, jamos, text } : null;
        return { value: newValue, start: caret, end: caret };
      }
      this.region = null;
      if (start !== end) return { value: value.slice(0, start) + value.slice(end), start, end: start };
      if (start === 0) return { value, start, end };
      // 글자 하나가 UTF-16 두 칸(이모지 등)이면 함께 지운다
      const low = value.charCodeAt(start - 1);
      const high = start >= 2 ? value.charCodeAt(start - 2) : 0;
      const size = low >= 0xdc00 && low <= 0xdfff && high >= 0xd800 && high <= 0xdbff ? 2 : 1;
      return { value: value.slice(0, start - size) + value.slice(start), start: start - size, end: start - size };
    }
  }

  root.OndeviceHangul = { compose, composeDetailed, isJamo, isVowel, isConsonant, Composer, CHO, JUNG, JONG };
})(typeof window !== "undefined" ? window : globalThis);
