"""Static web UI assets. Served same-origin with a strict CSP."""

from .saved_runs_ui import SAVED_RUNS_CSS, SAVED_RUNS_HTML, SAVED_RUNS_JS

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
""" + SAVED_RUNS_CSS + """
</style>
</head><body>
<main>
  <h1>AgentForge</h1>
  <p class="muted">Local only. Your token stays in this page's memory and is never stored.</p>
  <label>API token<input id="token" type="password" autocomplete="off"></label>
  <label>Goal or company mission<textarea id="text" rows="3" maxlength="2000"></textarea></label>
  <label>Company run name (optional)<input id="run-name" maxlength="120"></label>
  <div class="actions">
    <button id="agent" type="button">Run agent</button>
    <button id="company" type="button">Run company</button>
  </div>
  <p id="status" role="status">Ready.</p>
  <pre id="out" hidden></pre>
  <section id="run" aria-labelledby="run-heading" hidden>
    <h2 id="run-heading">Company run</h2>
    <p id="run-status" role="status"></p>
    <p class="muted">Output folder <code id="folder"></code></p>
    <ol id="timeline" class="timeline"></ol>
    <div id="run-report"></div>
  </section>
""" + SAVED_RUNS_HTML + """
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

async function apiRequest(path, payload, key) {
  const headers = { "Authorization": "Bearer " + document.getElementById("token").value };
  const options = { headers };
  if (payload !== undefined) {
    headers["Content-Type"] = "application/json";
    options.method = "POST";
    options.body = JSON.stringify(payload);
  }
  if (key) headers["Idempotency-Key"] = key;
  const response = await fetch(path, options);
  if (!response.ok) {
    const { error } = await response.json().catch(() => ({}));
    const message = response.status === 401 ? "Enter a valid API token." : error || "Request failed.";
    throw Object.assign(new Error(message), { status: response.status });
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
  return { item, badge, provider };
}

function setRoleState(role, state, label) {
  role.item.dataset.state = state;
  role.badge.textContent = label;
}

async function runAgent(goal) {
  statusText.textContent = "Agent running…";
  const response = await apiRequest("/agent", { goal });
  const result = await response.json();
  out.textContent = result.answer + (result.brain
    ? "\n\n[brain: " + result.brain + (result.degraded ? ", fallback" : "") + "]"
    : "");
  out.hidden = false;
  statusText.textContent = "Agent finished.";
}

async function start(run) {
  agentButton.disabled = true;
  companyButton.disabled = true;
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
""" + SAVED_RUNS_JS + r"""
companyButton.onclick = () => start(savedRuns);
"""
