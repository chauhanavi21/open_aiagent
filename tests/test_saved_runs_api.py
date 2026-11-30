import json
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager

from agentforge.agent import build_runtime
from agentforge.brains import Action, BrainError
from agentforge.config import Config
from agentforge.server import make_server


TOKEN = "t" * 32


@contextmanager
def running_server(config, brains=None):
    runtime = build_runtime(config)
    if brains is not None:
        runtime.agent.brains = brains
    server = make_server(runtime, TOKEN)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield runtime, f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def request(base, path, body=None, *, token=TOKEN, key=None):
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    if key is not None:
        headers["Idempotency-Key"] = key
    req = urllib.request.Request(base + path, None if body is None else json.dumps(body).encode(), headers)
    try:
        with urllib.request.urlopen(req, timeout=8) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as response:
        with response:
            return response.code, json.load(response)


def wait_for_run(base, run_id, condition):
    until = time.monotonic() + 5
    while time.monotonic() < until:
        status, run = request(base, f"/company/runs/{run_id}")
        assert status == 200
        if condition(run):
            return run
        time.sleep(0.03)
    raise AssertionError(f"Unexpected run state: {run['status']}")


class BrokenBrain:
    name = "preferred"

    def decide(self, *args):
        raise BrainError("diagnostic for server only")


class GatedBrain:
    name = "offline-test"

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def decide(self, goal, context, history, tools, role):
        if role == "Product Manager" and "First bakery" in goal:
            self.started.set()
            assert self.release.wait(8)
        if role == "Research Analyst" and not history:
            return Action(tool="write_doc", args={
                "template": "research brief", "subject": goal, "save_as": "notes.md",
            })
        return Action(final=f"{role} wrote about {goal} with café pricing.")


def test_parallel_same_name_runs_and_authenticated_persisted_documents(tmp_path):
    config = Config(data_dir=str(tmp_path / "data"), workspace_dir=str(tmp_path / "ws"), port=0)
    brain = GatedBrain()
    with running_server(config, [BrokenBrain(), brain]) as (runtime, base):
        try:
            assert request(base, "/company/runs", token=None)[0] == 401
            assert request(base, "/company/runs", {"mission": "x"})[0] == 400
            assert request(base, "/company/runs?offset=-1")[0] == 400
            payload = {"mission": "First bakery retail plan", "name": "Bakery"}
            first = request(base, "/company/runs", payload, key="first-company-run")
            assert first[0] == 202
            assert request(base, "/company/runs", payload, key="first-company-run") == first
            assert request(base, "/company/runs", {**payload, "mission": "Other mission"}, key="first-company-run")[0] == 409
            second = request(base, "/company/runs", {"mission": "Second bakery retail plan", "name": "Bakery"})
            first_id, second_id = first[1]["id"], second[1]["id"]
            assert first_id != second_id
            assert brain.started.wait(5)
            first_run = wait_for_run(base, first_id, lambda run: run["tasks"][2]["status"] == "running")
            second_run = wait_for_run(base, second_id, lambda run: run["status"] == "completed")
            assert first_run["folder"] != second_run["folder"]
            assert "First bakery" in runtime.workspace.read(f'{first_run["folder"]}/notes.md')
            assert "Second bakery" in runtime.workspace.read(f'{second_run["folder"]}/notes.md')
            assert first_run["tasks"][0]["degraded"] is True
            assert first_run["tasks"][0]["brain"] == "offline-test"
            assert "diagnostic for server only" not in json.dumps(first_run)
            source = f"/company/runs/{first_id}/documents/research"
            assert request(base, source, token=None)[0] == 401
            first_document = request(base, source)[1]
            assert first_document["content"] == runtime.workspace.read(first_run["tasks"][0]["file"])
            assert "First bakery" in first_document["content"]
            assert "Second bakery" in request(base, f"/company/runs/{second_id}/documents/research")[1]["content"]
            assert request(base, f"/company/runs/{first_id}/documents/product")[0] == 404
            brain.release.set()
            wait_for_run(base, first_id, lambda run: run["status"] == "completed")
            assert request(base, f"/company/runs/{first_id}/documents/report")[0] == 200
        finally:
            brain.release.set()


def test_restart_preserves_completed_documents_and_interrupts_active_roles(tmp_path):
    config = Config(data_dir=str(tmp_path / "data"), workspace_dir=str(tmp_path / "ws"), port=0)
    brain = GatedBrain()
    try:
        with running_server(config, [brain]) as (_, base):
            status, started = request(base, "/company/runs", {"mission": "First bakery retail plan"})
            assert status == 202
            run_id = started["id"]
            assert brain.started.wait(5)
            assert request(base, f"/company/runs/{run_id}/documents/research")[0] == 200
        with running_server(config) as (_, restarted):
            run = request(restarted, f"/company/runs/{run_id}")[1]
            assert run["status"] == "interrupted"
            assert run["tasks"][0]["status"] == "completed"
            assert run["tasks"][2]["status"] == "interrupted"
            assert "café pricing" in request(restarted, f"/company/runs/{run_id}/documents/research")[1]["content"]
            assert request(restarted, f"/company/runs/{run_id}/documents/report")[0] == 404
    finally:
        brain.release.set()
