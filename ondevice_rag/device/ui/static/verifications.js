/*
 * 사후 검증 결과 스크립트 OndeviceVerifications (SCR-D05, 체크리스트 P-19). 목록 조각(templates/verifications_panel.html)을
 * 담은 요소 하나를 맡는다. 두 곳에서 쓴다.
 * - 대화 화면의 사후 검증 패널(main.html의 #verify-panel): chat.js가 만들고 종 버튼을 누를 때마다 load()를 부른다.
 *   onUnread로 확인 뒤 건수를 받아 종 배지를 바로 고친다. 페이지를 옮기지 않아 대화 기록이 남는다.
 * - 독립 화면(verifications.html의 #verify-app): data-autostart="1"이면 스스로 시작한다.
 *
 * - GET /ui/verifications로 판정 목록을 읽어 카드(<template id="tpl-verify-item">)를 채운다. 순서는 API가 정한 그대로다.
 * - 카드마다 판정·고위험 표시, 질문·질문 시각, 오프라인 답변과 서버 답변(각 출처)을 나란히 보인다. 오프라인이 보류했으면
 *   보류 사유 문구를, 서버 답변이 권한 밖 근거라 숨겨졌으면 그 안내 문구를 답변 자리에 보인다.
 * - '확인' 버튼(알림 대상이고 아직 확인하지 않은 판정만): POST /ui/verifications/{record_id}/ack. 성공하면 그 카드를
 *   '확인함'으로 바꾸고 위쪽 건수를 받은 unread로 고친다.
 *
 * 화면 문구는 대부분 API가 만들어 보낸다(ui_routes.py). 받은 문자열은 모두 textContent로 넣는다(HTML로 해석하지 않음).
 * 시험은 가짜 api를 넣어 new OndeviceVerifications.VerificationScreen(root, { api })로 만든다.
 */
(function (global) {
  "use strict";

  const REQUEST_TIMEOUT_MS = 15000;     // chat.js와 같은 까닭으로 DB 쓰기 잠금 대기(10초)보다 길게 둔다

  const VERDICT_CLASS = {
    MATCH: "ok", MISMATCH: "bad", NEW_ANSWER: "info", BOTH_ABSTAINED: "mute", SERVER_UNCONFIRMED: "warn",
  };

  const TEXT = {
    loading: "불러오는 중입니다",
    empty: "아직 받은 사후 검증 결과가 없습니다.",
    failed: "사후 검증 결과를 불러오지 못했습니다. 잠시 뒤 다시 열어 주세요.",
    unread: (n) => "확인할 결과 " + (n > 99 ? "99+" : String(n)) + "건",
    asked: (t) => "질문 " + t,
    verified: (t) => "검증 " + t,
    noSources: "출처 없음",
    ack: "확인",
    acking: "처리 중…",
    acked: "확인함",
    ackFailed: "확인 처리를 하지 못했습니다. 다시 눌러 주세요.",
  };

  /** /ui API를 부르는 기본 api. 응답은 { ok, status, data }이고, 연결이 안 되면 status 0(예외 없음). */
  function httpApi(base, timeoutMs) {
    const root = String(base || "/ui").replace(/\/$/, "");
    const limit = timeoutMs || REQUEST_TIMEOUT_MS;
    async function call(method, path) {
      let res;
      try {
        res = await fetch(root + path, { method, cache: "no-store", signal: AbortSignal.timeout(limit) });
      } catch (e) {
        return { ok: false, status: 0, data: {} };
      }
      let data = null;
      try {
        data = await res.json();
      } catch (e) {
        data = null;
      }
      return { ok: res.ok, status: res.status, data: data && typeof data === "object" ? data : {} };
    }
    return {
      list: () => call("GET", "/verifications"),
      ack: (id) => call("POST", "/verifications/" + encodeURIComponent(id) + "/ack"),
    };
  }

  function slot(node, name) {
    return node.querySelector('[data-slot="' + name + '"]');
  }

  class VerificationScreen {
    /**
     * root     목록 조각을 담은 요소(#verify-app 또는 #verify-panel). 안에서 #verify-unread(없어도 됨)·#verify-status·
     *          #verify-list·#tpl-verify-item을 찾는다
     * options  api(기본 httpApi(root.dataset.apiBase)), onUnread(알림 건수가 바뀔 때 부를 함수. 숫자만 넘긴다)
     */
    constructor(root, options) {
      const opts = options || {};
      this.root = root;
      this.api = opts.api || httpApi(root.dataset.apiBase);
      this.onUnread = opts.onUnread || null;
      this.loading = false;
      const byId = (id) => root.querySelector("#" + id);
      this.el = {
        unread: byId("verify-unread"), status: byId("verify-status"), list: byId("verify-list"),
        tpl: byId("tpl-verify-item"),
      };
    }

    start() {
      return this.load();
    }

    async load() {
      if (this.loading) return;
      this.loading = true;
      this.el.status.hidden = false;
      this.el.status.textContent = TEXT.loading;
      let reply = null;
      try {
        reply = await this.api.list();
      } catch (e) {
        reply = null;
      } finally {
        this.loading = false;
      }
      if (!reply || !reply.ok) {
        const message = reply && reply.data && typeof reply.data.message === "string" ? reply.data.message : TEXT.failed;
        this.el.status.textContent = message;
        return;
      }
      this.render(reply.data);
    }

    render(data) {
      const items = Array.isArray(data.items) ? data.items : [];
      this.el.list.replaceChildren(...items.map((item) => this._card(item)));
      this.el.status.hidden = items.length > 0;
      this.el.status.textContent = items.length ? "" : TEXT.empty;
      this._renderUnread(data.unread);
    }

    _renderUnread(unread) {
      const n = typeof unread === "number" ? unread : 0;
      if (this.el.unread) {
        this.el.unread.hidden = n <= 0;
        this.el.unread.textContent = n > 0 ? TEXT.unread(n) : "";
      }
      if (typeof unread === "number" && this.onUnread) this.onUnread(unread);
    }

    _card(item) {
      const card = this.el.tpl.content.firstElementChild.cloneNode(true);
      card.dataset.recordId = String(item.record_id || "");
      card.classList.toggle("unread", !!item.notify && !item.acknowledged);
      card.classList.toggle("high", !!item.high_risk);

      const verdict = slot(card, "verdict");
      verdict.textContent = item.verdict_text || "";
      verdict.classList.add(VERDICT_CLASS[item.verdict] || "mute");
      slot(card, "risk").hidden = !item.high_risk;
      slot(card, "verified").textContent = item.verified_at_text ? TEXT.verified(item.verified_at_text) : "";
      slot(card, "question").textContent = item.question || "";
      slot(card, "asked").textContent = item.asked_at_text ? TEXT.asked(item.asked_at_text) : "";

      const offline = slot(card, "offline");
      const offlineText = typeof item.offline_answer === "string" ? item.offline_answer : item.offline_abstain_text;
      offline.textContent = offlineText || "";
      offline.classList.toggle("vnote", typeof item.offline_answer !== "string");
      this._sources(slot(card, "offline-sources"), item.offline_sources);

      const server = slot(card, "server");
      let serverText = item.server_answer;
      if (typeof serverText !== "string") serverText = item.withheld ? item.withheld_text : item.server_note;
      server.textContent = serverText || "";
      server.classList.toggle("vnote", typeof item.server_answer !== "string");
      server.classList.toggle("withheld", !!item.withheld);
      this._sources(slot(card, "server-sources"), item.withheld ? [] : item.server_sources, !item.withheld);

      const button = slot(card, "ack");
      const msg = slot(card, "ack-msg");
      const needsAck = !!item.notify && !item.acknowledged;
      button.hidden = !needsAck;
      msg.textContent = item.notify && item.acknowledged ? TEXT.acked : "";
      button.addEventListener("click", () => this.acknowledge(card, String(item.record_id || "")));
      return card;
    }

    _sources(box, sources, showEmpty) {
      const list = Array.isArray(sources) ? sources : [];
      box.replaceChildren();
      for (const s of list) {
        const span = document.createElement("span");
        span.className = "vsrc";
        span.textContent = (s && (s.label || s.title)) || "";
        if (s && s.sub) span.title = s.sub;
        box.appendChild(span);
      }
      if (!list.length && showEmpty !== false) {
        const none = document.createElement("span");
        none.className = "small";
        none.textContent = TEXT.noSources;
        box.appendChild(none);
      }
    }

    async acknowledge(card, recordId) {
      const button = slot(card, "ack");
      const msg = slot(card, "ack-msg");
      if (button.disabled) return;
      button.disabled = true;
      button.textContent = TEXT.acking;
      msg.textContent = "";
      let reply = null;
      try {
        reply = await this.api.ack(recordId);
      } catch (e) {
        reply = null;
      }
      button.textContent = TEXT.ack;
      if (reply && reply.ok) {
        button.hidden = true;
        button.disabled = false;
        msg.textContent = TEXT.acked;
        card.classList.remove("unread");
        if (typeof reply.data.unread === "number") this._renderUnread(reply.data.unread);
        return;
      }
      button.disabled = false;
      msg.textContent = reply && reply.data && typeof reply.data.message === "string" ? reply.data.message : TEXT.ackFailed;
    }
  }

  global.OndeviceVerifications = { VerificationScreen, httpApi, TEXT };

  const root = document.getElementById("verify-app");
  if (root && root.dataset.autostart === "1") {
    const screen = new VerificationScreen(root);
    global.OndeviceVerifications.instance = screen;
    screen.start();
  }
})(window);
