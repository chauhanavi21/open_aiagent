"""Static web UI assets. Served same-origin with a strict CSP."""

INDEX_HTML = """<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AgentForge</title>
<style>
* { box-sizing: border-box; }
body {
  font: 15px/1.55 -apple-system, "Segoe UI", system-ui, sans-serif;
  max-width: 780px; margin: 2rem auto; padding: 0 1rem; color: #1f2328;
}
h1 { font-size: 1.6rem; margin: 0; }
h2 { font-size: 1.1rem; margin: 0; }
input, textarea, button {
  font: inherit; padding: .55rem .7rem; border: 1px solid #cbd5e1; border-radius: 6px;
}
input, textarea { display: block; width: 100%; margin: .25rem 0 .75rem; }
button { min-height: 44px; background: #15569a; color: #fff; border: 0; cursor: pointer; }
button:disabled { opacity: .65; cursor: wait; }
:focus-visible { outline: 2px solid #15569a; outline-offset: 3px; }
.muted { color: #57606a; font-size: .88rem; }
.actions { display: flex; gap: .5rem; flex-wrap: wrap; }
.timeline { margin: .8rem 0 1.2rem; padding: 0; list-style: none; }
.task {
  margin: 0 0 .55rem; padding: .65rem .85rem; border: 1px solid #dbe3eb;
  border-inline-start: 3px solid #a9b5c2; border-radius: 6px;
  transition: border-color .15s ease;
}
.task[data-state="running"] { border-inline-start-color: #2563a7; }
.task[data-state="ready"] { border-inline-start-color: #23704a; }
.task[data-state="failed"] { border-inline-start-color: #a33230; }
.role { display: flex; align-items: baseline; justify-content: space-between; gap: .5rem; }
.task-status { background: #edf1f6; color: #344258; border-radius: 5px; padding: .1rem .45rem; font-size: .83rem; }
[data-state="running"] .task-status { background: #eaf2ff; color: #194d89; }
[data-state="ready"] .task-status { background: #e6f4ec; color: #205c3d; }
[data-state="failed"] .task-status { background: #faedeb; color: #8c2927; }
.task p { margin: .15rem 0; }
summary { cursor: pointer; }
details { margin-top: .4rem; }
pre {
  margin: .5rem 0; padding: .8rem; background: #f7f8fa; border: 1px solid #dbe3eb;
  border-radius: 6px; white-space: pre-wrap; overflow-wrap: anywhere; max-height: 26rem; overflow: auto;
}
code, .provider { overflow-wrap: anywhere; }
@media (prefers-reduced-motion: reduce) { .task { transition: none; } }
</style>
</head><body>
<main>
  <h1>AgentForge</h1>
  <p class="muted">Local only. Your token stays in this page's memory and is never stored.</p>
  <label>API token<input id="token" type="password" autocomplete="off"></label>
  <label>Goal or company mission<textarea id="text" rows="3" maxlength="2000"></textarea></label>
  <div class="actions">
    <button id="agent" type="button">Run agent</button>
    <button id="company" type="button">Run company</button>
  </div>
  <p id="status" role="status">Ready.</p>
  <section id="run" aria-labelledby="run-heading" hidden>
    <h2 id="run-heading">Company run</h2>
    <p class="muted">Output folder <code id="folder"></code></p>
    <ol id="timeline" class="timeline"></ol>
  </section>
  <pre id="out" hidden></pre>
</main>
<script src="/app.js"></script>
</body></html>
"""

APP_JS = r"""
const agentButton = document.getElementById("agent");
const companyButton = document.getElementById("company");
const statusText = document.getElementById("status");
const runPanel = document.getElementById("run");
const timeline = document.getElementById("timeline");
const out = document.getElementById("out");

async function post(path, payload) {
  const response = await fetch(path, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "Authorization": "Bearer " + document.getElementById("token").value,
    },
    body: JSON.stringify(payload),
  });
  if (!response.ok) {
    const { error } = await response.json();
    throw new Error(error || "Request failed.");
  }
  return response;
}

function element(tag, text, className = "") {
  const node = document.createElement(tag);
  node.textContent = text;
  node.className = className;
  return node;
}

function createRole({ title, document: draft }) {
  const item = element("li", "", "task");
  const heading = element("div", "", "role");
  const badge = element("span", "Queued", "task-status");
  const provider = element("p", "", "muted provider");
  provider.hidden = true;
  item.dataset.state = "queued";
  heading.append(element("strong", title), badge);
  item.append(heading, element("p", draft, "muted"), provider);
  timeline.append(item);
  return { item, badge, provider, previousProviders: [] };
}

function setRoleState(role, state, label) {
  role.item.dataset.state = state;
  role.badge.textContent = label;
}

function showProvider(role, brain) {
  role.provider.hidden = false;
  const providers = [...role.previousProviders, brain].join(" → ");
  role.provider.textContent = providers + (role.previousProviders.length ? " · fallback" : "");
}

function showDocument(role, file, output) {
  const details = document.createElement("details");
  details.append(element("summary", "Read document"), element("code", file), element("pre", output));
  role.item.append(details);
}

async function readEvents(response, onEvent) {
  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) throw new Error("Connection ended before the final report.");
      buffer += decoder.decode(value, { stream: true });
      let end;
      while ((end = buffer.indexOf("\n\n")) !== -1) {
        const [event, data] = buffer.slice(0, end).split("\n");
        buffer = buffer.slice(end + 2);
        if (event.startsWith("event: ") && data?.startsWith("data: ")) {
          if (onEvent(event.slice(7), JSON.parse(data.slice(6)))) return;
        }
      }
    }
  } finally {
    reader.releaseLock();
  }
}

async function runAgent(goal) {
  statusText.textContent = "Agent running…";
  const response = await post("/agent", { goal });
  const result = await response.json();
  out.textContent = result.answer + (result.brain
    ? "\n\n[brain: " + result.brain + (result.degraded ? ", fallback" : "") + "]"
    : "");
  out.hidden = false;
  statusText.textContent = "Agent finished.";
}

async function runCompany(mission) {
  statusText.textContent = "Starting company run…";
  const response = await post("/company/stream", { mission });
  const roles = new Map();
  let folder;
  let finished = 0;

  function onEvent(event, data) {
    if (event === "run_started") {
      folder = data.folder;
      document.getElementById("folder").textContent = folder;
      for (const task of data.tasks) roles.set(task.task, createRole(task));
      runPanel.hidden = false;
      statusText.textContent = "Company run started.";
      return false;
    }
    if (event === "run_completed") {
      out.textContent = data.report;
      out.hidden = false;
      statusText.textContent = data.failed_tasks.length
        ? "Run finished with " + data.failed_tasks.length + " failed roles."
        : "Company report ready.";
      return true;
    }
    if (event === "run_failed") {
      statusText.textContent = data.error;
      for (const role of roles.values()) {
        if (["queued", "running"].includes(role.item.dataset.state)) setRoleState(role, "stopped", "Stopped");
      }
      return true;
    }

    const role = roles.get(data.task);
    if (!role) return false;
    if (event === "task_started") {
      setRoleState(role, "running", "Running");
      showProvider(role, data.brain);
    } else if (event === "provider_fallback") {
      role.previousProviders.push(data.previous);
      showProvider(role, data.brain);
    } else if (event === "task_completed" || event === "task_failed") {
      if (event === "task_completed") {
        setRoleState(role, "ready", "Ready");
        showDocument(role, data.file, data.output);
      } else {
        setRoleState(role, "failed", "Failed");
        role.item.append(element("p", data.error));
      }
      finished += 1;
      statusText.textContent = finished + " of " + roles.size + " roles finished.";
    }
    return false;
  }

  try {
    await readEvents(response, onEvent);
  } catch (error) {
    if (!folder) throw error;
    statusText.textContent = "Connection ended. Check the output folder for the final report.";
  }
}

async function start(run) {
  agentButton.disabled = true;
  companyButton.disabled = true;
  runPanel.hidden = true;
  timeline.replaceChildren();
  out.hidden = true;
  out.textContent = "";
  try {
    await run(document.getElementById("text").value);
  } catch (error) {
    statusText.textContent = "Error: " + error.message;
  } finally {
    agentButton.disabled = false;
    companyButton.disabled = false;
  }
}

agentButton.onclick = () => start(runAgent);
companyButton.onclick = () => start(runCompany);
"""
