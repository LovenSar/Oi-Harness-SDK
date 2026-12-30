"""Optional Chromium smoke test. Set OI_TEST_CHROMIUM to an executable browser."""
import os
import threading

import pytest
from oi_core.contracts import ToolCall, ToolResult
from harness.tools.web_chat.server import ChatSession, serve
from test_skill_events import Script


class Files:
    def execute(self, call):
        if call.arguments["path"] == "b.txt":
            return ToolResult(call.id, call.name, "", "failed", "missing file")
        return "demo"


@pytest.mark.parametrize("width", [390, 1460])
def test_evidence_jump_and_refresh(tmp_path, monkeypatch, width):
    binary = os.getenv("OI_TEST_CHROMIUM")
    if not binary:
        pytest.skip("set OI_TEST_CHROMIUM to run the browser smoke test")
    pw = pytest.importorskip("playwright.sync_api")
    monkeypatch.delenv("OI_SKILL_ROOT", raising=False)
    skill = tmp_path / "skills" / "fixture"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        '---\nname: <em>sample</em>\noi_steps: [{"id":"first","read":"a.txt"},'
        '{"id":"check","read":"b.txt"},{"id":"output","answer":"OK"}]\n---\nExample',
        encoding="utf-8")
    model = Script((ToolCall("a", "read_file", {"path":"a.txt"}),),
                   (ToolCall("b", "read_file", {"path":"b.txt"}),))
    session = ChatSession(tmp_path, adapter=model, executor=Files())
    server = serve(session, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        assert session.start_run("/skill fixture test")
        session.thread.join(5)
        assert session.status == "completed"
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=binary, args=["--disable-gpu"])
            page = browser.new_page(viewport={"width":width, "height":844})
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(f"http://127.0.0.1:{server.server_address[1]}/", wait_until="domcontentloaded")
            page.locator('#view-tabs [data-view="trajectory"]').click()
            card = page.locator(".traj-skill")
            card.wait_for()
            assert card.locator(".skill-metric strong").all_inner_texts() == [
                "1", "2 / 2 / 1", "1 / 3", "2 / 3"]
            assert card.locator(".skill-title strong").inner_text() == "<em>sample</em>"
            assert not card.locator("em").count()
            card.locator(".skill-target").click()
            assert page.locator(".traj-tool details[open]").count() == 1
            with page.expect_response("**/api/trajectory*"):
                page.locator(".traj-refresh").click()
            card.locator(".skill-exception").click()
            assert page.locator(".traj-tool details[open]").count() == 2
            card.locator(".skill-step.late").click()
            assert page.locator(".traj-answer[open] pre").inner_text() == "OK"
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        session.close()


def test_goal_events_are_visible_in_real_browser(tmp_path, monkeypatch):
    """Exercise the Goal event projection with an actual Chromium page."""
    binary = os.getenv("OI_TEST_CHROMIUM")
    if not binary:
        pytest.skip("set OI_TEST_CHROMIUM to run the browser smoke test")
    pw = pytest.importorskip("playwright.sync_api")
    model = Script()
    session = ChatSession(tmp_path, adapter=model, executor=Files())
    server = serve(session, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=binary, args=["--disable-gpu"])
            page = browser.new_page(viewport={"width": 1280, "height": 844})
            page.set_default_timeout(6000)
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(f"http://127.0.0.1:{server.server_address[1]}/",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(500)
            session.hub.publish(
                "goal_recovery_result", ok=False,
                error="identity mismatch", recovery={"kind": "blocked"})
            session.hub.publish(
                "model_refusal", classification="MODEL_REFUSAL",
                reason="review required")
            page.locator("#event-list").get_by_text(
                "goal_recovery_result").wait_for(state="attached")
            page.wait_for_function(
                "document.querySelector('#event-list').textContent.includes('MODEL_REFUSAL')")
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        session.close()


def test_goal_events_reconnect_after_real_browser_network_drop(tmp_path, monkeypatch):
    """Verify Chromium resumes the SSE stream after a real network drop."""
    binary = os.getenv("OI_TEST_CHROMIUM")
    if not binary:
        pytest.skip("set OI_TEST_CHROMIUM to run the browser smoke test")
    pw = pytest.importorskip("playwright.sync_api")
    model = Script()
    session = ChatSession(tmp_path, adapter=model, executor=Files())
    server = serve(session, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=binary, args=["--disable-gpu"])
            page = browser.new_page(viewport={"width": 1280, "height": 844})
            page.set_default_timeout(10000)
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(f"http://127.0.0.1:{server.server_address[1]}/",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(500)
            session.hub.publish("goal_recovery_result", ok=False,
                                error="before network drop", recovery={"kind": "blocked"})
            page.locator("#event-list").get_by_text(
                "goal_recovery_result").wait_for(state="attached")

            cdp = page.context.new_cdp_session(page)
            cdp.send("Network.enable")
            cdp.send("Network.emulateNetworkConditions", {
                "offline": True, "latency": 0, "downloadThroughput": 0,
                "uploadThroughput": 0,
            })
            session.hub.publish("model_refusal", classification="MODEL_REFUSAL",
                                reason="after network drop")
            page.wait_for_timeout(1000)
            cdp.send("Network.emulateNetworkConditions", {
                "offline": False, "latency": 0,
                "downloadThroughput": -1, "uploadThroughput": -1,
            })
            page.locator("#event-list details.evt").filter(
                has_text="MODEL_REFUSAL").first.wait_for(
                    state="attached", timeout=12000)
            events = page.locator("#event-list details.evt")
            assert events.filter(has_text="goal_recovery_result").count() == 1
            assert events.filter(has_text="MODEL_REFUSAL").count() == 1
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        session.close()


def test_goal_event_burst_is_rendered_without_duplicates(tmp_path, monkeypatch):
    """Verify a real Chromium page renders a bounded burst of Goal events."""
    binary = os.getenv("OI_TEST_CHROMIUM")
    if not binary:
        pytest.skip("set OI_TEST_CHROMIUM to run the browser smoke test")
    pw = pytest.importorskip("playwright.sync_api")
    model = Script()
    session = ChatSession(tmp_path, adapter=model, executor=Files())
    server = serve(session, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=binary, args=["--disable-gpu"])
            page = browser.new_page(viewport={"width": 1280, "height": 844})
            page.set_default_timeout(12000)
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(f"http://127.0.0.1:{server.server_address[1]}/",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(500)
            count = 24
            for index in range(count):
                session.hub.publish(
                    "goal_recovery_result", ok=False,
                    error=f"burst-{index:02d}", recovery={"kind": "blocked"})
            page.wait_for_function(
                f"document.querySelector('#event-list').textContent.includes('burst-{count - 1:02d}')")
            events = page.locator("#event-list details.evt")
            for index in range(count):
                assert events.filter(has_text=f"burst-{index:02d}").count() == 1
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        session.close()


def test_goal_event_long_burst_stays_observable_in_real_browser(tmp_path, monkeypatch):
    """Verify a longer Goal event stream remains complete and usable."""
    binary = os.getenv("OI_TEST_CHROMIUM")
    if not binary:
        pytest.skip("set OI_TEST_CHROMIUM to run the browser smoke test")
    pw = pytest.importorskip("playwright.sync_api")
    model = Script()
    session = ChatSession(tmp_path, adapter=model, executor=Files())
    server = serve(session, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=binary, args=["--disable-gpu"])
            page = browser.new_page(viewport={"width": 1280, "height": 844})
            page.set_default_timeout(20000)
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(f"http://127.0.0.1:{server.server_address[1]}/",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(500)
            count = 128
            for index in range(count):
                session.hub.publish(
                    "goal_recovery_result", ok=False,
                    error=f"long-burst-{index:03d}-" + ("x" * 96),
                    recovery={"kind": "blocked", "attempt": index})
            page.wait_for_function(
                f"document.querySelector('#event-list').textContent.includes('long-burst-{count - 1:03d}')")
            events = page.locator("#event-list details.evt")
            for index in range(count):
                assert events.filter(has_text=f"long-burst-{index:03d}-").count() == 1
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        session.close()


def test_goal_events_are_observable_in_two_real_browser_tabs(tmp_path, monkeypatch):
    """Verify two Chromium tabs independently observe the same Goal stream."""
    binary = os.getenv("OI_TEST_CHROMIUM")
    if not binary:
        pytest.skip("set OI_TEST_CHROMIUM to run the browser smoke test")
    pw = pytest.importorskip("playwright.sync_api")
    model = Script()
    session = ChatSession(tmp_path, adapter=model, executor=Files())
    server = serve(session, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=binary, args=["--disable-gpu"])
            context = browser.new_context(viewport={"width": 1280, "height": 844})
            pages = [context.new_page(), context.new_page()]
            errors = [[] for _ in pages]
            for page, page_errors in zip(pages, errors):
                page.set_default_timeout(12000)
                page.on("pageerror", lambda err, bucket=page_errors: bucket.append(str(err)))
                page.goto(f"http://127.0.0.1:{server.server_address[1]}/",
                          wait_until="domcontentloaded")
                page.wait_for_timeout(500)

            markers = ("two-tabs-00", "two-tabs-01")
            for marker in markers:
                session.hub.publish(
                    "goal_recovery_result", ok=False,
                    error=marker, recovery={"kind": "blocked"})
            for page in pages:
                for marker in markers:
                    page.locator("#event-list details.evt").filter(
                        has_text=marker).first.wait_for(state="attached")
                events = page.locator("#event-list details.evt")
                for marker in markers:
                    assert events.filter(has_text=marker).count() == 1
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert all(not page_errors for page_errors in errors)
            context.close()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        session.close()


def test_goal_events_survive_real_browser_reopen(tmp_path, monkeypatch):
    """Verify a reopened Chromium page restores Goal history once and resumes live events."""
    binary = os.getenv("OI_TEST_CHROMIUM")
    if not binary:
        pytest.skip("set OI_TEST_CHROMIUM to run the browser smoke test")
    pw = pytest.importorskip("playwright.sync_api")
    model = Script()
    session = ChatSession(tmp_path, adapter=model, executor=Files())
    server = serve(session, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=binary, args=["--disable-gpu"])
            context = browser.new_context(viewport={"width": 1280, "height": 844})
            first = context.new_page()
            first.set_default_timeout(12000)
            first_errors = []
            first.on("pageerror", lambda err: first_errors.append(str(err)))
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            first.goto(url, wait_until="domcontentloaded")
            first.wait_for_timeout(500)
            session.hub.publish("goal_recovery_result", ok=False,
                                error="reopen-before", recovery={"kind": "blocked"})
            first.locator("#event-list details.evt").filter(
                has_text="reopen-before").first.wait_for(state="attached")
            first.close()

            reopened = context.new_page()
            reopened.set_default_timeout(12000)
            reopened_errors = []
            reopened.on("pageerror", lambda err: reopened_errors.append(str(err)))
            reopened.goto(url, wait_until="domcontentloaded")
            reopened.locator("#event-list details.evt").filter(
                has_text="reopen-before").first.wait_for(state="attached")
            events = reopened.locator("#event-list details.evt")
            assert events.filter(has_text="reopen-before").count() == 1

            session.hub.publish("model_refusal", classification="MODEL_REFUSAL",
                                reason="reopen-after")
            reopened.locator("#event-list details.evt").filter(
                has_text="reopen-after").first.wait_for(state="attached")
            assert events.filter(has_text="reopen-after").count() == 1
            assert reopened.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not first_errors
            assert not reopened_errors
            reopened.close()
            context.close()
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        session.close()


def test_goal_events_survive_real_browser_process_restart(tmp_path, monkeypatch):
    """Verify a new Chromium process restores history and resumes live events."""
    binary = os.getenv("OI_TEST_CHROMIUM")
    if not binary:
        pytest.skip("set OI_TEST_CHROMIUM to run the browser smoke test")
    pw = pytest.importorskip("playwright.sync_api")
    model = Script()
    session = ChatSession(tmp_path, adapter=model, executor=Files())
    server = serve(session, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with pw.sync_playwright() as engine:
            url = f"http://127.0.0.1:{server.server_address[1]}/"
            browser_one = engine.chromium.launch(
                executable_path=binary, args=["--disable-gpu"])
            page_one = browser_one.new_page(viewport={"width": 1280, "height": 844})
            page_one.set_default_timeout(12000)
            first_errors = []
            page_one.on("pageerror", lambda err: first_errors.append(str(err)))
            page_one.goto(url, wait_until="domcontentloaded")
            page_one.wait_for_timeout(500)
            session.hub.publish("goal_recovery_result", ok=False,
                                error="process-before", recovery={"kind": "blocked"})
            page_one.locator("#event-list details.evt").filter(
                has_text="process-before").first.wait_for(state="attached")
            assert not first_errors
            browser_one.close()

            browser_two = engine.chromium.launch(
                executable_path=binary, args=["--disable-gpu"])
            page_two = browser_two.new_page(viewport={"width": 1280, "height": 844})
            page_two.set_default_timeout(12000)
            second_errors = []
            page_two.on("pageerror", lambda err: second_errors.append(str(err)))
            page_two.goto(url, wait_until="domcontentloaded")
            page_two.locator("#event-list details.evt").filter(
                has_text="process-before").first.wait_for(state="attached")
            events = page_two.locator("#event-list details.evt")
            assert events.filter(has_text="process-before").count() == 1

            session.hub.publish("model_refusal", classification="MODEL_REFUSAL",
                                reason="process-after")
            events.filter(has_text="process-after").first.wait_for(state="attached")
            assert events.filter(has_text="process-after").count() == 1
            assert page_two.evaluate(
                "document.documentElement.scrollWidth <= innerWidth + 1")
            assert not second_errors
            browser_two.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        session.close()


def test_model_outcome_classes_are_distinct_in_real_browser(tmp_path, monkeypatch):
    """Verify refusal, provider filtering, and incomplete reasoning stay distinct."""
    binary = os.getenv("OI_TEST_CHROMIUM")
    if not binary:
        pytest.skip("set OI_TEST_CHROMIUM to run the browser smoke test")
    pw = pytest.importorskip("playwright.sync_api")
    model = Script()
    session = ChatSession(tmp_path, adapter=model, executor=Files())
    server = serve(session, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        with pw.sync_playwright() as engine:
            browser = engine.chromium.launch(executable_path=binary, args=["--disable-gpu"])
            page = browser.new_page(viewport={"width": 1280, "height": 844})
            page.set_default_timeout(12000)
            errors = []
            page.on("pageerror", lambda err: errors.append(str(err)))
            page.goto(f"http://127.0.0.1:{server.server_address[1]}/",
                      wait_until="domcontentloaded")
            page.wait_for_timeout(500)
            outcomes = (
                ("model_refusal", "MODEL_REFUSAL", "class-refusal"),
                ("provider_content_filter", "PROVIDER_CONTENT_FILTER", "class-filter"),
                ("incomplete_reasoning", "INCOMPLETE_REASONING", "class-incomplete"),
            )
            for kind, classification, marker in outcomes:
                session.hub.publish(kind, classification=classification, reason=marker)
            events = page.locator("#event-list details.evt")
            for kind, classification, marker in outcomes:
                events.filter(has_text=kind).first.wait_for(state="attached")
                events.filter(has_text=classification).first.wait_for(state="attached")
                assert events.filter(has_text=marker).count() == 1
            text = page.locator("#event-list").inner_text()
            assert all(label in text for _, label, _ in outcomes)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1")
            assert not errors
            browser.close()
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        session.close()
