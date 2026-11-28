/*
 * 대화 화면 스크립트 OndeviceChat (SCR-D01~D04, 체크리스트 I-36~I-40·I-47). templates/main.html의 #chat-app에서 시작한다.
 *
 * - 위쪽 상태 표시: GET /ui/status를 2초마다 읽어 운용 모드·자원·권한 등급·DB 버전·동기화 시각, 오래된 DB 경고,
 *   동기화 진행 막대, 승인 대기·사용 중지 안내를 그린다. 연결 상태가 바뀌거나 동기화가 끝나면 대화 안에 안내를 남긴다.
 * - 질문: POST /ui/query로 보내고 GET /ui/query/{job_id}를 1초마다 읽어 답변 로딩 말풍선(SCR-D02)을 바꾸다가,
 *   끝나면 답변(SCR-D03)·보류 안내(SCR-D04) 말풍선으로 바꾼다. 처리하는 동안은 입력창을 막는다(질의 워커 1개).
 * - 버튼: 지금 동기화(POST /ui/sync), 오프라인 모드 고정(POST /ui/offline-lock), 새 대화(확인 창 뒤 화면 기록만 지움).
 *   사후 검증 알림(종): /ui/status의 unread_count가 숫자면 누를 수 있고, 누르면 이 화면 안의 사후 검증 패널
 *   (#verify-panel, SCR-D05, verifications.js)을 연다. 페이지를 옮기지 않으므로 대화 기록과 처리 중 질문이 그대로 남는다
 *   (6.7절: 대화 기록은 '새 대화'나 앱 재시작 때만 지운다). 1 이상이면 빨간 배지에 건수(99 넘으면 99+)를 보이고 0이면
 *   숨긴다. 패널에서 확인하면 받은 건수로 배지를 바로 고친다. null이면(수신함을 조립하지 않음) 누를 수 없다.
 *
 * 화면 문구는 대부분 API가 만들어 보낸다(ui_routes.py). 받은 문자열은 모두 textContent로 넣는다(HTML로 해석하지 않음).
 * 시험(dev/tests/device/js/chat_screen_tests.js)은 가짜 api를 넣어 new OndeviceChat.ChatScreen(root, { api })로 만든다.
 */
(function (global) {
  "use strict";

  const STATUS_POLL_MS = 2000;      // 위쪽 상태 표시 갱신
  const JOB_POLL_MS = 1000;         // 질문 처리 단계 조회(6.7절)
  const JOB_UNKNOWN_AFTER_MS = 30000;   // 이만큼 계속 조회하지 못하면 처리 상태를 모른다고 알리고 입력창을 푼다
  const SYNC_REQUEST_GRACE_MS = 5000;   // '지금 동기화'를 누른 뒤 워커가 시작할 때까지 버튼을 돌고 있게 둔다
  // 요청 하나의 제한 시간. 127.0.0.1이라 보통 바로 오지만, 서버가 DB 쓰기 잠금을 기다리는 시간(busy_timeout 10초,
  // ragcore/database.py)보다 길게 둔다. 짧으면 서버는 바꿨는데 화면은 실패로 알리는 일이 생긴다
  const REQUEST_TIMEOUT_MS = 15000;
  const BOTTOM_SLACK_PX = 8;        // 대화 맨 아래에서 이만큼 안이면 맨 아래를 보는 중으로 친다(손가락 스크롤이 몇 px 덜 갈 수 있다)

  const MODE_CLASS = { INTERNAL: "net", OFFLINE: "off", OFFLINE_LOCKED: "off" };
  const MODE_ICON = { INTERNAL: "ic-wifi", OFFLINE: "ic-wifioff", OFFLINE_LOCKED: "ic-lock" };
  const RESOURCE_CLASS = { GOOD: "good", NORMAL: "mid", CRITICAL: "bad" };

  const TEXT = {
    inputReady: "질문을 입력하세요",
    inputBusy: "답변이 끝나면 다음 질문을 할 수 있습니다",
    statusUnknown: "상태 확인 중",
    statusFailed: "상태를 읽지 못했습니다",
    connected: "서버에 연결됐습니다",
    disconnected: "서버 연결이 끊겼습니다",
    askFailed: "질문을 보내지 못했습니다. 다시 질문해 주세요.",
    jobFailed: "질문을 처리하지 못했습니다. 다시 질문해 주세요.",
    jobUnknown: "질문 처리 상태를 확인하지 못했습니다. 다시 질문해 주세요.",
    cancelled: "질문을 취소했습니다.",
    cancel: "취소",
    cancelling: "취소하는 중…",
    cancelFailed: "취소하지 못했습니다. 다시 눌러 주세요.",
    working: "처리 중",
    sourceMissing: "원문을 단말기에서 찾지 못했습니다.",
    lockFailed: "설정을 바꾸지 못했습니다. 다시 눌러 주세요.",
    lockUnknown: "응답이 없어 바뀌었는지 모릅니다. 위쪽 자물쇠 표시를 확인해 주세요.",
    locked: "오프라인 모드를 고정했습니다",
    unlocked: "오프라인 모드 고정을 풀었습니다",
    syncFailed: "동기화를 시작하지 못했습니다. 다시 눌러 주세요.",
    newChatTitle: "새 대화를 시작할까요?",
    newChatText: "화면에 있는 질문과 답이 모두 지워집니다. 오프라인 답변 기록은 단말기에 그대로 남습니다.",
    ok: "확인",
    clear: "지우기",
    lockLabel: "오프라인 모드 고정",
    unlockLabel: "오프라인 모드 고정 풀기",
  };

  /**
   * /ui API를 부르는 기본 api. 응답은 { ok, status, data }이고, 연결이 안 되거나 timeoutMs 안에 답이 없으면 status 0으로
   * 돌려준다(예외 없음). 제한 시간이 없으면 멈춘 요청 하나 때문에 다음 조회를 예약하지 못해 화면이 멈춘다.
   */
  function httpApi(base, timeoutMs) {
    const root = String(base || "/ui").replace(/\/$/, "");
    const limit = timeoutMs || REQUEST_TIMEOUT_MS;
    async function call(method, path, body) {
      const init = { method, cache: "no-store", headers: {}, signal: AbortSignal.timeout(limit) };
      if (body !== undefined) {
        init.headers["Content-Type"] = "application/json";
        init.body = JSON.stringify(body);
      }
      let res;
      try {
        res = await fetch(root + path, init);
      } catch (e) {
        return { ok: false, status: 0, data: {} };
      }
      let data = null;
      try {
        data = await res.json();       // 본문을 읽다 제한 시간이 지나도 여기서 끝난다
      } catch (e) {
        data = null;
      }
      return { ok: res.ok, status: res.status, data: data && typeof data === "object" ? data : {} };
    }
    return {
      status: () => call("GET", "/status"),
      ask: (question, equipment) => call("POST", "/query", { question, equipment: equipment || null }),
      job: (id) => call("GET", "/query/" + encodeURIComponent(id)),
      cancel: (id) => call("POST", "/query/" + encodeURIComponent(id) + "/cancel"),
      lock: (locked) => call("POST", "/offline-lock", { locked }),
      sync: () => call("POST", "/sync"),
    };
  }

  function slot(node, name) {
    return node.querySelector('[data-slot="' + name + '"]');
  }

  function setIcon(owner, id) {
    const use = owner.querySelector("use");
    if (use) use.setAttribute("href", "#" + id);
  }

  class ChatScreen {
    /**
     * root     #chat-app 요소
     * options  api(기본 httpApi(root.dataset.apiBase)), statusPollMs, jobPollMs, now(밀리초 단조 시계, 기본 performance.now),
     *          verificationsApi(사후 검증 패널의 api, 기본 OndeviceVerifications.httpApi(root.dataset.apiBase))
     */
    constructor(root, options) {
      const opts = options || {};
      this.root = root;
      this.api = opts.api || httpApi(root.dataset.apiBase);
      this.statusPollMs = opts.statusPollMs || STATUS_POLL_MS;
      this.jobPollMs = opts.jobPollMs || JOB_POLL_MS;
      this.now = opts.now || (() => performance.now());   // 단조 시계: Pi의 시계가 맞춰지며 뛰어도 경과 시간이 틀어지지 않는다
      this.status = null;          // 마지막으로 받은 /ui/status 본문
      this.syncSeq = null;         // 처음 본 동기화 결과 번호. 이보다 커지면 완료·실패 안내를 띄운다
      this.syncEpoch = undefined;  // 단말기 앱 프로세스 표시(바뀌면 seq를 다시 맞춘다)
      this.job = null;             // 처리 중인 질문 { id, bubble, question, failingSince, cancelling, polling, again }
      this.submitting = false;
      this.pending = { lock: false, sync: false };
      this.syncRequestedAt = null;
      this.statusTimer = null;
      this.jobTimer = null;
      this.statusLoading = false;
      this.statusAgain = false;
      this.stopped = true;
      this.events = null;
      this.chatResize = null;      // 대화 영역 크기를 지켜보는 ResizeObserver
      this.chatHeight = 0;         // 마지막으로 본 대화 영역 높이
      const byId = (id) => root.querySelector("#" + id);
      this.el = {
        head: root.querySelector(".head"),
        modeChip: byId("mode-chip"), resChip: byId("res-chip"), meta: byId("meta"),
        bell: byId("btn-bell"), sync: byId("btn-sync"), lock: byId("btn-lock"), newChat: byId("btn-new"),
        prog: byId("sync-prog"), banner: byId("stale-banner"), linkBanner: byId("link-banner"),
        chat: byId("chat"), log: byId("chat-log"), syncToast: byId("sync-toast"), notice: byId("device-notice"),
        form: byId("ask-form"), input: byId("ask-input"), send: byId("ask-send"),
        sheet: byId("source-sheet"), sheetTitle: byId("sheet-title"), sheetSub: byId("sheet-sub"),
        sheetText: byId("sheet-text"), sheetClose: byId("sheet-close"),
        dialog: byId("dialog"), dialogTitle: byId("dialog-title"), dialogText: byId("dialog-text"),
        dialogActs: byId("dialog-acts"),
        tplLoading: byId("tpl-loading"), tplAnswer: byId("tpl-answer"), tplAbstain: byId("tpl-abstain"),
        verifyPanel: byId("verify-panel"), verifyClose: byId("verify-close"),
      };
      // 사후 검증 패널. verifications.js가 없거나 패널 요소가 없으면 종 버튼은 아무것도 하지 않는다
      const V = global.OndeviceVerifications;
      this.verifications = V && this.el.verifyPanel
        ? new V.VerificationScreen(this.el.verifyPanel, {
          api: opts.verificationsApi || V.httpApi(root.dataset.apiBase),
          onUnread: (n) => this._renderBadge(n),
        })
        : null;
    }

    start() {
      if (!this.stopped) return;
      this.stopped = false;
      this.events = new AbortController();
      const on = (el, type, fn) => el.addEventListener(type, fn, { signal: this.events.signal });
      on(this.el.form, "submit", (e) => {
        e.preventDefault();
        this.submit(this.el.input.value);
      });
      on(this.el.bell, "click", () => this.openVerifications());
      if (this.el.verifyPanel) {
        on(this.el.verifyClose, "click", () => this.closeVerifications());
        on(this.el.verifyPanel, "click", (e) => {
          if (e.target === this.el.verifyPanel) this.closeVerifications();
        });
      }
      on(this.el.sync, "click", () => this.requestSync());
      on(this.el.lock, "click", () => this.toggleLock());
      on(this.el.newChat, "click", () => this.confirmNewChat());
      on(this.el.sheetClose, "click", () => this.closeSheet());
      on(this.el.sheet, "click", (e) => {
        if (e.target === this.el.sheet) this.closeSheet();   // 어두운 바깥을 누르면 닫는다
      });
      // 가상 키보드가 올라오거나 안내 줄이 생겨 대화 영역이 줄면, 맨 아래를 보던 중이었으면 맨 아래를 그대로 보여 준다(ISS-187).
      // 키보드는 0.22초 동안 조금씩 올라오므로 줄어들 때마다 '줄기 직전 높이로 보면 맨 아래였는가'로 정한다.
      // scroll 이벤트로 정하면 맨 아래로 맞춘 뒤 이벤트가 올 때쯤 영역이 더 줄어 있어 '맨 아래 아님'으로 잘못 보게 된다
      this.chatHeight = this.el.chat.clientHeight;
      if (typeof ResizeObserver === "function") {
        this.chatResize = new ResizeObserver(() => this._keepBottomOnShrink());
        this.chatResize.observe(this.el.chat);
      }
      this._renderInput();
      this.refreshStatus();
    }

    stop() {
      this.stopped = true;
      clearTimeout(this.statusTimer);
      clearTimeout(this.jobTimer);
      this.statusTimer = this.jobTimer = null;
      if (this.events) this.events.abort();
      this.events = null;
      if (this.chatResize) this.chatResize.disconnect();
      this.chatResize = null;
    }

    // ------------------------------------------------------------ 위쪽 상태 표시 (I-36)

    async refreshStatus() {
      if (this.stopped) return;
      clearTimeout(this.statusTimer);
      this.statusTimer = null;
      if (this.statusLoading) {          // 읽는 중이면 끝난 뒤 한 번 더 읽는다
        this.statusAgain = true;
        return;
      }
      this.statusLoading = true;
      let reply = null;
      try {
        reply = await this.api.status();
      } catch (e) {
        reply = null;
      } finally {
        this.statusLoading = false;
      }
      if (this.stopped) return;
      if (reply && reply.ok) this.renderStatus(reply.data);
      else if (!this.status) this.el.meta.textContent = TEXT.statusFailed;
      if (this.statusAgain) {
        this.statusAgain = false;
        this.refreshStatus();
      } else {
        this.statusTimer = setTimeout(() => this.refreshStatus(), this.statusPollMs);
      }
    }

    renderStatus(s) {
      const prev = this.status;
      this.status = s;
      const el = this.el;

      el.modeChip.className = "chip " + (MODE_CLASS[s.operating_mode] || "");
      setIcon(el.modeChip, MODE_ICON[s.operating_mode] || "ic-wifioff");
      slot(el.modeChip, "text").textContent = s.mode_label || TEXT.statusUnknown;

      if (s.resource_label) {
        el.resChip.className = "chip " + (RESOURCE_CLASS[s.resource_level] || "");
        el.resChip.textContent = s.resource_label;
        el.resChip.hidden = false;
      } else {
        el.resChip.hidden = true;
      }

      // device_settings를 읽지 못했으면(meta_text 없음) 앞 값을 그대로 둔다
      if (typeof s.meta_text === "string") {
        el.meta.textContent = s.meta_text;
        el.meta.classList.toggle("stale", !!s.db_stale);
      } else if (!prev) {
        el.meta.textContent = TEXT.statusFailed;
      }
      if (s.settings_ok !== false) {
        el.banner.hidden = !s.stale_banner;
        slot(el.banner, "text").textContent = s.stale_banner || "";
      }

      // 서버 인증이 풀린 안내(관리자 토큰 재설정 필요). 입력창은 막지 않는다(질문은 단말기가 답한다)
      const linkText = typeof s.link_banner === "string" ? s.link_banner : "";
      el.linkBanner.hidden = !linkText;
      const linkSlot = slot(el.linkBanner, "text");
      if (linkSlot.textContent !== linkText) linkSlot.textContent = linkText;     // 같은 문구를 다시 넣어 낭독기가 되풀이하지 않게

      this._renderBadge(s.unread_count);

      this._renderSync(s.sync || null);
      this._renderNotice(s.device_notice || null);

      // 연결 상태 변화 안내. 오프라인 모드 고정으로 끊긴 것은 고정 안내가 대신한다
      if (prev && prev.reachable !== s.reachable) {
        if (s.reachable) this.addToast(TEXT.connected, "", "link");
        else if (s.offline_locked !== true && !s.link_banner) this.addToast(TEXT.disconnected, "warn", "link");
      }
      this._renderInput();
    }

    _renderLock() {
      const s = this.status;
      const locked = !!(s && s.offline_locked === true);
      const btn = this.el.lock;
      btn.classList.toggle("active", locked);
      btn.setAttribute("aria-pressed", locked ? "true" : "false");
      btn.setAttribute("aria-label", locked ? TEXT.unlockLabel : TEXT.lockLabel);
      setIcon(btn, locked ? "ic-lock" : "ic-unlock");
      // 질문을 처리하는 중에는 고정을 바꾸지 않는다(ISS-137). 운용 모드는 질문을 시작할 때 정해져, 처리 중에 고정을 켜도
      // 그 질문은 끝날 때까지 서버와 통신한다. 서버(POST /ui/offline-lock)도 처리 중이면 409로 거절한다
      btn.disabled = !s || typeof s.offline_locked !== "boolean" || this.pending.lock || this._queryBusy();
    }

    /** 처리 중인 질문이 있는지. 이 화면이 보낸 질문(job·submitting)과 다른 화면이 보낸 질문(query_busy)을 함께 본다. */
    _queryBusy() {
      const s = this.status;
      return !!(this.job || this.submitting || (s && s.query_busy));
    }

    _syncRunning(sync) {
      if (sync && sync.running) {
        this.syncRequestedAt = null;     // 워커가 시작했다
        return true;
      }
      if (this.pending.sync) return true;
      if (this.syncRequestedAt !== null && this.now() - this.syncRequestedAt < SYNC_REQUEST_GRACE_MS) return true;
      this.syncRequestedAt = null;
      return false;
    }

    _renderSync(sync) {
      const el = this.el;
      const s = this.status;
      const running = !!(sync && sync.running);
      const busy = this._syncRunning(sync);
      el.sync.classList.toggle("busy", busy);
      // 인증 안내가 떠 있는 동안은 눌러도 동기화되지 않는다(서버가 409 TOKEN_REJECTED). 안내가 이유를 설명한다
      el.sync.disabled = busy || !sync || !sync.available || !s || s.device_status !== "ACTIVE" || !!s.link_banner;

      el.prog.hidden = !running;
      const bar = el.prog.firstElementChild;
      if (running && typeof sync.fraction === "number") {
        el.prog.classList.remove("indeterminate");
        bar.style.width = Math.round(Math.max(0, Math.min(1, sync.fraction)) * 100) + "%";
      } else {
        el.prog.classList.toggle("indeterminate", running);
        bar.style.width = "";
      }
      el.syncToast.hidden = !(running && sync.text);
      el.syncToast.textContent = running && sync.text ? sync.text : "";

      if (sync && typeof sync.seq === "number") {
        // 단말기 앱만 다시 시작하면 seq가 0부터 다시 센다(새 프로세스는 결과 없이 시작한다). 화면을 처음 연 때가 아니면
        // 새 프로세스의 0을 기준으로 삼아, 다시 시작한 뒤에 끝난 동기화를 앞 프로세스의 seq와 비교해 놓치지 않게 한다
        if (sync.epoch !== this.syncEpoch) {
          if (this.syncEpoch !== undefined) this.syncSeq = 0;
          this.syncEpoch = sync.epoch;
        }
        if (this.syncSeq !== null && sync.seq > this.syncSeq && sync.event) {
          const ev = sync.event;
          this.addToast(ev.text, ev.kind === "failed" ? "warn" : "", "sync");
          if (ev.level_text) this.addToast(ev.level_text, "info", "level");
        }
        this.syncSeq = sync.seq;
      }
    }

    _renderNotice(notice) {
      const el = this.el.notice;
      if (!notice) {
        el.hidden = true;
        return;
      }
      const wasHidden = el.hidden;
      el.className = "notice " + (notice.kind || "");
      slot(el, "title").textContent = notice.title || "";
      slot(el, "message").textContent = notice.message || "";
      el.hidden = false;
      if (wasHidden) this._scrollToEnd();
    }

    _renderInput() {
      const s = this.status;
      let blocked = false;
      let hint = TEXT.inputReady;
      if (this._queryBusy()) {
        blocked = true;
        hint = TEXT.inputBusy;
      } else if (s && s.device_notice) {
        blocked = true;
        hint = s.device_notice.input_hint || TEXT.inputBusy;
      }
      this.el.input.disabled = blocked;
      this.el.send.disabled = blocked;
      this.el.input.placeholder = hint;
      this.el.newChat.disabled = !!this.job || this.submitting;
      this.root.querySelectorAll('[data-role="candidate"]').forEach((b) => {
        b.disabled = blocked;
      });
      this._renderLock();     // 질문을 보내거나 답이 끝날 때 자물쇠도 함께 막거나 푼다(ISS-137)
    }

    // ------------------------------------------------------------ 질문 (I-36·I-37)

    /** 질문을 보낸다. equipment를 주면 장비 후보 버튼으로 다시 묻는 것이다(I-39). 보냈으면 true. */
    async submit(question, equipment) {
      const text = String(question || "").trim();
      if (!text || this.job || this.submitting || this.stopped) return false;
      if (this.el.input.disabled) return false;
      this.submitting = true;
      this._renderInput();
      let reply;
      try {
        reply = await this.api.ask(text, equipment || null);
      } catch (e) {
        reply = { ok: false, status: 0, data: {} };
      }
      this.submitting = false;
      if (this.stopped) return false;
      if (!reply.ok || !reply.data.job_id) {
        this.addToast(reply.data.message || TEXT.askFailed, "warn", "ask");
        this._renderInput();
        return false;
      }
      if (!equipment) this.el.input.value = "";
      this._addUser(reply.data.question || text);
      const bubble = this._clone(this.el.tplLoading);
      bubble.querySelector('[data-action="cancel"]').addEventListener("click", () => this.cancel());
      this._append(bubble);
      this.job = { id: reply.data.job_id, bubble, question: reply.data.question || text, failingSince: null,
                   cancelling: false, polling: false, again: false };
      this._renderInput();
      this._pollJob();
      return true;
    }

    async cancel() {
      const job = this.job;
      if (!job || job.cancelling) return;
      job.cancelling = true;
      this._setCancelButton(job.bubble, true);
      let reply;
      try {
        reply = await this.api.cancel(job.id);
      } catch (e) {
        reply = { ok: false, status: 0, data: {} };
      }
      if (this.stopped || this.job !== job) return;
      if (!reply.ok && reply.status !== 404) {
        job.cancelling = false;
        this._setCancelButton(job.bubble, false);
        this.addToast(TEXT.cancelFailed, "warn", "cancel");
        return;
      }
      this._pollJob();
    }

    async _pollJob() {
      const job = this.job;
      if (!job || this.stopped) return;
      if (job.polling) {
        job.again = true;
        return;
      }
      clearTimeout(this.jobTimer);
      this.jobTimer = null;
      job.polling = true;
      const sentAt = this.now();
      let reply;
      try {
        reply = await this.api.job(job.id);
      } catch (e) {
        reply = { ok: false, status: 0, data: {} };
      } finally {
        job.polling = false;
      }
      if (this.stopped || this.job !== job) return;
      if (reply.ok) {
        job.failingSince = null;
        if (this._renderJob(job, reply.data)) return;
      } else if (reply.status === 404) {
        this._finishJob(job, () => this._replaceWithText(job.bubble, TEXT.jobFailed, "bad"));
        return;
      } else if (this._failingTooLong(job, sentAt)) {   // 횟수가 아니라 시간: 요청마다 제한 시간까지 걸릴 수 있다
        this._finishJob(job, () => this._replaceWithText(job.bubble, TEXT.jobUnknown, "bad"));
        return;
      }
      if (job.again) {
        job.again = false;
        this._pollJob();
        return;
      }
      this.jobTimer = setTimeout(() => this._pollJob(), this.jobPollMs);
    }

    /** 조회가 계속 실패한 시간이 한도를 넘었는지. 기준은 실패가 시작된 요청을 보낸 시각이다(응답이 없으면 제한 시간만큼 늦게 돌아온다). */
    _failingTooLong(job, sentAt) {
      if (job.failingSince === null) job.failingSince = sentAt;
      return this.now() - job.failingSince >= JOB_UNKNOWN_AFTER_MS;
    }

    /** job 본문을 그린다. 처리가 끝났으면 true. */
    _renderJob(job, d) {
      if (d.state === "RUNNING") {
        this._renderLoading(job, d);
        return false;
      }
      this._finishJob(job, () => {
        if (d.state === "DONE" && d.result) {
          this._showResult(job.bubble, d.result, d.question || job.question);
        } else if (d.state === "CANCELLED") {
          this._replaceWithText(job.bubble, d.message || TEXT.cancelled, "muted");
        } else {
          const e = d.error || {};
          if (e.code === "EMPTY_LOCAL_INDEX") {
            job.bubble.remove();
            this.showDialog({ title: e.title || "", text: e.message || "", actions: [{ label: TEXT.ok, kind: "pri" }] });
          } else {
            this._replaceWithText(job.bubble, e.message || TEXT.jobFailed, "bad");
            if (e.code === "DEVICE_NOT_ACTIVE") this.refreshStatus();
          }
        }
      });
      return true;
    }

    _finishJob(job, render) {
      if (this.job === job) this.job = null;
      clearTimeout(this.jobTimer);
      this.jobTimer = null;
      if (this.status) this.status.query_busy = false;   // 다음 상태 갱신 전에도 바로 질문할 수 있게
      render();
      this._renderInput();
    }

    _renderLoading(job, d) {
      const bubble = job.bubble;
      const notice = slot(bubble, "notice");
      notice.hidden = !d.notice;
      slot(bubble, "notice-text").textContent = d.notice || "";
      slot(bubble, "label").textContent = (d.label || TEXT.working) + "…";
      const step = typeof d.step === "number" ? d.step : null;
      slot(bubble, "steps").querySelectorAll("span").forEach((el, i) => {
        el.className = step === null ? "" : i < step ? "done" : i === step ? "now" : "";
      });
      if (d.cancel_requested && !job.cancelling) {
        job.cancelling = true;
        this._setCancelButton(bubble, true);
      }
    }

    _setCancelButton(bubble, cancelling) {
      const btn = bubble.querySelector('[data-action="cancel"]');
      btn.disabled = cancelling;
      slot(bubble, "cancel-text").textContent = cancelling ? TEXT.cancelling : TEXT.cancel;
    }

    // ------------------------------------------------------------ 답변·보류 말풍선 (I-38·I-39)

    _showResult(bubble, result, question) {
      if (result.failure_message) {
        this._replaceWithText(bubble, result.failure_message, "bad");
        return;
      }
      const node = result.status === "ABSTAINED" && result.abstain
        ? this._abstainBubble(result, question)
        : this._answerBubble(result);
      bubble.replaceWith(node);
      this._scrollToEnd();
    }

    _answerBubble(result) {
      const node = this._clone(this.el.tplAnswer);
      const place = slot(node, "place");
      place.textContent = result.place_label || "";
      place.className = "tag " + (result.processed_by === "DEVICE" ? "off" : "srv");
      slot(node, "meta").textContent = result.meta_text || "";
      this._fillAnswerText(slot(node, "text"), result.answer || "");
      const verify = slot(node, "verify");
      verify.hidden = !result.verification_text;
      verify.textContent = result.verification_text || "";
      this._fillSources(slot(node, "sources"), result.sources || []);
      const note = slot(node, "offline-note");
      note.hidden = !result.offline_notice;
      note.textContent = result.offline_notice || "";
      slot(node, "stale").hidden = !result.stale_warning;
      slot(node, "stale-text").textContent = result.stale_warning || "";
      return node;
    }

    /** 답변의 근거 번호 [n]을 강조한다. 글자는 모두 텍스트 노드로 넣는다. */
    _fillAnswerText(el, text) {
      el.textContent = "";
      for (const part of String(text).split(/(\[\d+\])/)) {
        if (!part) continue;
        if (/^\[\d+\]$/.test(part)) {
          const ref = document.createElement("span");
          ref.className = "ref";
          ref.textContent = part;
          el.appendChild(ref);
        } else {
          el.appendChild(document.createTextNode(part));
        }
      }
    }

    _fillSources(container, sources) {
      container.textContent = "";
      for (const src of sources) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "src";
        btn.textContent = src.label || "";
        btn.addEventListener("click", () => this.openSource(src, btn));
        container.appendChild(btn);
      }
      container.hidden = sources.length === 0;
    }

    _abstainBubble(result, question) {
      const a = result.abstain;
      const node = this._clone(this.el.tplAbstain);
      node.classList.toggle("warnline", !!a.warn);
      slot(node, "warn-icon").hidden = !a.warn;
      slot(node, "message").textContent = a.headline || a.message || "";
      const detail = slot(node, "detail");
      detail.hidden = !(a.headline && a.detail);
      detail.textContent = a.headline && a.detail ? a.detail : "";
      const next = slot(node, "next");
      next.hidden = !a.next_action_text;
      next.textContent = a.next_action_text || "";

      const cands = slot(node, "candidates");
      for (const name of a.equipment_candidates || []) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn";
        btn.dataset.role = "candidate";
        btn.textContent = name;
        btn.addEventListener("click", () => this.submit(question, name));
        cands.appendChild(btn);
      }
      cands.hidden = cands.childElementCount === 0;

      const vals = slot(node, "values");
      for (const conflict of a.conflicts || []) {
        for (const v of conflict.values || []) {
          const box = document.createElement("div");
          box.className = "val";
          box.appendChild(document.createTextNode(v.label || ""));
          const b = document.createElement("b");
          b.textContent = v.value_text || "";
          box.appendChild(b);
          vals.appendChild(box);
        }
      }
      vals.hidden = vals.childElementCount === 0;

      this._fillSources(slot(node, "sources"), result.sources || []);
      return node;
    }

    // ------------------------------------------------------------ 원문 창·확인 창

    openSource(src, button) {
      const el = this.el;
      el.sheetTitle.textContent = src.title || src.label || "";
      el.sheetSub.textContent = src.sub || "";
      el.sheetText.textContent = src.text || TEXT.sourceMissing;
      el.sheetText.classList.toggle("missing", !src.text);
      this.root.querySelectorAll(".src.sel").forEach((b) => b.classList.remove("sel"));
      if (button) button.classList.add("sel");
      el.sheet.style.top = (el.head ? el.head.offsetHeight : 0) + "px";
      el.sheet.hidden = false;
    }

    // ------------------------------------------------------------ 사후 검증 패널 (SCR-D05)

    /** 종 배지. unread가 숫자가 아니면(null, 읽지 못함) 배지는 숨기고 버튼은 앞 상태를 둔다. */
    _renderBadge(unread) {
      const badge = this.el.bell.querySelector(".badge");
      const n = typeof unread === "number" ? unread : 0;
      // 건수를 읽은 적이 있으면(수신함이 있으면) 0이어도 지난 결과를 보러 갈 수 있다
      if (typeof unread === "number" && this.verifications) this.el.bell.disabled = false;
      badge.hidden = n <= 0;
      badge.textContent = n > 99 ? "99+" : String(n);
    }

    openVerifications() {
      if (!this.verifications) return;
      const panel = this.el.verifyPanel;
      panel.style.top = (this.el.head ? this.el.head.offsetHeight : 0) + "px";   // 위쪽 상태 표시(종 배지)는 가리지 않는다
      panel.hidden = false;
      return this.verifications.load();
    }

    closeVerifications() {
      if (this.el.verifyPanel) this.el.verifyPanel.hidden = true;
    }

    closeSheet() {
      this.el.sheet.hidden = true;
      this.root.querySelectorAll(".src.sel").forEach((b) => b.classList.remove("sel"));
    }

    /** 확인 창. actions: [{ label, kind("pri"·"danger"), run }]. 어느 버튼이든 누르면 창을 닫고 run을 부른다. */
    showDialog({ title, text, actions }) {
      const el = this.el;
      el.dialogTitle.textContent = title || "";
      el.dialogText.textContent = text || "";
      el.dialogActs.textContent = "";
      for (const action of actions || [{ label: TEXT.ok, kind: "pri" }]) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn" + (action.kind ? " " + action.kind : "");
        btn.textContent = action.label;
        btn.addEventListener("click", () => {
          this.closeDialog();
          if (action.run) action.run();
        });
        el.dialogActs.appendChild(btn);
      }
      el.dialog.hidden = false;
    }

    closeDialog() {
      this.el.dialog.hidden = true;
      this.el.dialogActs.textContent = "";
    }

    // ------------------------------------------------------------ 위쪽 버튼 (I-28·I-29·I-47)

    confirmNewChat() {
      if (this.job || this.submitting) return;
      this.showDialog({
        title: TEXT.newChatTitle,
        text: TEXT.newChatText,
        actions: [{ label: TEXT.cancel }, { label: TEXT.clear, kind: "danger", run: () => this.clearChat() }],
      });
    }

    /** 화면에 쌓인 질문·답을 지운다(I-47). 대화 기록은 화면에만 있다. 오프라인 이력(offline_history)은 그대로다. */
    clearChat() {
      if (this.job || this.submitting) return;
      this.closeSheet();
      this.el.log.textContent = "";
    }

    async toggleLock() {
      const s = this.status;
      if (!s || typeof s.offline_locked !== "boolean" || this.pending.lock || this._queryBusy()) return;
      const want = !s.offline_locked;
      this.pending.lock = true;
      this._renderLock();
      let reply;
      try {
        reply = await this.api.lock(want);
      } catch (e) {
        reply = { ok: false, status: 0, data: {} };
      }
      this.pending.lock = false;
      if (this.stopped) return;
      if (reply.ok) {
        const locked = reply.data.offline_locked === true;
        this.status.offline_locked = locked;   // 상태를 다시 읽기 전에도 자물쇠를 바로 바꾼다
        this.addToast(reply.data.message || (locked ? TEXT.locked : TEXT.unlocked), locked ? "warn" : "info", "lock");
      } else {
        // 응답이 없으면(status 0) 서버가 바꿨을 수도 있다. '다시 눌러'라고 하면 반대로 바뀔 수 있어 상태를 보게 한다
        const fallback = reply.status === 0 ? TEXT.lockUnknown : TEXT.lockFailed;
        this.addToast(reply.data.message || fallback, "warn", "lock");
      }
      this._renderLock();
      this.refreshStatus();
    }

    async requestSync() {
      if (this.pending.sync || this.el.sync.disabled) return;
      this.pending.sync = true;
      this._renderSync(this.status ? this.status.sync : null);
      let reply;
      try {
        reply = await this.api.sync();
      } catch (e) {
        reply = { ok: false, status: 0, data: {} };
      }
      this.pending.sync = false;
      if (this.stopped) return;
      if (reply.ok) {
        this.syncRequestedAt = this.now();
      } else {
        this.syncRequestedAt = null;
        this.addToast(reply.data.message || TEXT.syncFailed, "warn", "sync-request");
      }
      this._renderSync(this.status ? this.status.sync : null);
      this.refreshStatus();
    }

    // ------------------------------------------------------------ 대화 영역

    /** 대화 안에 안내를 남긴다. 바로 앞 안내와 key가 같으면 새로 쌓지 않고 바꾼다(연결이 오락가락할 때). */
    addToast(text, kind, key) {
      if (!text) return;
      const last = this.el.log.lastElementChild;
      let el;
      if (key && last && last.dataset.toast === key) {
        el = last;
      } else {
        el = document.createElement("div");
        el.dataset.toast = key || "";
        this._append(el);
      }
      el.className = "toast" + (kind ? " " + kind : "");
      el.textContent = text;
      this._scrollToEnd();
    }

    _addUser(text) {
      const el = document.createElement("div");
      el.className = "u";
      el.textContent = text;
      this._append(el);
    }

    _replaceWithText(bubble, text, kind) {
      const el = document.createElement("div");
      el.className = "a" + (kind ? " " + kind : "");
      el.textContent = text;
      bubble.replaceWith(el);
      this._scrollToEnd();
    }

    _clone(template) {
      return template.content.firstElementChild.cloneNode(true);
    }

    _append(node) {
      this.el.log.appendChild(node);
      this._scrollToEnd();
    }

    _scrollToEnd() {
      this.el.chat.scrollTop = this.el.chat.scrollHeight;
    }

    _keepBottomOnShrink() {
      const c = this.el.chat;
      const before = this.chatHeight;
      this.chatHeight = c.clientHeight;
      // 커질 때는 브라우저가 스크롤 위치를 알아서 당기므로 줄 때만 본다. 위로 올려 읽던 중이면 그 자리를 둔다
      if (c.clientHeight < before && c.scrollHeight - c.scrollTop - before <= BOTTOM_SLACK_PX) this._scrollToEnd();
    }
  }

  global.OndeviceChat = { ChatScreen, httpApi, TEXT };

  const root = document.getElementById("chat-app");
  if (root && root.dataset.autostart === "1") {
    const screen = new ChatScreen(root);
    global.OndeviceChat.instance = screen;
    screen.start();
  }
})(window);
