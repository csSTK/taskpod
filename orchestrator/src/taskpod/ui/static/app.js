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
    const attempt = { n, steps: [], status: "running", answered: false };
    attempts.push(attempt);
    newStep(attempt, "setup", "Set up sandbox", at);
    return attempt;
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
      attempt.answered = true;
      addLine(current(attempt), e, "Your answers were sent; the task runs again.");
      return;
    }
    if (e.stage === "revision") {
      // A revision request comes after a finished attempt; the next attempt carries it out.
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
             needs_input: "needs_input" }[step.status] || "queued";
  }

  function render() {
    applyStatus();
    const latest = attempts[attempts.length - 1];
    const attempt = shown || latest;
    if (!attempt) return;
    // Steps of the attempt, then (latest attempt, still going) the steps still to come.
    const items = attempt.steps.map((s) => s.li);
    const pending = attempt === latest && !TERMINAL.includes(taskStatus) && taskStatus !== "needs_input";
    const ended = attempt === latest && ["failed", "stopped", "cancelled"].includes(taskStatus);
    if (pending || ended) {
      const seen = new Set(attempt.steps.map((s) => s.id));
      planned.filter((p) => !seen.has(p.id)).forEach((p) => {
        const li = document.createElement("li");
        li.className = "step future";
        const head = document.createElement("div");
        head.className = "step-head";
        const chevron = document.createElement("span");
        chevron.className = "chevron";
        const ic = document.createElement("span");
        ic.className = "step-icon";
        ic.append(icon(ended ? "skipped" : "queued"));
        const name = document.createElement("span");
        name.className = "step-name";
        name.textContent = p.title;
        head.append(chevron, ic, name);
        li.append(head);
        items.push(li);
      });
    }
    list.replaceChildren(...items);
    const now = Date.now();
    attempt.steps.forEach((s, k) => {
      const kind = stepKind(s);
      s.ic.replaceChildren(icon(kind));
      s.li.dataset.status = kind;
      s.head.disabled = s.lines === 0;
      const end = s.end || (attempt.steps[k + 1] && attempt.steps[k + 1].at);
      s.time.textContent = end ? duration(Date.parse(end) - Date.parse(s.at))
        : s.status === "running" ? duration(now - Date.parse(s.at)) : "";
      // Open the step that is running or that stopped the run, unless you chose otherwise.
      if (!s.toggled) setOpen(s, ["running", "failed", "needs_input"].includes(s.status));
    });
    attemptTitle.textContent = root.dataset.pipeline + " · attempt " + attempt.n;
    expandAll.textContent = attempt.steps.some((s) => s.open) ? "Collapse all" : "Expand all";
    renderAttempts(attempt);
  }

  function renderAttempts(active) {
    attemptsEl.replaceChildren(...attempts.slice().reverse().map((a) => {
      const li = document.createElement("li");
      const b = document.createElement("button");
      b.type = "button";
      b.className = "attempt";
      if (a === active) b.setAttribute("aria-current", "true");
      const kind = { running: "running", done: "done", failed: "failed", stopped: "stopped", cancelled: "cancelled",
                     needs_input: "needs_input" }[a.status] || "running";
      const label = document.createElement("span");
      label.textContent = "Attempt " + a.n;
      const note = document.createElement("span");
      note.className = "muted";
      note.textContent = a.paused ? "plan limit" : a.status === "needs_input" ? (a.answered ? "answered" : "questions") : (STATUS_TEXT[a.status] || "");
      b.append(icon(kind), label, note);
      b.addEventListener("click", () => {
        shown = a === attempts[attempts.length - 1] ? null : a;
        render();
      });
      li.append(b);
      return li;
    }));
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
      const kind = { done: "done", failed: "failed", stopped: "stopped", cancelled: "cancelled", needs_input: "needs_input",
                     queued: "queued", waiting: "queued" }[status] || "running";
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

  const source = new EventSource("/api/tasks/" + taskId + "/events");
  source.addEventListener("line", (msg) => { onLine(JSON.parse(msg.data)); schedule(); });
  source.addEventListener("waves", (msg) => { setWaves(JSON.parse(msg.data).html); });
  source.addEventListener("status", (msg) => {
    const t = JSON.parse(msg.data);
    // Paused for the plan limit, or resumed: the header text and buttons are server-rendered.
    const badge = document.getElementById("task-status");
    if (live && badge && (t.status === "waiting") !== (badge.dataset.status === "waiting")) {
      window.location.reload();
      return;
    }
    taskStatus = t.display_status || t.status;
    updateHeader(taskStatus);
    schedule();
  });
  source.addEventListener("end", () => {
    source.close();
    // Summary, PR link and questions are server-rendered: reload once the run settles.
    if (live) window.location.reload();
  });
  setInterval(() => { if (!TERMINAL.includes(taskStatus) && taskStatus !== "needs_input") { render(); tickWaves(); } }, 1000);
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

  function load(file) {
    return new Promise((resolve, reject) => {
      const img = new Image();
      const url = URL.createObjectURL(file);
      img.onload = () => { URL.revokeObjectURL(url); resolve(img); };
      img.onerror = () => { URL.revokeObjectURL(url); reject(new Error("not an image")); };
      img.src = url;
    });
  }
  const blob = (canvas, type, q) => new Promise((resolve) => canvas.toBlob(resolve, type, q));

  async function shrink(file, maxBytes) {
    let img;
    try { img = await load(file); } catch (e) { return file; }  // the server says what is wrong
    const scale = Math.min(1, LONG_EDGE / Math.max(img.naturalWidth, img.naturalHeight));
    if (scale === 1 && file.size <= maxBytes) return file;
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(img.naturalWidth * scale);
    canvas.height = Math.round(img.naturalHeight * scale);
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
    const maxFiles = Number(el.dataset.maxFiles), maxBytes = Number(el.dataset.maxBytes);
    const preview = el.querySelector(".shots-preview");
    busy.add(input);
    preview.textContent = "Preparing screenshots…";
    const images = files.filter((f) => f.type.startsWith("image/")).slice(0, maxFiles);
    const ready = [];
    for (const f of images) ready.push(await shrink(f, maxBytes));
    const dt = new DataTransfer();
    ready.forEach((f) => dt.items.add(f));
    input.files = dt.files;
    preview.textContent = "";
    ready.forEach((f) => {
      const li = document.createElement("li");
      const img = document.createElement("img");
      img.src = URL.createObjectURL(f);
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

// The list of failed tasks refreshes itself; not while tasks are picked, or the picks would be lost.
document.addEventListener("htmx:beforeRequest", (e) => {
  if (e.target.id === "task-list" && e.target.querySelector('input[name="task_id"]:checked')) e.preventDefault();
});
