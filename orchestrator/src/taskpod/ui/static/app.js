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
