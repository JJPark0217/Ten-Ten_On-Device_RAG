/*
 * 대화 화면 스크립트(chat.js) 시험. test_chat_screen_js.py가 실제 main.html에 window.FIXTURES(실제 UiEndpoints로 만든
 * /ui 본문)와 이 파일을 붙여 헤드리스 브라우저로 연다. 결과는 <pre id="chat-test-result">에 JSON으로 남긴다.
 * 시나리오마다 #chat-app을 처음 모양으로 되돌리고 가짜 api로 새 ChatScreen을 만든다.
 */
(async function () {
  "use strict";
  const F = window.FIXTURES;
  const out = document.createElement("pre");
  out.id = "chat-test-result";
  out.textContent = "running";
  document.body.appendChild(out);

  const results = { cases: 0, failed: [], sections: {} };
  const root = document.getElementById("chat-app");
  const pristine = root.innerHTML;
  const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
  const clone = (value) => JSON.parse(JSON.stringify(value));
  let current = "";

  function check(ok, message) {
    results.cases += 1;
    results.sections[current] = (results.sections[current] || 0) + 1;
    if (!ok) results.failed.push(current + ": " + message);
  }
  function eq(actual, expected, message) {
    check(JSON.stringify(actual) === JSON.stringify(expected),
          message + " — got " + JSON.stringify(actual) + ", want " + JSON.stringify(expected));
  }
  const reply = (status, data) => ({ ok: status >= 200 && status < 300, status, data: data || {} });
  const $ = (sel) => root.querySelector(sel);
  const $$ = (sel) => Array.from(root.querySelectorAll(sel));
  // 실제로 그려졌는지로 본다(el.hidden 값은 SVG 요소에서 속성과 따로 놀 수 있어 믿지 않는다)
  const visible = (el) => !!el && el.getClientRects().length > 0 && getComputedStyle(el).visibility !== "hidden";
  const iconOf = (el) => el.querySelector("use").getAttribute("href");
  const logItems = () => Array.from($("#chat-log").children);
  const toasts = () => $$("#chat-log > .toast").map((t) => [t.textContent, t.className]);

  class FakeApi {
    constructor() {
      this.calls = [];
      this.statuses = [];
      this.statusDefault = F.status_normal;
      this.jobs = [];
      this.jobDefault = null;
      this.onAsk = null;
      this.onCancel = null;
      this.onLock = null;
      this.onSync = null;
      // 사후 검증 패널(verifications.js)이 쓰는 api
      this.verifications = {
        list: async () => {
          this.calls.push(["verifyList"]);
          return reply(200, clone(F.verify_list));
        },
        ack: async (id) => {
          this.calls.push(["verifyAck", id]);
          return reply(200, { record_id: id, acknowledged: true, changed: true, unread: 1 });
        },
      };
    }
    async status() {
      this.calls.push(["status"]);
      return reply(200, clone(this.statuses.length ? this.statuses.shift() : this.statusDefault));
    }
    async ask(question, equipment) {
      this.calls.push(["ask", question, equipment]);
      if (this.onAsk) return this.onAsk(question, equipment);
      return reply(202, { job_id: "j1", question: equipment ? equipment + " " + question : question });
    }
    async job(id) {
      this.calls.push(["job", id]);
      const next = this.jobs.length ? this.jobs.shift() : this.jobDefault;
      return typeof next === "function" ? next() : reply(200, clone(next));
    }
    async cancel(id) {
      this.calls.push(["cancel", id]);
      return this.onCancel ? this.onCancel(id) : reply(200, {});
    }
    async lock(locked) {
      this.calls.push(["lock", locked]);
      if (this.onLock) return this.onLock(locked);
      return reply(200, { offline_locked: locked, message: locked ? "오프라인 모드를 고정했습니다" : "오프라인 모드 고정을 풀었습니다" });
    }
    async sync() {
      this.calls.push(["sync"]);
      return this.onSync ? this.onSync() : reply(202, { accepted: true });
    }
    count(name) {
      return this.calls.filter((c) => c[0] === name).length;
    }
  }

  async function scenario(name, fn) {
    current = name;
    root.innerHTML = pristine;
    const api = new FakeApi();
    let clock = 0;
    const screen = new OndeviceChat.ChatScreen(root, { api, statusPollMs: 100000, jobPollMs: 100, now: () => clock,
                                                       verificationsApi: api.verifications });
    const ctx = { api, screen, advance: (ms) => { clock += ms; } };
    try {
      await fn(ctx);
    } catch (e) {
      results.failed.push(name + ": threw " + ((e && e.stack) || e));
    } finally {
      screen.stop();
    }
  }

  async function started(ctx, status) {
    if (status) ctx.api.statusDefault = status;
    ctx.screen.start();
    await wait(20);
  }

  async function askAndFinish(ctx, question, jobs) {
    ctx.api.jobs = jobs.slice();
    $("#ask-input").value = question;
    $("#ask-form").requestSubmit();   // 가상 키보드의 '확인'과 같은 길
    await wait(50 + jobs.length * 120);
  }

  // ------------------------------------------------------------ 위쪽 상태 표시

  await scenario("status", async (ctx) => {
    await started(ctx);
    const chip = $("#mode-chip");
    eq(chip.textContent.trim(), "내부망", "운용 모드 문구");
    check(chip.classList.contains("net"), "내부망 색");
    eq(iconOf(chip), "#ic-wifi", "내부망 아이콘");
    eq([$("#res-chip").textContent, $("#res-chip").className, $("#res-chip").hidden], ["자원 좋음", "chip good", false], "자원");
    eq($("#meta").textContent, "권한 등급 2 · DB v57 · 마지막 동기화 11-11 09:20", "둘째 줄");
    check(!$("#meta").classList.contains("stale"), "오래되지 않음");
    check($("#stale-banner").hidden, "경고 띠 숨김");
    check($("#link-banner").hidden, "인증 안내 숨김");
    eq([$("#btn-lock").getAttribute("aria-pressed"), iconOf($("#btn-lock")), $("#btn-lock").disabled], ["false", "#ic-unlock", false], "자물쇠 풀림");
    check(!$("#btn-lock").classList.contains("active"), "자물쇠 색 없음");
    check(!$("#btn-sync").disabled && !$("#btn-sync").classList.contains("busy"), "동기화 버튼 누를 수 있음");
    check($("#btn-bell").disabled, "수신함이 없으면(unread_count null) 사후 검증 알림을 누를 수 없다");
    check($("#btn-bell .badge").hidden, "배지 없음");
    check(!$("#btn-new").disabled, "새 대화 누를 수 있음");
    check($("#device-notice").hidden, "단말기 안내 없음");
    check($("#sync-prog").hidden && $("#sync-toast").hidden, "동기화 막대 없음");
    eq([$("#ask-input").disabled, $("#ask-send").disabled, $("#ask-input").placeholder], [false, false, "질문을 입력하세요"], "입력창");
    eq(logItems().length, 0, "처음 상태에서는 안내를 쌓지 않는다");
  });

  await scenario("bell-badge", async (ctx) => {
    ctx.api.statuses = [F.status_unread, F.status_unread_many, F.status_unread_zero, F.status_normal];
    await started(ctx);
    const bell = $("#btn-bell"), badge = $("#btn-bell .badge");
    check(!bell.disabled, "건수가 있으면 종 버튼을 누를 수 있다");
    check(visible(badge), "배지 보임");
    eq(badge.textContent, "3", "배지 건수");
    await ctx.screen.refreshStatus();
    eq(badge.textContent, "99+", "100건 이상은 99+");
    await ctx.screen.refreshStatus();
    check(!visible(badge), "0건이면 배지를 숨긴다");
    check(!bell.disabled, "0건이어도 지난 결과를 보러 갈 수 있다");
    await ctx.screen.refreshStatus();
    check(!visible(badge) && !bell.disabled, "건수를 읽지 못하면(null) 배지는 숨기고 버튼은 그대로 둔다");
    ctx.screen._renderBadge(99);
    eq(badge.textContent, "99", "99건은 그대로");
    ctx.screen._renderBadge(100);
    eq(badge.textContent, "99+", "100건부터 99+");
  });

  await scenario("verify-panel", async (ctx) => {
    ctx.api.statusDefault = F.status_unread;
    await started(ctx);
    // 답이 하나 끝나 있고, 둘째 질문은 처리 중이다
    await askAndFinish(ctx, "첫 질문", [F.job_server_answer]);
    ctx.api.jobDefault = F.job_generating;
    $("#ask-input").value = "둘째 질문";
    $("#ask-form").requestSubmit();
    await wait(150);
    const before = logItems().map((n) => n.textContent);
    check(before.length >= 3 && $("#ask-input").disabled, "답 하나와 처리 중 질문이 있다");

    const panel = $("#verify-panel"), badge = $("#btn-bell .badge");
    check(panel.hidden, "패널은 처음에 닫혀 있다");
    $("#btn-bell").click();
    await wait(30);
    check(visible(panel), "종 버튼을 누르면 화면 안에서 패널이 열린다");
    eq(panel.style.top, $(".head").offsetHeight + "px", "위쪽 상태 표시(배지)는 가리지 않는다");
    eq(ctx.api.count("verifyList"), 1, "열 때 목록을 읽는다");
    const cards = $$("#verify-panel .vcard");
    eq(cards.map((c) => c.dataset.recordId), ["r1", "r2"], "목록");
    eq($("#verify-unread").textContent, "확인할 결과 2건", "패널 건수");
    eq(badge.textContent, "2", "목록의 건수로 배지를 고친다");
    const ack = cards[0].querySelector('[data-slot="ack"]');
    const box = ack.getBoundingClientRect();
    check(box.width >= 48 && box.height >= 48, "확인 버튼 48px 이상");
    ack.click();
    await wait(30);
    eq(ctx.api.calls.filter((c) => c[0] === "verifyAck").map((c) => c[1]), ["r1"], "확인 요청");
    eq(badge.textContent, "1", "확인하면 배지를 바로 고친다");
    check(!visible(ack), "확인 뒤 버튼 숨김");

    $("#verify-close").click();
    check(panel.hidden, "닫기");
    eq(logItems().map((n) => n.textContent), before, "패널을 열고 닫아도 대화 기록이 그대로다");
    check(!!ctx.screen.job && $("#ask-input").disabled, "처리 중 질문도 그대로다");
    $("#btn-bell").click();
    await wait(30);
    eq(ctx.api.count("verifyList"), 2, "다시 열면 목록을 새로 읽는다");
    panel.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    check(panel.hidden, "바깥(어두운 곳)을 누르면 닫힌다");
    ctx.api.jobDefault = F.job_server_answer;
    await wait(300);
    check(!ctx.screen.job && !$("#ask-input").disabled, "처리 중이던 질문이 끝까지 처리된다");
  });

  await scenario("status-stale", async (ctx) => {
    await started(ctx, F.status_stale);
    check(visible($("#stale-banner")), "경고 띠 보임");
    eq($("#stale-banner").textContent.trim(), "마지막 동기화 후 8일이 지났습니다. 최신 문서가 아닐 수 있습니다", "경고 문구");
    check($("#meta").classList.contains("stale"), "둘째 줄 주황");
    eq($("#meta").textContent, "권한 등급 2 · DB v57 · 마지막 동기화 11-03 09:20 (8일 전)", "둘째 줄 날수");
    ctx.api.statusDefault = F.status_normal;
    await ctx.screen.refreshStatus();
    check($("#stale-banner").hidden && !$("#meta").classList.contains("stale"), "동기화 뒤 경고가 사라진다");
  });

  await scenario("status-pending", async (ctx) => {
    await started(ctx, F.status_pending);
    const notice = $("#device-notice");
    check(visible(notice) && notice.classList.contains("warn"), "승인 대기 안내(주황)");
    eq(notice.querySelector('[data-slot="title"]').textContent, "승인 대기 중인 단말기입니다", "안내 제목");
    eq([$("#ask-input").disabled, $("#ask-send").disabled, $("#ask-input").placeholder], [true, true, "승인 후 질문할 수 있습니다"], "입력창 막힘");
    check($("#btn-sync").disabled, "승인 전에는 동기화할 수 없다");
    eq($("#meta").textContent, "권한 등급 - · DB - · 동기화 전", "동기화 전 둘째 줄");
    check($("#res-chip").hidden === false, "자원 표시는 그대로");
    ctx.screen.submit("질문");
    await wait(20);
    eq(ctx.api.count("ask"), 0, "막힌 입력창으로는 보내지 않는다");
    ctx.api.statusDefault = F.status_normal;
    await ctx.screen.refreshStatus();
    check($("#device-notice").hidden && !$("#ask-input").disabled, "승인되면 화면이 바뀐다");
  });

  await scenario("status-suspended", async (ctx) => {
    await started(ctx, F.status_suspended);
    const notice = $("#device-notice");
    check(visible(notice) && notice.classList.contains("bad"), "사용 중지 안내(빨강)");
    eq(notice.querySelector('[data-slot="message"]').textContent, "관리자에게 문의하세요.", "안내 문구");
    eq($("#ask-input").placeholder, "사용이 중지된 단말기입니다", "입력창 안내");
  });

  await scenario("status-locked", async (ctx) => {
    await started(ctx, F.status_locked);
    const lock = $("#btn-lock");
    eq([lock.getAttribute("aria-pressed"), iconOf(lock), lock.getAttribute("aria-label")],
       ["true", "#ic-lock", "오프라인 모드 고정 풀기"], "자물쇠 잠김");
    check(lock.classList.contains("active"), "자물쇠 주황");
    eq([$("#mode-chip").textContent.trim(), iconOf($("#mode-chip"))], ["오프라인 고정", "#ic-lock"], "운용 모드");
    check($("#mode-chip").classList.contains("off"), "오프라인 색");
  });

  await scenario("status-critical", async (ctx) => {
    await started(ctx, F.status_critical);
    eq([$("#res-chip").textContent, $("#res-chip").className], ["자원 위험", "chip bad"], "자원 위험");
  });

  await scenario("status-unknown", async (ctx) => {
    await started(ctx, F.status_unknown_mode);
    eq($("#mode-chip").textContent.trim(), "상태 확인 중", "운용 모드를 모름");
    check($("#res-chip").hidden, "자원 모름");
    check($("#btn-lock").disabled, "고정 여부를 모르면 자물쇠를 누를 수 없다");
  });

  await scenario("sync-progress", async (ctx) => {
    await started(ctx, F.status_syncing);
    check(visible($("#sync-prog")), "진행 막대 보임");
    eq($("#sync-prog > div").style.width, "62%", "진행률");
    check(!$("#sync-prog").classList.contains("indeterminate"), "진행률을 알면 움직이는 막대가 아니다");
    check($("#btn-sync").classList.contains("busy") && $("#btn-sync").disabled, "동기화 버튼 도는 중");
    eq($("#sync-toast").textContent, "동기화 중… 문서 5개 중 3개", "진행 안내");
    check(visible($("#sync-toast")), "진행 안내 보임");
    ctx.api.statusDefault = F.status_sync_planning;
    await ctx.screen.refreshStatus();
    check($("#sync-prog").classList.contains("indeterminate"), "진행률을 모르면 움직이는 막대");
    eq($("#sync-toast").textContent, "동기화 준비 중…", "단계 안내");
    ctx.api.statusDefault = F.status_normal;
    await ctx.screen.refreshStatus();
    check($("#sync-prog").hidden && $("#sync-toast").hidden && !$("#btn-sync").classList.contains("busy"), "끝나면 사라진다");
  });

  await scenario("sync-events", async (ctx) => {
    await started(ctx, F.status_sync_done);
    eq(toasts().length, 0, "화면을 연 순간의 결과는 안내하지 않는다");
    ctx.api.statusDefault = F.status_sync_failed;
    await ctx.screen.refreshStatus();
    eq(toasts(), [["동기화하지 못했습니다. 잠시 뒤 다시 시도해 주세요.", "toast warn"]], "실패 안내");
    await ctx.screen.refreshStatus();
    eq(toasts().length, 1, "같은 결과는 다시 안내하지 않는다");

    root.innerHTML = pristine;            // 처음부터: 결과 없음 → 동기화 완료
    const api = new FakeApi();
    api.statusDefault = F.status_normal;
    const screen = new OndeviceChat.ChatScreen(root, { api, statusPollMs: 100000 });
    screen.start();
    await wait(20);
    api.statusDefault = F.status_sync_done;
    await screen.refreshStatus();
    eq(toasts(), [["동기화를 마쳤습니다 · DB v58 · 추가 1건, 삭제 0건", "toast"], ["권한 등급이 2에서 3으로 바뀌었습니다", "toast info"]],
       "완료·권한 변경 안내");
    screen.stop();
  });

  await scenario("sync-epoch", async (ctx) => {
    // 화면은 그대로인데 단말기 앱만 다시 시작했다: seq가 0부터 다시 세도 다음 결과를 안내해야 한다
    await started(ctx, F.status_sync_failed);           // seq 2
    ctx.api.statusDefault = F.status_restart0;          // 새 프로세스, seq 0
    await ctx.screen.refreshStatus();
    eq(toasts().length, 0, "다시 시작한 것만으로는 안내하지 않는다");
    ctx.api.statusDefault = F.status_restart1;          // 새 프로세스에서 첫 동기화 완료, seq 1
    await ctx.screen.refreshStatus();
    eq(toasts(), [["동기화를 마쳤습니다 · DB v59 · 추가 2건, 삭제 1건", "toast"]], "다시 시작한 뒤의 첫 결과도 안내한다");

    root.innerHTML = pristine;            // 다시 시작한 뒤 첫 조회 전에 이미 동기화가 끝났다(seq 2 → 새 프로세스 seq 1)
    const api = new FakeApi();
    api.statusDefault = F.status_sync_failed;
    const screen = new OndeviceChat.ChatScreen(root, { api, statusPollMs: 100000 });
    screen.start();
    await wait(20);
    api.statusDefault = F.status_restart1;
    await screen.refreshStatus();
    eq(toasts(), [["동기화를 마쳤습니다 · DB v59 · 추가 2건, 삭제 1건", "toast"]], "앞 프로세스의 seq보다 작아도 안내한다");
    screen.stop();
  });

  await scenario("link-toasts", async (ctx) => {
    await started(ctx, F.status_normal);
    ctx.api.statusDefault = F.status_offline;
    await ctx.screen.refreshStatus();
    eq(toasts(), [["서버 연결이 끊겼습니다", "toast warn"]], "끊김 안내");
    ctx.api.statusDefault = F.status_normal;
    await ctx.screen.refreshStatus();
    eq(toasts(), [["서버에 연결됐습니다", "toast"]], "바로 앞 연결 안내를 바꾼다(쌓지 않음)");
    ctx.api.statusDefault = F.status_locked;
    await ctx.screen.refreshStatus();
    eq(toasts(), [["서버에 연결됐습니다", "toast"]], "고정으로 끊긴 것은 끊김 안내를 하지 않는다");
  });

  await scenario("status-token-rejected", async (ctx) => {
    // 서버가 단말기 토큰을 거절 중이다. device_status는 ACTIVE라 승인 대기·사용 중지 안내와는 다르다
    await started(ctx, F.status_token_rejected);
    const banner = $("#link-banner");
    check(visible(banner), "인증 안내 보임");
    eq(banner.textContent.trim(), "서버 인증이 풀렸습니다. 관리자에게 인증 재설정을 요청하세요. 그동안은 단말기에 저장된 문서로 답합니다.", "안내 문구");
    eq(iconOf(banner), "#ic-wifioff", "다른 경고 띠(#ic-alert)와 구별되는 아이콘");
    eq(banner.getAttribute("role"), "status", "낭독기에 알림");
    eq($("#btn-sync").getAttribute("aria-describedby"), "link-banner", "꺼진 까닭을 연결");
    check($("#btn-sync").disabled, "배너가 떠 있는 동안 동기화 버튼이 꺼진다");
    check($("#device-notice").hidden && $("#stale-banner").hidden, "다른 안내와 섞이지 않는다");
    eq([$("#ask-input").disabled, $("#ask-send").disabled, $("#ask-input").placeholder], [false, false, "질문을 입력하세요"], "입력창은 막지 않는다");

    // 같은 상태를 다시 받으면 문구를 다시 넣지 않는다(낭독기가 같은 안내를 되풀이해 읽지 않게)
    let mutations = 0;
    const observer = new MutationObserver((records) => { mutations += records.length; });
    observer.observe(banner.querySelector('[data-slot="text"]'), { childList: true, characterData: true, subtree: true });
    await ctx.screen.refreshStatus();
    await wait(0);
    observer.disconnect();
    eq(mutations, 0, "같은 문구를 다시 쓰지 않는다");

    // 연결 끊김 판정이 나도 끊김 토스트를 따로 띄우지 않는다(안내와 모순되지 않게). 안내는 그대로다
    ctx.api.statusDefault = F.status_token_rejected_down;
    await ctx.screen.refreshStatus();
    eq(toasts(), [], "끊김 토스트 없음");
    check(visible(banner) && $("#btn-sync").disabled, "안내와 버튼은 그대로");

    // 토큰이 복구되면 안내가 사라지고 버튼이 켜진다
    ctx.api.statusDefault = F.status_normal;
    await ctx.screen.refreshStatus();
    check(banner.hidden && !$("#btn-sync").disabled, "복구되면 안내가 사라진다");
    eq(toasts(), [["서버에 연결됐습니다", "toast"]], "연결 복구 안내는 한다");

    // 오프라인 고정 중에는 안내하지 않고, 사용 중지 안내가 있으면 그것만 보인다
    ctx.api.statusDefault = F.status_token_rejected_locked;
    await ctx.screen.refreshStatus();
    check(banner.hidden, "고정 중에는 숨김");
    check(!$("#btn-sync").disabled, "고정 중 동기화 버튼은 인증 안내가 아니라 고정 규칙(누를 수 있음, 누르면 409 안내)만 따른다");
    ctx.api.statusDefault = F.status_token_rejected_suspended;
    await ctx.screen.refreshStatus();
    check(banner.hidden && visible($("#device-notice")), "사용 중지 안내가 우선");

    // 사용 중지 안내가 있으면 배너가 없으므로 연결이 끊기면 끊김 토스트는 한다(안내가 겹치지 않는다)
    ctx.api.statusDefault = F.status_token_rejected_suspended_down;
    await ctx.screen.refreshStatus();
    eq(toasts(), [["서버 연결이 끊겼습니다", "toast warn"]], "배너가 없을 때는 끊김 안내를 한다");
  });

  await scenario("settings-unreadable", async (ctx) => {
    await started(ctx, F.status_stale);
    ctx.api.statusDefault = F.status_unreadable;
    await ctx.screen.refreshStatus();
    eq($("#meta").textContent, "권한 등급 2 · DB v57 · 마지막 동기화 11-03 09:20 (8일 전)", "읽지 못하면 앞 값을 둔다");
    check(visible($("#stale-banner")), "경고 띠도 그대로");

    root.innerHTML = pristine;
    const api = new FakeApi();
    api.statusDefault = F.status_unreadable;
    const screen = new OndeviceChat.ChatScreen(root, { api, statusPollMs: 100000 });
    screen.start();
    await wait(20);
    eq($("#meta").textContent, "상태를 읽지 못했습니다", "처음부터 읽지 못함");
    screen.stop();
  });

  await scenario("query-busy-status", async (ctx) => {
    await started(ctx, F.status_query_busy);   // 화면을 다시 열었는데 질의 워커가 아직 처리 중
    eq([$("#ask-input").disabled, $("#ask-input").placeholder], [true, "답변이 끝나면 다음 질문을 할 수 있습니다"], "입력창 막힘");
  });

  // ------------------------------------------------------------ 질문과 답 (SCR-D02·D03)

  await scenario("ask-answer", async (ctx) => {
    await started(ctx);
    ctx.api.jobs = [F.job_submit, F.job_generating];
    ctx.api.jobDefault = F.job_generating;
    $("#ask-input").value = "  비상 정지 절차는?  ";
    $("#ask-form").requestSubmit();
    await wait(30);
    eq(ctx.api.calls.find((c) => c[0] === "ask"), ["ask", "비상 정지 절차는?", null], "질문을 보냄");
    eq($("#ask-input").value, "", "보낸 뒤 입력창을 비운다");
    eq($(".u").textContent, "비상 정지 절차는?", "질문 말풍선");
    const loading = $('[data-role="loading"]');
    check(!!loading, "답변 로딩 말풍선");
    eq([$("#ask-input").disabled, $("#ask-send").disabled, $("#ask-input").placeholder],
       [true, true, "답변이 끝나면 다음 질문을 할 수 있습니다"], "처리 중 입력창 막힘");
    check($("#btn-new").disabled, "처리 중에는 새 대화를 누를 수 없다");
    eq(loading.querySelector('[data-slot="label"]').textContent, "서버에 질문을 보내는 중…", "보내는 중 문구");
    eq(Array.from(loading.querySelectorAll('[data-slot="steps"] span')).map((s) => s.className), ["", "", "", ""], "단계 줄 비어 있음");
    await wait(120);
    eq(loading.querySelector('[data-slot="label"]').textContent, "답변 생성 중…", "단계 문구(시안처럼 붙여 쓴 말줄임표)");
    eq(loading.querySelector(".stage").textContent.trim(), "답변 생성 중…", "말줄임표가 따로 떨어지지 않는다");
    eq(Array.from(loading.querySelectorAll('[data-slot="steps"] span')).map((s) => s.className), ["done", "done", "now", ""], "단계 줄");
    check(visible(loading.querySelector('[data-slot="notice"]')), "전환 안내 보임");
    eq(loading.querySelector('[data-slot="notice-text"]').textContent, "서버 연결이 끊겨 단말기에서 답변합니다", "전환 안내 문구");
    ctx.api.jobDefault = F.job_server_answer;
    await wait(150);
    check(!$('[data-role="loading"]'), "로딩 말풍선이 답변으로 바뀐다");
    const ans = $('[data-role="answer"]');
    eq([ans.querySelector('[data-slot="place"]').textContent, ans.querySelector('[data-slot="place"]').className], ["서버 답변", "tag srv"], "처리 위치");
    eq(ans.querySelector('[data-slot="meta"]').textContent, "DB v57", "DB 버전");
    eq(ans.querySelector('[data-slot="text"]').textContent, "1. 주 차단기를 내린다 [1]\n2. 냉각팬 정지 후 30초 대기한다 [2]", "답변");
    eq(Array.from(ans.querySelectorAll(".ref")).map((r) => r.textContent), ["[1]", "[2]"], "근거 번호 강조");
    eq(Array.from(ans.querySelectorAll(".src")).map((b) => b.textContent), ["[1] MEP-803A 운용교범 v2 p.34", "[2] 같은 문서 p.35"], "출처 버튼");
    check(ans.querySelector('[data-slot="offline-note"]').hidden && ans.querySelector('[data-slot="stale"]').hidden, "서버 답변에는 오프라인 안내 없음");
    eq([$("#ask-input").disabled, $("#ask-input").placeholder, $("#btn-new").disabled], [false, "질문을 입력하세요", false], "끝나면 입력창이 풀린다");
    const polls = ctx.api.count("job");
    await wait(400);
    eq(ctx.api.count("job"), polls, "끝난 뒤에는 조회하지 않는다");
  });

  await scenario("busy-flag-cleared", async (ctx) => {
    // 처리 중에 읽은 상태(query_busy: true)가 남아 있어도, 내 질문이 끝나면 다음 상태 갱신을 기다리지 않고 풀린다
    await started(ctx);
    ctx.api.jobDefault = F.job_generating;
    $("#ask-input").value = "질문";
    $("#ask-form").requestSubmit();
    await wait(30);
    ctx.api.statusDefault = F.status_query_busy;
    await ctx.screen.refreshStatus();
    ctx.api.jobDefault = F.job_server_answer;
    await wait(150);
    check(!!$('[data-role="answer"]'), "답변 도착");
    eq([$("#ask-input").disabled, $("#ask-input").placeholder], [false, "질문을 입력하세요"], "바로 다시 질문할 수 있다");
  });

  await scenario("hidden-css", async (ctx) => {
    // hidden 속성이 display를 정한 클래스(.chip·.overlay·.dim·.notice 등)보다 앞서야 실제로 숨는다
    await started(ctx, F.status_unknown_mode);
    for (const sel of ["#res-chip", "#source-sheet", "#dialog", "#device-notice", "#sync-toast", "#stale-banner",
                       "#link-banner", "#sync-prog", "#btn-bell .badge"]) {
      eq([sel, getComputedStyle($(sel)).display], [sel, "none"], "숨긴 요소");
    }
    await askAndFinish(ctx, "질문", [F.job_server_answer]);
    const ans = $('[data-role="answer"]');
    eq(getComputedStyle(ans.querySelector('[data-slot="offline-note"]')).display, "none", "오프라인 안내 숨김");
    eq(getComputedStyle(ans.querySelector('[data-slot="stale"]')).display, "none", "경고 숨김");
  });

  await scenario("empty-question", async (ctx) => {
    await started(ctx);
    $("#ask-input").value = "   ";
    $("#ask-form").requestSubmit();
    await wait(30);
    eq(ctx.api.count("ask"), 0, "빈 질문은 보내지 않는다");
    eq(logItems().length, 0, "말풍선 없음");
  });

  await scenario("source-sheet", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "질문", [F.job_server_answer]);
    const [first, second] = $$(".src");
    first.click();
    const sheet = $("#source-sheet");
    check(visible(sheet), "원문 창 열림");
    eq([$("#sheet-title").textContent, $("#sheet-sub").textContent, $("#sheet-text").textContent],
       ["[1] MEP-803A 운용교범 v2", "p.34 · §비상 정지", "비상 시에는 먼저 주 차단기를 OFF 위치로 내려 부하를 분리한다."], "원문");
    check(first.classList.contains("sel") && !$("#sheet-text").classList.contains("missing"), "누른 출처 표시");
    eq(sheet.style.top, $(".head").offsetHeight + "px", "위쪽 상태 표시는 가리지 않는다");
    $("#sheet-close").click();
    check(sheet.hidden && !first.classList.contains("sel"), "닫기");
    second.click();
    eq($("#sheet-text").textContent, "원문을 단말기에서 찾지 못했습니다.", "원문이 없을 때");
    check($("#sheet-text").classList.contains("missing"), "없을 때 흐리게");
    sheet.dispatchEvent(new MouseEvent("click", { bubbles: true }));
    check(sheet.hidden, "바깥(어두운 곳)을 누르면 닫힌다");
    second.click();
    $(".sheet").dispatchEvent(new MouseEvent("click", { bubbles: true }));
    check(!sheet.hidden, "창 안을 누르면 닫히지 않는다");
  });

  await scenario("offline-answer", async (ctx) => {
    await started(ctx, F.status_stale);
    await askAndFinish(ctx, "질문", [F.job_offline_answer]);
    const ans = $('[data-role="answer"]');
    eq([ans.querySelector('[data-slot="place"]').textContent, ans.querySelector('[data-slot="place"]').className], ["오프라인 답변", "tag off"], "처리 위치");
    eq(ans.querySelector('[data-slot="meta"]').textContent, "DB v57 · 11-03 09:20", "DB 버전과 동기화 시각");
    check(visible(ans.querySelector('[data-slot="offline-note"]')), "오프라인 안내 보임");
    eq(ans.querySelector('[data-slot="offline-note"]').textContent, "단말기에 저장된 문서로 답했습니다. 연결되면 서버에서 다시 확인합니다.", "오프라인 안내");
    check(visible(ans.querySelector('[data-slot="stale"]')), "오래된 DB 경고 보임");
    eq(ans.querySelector('[data-slot="stale-text"]').textContent, "8일 전에 동기화한 문서로 답했습니다", "오래된 DB 경고");
  });

  await scenario("xss", async (ctx) => {
    await started(ctx);
    window.__xss = 0;
    await askAndFinish(ctx, "<b>굵게</b>", [F.job_xss_answer]);
    check(!$("#chat-log img") && !$("#chat-log b"), "받은 문자열을 HTML로 해석하지 않는다");
    check($('[data-role="answer"] [data-slot="text"]').textContent.startsWith("<img"), "글자 그대로 보인다");
    eq($(".u").textContent, "<b>굵게</b>", "질문도 글자 그대로");
    await wait(20);
    eq(window.__xss, 0, "스크립트가 돌지 않았다");
  });

  // ------------------------------------------------------------ 보류 안내 (SCR-D04)

  await scenario("abstain-conflict", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "대기 시간은?", [F.job_conflict]);
    const bubble = $('[data-role="abstain"]');
    check(bubble.classList.contains("warnline"), "주황 테두리");
    const icon = bubble.querySelector('[data-slot="warn-icon"]');
    check(visible(icon) && icon.querySelector("svg").getBoundingClientRect().width >= 18, "경고 아이콘이 실제로 그려진다");
    eq(bubble.querySelector('[data-slot="message"]').textContent, "문서 간 내용이 다릅니다(A 문서: 30초 / B 문서: 60초).", "첫 문장");
    eq(getComputedStyle(bubble.querySelector(".abstain-title")).fontWeight, "700", "첫 문장은 굵게");
    const detail = bubble.querySelector('[data-slot="detail"]');
    check(visible(detail), "나머지 문장 보임");
    eq([detail.textContent, getComputedStyle(detail).fontWeight], ["관리자 확인이 필요합니다.", "400"], "나머지 문장은 보통 글씨");
    check(bubble.querySelector('[data-slot="next"]').hidden, "문장 안내 없음");
    eq(Array.from(bubble.querySelectorAll(".val")).map((v) => [v.firstChild.textContent, v.querySelector("b").textContent]),
       [["MEP-803A 운용교범 v2 · p.34", "30초"], ["MEP-803A 운용교범 v2 · p.35", "60초"]], "문서별 값");
    eq(Array.from(bubble.querySelectorAll(".src")).map((b) => b.textContent), ["[1] MEP-803A 운용교범 v2 p.34", "[2] 같은 문서 p.35"], "근거 원문 버튼");
    check(bubble.querySelector('[data-slot="candidates"]').hidden, "장비 후보 없음");
  });

  for (const [name, job, text] of [
    ["verification-text", "job_verify_all", "3개 모델 중 3개 일치"],
    ["verification-partial", "job_verify_partial", "2개 모델 응답, 2개 일치"],
    ["verification-incomplete", "job_verify_incomplete", "서버 검증 미완료"],
  ]) {
    await scenario(name, async (ctx) => {
      await started(ctx);
      await askAndFinish(ctx, "질문", [F[job]]);
      const note = $('[data-role="answer"] [data-slot="verify"]');
      check(visible(note), "검증 표시 보임");
      eq(note.textContent, text, "검증 표시 문구");
      check(!!$('[data-role="answer"] [data-slot="text"]').textContent, "답변은 숨기지 않는다");
    });
  }

  await scenario("verification-none", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "질문", [F.job_verify_none]);
    check(!visible($('[data-role="answer"] [data-slot="verify"]')), "검증 기록이 없으면 표시 없음");
  });

  await scenario("abstain-ensemble-disagree", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "질문", [F.job_ensemble_disagree]);
    const bubble = $('[data-role="abstain"]');
    check(bubble.classList.contains("warnline") && visible(bubble.querySelector('[data-slot="warn-icon"]')), "주황 테두리·아이콘");
    eq(bubble.querySelector('[data-slot="message"]').textContent, "모델 간 답변이 일치하지 않습니다.", "첫 문장");
    const detail = bubble.querySelector('[data-slot="detail"]');
    check(visible(detail), "나머지 문장 보임");
    eq(detail.textContent, "아래 원문을 확인하세요.", "나머지 문장");
    eq(Array.from(bubble.querySelectorAll(".src")).map((b) => b.textContent), ["[1] MEP-803A 운용교범 v2 p.34"], "출처 버튼");
    bubble.querySelector(".src").click();
    eq($("#sheet-text").textContent, "비상 시에는 먼저 주 차단기를 OFF 위치로 내려 부하를 분리한다.", "근거 원문");
  });

  await scenario("abstain-offline-uncertain", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "질문", [F.job_offline_uncertain]);
    const bubble = $('[data-role="abstain"]');
    check(bubble.classList.contains("warnline"), "주황 테두리");
    eq(bubble.querySelector('[data-slot="message"]').textContent, "답변을 확신할 수 없습니다.", "첫 문장");
    eq(bubble.querySelector('[data-slot="detail"]').textContent, "아래 원문을 확인하세요.", "나머지 문장");
    eq(Array.from(bubble.querySelectorAll(".src")).map((b) => b.textContent), ["[1] MEP-803A 운용교범 v2 p.34"], "출처 버튼");
    bubble.querySelector(".src").click();
    eq([$("#sheet-title").textContent, $("#sheet-text").textContent], ["[1] MEP-803A 운용교범 v2", "오프라인 근거 원문"], "근거 원문");
  });

  await scenario("abstain-equipment", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "연료 밸브 점검 주기는?", [F.job_ambiguous]);
    const buttons = $$('[data-role="candidate"]');
    eq(buttons.map((b) => b.textContent), ["MEP-803A", "MEP-806B", "MEP-831A"], "장비 후보 버튼");
    check(!$('[data-role="abstain"]').classList.contains("warnline"), "주황 테두리 없음");
    check(!visible($('[data-role="abstain"] [data-slot="warn-icon"]')), "경고 아이콘 없음");
    check(!visible($('[data-role="abstain"] [data-slot="detail"]')), "한 문장이면 나머지 칸 없음");
    ctx.api.jobs = [F.job_generating];
    ctx.api.jobDefault = F.job_generating;
    buttons[1].click();
    await wait(30);
    eq(ctx.api.calls.filter((c) => c[0] === "ask")[1], ["ask", "비상 정지 절차는?", "MEP-806B"], "장비명을 붙여 다시 처리");
    eq($$(".u").map((u) => u.textContent).pop(), "MEP-806B 비상 정지 절차는?", "새 질문 말풍선");
    check($$('[data-role="candidate"]').every((b) => b.disabled), "처리 중에는 후보 버튼도 막는다");
  });

  await scenario("abstain-no-result", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "배터리 전해액 비중은?", [F.job_no_result]);
    const bubble = $('[data-role="abstain"]');
    eq(bubble.querySelector('[data-slot="message"]').textContent, "질문과 관련된 등록 문서를 찾지 못했습니다.", "메시지");
    check(visible(bubble.querySelector('[data-slot="next"]')), "다음 행동 보임");
    eq(bubble.querySelector('[data-slot="next"]').textContent, "질문을 바꾸거나 관리자에게 문서 등록을 요청해 주세요.", "다음 행동");
    check(bubble.querySelector('[data-slot="sources"]').hidden && bubble.querySelector('[data-slot="values"]').hidden, "값·출처 없음");
  });

  await scenario("failed-result", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "질문", [F.job_failed]);
    const last = logItems().pop();
    eq([last.className, last.textContent], ["a bad", "답변을 만들지 못했습니다. 다시 질문해 주세요."], "처리 실패");
  });

  // ------------------------------------------------------------ 취소·오류

  await scenario("cancel", async (ctx) => {
    await started(ctx);
    ctx.api.jobDefault = F.job_generating;
    $("#ask-input").value = "질문";
    $("#ask-form").requestSubmit();
    await wait(150);
    const loading = $('[data-role="loading"]');
    loading.querySelector('[data-action="cancel"]').click();
    await wait(5);
    eq(ctx.api.calls.filter((c) => c[0] === "cancel"), [["cancel", "j1"]], "취소 요청");
    eq([loading.querySelector('[data-action="cancel"]').disabled, loading.querySelector('[data-slot="cancel-text"]').textContent],
       [true, "취소하는 중…"], "취소하는 중");
    loading.querySelector('[data-action="cancel"]').click();
    ctx.screen.cancel();
    await wait(5);
    eq(ctx.api.count("cancel"), 1, "한 번만 보낸다");
    ctx.api.jobDefault = F.job_cancelled;
    await wait(250);
    const last = logItems().pop();
    eq([last.className, last.textContent], ["a muted", "질문을 취소했습니다."], "취소 결과");
    check(!$("#ask-input").disabled, "입력창 풀림");
  });

  await scenario("cancel-failure", async (ctx) => {
    await started(ctx);
    ctx.api.jobDefault = F.job_generating;
    ctx.api.onCancel = () => reply(500, { code: "INTERNAL" });
    $("#ask-input").value = "질문";
    $("#ask-form").requestSubmit();
    await wait(50);
    const loading = $('[data-role="loading"]');
    loading.querySelector('[data-action="cancel"]').click();
    await wait(20);
    eq([loading.querySelector('[data-action="cancel"]').disabled, loading.querySelector('[data-slot="cancel-text"]').textContent],
       [false, "취소"], "다시 누를 수 있다");
    eq(toasts().pop(), ["취소하지 못했습니다. 다시 눌러 주세요.", "toast warn"], "취소 실패 안내");
    ctx.api.jobDefault = F.job_cancel_requested;     // 서버가 취소 요청을 이미 받았다고 알려 오면 버튼을 막는다
    await wait(150);
    eq(loading.querySelector('[data-slot="cancel-text"]').textContent, "취소하는 중…", "취소 요청 반영");
  });

  await scenario("empty-index", async (ctx) => {
    await started(ctx, F.status_offline);
    await askAndFinish(ctx, "비상 정지 절차는?", [F.job_empty]);
    check(visible($("#dialog")), "안내 창");
    eq([$("#dialog-title").textContent, $("#dialog-text").textContent],
       ["단말기에 문서가 없습니다", "아직 동기화한 문서가 없어 단말기에서 답할 수 없습니다. 서버에 연결된 상태에서 위쪽의 '지금 동기화'를 눌러 문서를 받아 주세요."], "안내 문구");
    check(!$('[data-role="loading"]') && $$(".u").length === 1, "로딩 말풍선만 사라지고 질문은 남는다");
    const ok = $("#dialog-acts button");
    eq([ok.textContent, ok.className], ["확인", "btn pri"], "확인 버튼");
    ok.click();
    check($("#dialog").hidden, "닫힘");
    check(!$("#ask-input").disabled, "다시 질문할 수 있다");
  });

  await scenario("device-not-active", async (ctx) => {
    await started(ctx);
    const before = ctx.api.count("status");
    await askAndFinish(ctx, "질문", [F.job_pending]);
    const last = logItems().pop();
    eq([last.className, last.textContent], ["a bad", "사용이 중지된 단말기입니다. 관리자에게 문의하세요."], "안내 말풍선");
    check(ctx.api.count("status") > before, "상태를 바로 다시 읽는다");
  });

  await scenario("server-error", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "질문", [F.job_server_error]);
    eq(logItems().pop().textContent, "서버가 이 질문을 처리할 수 없습니다. 같은 문제가 계속되면 관리자에게 알려 주세요.", "서버 거절");
  });

  await scenario("busy-409", async (ctx) => {
    await started(ctx);
    ctx.api.onAsk = () => reply(409, { code: "QUERY_BUSY", message: "답변이 끝나면 다음 질문을 할 수 있습니다." });
    $("#ask-input").value = "질문";
    $("#ask-form").requestSubmit();
    await wait(30);
    eq(toasts(), [["답변이 끝나면 다음 질문을 할 수 있습니다.", "toast warn"]], "안내");
    eq($$(".u").length, 0, "질문 말풍선 없음");
    eq([$("#ask-input").value, $("#ask-input").disabled], ["질문", false], "입력한 글자는 남긴다");
    ctx.api.onAsk = () => { throw new Error("network"); };
    $("#ask-form").requestSubmit();
    await wait(30);
    eq(toasts().pop(), ["질문을 보내지 못했습니다. 다시 질문해 주세요.", "toast warn"], "보내지 못함");
  });

  await scenario("job-404", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "질문", [() => reply(404, { code: "JOB_NOT_FOUND" })]);
    eq(logItems().pop().textContent, "질문을 처리하지 못했습니다. 다시 질문해 주세요.", "질문을 잃음");
    check(!$("#ask-input").disabled, "입력창 풀림");
  });

  await scenario("job-unreachable", async (ctx) => {
    // 조회가 계속 실패하면(응답 없음) 횟수가 아니라 시간으로 판단한다: 30초가 지나면 모른다고 알리고 입력창을 푼다
    await started(ctx);
    ctx.api.jobDefault = () => reply(0, {});
    $("#ask-input").value = "질문";
    $("#ask-form").requestSubmit();
    await wait(450);                          // 실패가 여러 번(조회 간격 100ms) 이어져도
    check(!!$('[data-role="loading"]') && $("#ask-input").disabled, "시간이 덜 지나면 기다린다");
    ctx.advance(29000);
    await wait(150);
    check(!!$('[data-role="loading"]'), "29초까지는 기다린다");
    ctx.advance(1500);
    await wait(150);
    eq(logItems().pop().textContent, "질문 처리 상태를 확인하지 못했습니다. 다시 질문해 주세요.", "모른다고 알림");
    check(!$("#ask-input").disabled, "입력창 풀림");
  });

  await scenario("job-unreachable-slow", async (ctx) => {
    // 응답 없이 제한 시간이 지나서야 실패가 돌아오는 경우: 실패를 받은 때가 아니라 요청을 보낸 때부터 잰다
    await started(ctx);
    ctx.api.jobDefault = () => { ctx.advance(15000); return reply(0, {}); };   // 요청마다 15초 걸려 실패
    $("#ask-input").value = "질문";
    $("#ask-form").requestSubmit();
    await wait(30);
    check(!!$('[data-role="loading"]'), "첫 실패가 돌아온 때(15초)는 기다린다");
    await wait(100);
    // 기준이 첫 요청을 보낸 0초라 두 번째 실패(30초)에서 포기한다. 실패를 받은 15초를 기준으로 잡으면 45초까지 간다
    eq(logItems().pop().textContent, "질문 처리 상태를 확인하지 못했습니다. 다시 질문해 주세요.", "30초에서 포기한다");
  });

  await scenario("job-recovers", async (ctx) => {
    // 잠깐 실패했다가 다시 읽히면 실패 시간을 처음부터 잰다
    await started(ctx);
    ctx.api.jobs = [() => reply(0, {}), F.job_generating, () => reply(0, {})];
    ctx.api.jobDefault = () => reply(0, {});
    $("#ask-input").value = "질문";
    $("#ask-form").requestSubmit();
    await wait(30);
    ctx.advance(25000);
    await wait(250);                          // 두 번째 조회가 성공해 기준이 지워진다
    ctx.advance(25000);
    await wait(150);
    check(!!$('[data-role="loading"]'), "성공한 뒤로는 25초만 지났다");
  });

  // ------------------------------------------------------------ 위쪽 버튼 (I-28·I-29·I-47)

  await scenario("new-chat", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "질문", [F.job_server_answer]);
    $(".src").click();
    $("#btn-new").click();
    check(visible($("#dialog")), "확인 창");
    eq([$("#dialog-title").textContent, $("#dialog-text").textContent],
       ["새 대화를 시작할까요?", "화면에 있는 질문과 답이 모두 지워집니다. 오프라인 답변 기록은 단말기에 그대로 남습니다."], "확인 문구");
    const [cancel, clear] = $$("#dialog-acts button");
    eq([cancel.textContent, clear.textContent, clear.className], ["취소", "지우기", "btn danger"], "버튼");
    cancel.click();
    check($("#dialog").hidden && logItems().length === 2, "취소하면 그대로");
    $("#btn-new").click();
    $$("#dialog-acts button")[1].click();
    eq(logItems().length, 0, "지우기");
    check($("#source-sheet").hidden && $("#dialog").hidden, "열린 창도 닫는다");
  });

  await scenario("new-chat-during-job", async (ctx) => {
    await started(ctx);
    ctx.api.jobDefault = F.job_generating;
    $("#ask-input").value = "질문";
    $("#ask-form").requestSubmit();
    await wait(30);
    check($("#btn-new").disabled, "처리 중 막힘");
    ctx.screen.confirmNewChat();
    ctx.screen.clearChat();
    check($("#dialog").hidden && logItems().length === 2, "처리 중에는 지우지 않는다");
  });

  await scenario("lock-toggle", async (ctx) => {
    await started(ctx);
    $("#btn-lock").click();
    check($("#btn-lock").disabled, "요청하는 동안 막는다");
    await wait(20);
    eq(ctx.api.calls.filter((c) => c[0] === "lock"), [["lock", true]], "고정 요청");
    eq(toasts().pop(), ["오프라인 모드를 고정했습니다", "toast warn"], "고정 안내");
    ctx.api.statusDefault = F.status_locked;
    await ctx.screen.refreshStatus();
    $("#btn-lock").click();
    await wait(20);
    eq(ctx.api.calls.filter((c) => c[0] === "lock").pop(), ["lock", false], "풀기 요청");
    eq(toasts().pop(), ["오프라인 모드 고정을 풀었습니다", "toast info"], "풀기 안내");
  });

  await scenario("lock-failure", async (ctx) => {
    await started(ctx);
    ctx.api.onLock = () => reply(503, { code: "SETTINGS_WRITE_FAILED", message: "설정을 저장하지 못했습니다. 다시 눌러 주세요." });
    $("#btn-lock").click();
    await wait(20);
    eq(toasts().pop(), ["설정을 저장하지 못했습니다. 다시 눌러 주세요.", "toast warn"], "실패 안내");
    eq([$("#btn-lock").getAttribute("aria-pressed"), $("#btn-lock").disabled], ["false", false], "자물쇠는 그대로");
    ctx.api.onLock = () => reply(0, {});     // 응답 없음: 서버는 바꿨을 수도 있다
    $("#btn-lock").click();
    await wait(20);
    eq(toasts().pop(), ["응답이 없어 바뀌었는지 모릅니다. 위쪽 자물쇠 표시를 확인해 주세요.", "toast warn"],
       "'다시 눌러'라고 하지 않는다");
  });

  await scenario("lock-pause-failure", async (ctx) => {
    // 고정 값은 썼지만 연결 확인을 멈추지 못함: 자물쇠는 잠긴 채로 보이고 안내를 띄운다
    await started(ctx);
    ctx.api.onLock = () => reply(500, { code: "MONITOR_PAUSE_FAILED", offline_locked: true,
                                        message: "오프라인 모드는 고정했지만 서버 연결 확인을 멈추지 못했습니다. 관리자에게 알려 주세요." });
    ctx.api.statusDefault = F.status_locked;
    $("#btn-lock").click();
    await wait(20);
    eq(toasts().pop(), ["오프라인 모드는 고정했지만 서버 연결 확인을 멈추지 못했습니다. 관리자에게 알려 주세요.", "toast warn"], "안내");
    eq($("#btn-lock").getAttribute("aria-pressed"), "true", "자물쇠 잠김");
  });

  await scenario("lock-during-job", async (ctx) => {
    // ISS-137: 질문을 처리하는 중에는 오프라인 모드 고정을 바꾸지 않는다(켜기·끄기 모두)
    await started(ctx);
    ctx.api.jobDefault = F.job_generating;
    $("#ask-input").value = "질문";
    $("#ask-form").requestSubmit();
    check($("#btn-lock").disabled, "질문을 보내는 동안 막힌다");
    await wait(30);
    check($("#btn-lock").disabled, "처리 중 막힌다");
    ctx.screen.toggleLock();                         // 막힌 버튼을 우회해 불러도 요청하지 않는다
    await wait(20);
    eq(ctx.api.count("lock"), 0, "처리 중에는 고정 요청을 보내지 않는다");
    ctx.api.jobDefault = F.job_server_answer;
    await wait(150);
    check(!!$('[data-role="answer"]'), "답변 도착");
    check(!$("#btn-lock").disabled, "답이 끝나면 다시 누를 수 있다");
    $("#btn-lock").click();
    await wait(20);
    eq(ctx.api.calls.filter((c) => c[0] === "lock"), [["lock", true]], "끝난 뒤에는 고정한다");

    // 다른 화면이 보낸 질문이 처리 중이면(query_busy) 고정을 풀 수도 없다
    ctx.api.statusDefault = Object.assign(clone(F.status_locked), { query_busy: true });
    await ctx.screen.refreshStatus();
    eq([$("#btn-lock").getAttribute("aria-pressed"), $("#btn-lock").disabled], ["true", true], "잠긴 채로 막힌다");
    ctx.api.statusDefault = F.status_locked;
    await ctx.screen.refreshStatus();
    check(!$("#btn-lock").disabled, "처리가 끝나면 풀 수 있다");

    // 화면이 알기 전에 서버가 처리 중이라고 거절하면(409) 안내만 하고 자물쇠는 그대로 둔다
    ctx.api.onLock = () => reply(409, { code: "QUERY_BUSY",
                                        message: "질문을 처리하는 중에는 오프라인 모드 고정을 바꿀 수 없습니다. 답변이 끝난 뒤 눌러 주세요." });
    $("#btn-lock").click();
    await wait(20);
    eq(toasts().pop(), ["질문을 처리하는 중에는 오프라인 모드 고정을 바꿀 수 없습니다. 답변이 끝난 뒤 눌러 주세요.", "toast warn"],
       "거절 안내");
    eq($("#btn-lock").getAttribute("aria-pressed"), "true", "자물쇠는 그대로");
  });

  await scenario("http-api", async (ctx) => {
    // 기본 api(httpApi)가 경로·메서드·본문을 맞게 만들고, 답이 오지 않는 요청은 제한 시간 뒤 status 0으로 끝내는지
    const realFetch = window.fetch;
    const seen = [];
    try {
      window.fetch = async (url, init) => {
        seen.push([url, init.method, init.body || null, (init.headers || {})["Content-Type"] || null, !!init.signal]);
        return new Response(JSON.stringify({ job_id: "j9" }), { status: 202, headers: { "Content-Type": "application/json" } });
      };
      const api = OndeviceChat.httpApi("/ui/", 1000);
      eq(await api.ask("질문", "MEP-806B"), { ok: true, status: 202, data: { job_id: "j9" } }, "응답");
      await api.status();
      await api.job("a/b");
      await api.cancel("j9");
      await api.lock(true);
      await api.sync();
      eq(seen, [
        ["/ui/query", "POST", '{"question":"질문","equipment":"MEP-806B"}', "application/json", true],
        ["/ui/status", "GET", null, null, true],
        ["/ui/query/a%2Fb", "GET", null, null, true],
        ["/ui/query/j9/cancel", "POST", null, null, true],
        ["/ui/offline-lock", "POST", '{"locked":true}', "application/json", true],
        ["/ui/sync", "POST", null, null, true],
      ], "요청 모양");

      window.fetch = (url, init) => new Promise((resolve, reject) => {
        init.signal.addEventListener("abort", () => reject(init.signal.reason));
      });
      const stuck = await OndeviceChat.httpApi("/ui", 1000).status();
      eq(stuck, { ok: false, status: 0, data: {} }, "멈춘 요청은 제한 시간 뒤 실패로 끝난다");

      window.fetch = async () => new Response("<html>오류</html>", { status: 500 });
      eq(await OndeviceChat.httpApi("/ui", 1000).sync(), { ok: false, status: 500, data: {} }, "JSON이 아닌 본문");
      window.fetch = async () => { throw new TypeError("Failed to fetch"); };
      eq(await OndeviceChat.httpApi("/ui", 1000).sync(), { ok: false, status: 0, data: {} }, "연결 실패");
    } finally {
      window.fetch = realFetch;
    }
  });

  await scenario("sync-request", async (ctx) => {
    await started(ctx);
    $("#btn-sync").click();
    check($("#btn-sync").classList.contains("busy"), "누르자마자 돈다");
    await wait(20);
    eq(ctx.api.count("sync"), 1, "동기화 요청");
    check($("#btn-sync").classList.contains("busy"), "워커가 시작하기 전에도 돈다");
    ctx.advance(6000);
    await ctx.screen.refreshStatus();
    check(!$("#btn-sync").classList.contains("busy"), "시작하지 않고 시간이 지나면 멈춘다");
  });

  await scenario("sync-refused", async (ctx) => {
    await started(ctx);
    ctx.api.onSync = () => reply(409, { code: "SERVER_UNREACHABLE", message: "서버에 연결되지 않아 동기화할 수 없습니다." });
    $("#btn-sync").click();
    await wait(20);
    eq(toasts().pop(), ["서버에 연결되지 않아 동기화할 수 없습니다.", "toast warn"], "거절 까닭");
    check(!$("#btn-sync").classList.contains("busy"), "돌지 않는다");
  });

  // ------------------------------------------------------------ 터치 크기 (I-40)

  await scenario("touch-size", async (ctx) => {
    await started(ctx);
    await askAndFinish(ctx, "질문", [F.job_server_answer]);
    await askAndFinish(ctx, "질문", [F.job_ambiguous]);
    ctx.api.jobDefault = F.job_generating;
    $("#ask-input").value = "질문";
    $("#ask-form").requestSubmit();
    await wait(150);
    const measure = () => $$("button, input").filter(visible).map((el) => {
      const r = el.getBoundingClientRect();
      return [el.id || el.className || el.textContent, Math.round(r.width), Math.round(r.height)];
    });
    const small = (list) => list.filter(([, w, h]) => w < 48 || h < 48);
    const page = measure();
    check(page.length >= 12, "잰 요소 수 " + page.length);
    eq(small(page), [], "화면의 버튼·입력창 48px 이상");
    $(".src").click();
    eq(small(measure()), [], "원문 창 48px 이상");
    $("#sheet-close").click();
    ctx.screen.showDialog({ title: "t", text: "d", actions: [{ label: "취소" }, { label: "지우기", kind: "danger" }] });
    eq(small(measure()), [], "확인 창 48px 이상");
    ctx.screen.closeDialog();
  });

  // ------------------------------------------------------------ 대화 영역이 줄 때 맨 아래 유지 (ISS-187)

  // 이 시험(--dump-dom, 가상 시간)에서는 화면을 다시 그리지 않아 ResizeObserver 알림이 오지 않는다. 그래서 크기 감시가
  // 걸려 있는지만 보고, 알림 대신 처리 함수를 직접 부른다. 실제 키보드로 여는 경우는 test_virtual_keyboard_chat.py가 본다
  await scenario("keep-bottom-on-shrink", async (ctx) => {
    await started(ctx);
    check(ctx.screen.chatResize instanceof ResizeObserver, "대화 영역 크기를 지켜본다");
    for (let i = 0; i < 6; i++) await askAndFinish(ctx, "질문 " + i, [F.job_server_answer]);
    const chat = $("#chat");
    const gap = () => Math.round(chat.scrollHeight - chat.scrollTop - chat.clientHeight);
    const resize = (height) => {
      root.style.height = height;
      ctx.screen._keepBottomOnShrink();
    };
    const full = root.clientHeight;
    const tall = chat.clientHeight;
    try {
      check(chat.scrollHeight > tall + 300, "대화가 영역보다 길다 " + chat.scrollHeight + "/" + tall);
      eq(gap(), 0, "처음에는 맨 아래");
      for (const cut of [60, 140, 264]) resize((full - cut) + "px");   // 가상 키보드(264px)가 조금씩 올라오는 것처럼
      check(chat.clientHeight <= tall - 250, "대화 영역이 줄었다 " + tall + " → " + chat.clientHeight);
      eq(gap(), 0, "줄어든 뒤에도 맨 아래(마지막 답변이 보인다)");
      resize("");
      eq(gap(), 0, "다시 커져도 맨 아래");
      chat.scrollTop = 0;   // 위로 올려 예전 대화를 읽는 중
      resize((full - 264) + "px");
      eq(chat.scrollTop, 0, "위로 올려 읽던 중이면 줄어도 그 자리");
      resize("");
      chat.scrollTop = chat.scrollHeight - chat.clientHeight - 5;   // 손가락 스크롤이 맨 아래에서 몇 px 덜 간 경우
      eq(gap(), 5, "맨 아래에서 5px 위");
      resize((full - 264) + "px");
      eq(gap(), 0, "맨 아래에서 몇 px 안이면 맨 아래로 친다");
      ctx.screen.stop();
      eq(ctx.screen.chatResize, null, "멈추면 크기 감시도 끊는다");
    } finally {
      root.style.height = "";
    }
  });

  out.textContent = JSON.stringify(results);
})();
