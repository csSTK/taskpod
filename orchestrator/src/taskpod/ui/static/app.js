// What was typed into a long form is kept for this browser tab while it is sent (data-draft: the page
// that shows the form). Normally the answer drops it. When the session had ended, the login page
// comes instead: after the login the form opens again, filled in. After an error page it is filled in
// again when the person goes back to the form.
(function () {
  const KEY = "taskpod-draft";
  const user = document.body.dataset.user || "";
  const path = location.pathname;
  const read = () => { try { return JSON.parse(sessionStorage.getItem(KEY)); } catch (e) { return null; } };
  const write = (draft) => { try { sessionStorage.setItem(KEY, JSON.stringify(draft)); } catch (e) { /* full or blocked */ } };

  function restore(draft) {
    const form = [...document.querySelectorAll("form[data-draft]")].find((f) => f.getAttribute("action") === draft.action);
    if (!form) return;
    const left = draft.fields.slice();
    for (const el of form.elements) {
      if (!el.name || el.type === "hidden" || el.type === "file" || el.type === "submit") continue;
      const pick = el.type === "checkbox" || el.type === "radio";
      const i = left.findIndex(([name, value]) => name === el.name && (!pick || value === el.value));
      if (pick) el.checked = i >= 0;
      else if (i >= 0) el.value = left.splice(i, 1)[0][1];
      const box = el.closest("details");
      if (box && (pick ? el.checked : el.tagName !== "SELECT" && el.value !== "")) box.open = true;
    }
    const note = document.createElement("p");
    note.className = "notice";
    note.id = "draft-note";
    note.setAttribute("role", "status");
    note.textContent = "This was not sent. What you wrote is filled in again: check it and send it once more."
      + (form.querySelector("input[type=file]") ? " Attach screenshots again." : "");
    form.prepend(note);
  }

  const draft = read();
  if (draft && path !== "/login" && !path.startsWith("/login/") && path !== "/notice") {
    sessionStorage.removeItem(KEY);
    if (document.getElementById("error-page")) write({ ...draft, unsent: "error" });
    else if (draft.unsent && draft.user === user) {
      if (path === draft.page) restore(draft);
      else if (draft.unsent === "login") { write(draft); location.replace(draft.page); }
    }
  } else if (draft) {
    write({ ...draft, unsent: "login" });
  }

  window.addEventListener("submit", (e) => {
    const form = e.target;
    if (e.defaultPrevented || !form.dataset || !form.dataset.draft) return;
    const fields = [...new FormData(form)].filter(([name, value]) => typeof value === "string"
      && name !== "csrf_token" && name !== "form_key");
    write({ user, page: form.dataset.draft, action: form.getAttribute("action"), fields });
  });
})();

// One submit per click: the buttons of a form that is being sent are off until the answer comes, or
// for 15 seconds, in case it never does. The server also knows a form sent twice by its form_key;
// a page opened again with Back gets a new one.
(function () {
  const sent = new Map();  // form -> the buttons turned off
  function release(form) {
    (sent.get(form) || []).forEach((b) => { b.disabled = false; });
    sent.delete(form);
  }
  window.addEventListener("submit", (e) => {
    const form = e.target;
    if (e.defaultPrevented || form.method !== "post") return;
    if (sent.has(form)) { e.preventDefault(); return; }
    sent.set(form, []);
    setTimeout(() => {  // later: a button turned off now would not be sent with the form
      const buttons = [...form.elements].filter((b) => b.type === "submit" && !b.disabled);
      buttons.forEach((b) => { b.disabled = true; });
      sent.set(form, buttons);
    }, 0);
    setTimeout(() => release(form), 15000);
  });
  window.addEventListener("pagehide", () => { [...sent.keys()].forEach(release); });
  window.addEventListener("pageshow", (e) => {
    const nav = performance.getEntriesByType("navigation")[0];
    if (!e.persisted && !(nav && nav.type === "back_forward")) return;
    document.querySelectorAll("input[name=form_key]").forEach((input) => {
      const b = crypto.getRandomValues(new Uint8Array(16));
      input.value = [...b].map((x) => x.toString(16).padStart(2, "0")).join("");
    });
  });
})();

// Task page: the log as CI-style steps. The page streams every event over SSE
// (/api/tasks/{id}/events) and groups it here: "starting attempt N" opens an attempt,
// "TASKPOD_STEP <id> <title>" lines (runner and worker, BUILD_SPEC 10.6) open a step, and every
// other line belongs to the step before it.
(function () {
  const root = document.getElementById("steps");
  if (!root) return;
  const taskId = root.dataset.task;
  const live = root.dataset.live === "yes";
  const planned = JSON.parse(root.dataset.steps || "[]");
  const ended = JSON.parse(root.dataset.ended || "{}");  // attempt -> { reason, at }, as of page load
  const list = document.getElementById("step-list");
  const attemptsEl = document.getElementById("attempts");
  const attemptTitle = document.getElementById("attempt-title");
  const search = document.getElementById("log-search");
  const expandAll = document.getElementById("expand-all");
  // "stopped": failed for a soft reason (the agent handed over, work saved), shown as a warning.
  const TERMINAL = ["done", "failed", "stopped", "cancelled", "dismissed"];
  const STATUS_TEXT = { waiting: "Waiting for you to start it", queued: "Queued", starting: "Starting", running: "Running", pushing: "Opening PR",
    needs_input: "Needs your answers", done: "Done", failed: "Failed", stopped: "Stopped, work saved", cancelled: "Cancelled",
    dismissed: "Dismissed" };

  let taskStatus = root.dataset.status;
  const attempts = [];
  let shown = null;  // the attempt on screen; null follows the latest

  function icon(kind) {
    if (kind === "ended") {  // over, and the log does not say how
      const svg = icon("queued");
      svg.setAttribute("aria-label", "Ended");
      return svg;
    }
    const t = document.getElementById("icon-" + kind);
    return t ? t.content.firstElementChild.cloneNode(true) : document.createElement("span");
  }
  const clock = (iso) => iso.slice(11, 19);
  function duration(ms) {
    if (!(ms >= 0)) return "";
    const s = Math.round(ms / 1000);
    if (s < 60) return s + "s";
    const m = Math.floor(s / 60);
    return m < 60 ? m + "m " + (s % 60) + "s" : Math.floor(m / 60) + "h " + (m % 60) + "m";
  }

  function newStep(attempt, id, title, at) {
    const step = { id, title, at, end: null, status: "running", lines: 0, open: false, toggled: false };
    const li = document.createElement("li");
    li.className = "step";
    const head = document.createElement("button");
    head.type = "button";
    head.className = "step-head";
    head.setAttribute("aria-expanded", "false");
    const chevron = document.createElement("span");
    chevron.className = "chevron";
    chevron.setAttribute("aria-hidden", "true");
    const ic = document.createElement("span");
    ic.className = "step-icon";
    const name = document.createElement("span");
    name.className = "step-name";
    name.textContent = title;
    const time = document.createElement("span");
    time.className = "step-time";
    head.append(chevron, ic, name, time);
    const log = document.createElement("div");
    log.className = "step-log";
    log.hidden = true;
    li.append(head, log);
    head.addEventListener("click", () => { step.toggled = true; setOpen(step, !step.open); });
    Object.assign(step, { li, head, ic, time, log });
    attempt.steps.push(step);
    return step;
  }

  function setOpen(step, open) {
    step.open = open && step.lines > 0;
    step.log.hidden = !step.open;
    step.head.setAttribute("aria-expanded", String(step.open));
    step.li.classList.toggle("open", step.open);
    if (step.open) step.log.scrollTop = step.log.scrollHeight;
  }

  function current(attempt) { return attempt.steps[attempt.steps.length - 1]; }

  function newAttempt(n, at) {
    if (attempts.length) endAttempt(attempts[attempts.length - 1]);
    const attempt = { n, steps: [], status: "running", answered: false };
    attempts.push(attempt);
    newStep(attempt, "setup", "Set up sandbox", at);
    return attempt;
  }

  // Another attempt follows this one, so it is over, whatever its log says.
  function endAttempt(attempt) {
    const step = current(attempt);
    const info = ended[attempt.n] || {};
    const status = { ok: "done", needs_input: "needs_input", stopped: "stopped", cancelled: "cancelled" }[info.reason]
      || (info.reason ? "failed" : "ended");
    if (attempt.status === "running") attempt.status = status;
    if (step.status === "running") {
      step.status = status;
      step.end = info.at || step.lastAt || step.at;
    }
  }

  function addLine(step, e, text) {
    step.lines += 1;
    const row = document.createElement("div");
    row.className = "ln";
    const n = document.createElement("span");
    n.className = "n";
    n.textContent = step.lines;
    const t = document.createElement("span");
    t.className = "t";
    t.textContent = clock(e.at);
    const x = document.createElement("span");
    x.className = "x " + e.stage;
    x.textContent = text;
    row.append(n, t, x);
    if (e.id) row.id = "ev-" + e.id;
    const atBottom = step.log.scrollTop + step.log.clientHeight >= step.log.scrollHeight - 20;
    step.log.append(row);
    if (search.value) filterRow(row, search.value.toLowerCase());
    if (step.open && atBottom) step.log.scrollTop = step.log.scrollHeight;
    step.lastAt = e.at;
  }

  function onLine(e) {
    const started = e.stage === "orchestrator" && /^starting attempt (\d+)/.exec(e.line);
    if (started) { newAttempt(Number(started[1]), e.at); return; }
    let attempt = attempts[attempts.length - 1] || newAttempt(1, e.at);
    if (e.stage === "answers") {
      // Answers arrive after an attempt ended with questions; they belong to that attempt.
      endAttempt(attempt);
      attempt.answered = true;
      addLine(current(attempt), e, "Your answers were sent; the task runs again.");
      return;
    }
    if (e.stage === "revision") {
      // A revision request comes after a finished attempt; the next attempt carries it out.
      endAttempt(attempt);
      addLine(current(attempt), e, "Revision requested from the pull request's review; the task runs again.");
      return;
    }
    if (e.stage === "runner" && e.line.startsWith("TASKPOD_WAVEWORK ")) {
      // wavework progress (BUILD_SPEC 10.6): data for the wave view, not a log line. Its links
      // point at the log line it belongs to.
      waveAnchor(attempt, e);
      return;
    }
    const marker = /^TASKPOD_STEP (\S+) ?(.*)$/.exec(e.line);
    if (marker) {
      const prev = current(attempt);
      prev.status = "done";
      prev.end = e.at;
      newStep(attempt, marker[1], marker[2] || marker[1], e.at);
      return;
    }
    if (e.stage === "questions") {
      let count = "";
      try { count = JSON.parse(e.line).length + " "; } catch (err) { /* plain text */ }
      const step = current(attempt);
      step.status = "needs_input";
      step.end = e.at;
      attempt.status = "needs_input";
      addLine(step, e, "Planning stopped with " + count + "questions for you.");
      return;
    }
    const text = (e.stage === "runner" ? "" : "[" + e.stage + "] ") + e.line;
    addLine(current(attempt), e, text);
    if (e.stage === "orchestrator" && e.line.startsWith("paused: plan limit")) {
      // This attempt ended on the plan limit; the task resumes as the next attempt.
      const step = current(attempt);
      if (step.status === "running") { step.status = "failed"; step.end = e.at; }
      attempt.status = "failed";
      attempt.paused = true;
    }
  }

  // Wave view: each progress line's id maps to a row of the log. A sub-agent's line follows the
  // "tool: Agent <description>" row of its call; anything else maps to the row before it.
  const anchors = new Map();
  function waveAnchor(attempt, e) {
    const step = current(attempt);
    const rows = step.log.children;
    let row = rows[rows.length - 1] || null;
    try {
      const data = JSON.parse(e.line.slice("TASKPOD_WAVEWORK ".length));
      if (data.k === "agent" && data.desc) {
        for (let i = rows.length - 1; i >= Math.max(0, rows.length - 20); i--) {
          const text = rows[i].querySelector(".x").textContent;
          if (text.startsWith("tool: Agent " + data.desc) || text.startsWith("tool: Task " + data.desc)) { row = rows[i]; break; }
        }
      }
    } catch (err) { /* keep the previous row */ }
    anchors.set(String(e.id), { attempt, step, row });
  }
  const wavesEl = document.getElementById("waves");
  const waveOpen = new Map();  // waves you opened or closed yourself, kept across updates
  function setWaves(html) {
    if (!wavesEl) return;
    wavesEl.innerHTML = html;
    wavesEl.hidden = !html.trim();
    wavesEl.querySelectorAll("details[data-wave]").forEach((d) => {
      if (waveOpen.has(d.dataset.wave)) d.open = waveOpen.get(d.dataset.wave);
    });
    tickWaves();
  }
  function tickWaves() {
    if (!wavesEl) return;
    const now = Date.now();
    wavesEl.querySelectorAll("[data-since]").forEach((el) => { el.textContent = duration(now - Date.parse(el.dataset.since)); });
  }
  function reveal(id) {
    const a = anchors.get(id);
    if (!a) return false;
    shown = a.attempt === attempts[attempts.length - 1] ? null : a.attempt;
    render();
    a.step.toggled = true;
    setOpen(a.step, true);
    const target = a.row || a.step.head;
    target.scrollIntoView({ block: "center" });
    target.classList.add("hl");
    setTimeout(() => target.classList.remove("hl"), 2000);
    return true;
  }
  if (wavesEl) {
    wavesEl.addEventListener("click", (ev) => {
      const summary = ev.target.closest("summary");
      if (summary && summary.parentElement.dataset.wave) {
        waveOpen.set(summary.parentElement.dataset.wave, !summary.parentElement.open);
      }
      const link = ev.target.closest("a[data-ev]");
      if (link && reveal(link.dataset.ev)) ev.preventDefault();
    });
  }

  // The task's status decides how the latest attempt's open step ends.
  function applyStatus() {
    const attempt = attempts[attempts.length - 1];
    if (!attempt) return;
    const step = current(attempt);
    if (TERMINAL.includes(taskStatus)) {
      attempt.status = taskStatus;
      if (step.status === "running") {
        step.status = taskStatus;
        step.end = step.lastAt || step.at;
      }
    } else if (taskStatus === "needs_input") {
      attempt.status = "needs_input";
    }
  }

  function stepKind(step) {
    return { running: "running", done: "done", failed: "failed", stopped: "stopped", cancelled: "cancelled",
             dismissed: "dismissed", ended: "ended", needs_input: "needs_input" }[step.status] || "queued";
  }
  function setIcon(el, kind) {
    if (el.dataset.kind === kind) return;
    el.dataset.kind = kind;
    el.replaceChildren(icon(kind));
  }

  // The steps still to come, one row each, kept across renders.
  const futures = new Map();
  function futureStep(p, kind) {
    let row = futures.get(p.id);
    if (!row) {
      const li = document.createElement("li");
      li.className = "step future";
      const head = document.createElement("div");
      head.className = "step-head";
      const chevron = document.createElement("span");
      chevron.className = "chevron";
      const ic = document.createElement("span");
      ic.className = "step-icon";
      const name = document.createElement("span");
      name.className = "step-name";
      name.textContent = p.title;
      head.append(chevron, ic, name);
      li.append(head);
      row = { li, ic };
      futures.set(p.id, row);
    }
    setIcon(row.ic, kind);
    return row.li;
  }

  // Makes `items` the children of `parent` and leaves alone what is already in place: a row that is
  // taken out and put back loses its scroll position and the keyboard focus.
  function place(parent, items) {
    const keep = new Set(items);
    [...parent.children].forEach((el) => { if (!keep.has(el)) el.remove(); });
    items.forEach((el, i) => { if (parent.children[i] !== el) parent.insertBefore(el, parent.children[i] || null); });
  }

  function render() {
    applyStatus();
    const latest = attempts[attempts.length - 1];
    const attempt = shown || latest;
    if (!attempt) return;
    // Steps of the attempt, then (latest attempt, still going) the steps still to come.
    const items = attempt.steps.map((s) => s.li);
    const pending = attempt === latest && !TERMINAL.includes(taskStatus) && taskStatus !== "needs_input";
    const over = attempt === latest && ["failed", "stopped", "cancelled", "dismissed"].includes(taskStatus);
    if (pending || over) {
      const seen = new Set(attempt.steps.map((s) => s.id));
      planned.filter((p) => !seen.has(p.id)).forEach((p) => items.push(futureStep(p, over ? "skipped" : "queued")));
    }
    const arrived = attempt.steps.filter((s) => s.open && s.li.parentNode !== list);  // from another attempt
    place(list, items);
    arrived.forEach((s) => { s.log.scrollTop = s.log.scrollHeight; });
    const now = Date.now();
    attempt.steps.forEach((s, k) => {
      const kind = stepKind(s);
      setIcon(s.ic, kind);
      s.li.dataset.status = kind;
      s.head.disabled = s.lines === 0;
      const end = s.end || (attempt.steps[k + 1] && attempt.steps[k + 1].at);
      s.time.textContent = end ? duration(Date.parse(end) - Date.parse(s.at))
        : s.status === "running" ? duration(now - Date.parse(s.at)) : "";
      // Open the step that is running or that stopped the run, unless you chose otherwise.
      const open = s.lines > 0 && ["running", "failed", "needs_input"].includes(s.status);
      if (!s.toggled && open !== s.open) setOpen(s, open);
    });
    attemptTitle.textContent = root.dataset.pipeline + " · attempt " + attempt.n;
    expandAll.textContent = attempt.steps.some((s) => s.open) ? "Collapse all" : "Expand all";
    renderAttempts(attempt);
  }

  function renderAttempts(active) {
    place(attemptsEl, attempts.slice().reverse().map((a) => {
      if (!a.row) a.row = attemptRow(a);
      const { li, b, ic, note } = a.row;
      if (a === active) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current");
      setIcon(ic, { running: "running", done: "done", failed: "failed", stopped: "stopped", cancelled: "cancelled",
                    dismissed: "dismissed", ended: "ended", needs_input: "needs_input" }[a.status] || "running");
      const text = a.paused ? "plan limit" : a.status === "needs_input" ? (a.answered ? "answered" : "questions")
        : a.status === "ended" ? "Ended" : (STATUS_TEXT[a.status] || "");
      if (note.textContent !== text) note.textContent = text;
      return li;
    }));
  }
  function attemptRow(a) {
    const li = document.createElement("li");
    const b = document.createElement("button");
    b.type = "button";
    b.className = "attempt";
    const ic = document.createElement("span");
    ic.className = "step-icon";
    const label = document.createElement("span");
    label.textContent = "Attempt " + a.n;
    const note = document.createElement("span");
    note.className = "muted";
    b.append(ic, label, note);
    b.addEventListener("click", () => {
      shown = a === attempts[attempts.length - 1] ? null : a;
      render();
    });
    li.append(b);
    return { li, b, ic, note };
  }

  function filterRow(row, q) {
    row.hidden = !!q && !row.textContent.toLowerCase().includes(q);
  }
  search.addEventListener("input", () => {
    const q = search.value.toLowerCase();
    const attempt = shown || attempts[attempts.length - 1];
    if (!attempt) return;
    attempt.steps.forEach((s) => {
      let hits = 0;
      s.log.querySelectorAll(".ln").forEach((row) => { filterRow(row, q); hits += row.hidden ? 0 : 1; });
      if (q) { s.toggled = true; setOpen(s, hits > 0); }
    });
  });
  expandAll.addEventListener("click", () => {
    const attempt = shown || attempts[attempts.length - 1];
    if (!attempt) return;
    const open = !attempt.steps.some((s) => s.open);
    attempt.steps.forEach((s) => { s.toggled = true; setOpen(s, open); });
    expandAll.textContent = open ? "Collapse all" : "Expand all";
  });

  function updateHeader(status) {
    const badge = document.getElementById("task-status");
    if (!badge || badge.dataset.status === status) return;
    badge.dataset.status = status;
    badge.textContent = STATUS_TEXT[status] || status;
    badge.className = "s-text s-" + status;
    const head = document.getElementById("task-icon");
    if (head) {
      const kind = { done: "done", failed: "failed", stopped: "stopped", cancelled: "cancelled", dismissed: "dismissed",
                     needs_input: "needs_input", queued: "queued", waiting: "queued" }[status] || "running";
      const svg = icon(kind);
      svg.setAttribute("width", "26");
      svg.setAttribute("height", "26");
      head.className = "task-icon s-" + status;
      head.replaceChildren(svg);
    }
  }

  let pending = false;
  function schedule() {
    if (pending) return;
    pending = true;
    requestAnimationFrame(() => { pending = false; render(); });
  }

  // The page may be the answer to a form (a refused revision): never send that form again.
  function reload() {
    if (location.pathname === "/tasks/" + taskId) location.reload(); else location.replace("/tasks/" + taskId);
  }

  const streamNote = document.getElementById("stream-note");
  let lastId = 0, wait = 1000;
  function onStatus(msg) {
    const t = JSON.parse(msg.data);
    // Paused for the plan limit, or resumed: the header text and buttons are server-rendered.
    const badge = document.getElementById("task-status");
    if (live && badge && (t.status === "waiting") !== (badge.dataset.status === "waiting")) {
      reload();
      return;
    }
    taskStatus = t.display_status || t.status;
    updateHeader(taskStatus);
    schedule();
  }
  function connect() {
    const source = new EventSource("/api/tasks/" + taskId + "/events" + (lastId ? "?after=" + lastId : ""));
    source.addEventListener("open", () => { wait = 1000; streamNote.hidden = true; });
    source.addEventListener("line", (msg) => {
      const e = JSON.parse(msg.data);
      if (e.id <= lastId) return;
      lastId = e.id;
      onLine(e);
      schedule();
    });
    source.addEventListener("waves", (msg) => { setWaves(JSON.parse(msg.data).html); });
    source.addEventListener("status", onStatus);
    source.addEventListener("end", () => {
      source.close();
      // Summary, PR link and questions are server-rendered: reload once the run settles.
      if (live) reload();
    });
    // The browser reconnects after a broken connection, but gives up for good on any answer that is
    // not the stream: while Taskpod restarts, or once the session has ended.
    source.addEventListener("error", async () => {
      streamNote.textContent = "Connection lost. Trying again…";
      streamNote.hidden = false;
      if (source.readyState !== EventSource.CLOSED) return;
      let status = 0;
      try { status = (await fetch("/api/tasks/" + taskId, { credentials: "same-origin" })).status; } catch (e) { /* down */ }
      if (status === 401) {
        const link = document.createElement("a");
        link.href = "/login";
        link.textContent = "Log in";
        streamNote.replaceChildren("Your session ended, so this page no longer updates. ", link, " and open the task again.");
        return;
      }
      if (status === 403 || status === 404) {
        streamNote.textContent = "This page no longer updates. Reload it.";
        return;
      }
      setTimeout(connect, wait);
      wait = Math.min(wait * 2, 30000);
    });
  }
  connect();
  setInterval(() => { if (!TERMINAL.includes(taskStatus) && taskStatus !== "needs_input") { render(); tickWaves(); } }, 1000);
})();

// A merge that was asked for goes on after the run ended, so nothing streams: ask how far it is.
(function () {
  const card = document.querySelector("[data-merge-state]");
  const steps = document.getElementById("steps");
  if (!card || !steps || steps.dataset.live === "yes") return;  // a live run reloads the page itself
  const url = "/tasks/" + card.dataset.mergeTask;
  const timer = setInterval(async () => {
    let t;
    try {
      const resp = await fetch("/api" + url, { credentials: "same-origin" });
      if (resp.status === 401) { clearInterval(timer); location.href = "/login"; return; }
      if (!resp.ok) return;
      t = await resp.json();
    } catch (e) {
      return;
    }
    if (t.merge_state !== card.dataset.mergeState || t.display_status !== steps.dataset.status) {
      clearInterval(timer);
      if (location.pathname === url) location.reload(); else location.replace(url);
    } else if (t.merge_detail) {
      document.getElementById("merge-detail").textContent = t.merge_detail;
    }
  }, 5000);
})();

// Planning questions: one question at a time, then a review step. Without JS the form shows
// every question at once and still works.
(function () {
  const form = document.getElementById("answer-form");
  if (!form) return;
  const steps = Array.from(form.querySelectorAll(".question"));
  const review = form.querySelector(".q-review");
  const progress = form.querySelector(".q-progress");
  const label = form.querySelector(".q-step-label");
  const dots = Array.from(form.querySelectorAll(".q-dots span"));
  const back = form.querySelector(".q-back");
  const next = form.querySelector(".q-next");
  const submit = form.querySelector(".q-submit");
  const summary = form.querySelector(".q-summary");
  const accept = form.querySelector(".q-accept");
  let current = 0;

  // "Something else" needs your own answer; a chosen option makes the note optional.
  function syncNote(step) {
    const note = step.querySelector("textarea");
    const radios = step.querySelectorAll("input[type=radio]");
    if (!note || radios.length === 0) return;
    const other = step.querySelector("input[value=other]");
    note.required = !!(other && other.checked);
  }

  function valid(step) {
    syncNote(step);
    return Array.from(step.querySelectorAll("input, textarea")).every((el) => el.checkValidity());
  }

  function answerText(step) {
    const checked = step.querySelector("input[type=radio]:checked");
    const note = (step.querySelector("textarea") || {}).value || "";
    if (checked && checked.value !== "other") {
      const text = checked.closest(".option").querySelector(".option-label").firstChild.textContent.trim();
      return note.trim() ? text + " · " + note.trim() : text;
    }
    return note.trim();
  }

  function buildSummary() {
    summary.replaceChildren();
    steps.forEach((step, k) => {
      const li = document.createElement("li");
      const what = document.createElement("span");
      what.className = "what";
      const q = document.createElement("span");
      q.textContent = step.querySelector("legend").textContent.trim();
      const a = document.createElement("span");
      const text = answerText(step);
      a.textContent = text || "Not answered yet";
      if (!text || !valid(step)) a.className = "missing";
      what.append(q, a);
      const change = document.createElement("button");
      change.type = "button";
      change.className = "secondary";
      change.textContent = "Change";
      change.addEventListener("click", () => show(k));
      li.append(what, change);
      summary.append(li);
    });
  }

  function show(i) {
    current = i;
    const inReview = i >= steps.length;
    steps.forEach((step, k) => step.classList.toggle("current", k === i));
    review.hidden = !inReview;
    if (inReview) buildSummary();
    label.textContent = inReview ? "Review" : "Question " + (i + 1) + " of " + steps.length;
    dots.forEach((d, k) => d.classList.toggle("on", k <= i));
    back.hidden = i === 0;
    next.hidden = inReview;
    next.textContent = i === steps.length - 1 ? "Review answers" : "Next question";
    submit.hidden = !inReview;
    const focus = inReview ? review.querySelector("h3") : steps[i].querySelector("input, textarea");
    if (focus) focus.focus({ preventScroll: true });
  }

  function firstIncomplete() {
    const k = steps.findIndex((step) => !valid(step));
    return k < 0 ? steps.length : k;
  }

  steps.forEach((step) => step.addEventListener("change", () => syncNote(step)));
  next.addEventListener("click", () => {
    const step = steps[current];
    if (!valid(step)) {
      const bad = Array.from(step.querySelectorAll("input, textarea")).find((el) => !el.checkValidity());
      if (bad) bad.reportValidity();
      return;
    }
    show(current + 1);
  });
  back.addEventListener("click", () => show(Math.max(0, current - 1)));
  if (accept) accept.addEventListener("click", () => {
    steps.forEach((step) => {
      if (step.querySelector("input[type=radio]:checked")) return;
      const rec = step.querySelector("input[data-recommended]");
      if (rec) rec.checked = true;
      syncNote(step);
    });
    show(firstIncomplete());
  });
  // Hidden required fields can't show the browser's message: jump to the first incomplete one.
  form.addEventListener("submit", (e) => {
    const k = firstIncomplete();
    if (k < steps.length) { e.preventDefault(); show(k); next.click(); }
  });

  form.classList.add("wizard");
  progress.hidden = false;
  next.hidden = false;
  form.querySelector("h3").tabIndex = -1;
  show(0);
})();

// New-task form: the overlap warning and the "Start after" list follow the chosen repository and
// base branch. Without JS the warning lists every unfinished task and the server checks the choice.
(function () {
  const box = document.querySelector("[data-overlap][data-filter]");
  const form = box ? box.closest("form") : null;
  if (!form || !form.elements.repo || !form.elements.base_branch) return;
  const repo = form.elements.repo, base = form.elements.base_branch;
  function sync() {
    let shown = 0;
    box.querySelectorAll("li[data-repo]").forEach((li) => {
      li.hidden = !(li.dataset.repo === repo.value && li.dataset.base === base.value.trim());
      shown += li.hidden ? 0 : 1;
    });
    box.hidden = shown === 0;
    form.querySelectorAll("select[name=start_after] option[data-repo]").forEach((o) => {
      o.hidden = o.dataset.repo !== repo.value;
      if (o.hidden && o.selected) o.parentNode.value = "";
    });
  }
  repo.addEventListener("change", sync);
  base.addEventListener("input", sync);
  sync();
})();

// Base branch fields: suggest the repository's branches (GET /api/repos/{repo}/branches, cached
// by the server). Without JS, or when the Git host cannot be reached, the field is plain text and
// the server still checks the branch on submit.
(function () {
  document.querySelectorAll("input[data-branches]").forEach((input) => {
    const list = document.getElementById(input.dataset.branches);
    const repo = input.form && input.form.elements.repo;
    if (!list || !repo) return;
    const cache = {};
    function fill(names) {
      list.replaceChildren(...names.map((n) => { const o = document.createElement("option"); o.value = n; return o; }));
    }
    function load() {
      const name = repo.value;
      if (cache[name]) { fill(cache[name]); return; }
      fetch("/api/repos/" + name.split("/").map(encodeURIComponent).join("/") + "/branches", { credentials: "same-origin" })
        .then((r) => (r.ok ? r.json() : { branches: [] }))
        .then((data) => { cache[name] = data.branches || []; if (repo.value === name) fill(cache[name]); })
        .catch(() => {});
    }
    repo.addEventListener("change", load);
    load();
  });
})();

// Scoping chat screenshots (BUILD_SPEC 15.2): paste images into the message box, and shrink
// big ones in the browser so they fit the server's limits (long edge 1568 px, as Claude scales
// them anyway). Delegated on document: the chat page swaps its content while the agent answers.
(function () {
  const LONG_EDGE = 1568;
  const busy = new WeakSet();  // inputs still shrinking images

  function box(input) { return input.closest(".shots-input"); }

  // The page's CSP allows images from this server and data: URLs, not blob: URLs. So files are
  // decoded with createImageBitmap, which loads nothing, and previewed from a data: URL.
  const dataUrl = (file) => new Promise((resolve) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => resolve("");
    reader.readAsDataURL(file);
  });
  const blob = (canvas, type, q) => new Promise((resolve) => canvas.toBlob(resolve, type, q));

  async function shrink(file, maxBytes) {
    let img;
    try { img = await createImageBitmap(file); } catch (e) { return file; }  // the server says what is wrong
    const scale = Math.min(1, LONG_EDGE / Math.max(img.width, img.height));
    if (scale === 1 && file.size <= maxBytes) return file;
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(img.width * scale);
    canvas.height = Math.round(img.height * scale);
    canvas.getContext("2d").drawImage(img, 0, 0, canvas.width, canvas.height);
    const base = (file.name || "screenshot").replace(/\.[^.]*$/, "");
    let out = await blob(canvas, "image/png");
    if (out && out.size <= maxBytes) return new File([out], base + ".png", { type: "image/png" });
    for (const q of [0.88, 0.75, 0.6, 0.45]) {
      out = await blob(canvas, "image/jpeg", q);
      if (out && out.size <= maxBytes) return new File([out], base + ".jpg", { type: "image/jpeg" });
    }
    return out ? new File([out], base + ".jpg", { type: "image/jpeg" }) : file;
  }

  async function prepare(input, files) {
    const el = box(input);
    const maxFiles = Number(el.dataset.maxFiles);
    const preview = el.querySelector(".shots-preview");
    busy.add(input);
    preview.textContent = "Preparing screenshots…";
    const images = files.filter((f) => f.type.startsWith("image/")).slice(0, maxFiles);
    // The chat's screenshots together have a limit too.
    const maxBytes = Math.min(Number(el.dataset.maxBytes), Math.floor(Number(el.dataset.maxTotal) / (images.length || 1)));
    const ready = [];
    for (const f of images) ready.push(await shrink(f, maxBytes));
    const dt = new DataTransfer();
    ready.forEach((f) => dt.items.add(f));
    input.files = dt.files;
    const urls = await Promise.all(ready.map(dataUrl));
    preview.textContent = "";
    ready.forEach((f, i) => {
      const li = document.createElement("li");
      const img = document.createElement("img");
      img.src = urls[i];
      img.alt = "Screenshot to send: " + f.name;
      li.append(img, Math.round(f.size / 1000) + " KB");
      preview.append(li);
    });
    if (files.length > maxFiles) preview.append(Object.assign(document.createElement("li"),
      { textContent: "Only the first " + maxFiles + " are sent." }));
    busy.delete(input);
  }

  document.addEventListener("change", (e) => {
    const input = e.target;
    if (input.matches && input.matches(".shots-input input[type=file]")) {
      prepare(input, Array.from(input.files));
    }
  });

  document.addEventListener("paste", (e) => {
    const area = e.target.closest && e.target.closest("textarea[data-paste-shots]");
    if (!area) return;
    const input = area.form && area.form.querySelector(".shots-input input[type=file]");
    const pasted = Array.from((e.clipboardData && e.clipboardData.files) || []).filter((f) => f.type.startsWith("image/"));
    if (!input || input.disabled || !pasted.length) return;
    if (!(e.clipboardData.getData("text") || "").trim()) e.preventDefault();  // an image only, no text to paste
    const named = pasted.map((f, i) => new File([f], f.name && f.name !== "image.png" ? f.name
      : "pasted-" + (input.files.length + i + 1) + ".png", { type: f.type }));
    prepare(input, Array.from(input.files).concat(named));
  });

  document.addEventListener("submit", (e) => {
    const input = e.target.querySelector && e.target.querySelector(".shots-input input[type=file]");
    if (input && busy.has(input)) {
      e.preventDefault();
      box(input).querySelector(".shots-preview").textContent = "Still preparing the screenshots. Send again in a moment.";
    }
  });
})();

// Browser notifications (BUILD_SPEC 15.3): while a Taskpod page is open and the user turned them
// on in this browser, poll /api/me/notifications and show each new one. The newest id seen is kept
// in localStorage, shared by the open tabs; the first poll in a browser only records it.
(function () {
  if (document.body.dataset.notifyPoll !== "yes" || !("Notification" in window)) {
    const state = document.getElementById("browser-notify-state");
    if (state && !("Notification" in window)) state.textContent = "This browser does not support notifications.";
    return;
  }
  const ON = "taskpod-notify", SEEN = "taskpod-notify-seen", INTERVAL = 20000;
  const enabled = () => localStorage.getItem(ON) === "on" && Notification.permission === "granted";

  const state = document.getElementById("browser-notify-state");
  const toggle = document.getElementById("browser-notify-toggle");
  function render() {
    if (!state) return;
    toggle.hidden = false;
    if (Notification.permission === "denied") {
      state.textContent = "Blocked in this browser's site settings. Allow notifications for this site to turn them on.";
      toggle.hidden = true;
    } else if (enabled()) {
      state.textContent = "On in this browser.";
      toggle.textContent = "Turn off";
    } else {
      state.textContent = "Off in this browser.";
      toggle.textContent = "Turn on";
    }
  }
  if (toggle) {
    toggle.addEventListener("click", async () => {
      if (enabled()) {
        localStorage.removeItem(ON);
      } else if ((await Notification.requestPermission()) === "granted") {
        localStorage.setItem(ON, "on");
        poll();
      }
      render();
    });
    render();
  }

  async function poll() {
    if (!enabled()) return;
    const seen = localStorage.getItem(SEEN);
    const url = seen === null ? "/api/me/notifications" : "/api/me/notifications?after=" + encodeURIComponent(seen);
    let items;
    try {
      const resp = await fetch(url, { credentials: "same-origin", headers: { Accept: "application/json" } });
      if (!resp.ok) return;
      items = (await resp.json()).items;
    } catch (e) {
      return;
    }
    if (seen === null) {  // newest first: only remember where we are
      localStorage.setItem(SEEN, String(items.length ? items[0].id : 0));
      return;
    }
    for (const n of items) {
      if (Number(localStorage.getItem(SEEN)) >= n.id) continue;  // another tab showed it
      localStorage.setItem(SEEN, String(n.id));
      const shown = new Notification(n.text, { body: n.task.title + " (" + n.task.repo + ")", tag: "taskpod-" + n.id });
      shown.onclick = () => { window.focus(); location.href = n.task.url; };
    }
  }
  poll();
  setInterval(poll, INTERVAL);
})();

// Task templates (BUILD_SPEC 15): picking one fills the new-task form.
(function () {
  const pick = document.getElementById("template-pick");
  if (!pick) return;
  pick.addEventListener("change", () => {
    const o = pick.selectedOptions[0];
    if (!o || !o.value) return;
    const form = pick.form;
    form.elements.title.value = o.dataset.title;
    form.elements.prompt.value = o.dataset.prompt;
    if (o.dataset.repo && [...form.elements.repo.options].some((x) => x.value === o.dataset.repo)) {
      form.elements.repo.value = o.dataset.repo;
      form.elements.repo.dispatchEvent(new Event("change", { bubbles: true }));
    }
    if (o.dataset.base) form.elements.base_branch.value = o.dataset.base;
    const name = form.elements.template_name;
    if (name && !name.value) name.value = o.textContent.replace(/ \(shared\)$/, "");
  });
})();

// Enter in the template's name saves the template, not the task.
(function () {
  const name = document.querySelector("#save-template input[name=template_name]");
  if (name) name.addEventListener("keydown", (e) => {
    if (e.key !== "Enter" || e.isComposing) return;
    e.preventDefault();
    document.getElementById("save-template-button").click();
  });
})();

// Forms with data-confirm ask before they submit (inline handlers are blocked by the CSP).
document.addEventListener("submit", (e) => {
  const msg = e.target.dataset && e.target.dataset.confirm;
  if (msg && !window.confirm(msg)) e.preventDefault();
}, true);

// Admin page: remember whether "All tasks" is folded, across reloads and page changes.
(function () {
  const box = document.querySelector("details.all-tasks");
  if (!box) return;
  const KEY = "taskpod.admin.allTasksFolded";
  if (localStorage.getItem(KEY) === "yes") box.open = false;
  box.addEventListener("toggle", () => {
    if (box.open) localStorage.removeItem(KEY); else localStorage.setItem(KEY, "yes");
  });
})();

// Pages that refresh a part of themselves (Inbox, All tasks, the scoping chat).
(function () {
  // Not while tasks are picked, or the picks would be lost.
  const picked = (el) => el.id === "task-list" && el.querySelector('input[name="task_id"]:checked');
  document.addEventListener("htmx:beforeRequest", (e) => { if (picked(e.target)) e.preventDefault(); });
  let unsent = "";
  document.addEventListener("htmx:beforeSwap", (e) => {
    const el = e.detail.target;
    if (!e.detail.shouldSwap || !el.id) return;
    const fresh = new DOMParser().parseFromString(e.detail.serverResponse, "text/html").getElementById(el.id);
    // Nothing new: leave the page alone, so focus, selection and a click in progress survive.
    if (fresh && (picked(el) || fresh.innerHTML === el.innerHTML)) e.detail.shouldSwap = false;
    const message = el.querySelector("#scope-msg");
    unsent = message ? message.value : "";
  });
  // A message that could not be sent while the agent answers stays in the box.
  document.addEventListener("htmx:afterSwap", () => {
    const message = document.getElementById("scope-msg");
    if (message && unsent && !message.value) message.value = unsent;
  });
})();
