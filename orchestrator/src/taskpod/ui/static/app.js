// Live log for the task page: server-sent events from /api/tasks/{id}/events.
(function () {
  const log = document.getElementById("log");
  if (!log) return;
  const taskId = log.dataset.task;
  let lastId = 0;

  function append(e) {
    const row = document.createElement("div");
    const time = document.createElement("span");
    time.className = "stage";
    time.textContent = e.at.slice(11, 19) + " ";
    const text = document.createElement("span");
    text.className = e.stage;
    text.textContent = (e.stage === "runner" ? "" : "[" + e.stage + "] ") + e.line;
    row.append(time, text);
    const atBottom = log.scrollTop + log.clientHeight >= log.scrollHeight - 20;
    log.append(row);
    if (atBottom) log.scrollTop = log.scrollHeight;
  }

  const source = new EventSource("/api/tasks/" + taskId + "/events");
  source.addEventListener("line", (msg) => { const e = JSON.parse(msg.data); lastId = e.id; append(e); });
  source.addEventListener("status", (msg) => {
    const t = JSON.parse(msg.data);
    const badge = document.getElementById("task-status");
    if (badge && badge.textContent !== t.status && log.dataset.live === "yes") {
      badge.textContent = t.status;
      badge.className = "status s-" + t.status;
    }
  });
  source.addEventListener("end", () => {
    source.close();
    // The page shows the final state (summary, PR link, questions) after a reload.
    if (log.dataset.live === "yes") window.location.reload();
  });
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
