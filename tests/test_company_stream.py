import json
import threading
import urllib.error
import urllib.request

import pytest

from agentforge.agent import build_runtime
from agentforge.brains import Action, BrainError
from agentforge.config import Config
from agentforge.server import make_server


TOKEN = "t" * 32


@pytest.fixture
def company_server(tmp_path):
    runtime = build_runtime(Config(data_dir=str(tmp_path / "data"), workspace_dir=str(tmp_path / "ws"), port=0))
    server = make_server(runtime, TOKEN)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        yield runtime, f"http://127.0.0.1:{server.server_port}/company/stream"
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def open_stream(url, mission="a neighborhood bakery", token=TOKEN):
    request = urllib.request.Request(
        url,
        json.dumps({"mission": mission}).encode(),
        {"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
    )
    return urllib.request.urlopen(request, timeout=8)


def stream_events(response):
    for event in response:
        assert event.startswith(b"event: ")
        data = response.readline()
        assert data.startswith(b"data: ")
        assert response.readline() == b"\n"
        yield event[7:].strip().decode(), json.loads(data[6:])


class UnavailableBrain:
    name = "test:preferred"

    def decide(self, *args):
        raise BrainError("internal test diagnostic")


def test_company_stream_reports_fallback_and_completions_before_a_slow_sibling(company_server):
    runtime, url = company_server
    product_started = threading.Event()
    release_product = threading.Event()

    class GatedBrain:
        name = "test:secondary"

        def decide(self, goal, context, history, tools, role):
            if role == "Product Manager":
                product_started.set()
                assert release_product.wait(8)
            if role == "Chief Financial Officer":
                assert product_started.wait(8)
            return Action(final=f"{role}\nGenerated draft with café pricing.")

    runtime.agent.brains = [UnavailableBrain(), GatedBrain()]
    try:
        with open_stream(url) as response:
            assert response.status == 200
            assert response.headers.get_content_type() == "text/event-stream"
            assert response.headers["Cache-Control"] == "no-store, no-transform"
            events = stream_events(response)
            name, run = next(events)
            assert name == "run_started"
            assert [task["task"] for task in run["tasks"]] == [
                "research", "strategy", "product", "marketing", "finance", "summary",
            ]
            received = []
            for name, data in events:
                received.append((name, data))
                if name == "task_completed" and data["task"] == "finance":
                    assert data["output"] == runtime.workspace.read(data["file"])
                    assert "café" in data["output"]
                    break
            assert ("provider_fallback", {
                "task": "finance", "previous": "test:preferred", "brain": "test:secondary",
            }) in received
            assert any(name == "task_started" and data["task"] == "product" for name, data in received)
            assert not any(name == "task_completed" and data["task"] == "product" for name, data in received)
            release_product.set()
            completed = list(events)
            assert any(name == "task_completed" and data["task"] == "product" for name, data in completed)
            name, data = completed[-1]
            assert name == "run_completed"
            assert data["folder"] == run["folder"]
            assert data["failed_tasks"] == []
            assert [file.rsplit("/", 1)[-1] for file in data["files"]] == [
                "research.md", "strategy.md", "product.md", "marketing.md", "finance.md", "summary.md",
            ]
            assert runtime.workspace.read(data["folder"] + "/REPORT.md") == data["report"]
    finally:
        release_product.set()


@pytest.mark.parametrize(("mission", "token", "status"), [
    ("neighborhood bakery", "wrong-token", 401),
    ("x", TOKEN, 400),
])
def test_stream_validates_requests_before_sending_events(company_server, mission, token, status):
    runtime, url = company_server
    with pytest.raises(urllib.error.HTTPError) as caught:
        open_stream(url, mission, token)
    with caught.value as response:
        assert response.code == status
        assert response.headers.get_content_type() == "application/json"
    assert list(runtime.workspace.root.iterdir()) == []


def test_exhausted_providers_mark_roles_as_failed(company_server):
    runtime, url = company_server
    runtime.agent.brains = [UnavailableBrain()]
    with open_stream(url) as response:
        events = list(stream_events(response))
    failures = [data for name, data in events if name == "task_failed"]
    assert len(failures) == 6
    assert all(data["error"] == "All model providers failed." for data in failures)
    assert not any(name == "task_completed" for name, _ in events)
    assert events[-1][0] == "run_completed"
    assert len(events[-1][1]["failed_tasks"]) == 6
    assert "internal test diagnostic" not in str(events)


def test_unexpected_stream_failure_sends_generic_terminal_event(company_server, monkeypatch):
    runtime, url = company_server

    def failing_write(path, content):
        raise OSError("internal test diagnostic")

    monkeypatch.setattr(runtime.workspace, "write", failing_write)
    with open_stream(url) as response:
        events = list(stream_events(response))
    assert [name for name, _ in events] == ["run_started", "task_started", "task_failed", "run_failed"]
    assert events[-1][1] == {"error": "The company run could not finish."}
    assert "internal test diagnostic" not in str(events)


def test_disconnected_run_finishes_and_same_mission_uses_a_new_folder(company_server, monkeypatch):
    runtime, url = company_server
    release = threading.Event()
    first_report = threading.Event()
    first_folder = ""
    write = runtime.workspace.write

    class GatedBrain:
        name = "test:gated"

        def decide(self, goal, context, history, tools, role):
            assert release.wait(8)
            return Action(final=role)

    def record_report(path, content):
        result = write(path, content)
        if result == f"{first_folder}/REPORT.md":
            first_report.set()
        return result

    runtime.agent.brains = [GatedBrain()]
    monkeypatch.setattr(runtime.workspace, "write", record_report)
    try:
        with open_stream(url) as response:
            name, start = next(stream_events(response))
            assert name == "run_started"
            first_folder = start["folder"]
        with open_stream(url) as response:
            events = stream_events(response)
            name, second = next(events)
            assert name == "run_started"
            assert second["folder"] != first_folder
            release.set()
            assert list(events)[-1][0] == "run_completed"
        assert first_report.wait(8)
        for folder in (first_folder, second["folder"]):
            assert "company report" in runtime.workspace.read(folder + "/REPORT.md")
    finally:
        release.set()
