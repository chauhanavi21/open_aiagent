"""Saved runs in the browser, using the company timeline's role cards."""

SAVED_RUNS_HTML = """
  <section id="saved-runs" aria-labelledby="saved-heading" hidden>
    <div class="saved-heading">
      <h2 id="saved-heading">Run history</h2>
      <button id="refresh-runs" type="button" class="secondary">Refresh</button>
    </div>
    <p id="saved-status" class="muted" role="status"></p>
    <ul id="saved-list" class="saved-list"></ul>
    <button id="older-runs" type="button" class="secondary" hidden>Show older runs</button>
  </section>
"""

SAVED_RUNS_CSS = """
#saved-runs { margin-top: 1.5rem; }
.saved-heading { display: flex; align-items: center; justify-content: space-between; gap: .5rem; }
button.secondary { background: #f0f5fa; color: #194d89; border: 1px solid #cbd5e1; }
.saved-list { list-style: none; margin: .65rem 0; padding: 0; display: grid; gap: .45rem; }
.saved-list button {
  width: 100%; display: grid; grid-template-columns: minmax(0, 1fr) auto;
  column-gap: .6rem; text-align: left; color: inherit; background: #f7f8fa; border: 1px solid #dbe3eb;
}
.saved-list button[aria-current="true"] { background: #eaf2ff; border-color: #2563a7; }
.saved-list button .mission { grid-column: 1 / -1; }
.saved-list button strong, .mission { overflow-wrap: anywhere; }
.task[data-state="interrupted"] { border-inline-start-color: #986019; }
[data-state="interrupted"] .task-status { background: #fff3de; color: #74470b; }
"""

SAVED_RUNS_JS = r"""
const savedRuns = (() => {
  const tokenInput = document.getElementById("token");
  const historyPanel = document.getElementById("saved-runs");
  const historyList = document.getElementById("saved-list");
  const historyStatus = document.getElementById("saved-status");
  const moreButton = document.getElementById("older-runs");
  const refreshButton = document.getElementById("refresh-runs");
  const stateText = {
    queued: "Queued", running: "Running", completed: "Ready", failed: "Failed",
    interrupted: "Interrupted", skipped: "Not started",
  };
  const active = new Set(["queued", "running"]);
  const dateFormatter = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
  let tokenRevision = 0;
  let historyRequest = 0;
  let tokenTimer;
  let pollTimer;
  let selected;
  let offset = 0;
  let lastStart;

  async function read(path) {
    return (await apiRequest(path)).json();
  }

  function historyRunId() {
    return /^#run=([0-9a-f]{32})$/.exec(location.hash)?.[1];
  }

  function setHistoryState(button, state) {
    button.dataset.state = state === "completed" ? "ready" : state;
    button.querySelector(".task-status").textContent = stateText[state];
  }

  function setCurrentButton() {
    for (const button of historyList.querySelectorAll("button")) {
      if (button.dataset.run === selected?.id) {
        button.setAttribute("aria-current", "true");
        if (selected.status) setHistoryState(button, selected.status);
      } else {
        button.removeAttribute("aria-current");
      }
    }
  }

  async function loadHistory(page = 0) {
    const request = ++historyRequest;
    moreButton.disabled = true;
    refreshButton.disabled = true;
    try {
      const { runs, more } = await read("/company/runs?offset=" + page);
      if (request !== historyRequest) return;
      if (page === 0) historyList.replaceChildren();
      const shown = new Set(Array.from(historyList.querySelectorAll("button"), (button) => button.dataset.run));
      for (const run of runs) {
        if (shown.has(run.id)) continue;
        const item = element("li", "");
        const button = element("button", "");
        button.type = "button";
        button.dataset.run = run.id;
        const timestamp = dateFormatter.format(run.created_at * 1000);
        button.append(element("strong", run.name), element("span", "", "task-status"),
          element("span", run.mission, "muted mission"), element("span", timestamp + " · " + run.id.slice(0, 8), "muted mission"));
        setHistoryState(button, run.status);
        button.addEventListener("click", () => openRun(run.id));
        item.append(button);
        historyList.append(item);
      }
      offset = page + runs.length;
      moreButton.hidden = !more;
      historyStatus.textContent = historyList.children.length ? "" : "No saved company runs yet.";
      setCurrentButton();
    } catch (error) {
      if (request === historyRequest) historyStatus.textContent = error.message;
    } finally {
      if (request === historyRequest) {
        moreButton.disabled = false;
        refreshButton.disabled = false;
      }
    }
  }

  function documentPanel(view, key, label, path) {
    const details = document.createElement("details");
    const preview = element("pre", "");
    preview.hidden = true;
    const message = element("p", "", "muted");
    message.setAttribute("role", "status");
    details.append(element("summary", label), element("code", path), message, preview);
    let loaded = false;
    let fetching = false;
    details.addEventListener("toggle", async () => {
      if (!details.open || loaded || fetching || selected !== view) return;
      fetching = true;
      message.textContent = "Loading document…";
      try {
        const doc = await read(`/company/runs/${view.id}/documents/${key}`);
        if (selected !== view) return;
        preview.textContent = doc.content;
        preview.hidden = false;
        message.textContent = "";
        loaded = true;
      } catch (error) {
        message.textContent = error.message + " Close and reopen to retry.";
      } finally {
        fetching = false;
      }
    });
    return details;
  }

  function renderRun(run, view) {
    const heading = document.getElementById("run-heading");
    const progress = document.getElementById("run-status");
    heading.textContent = run.name;
    document.getElementById("folder").textContent = run.folder || "Pending";
    const count = run.tasks.filter((task) => task.status === "completed").length;
    const text = `${stateText[run.status]}. ${count} of ${run.tasks.length} roles ready.`;
    if (progress.textContent !== text) progress.textContent = text;
    view.status = run.status;
    const button = historyList.querySelector('[aria-current="true"]');
    if (button) setHistoryState(button, run.status);
    for (const task of run.tasks) {
      let role = view.roles.get(task.key);
      if (!role) {
        role = createRole(task);
        view.roles.set(task.key, role);
      }
      setRoleState(role, task.status === "completed" ? "ready" : task.status, stateText[task.status]);
      role.provider.hidden = !task.brain;
      role.provider.textContent = (task.brain || "") + (task.degraded ? " · fallback" : "");
      if (task.file && !role.document) {
        role.document = documentPanel(view, task.key, "Read document", task.file);
        role.item.append(role.document);
      }
    }
    if (run.report_file && !view.report) {
      view.report = documentPanel(view, "report", "Read company report", run.report_file);
      document.getElementById("run-report").append(view.report);
    }
  }

  async function poll(view) {
    try {
      const run = await read(`/company/runs/${view.id}`);
      if (selected !== view) return;
      if (view.revision !== run.revision) {
        renderRun(run, view);
        view.revision = run.revision;
      }
      if (active.has(run.status)) pollTimer = setTimeout(() => poll(view), document.hidden ? 2500 : 650);
    } catch (error) {
      if (selected !== view) return;
      document.getElementById("run-status").textContent = error.message;
      view.revision = -1;
      if (!error.status || error.status >= 500) pollTimer = setTimeout(() => poll(view), 1500);
    }
  }

  function clearRun() {
    clearTimeout(pollTimer);
    selected = undefined;
    runPanel.hidden = true;
    timeline.replaceChildren();
    document.getElementById("run-report").replaceChildren();
  }

  function openRun(id) {
    clearRun();
    const view = { id, revision: -1, roles: new Map() };
    selected = view;
    setCurrentButton();
    if (historyRunId() !== id) window.history.replaceState(null, "", "#run=" + id);
    document.getElementById("run-heading").textContent = "Company run";
    document.getElementById("folder").textContent = "";
    document.getElementById("run-status").textContent = "Loading run…";
    runPanel.hidden = false;
    return poll(view);
  }

  function connect() {
    tokenRevision += 1;
    historyRequest += 1;
    lastStart = undefined;
    clearTimeout(tokenTimer);
    clearRun();
    historyList.replaceChildren();
    historyPanel.hidden = !tokenInput.value;
    moreButton.hidden = true;
    const remembered = historyRunId();
    statusText.textContent = "Ready.";
    if (!tokenInput.value) {
      if (remembered) statusText.textContent = "Enter the API token to reopen the saved run.";
      return;
    }
    historyStatus.textContent = "Loading saved runs…";
    tokenTimer = setTimeout(() => {
      if (remembered) void openRun(remembered);
      void loadHistory();
    }, 220);
  }

  tokenInput.addEventListener("input", connect);
  refreshButton.addEventListener("click", () => loadHistory());
  moreButton.addEventListener("click", () => loadHistory(offset));
  connect();

  return async function submit(mission) {
    const revision = tokenRevision;
    clearTimeout(tokenTimer);
    statusText.textContent = "Starting company run…";
    const name = document.getElementById("run-name").value.trim();
    const payload = { mission, name };
    const signature = JSON.stringify(payload);
    if (!lastStart || signature !== lastStart.signature) lastStart = { signature, key: crypto.randomUUID() };
    try {
      const response = await apiRequest("/company/runs", payload, lastStart.key);
      const { id } = await response.json();
      if (revision !== tokenRevision) return;
      lastStart = undefined;
      statusText.textContent = "Company run accepted.";
      void openRun(id);
    } finally {
      if (revision === tokenRevision && tokenInput.value) void loadHistory();
    }
  };
})();
"""
