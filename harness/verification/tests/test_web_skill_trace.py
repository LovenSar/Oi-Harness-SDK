"""Exercise the actual Web session and read-only HTTP endpoint with a scripted model."""
import json
import threading
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import pytest
from harness.tools.web_chat.server import ChatSession, serve
from harness.tools.web_chat.skill_loader import SkillSelectionError, resolve_skills
from test_skill_events import Script, Executor


def write_card(folder, name="label"):
    folder = folder / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(
        '---\nversion: 1.1\noi_steps: [{"id":"format","answer":"OK"}]\n---\nsecret-format-rule',
        encoding="utf-8")


@pytest.mark.parametrize("loc", ["skills", ".agents/skills", ".claude/skills"])
def test_explicit_only_in_workspace(tmp_path, monkeypatch, loc):
    monkeypatch.delenv("OI_SKILL_ROOT", raising=False)
    write_card(tmp_path / loc)
    assert not resolve_skills(tmp_path, "label example")
    s = resolve_skills(tmp_path, "/skill label example")[0]
    assert s.source == "explicit" and s.steps[0].id == "format"


def test_auto_only_in_trusted_root(tmp_path, monkeypatch):
    root = tmp_path / "trusted"
    write_card(root)
    write_card(tmp_path / "skills", "other")
    monkeypatch.setenv("OI_SKILL_ROOT", str(root))
    assert resolve_skills(tmp_path, "label example")[0].source == "auto"
    assert not resolve_skills(tmp_path, "other")
    with pytest.raises(SkillSelectionError):
        resolve_skills(tmp_path, "/skill other task")


def test_no_symlink_or_path_escape(tmp_path, monkeypatch):
    monkeypatch.delenv("OI_SKILL_ROOT", raising=False)
    write_card(tmp_path / "private")
    folder = tmp_path / "skills"
    folder.mkdir()
    try:
        (folder / "link").symlink_to(tmp_path / "private" / "label", target_is_directory=True)
    except OSError:
        pytest.skip("symlink unavailable")
    for key in ["link", "../private", "a,b,c", "foo,foo", ""]:
        with pytest.raises(SkillSelectionError):
            resolve_skills(tmp_path, "/skill " + key)


def test_web_round_trip_and_no_history_leak(tmp_path, monkeypatch):
    monkeypatch.delenv("OI_SKILL_ROOT", raising=False)
    write_card(tmp_path / "skills")
    model = Script()
    session = ChatSession(tmp_path, adapter=model, executor=Executor())
    server = serve(session, port=0)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    url = f"http://127.0.0.1:{server.server_address[1]}/api/"

    def post(text):
        req = Request(url+"chat", data=json.dumps({"message":text}).encode(),
                      headers={"Content-Type":"application/json"})
        with urlopen(req, timeout=4) as r:
            assert r.status == 202
        session.thread.join(5)
        assert not session.busy and session.status == "completed"

    try:
        with pytest.raises(HTTPError) as exc:
            post("/skill missing test")
        assert exc.value.code == 400 and not session.busy
        post("/skill label test")
        post("next")
        with urlopen(url+"trajectory", timeout=4) as r:
            data = json.load(r)
        run, other = data["runs"]
        assert "secret-format-rule" in str(model.views[0])
        assert "secret-format-rule" not in str(model.views[1]) + str(data)
        assert run["skills"][0]["depth"] == 1
        assert run["turns"][0]["skills"][0]["state"] == "full"
        assert not other["skills"]
    finally:
        server.shutdown()
        server.server_close()
        worker.join(2)
        session.close()
