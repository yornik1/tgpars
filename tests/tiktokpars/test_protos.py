"""«Прототипы»: a prototype's own handler answers on the site's port under /p/<slug>/."""

from __future__ import annotations

import json
import textwrap

from fastapi.testclient import TestClient

from tiktokpars.config import Settings
from tiktokpars.web.app import create_app
from tiktokpars.web.protos import ProtoServer, rewrite_html

SERVER = textwrap.dedent('''
    import json, os
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from pathlib import Path
    import helper  # its own module, next to server.py
    PORT = int(os.environ.get("PORT") or 0)
    ROOT = Path(__file__).resolve().parent

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, body, ctype):
            data = body.encode()
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.headers.get("Host") != f"127.0.0.1:{PORT}":
                return self._send(403, "bad host", "text/plain")
            if self.path == "/":
                return self._send(200, (ROOT / "static" / "index.html").read_text(), "text/html; charset=utf-8")
            if self.path.startswith("/api/hello"):
                return self._send(200, json.dumps({"hi": helper.NAME, "path": self.path}), "application/json")
            self._send(404, "nope", "text/plain")

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            self._send(200, json.dumps({"got": json.loads(self.rfile.read(n))}), "application/json")

    if __name__ == "__main__":
        ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
''')


def _proto(root, n, slug, name):
    d = root / f"{n:03d}-{slug}"
    (d / "static").mkdir(parents=True)
    (d / "server.py").write_text(SERVER)
    (d / "helper.py").write_text(f"NAME = {name!r}\n")
    (d / "static" / "index.html").write_text(
        '<html><head><title>t</title></head><body><a href="/api/hello">x</a>'
        '<script>fetch("/api/hello")</script></body></html>')
    (d / "README.md").write_text(f"# Прототип {name}\n\nПоказывает привет от {name} на одном экране.\n\n## Дальше\n")
    return d


def test_prototypes_answer_on_the_site_port(tmp_path, monkeypatch):
    root = tmp_path / "prototypes"
    _proto(root, 1, "one", "first")
    _proto(root, 2, "two", "second")  # same helper module name, its own value
    settings = Settings(TT_DATABASE_URL=f"sqlite:///{tmp_path / 'db.sqlite'}",
                        TT_DATA_DIR=str(tmp_path / "data"), TT_PROTOTYPES_DIR=str(root))
    client = TestClient(create_app(settings))

    items = client.get("/api/protos").json()["items"]
    assert [i["slug"] for i in items] == ["two", "one"]  # newest first
    assert items[1]["title"] == "Прототип first"
    assert items[1]["result"] == "Показывает привет от first на одном экране."
    assert items[1]["url"] == "/p/one/"

    page = client.get("/p/one/")
    assert page.status_code == 200  # the Host check sees the site's port
    assert 'href="/p/one/api/hello"' in page.text and "const P=" in page.text
    assert client.get("/p/one/api/hello?x=1").json() == {"hi": "first", "path": "/api/hello?x=1"}
    assert client.get("/p/two/api/hello").json()["hi"] == "second"
    assert client.post("/p/one/api/save", json={"a": 1}).json() == {"got": {"a": 1}}
    assert client.get("/p/nope/").status_code == 404


def test_rewrite_keeps_external_links():
    out = rewrite_html('<head></head><a href="https://x.y/">e</a><img src="//cdn/x.png">', "/p/s")
    assert 'href="https://x.y/"' in out and 'src="//cdn/x.png"' in out


def test_listing_without_prototypes_dir(tmp_path):
    assert ProtoServer(tmp_path / "none").folders() == {}
    assert json.dumps([])  # nothing to list, nothing to crash


def test_prototype_page_starts_with_its_report():
    from tiktokpars.web.protos import with_report
    page = with_report("<html><body><h1>tool</h1></body></html>", "s",
                       {"status": "demo", "question": "Правда ли X?", "answer": "Ответа нет: нужен ключ.",
                        "fake": "ответы моделей выдуманы"})
    bar = page[:page.index("<h1>")]
    assert "Демо: данные выдуманы" in bar and "Правда ли X?" in bar and "Ответа нет" in bar
    assert 'href="/#protos/s"' in bar


def test_page_bar_links_back_to_the_video_and_the_list():
    from tiktokpars.web.protos import report_html
    bar = report_html("s", {"status": "real", "question": "Q?", "answer": "Да.",
                            "headline": "Видео H", "video_url": "https://www.tiktok.com/@a/video/1",
                            "use": "запустить server.py и открыть http://127.0.0.1:8000"})
    assert 'href="https://www.tiktok.com/@a/video/1"' in bar and "Видео H" in bar
    assert 'href="/#protos/s"' in bar and 'href="/#feed"' in bar
    assert "server.py" not in bar  # run instructions are pointless on the site
    # the page's path fixer must leave the bar's links to the site alone
    assert bar.startswith("<div data-site")
    from tiktokpars.web.protos import path_script
    assert "closest('[data-site]')" in path_script("/p/s")


def test_hide_and_return_a_prototype(tmp_path):
    from tiktokpars.db.models import Analysis
    from tiktokpars.db.session import create_db_engine, init_db, make_session_factory
    engine = create_db_engine(f"sqlite:///{tmp_path / 'db.sqlite'}")
    init_db(engine)
    sessions = make_session_factory(engine)
    root = tmp_path / "prototypes"
    _proto(root, 1, "one", "first")
    with sessions() as s:
        s.add(Analysis(video_id="v1", kind="poc", json=json.dumps({"slug": "one", "path": str(root / "001-one")})))
        s.commit()
    ps = ProtoServer(root, sessions)
    assert ps.set_hidden(["one", "nope"], True) == 1
    with sessions() as s:
        assert ps.listing(s)[0]["hidden"] is True
    ps.set_hidden(["one"], False)
    with sessions() as s:
        assert ps.listing(s)[0]["hidden"] is False
    assert (root / "001-one" / "server.py").exists()  # hiding never touches the folder


def test_reveal_opens_folder_or_terminal(tmp_path, monkeypatch):
    import subprocess as sp

    from tiktokpars.web import app as webapp
    root = tmp_path / "prototypes"
    d = _proto(root, 1, "one", "first")
    settings = Settings(TT_DATABASE_URL=f"sqlite:///{tmp_path / 'db.sqlite'}",
                        TT_DATA_DIR=str(tmp_path / "data"), TT_PROTOTYPES_DIR=str(root))
    calls = []
    monkeypatch.setattr(webapp.subprocess, "run",
                        lambda cmd, **k: calls.append(cmd) or sp.CompletedProcess(cmd, 0, "", ""))
    monkeypatch.setattr(webapp, "terminal_app", lambda: "/Applications/iTerm.app")
    client = TestClient(create_app(settings))
    assert client.post("/api/protos/one/reveal", json={"where": "folder"}).status_code == 200
    assert client.post("/api/protos/one/reveal", json={"where": "terminal"}).status_code == 200
    assert calls == [["open", str(d)], ["open", "-a", "/Applications/iTerm.app", str(d)]]
    assert client.post("/api/protos/one/reveal", json={"where": "rm -rf"}).status_code == 422
    assert client.post("/api/protos/nope/reveal", json={"where": "folder"}).status_code == 404


def test_edited_server_py_is_picked_up_without_a_restart(tmp_path):
    import os
    root = tmp_path / "prototypes"
    d = _proto(root, 1, "one", "first")
    server = ProtoServer(root, None)
    assert b'"hi": "first"' in server.serve("one", "GET", "/api/hello", {}, b"")[2]
    # a rebuild rewrites the handler; the next request must run the new code
    (d / "server.py").write_text(SERVER.replace("helper.NAME", "'rebuilt'"))
    st = (d / "server.py").stat()
    os.utime(d / "server.py", ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert b'"hi": "rebuilt"' in server.serve("one", "GET", "/api/hello", {}, b"")[2]


def test_bar_drops_run_commands_and_says_how_fresh_it_is():
    from tiktokpars.web.protos import report_html, without_commands
    assert without_commands("Нажать «Проверить». Полный набор: python3 runner.py --full.") == "Нажать «Проверить»."
    assert without_commands("Запустить сервер, открыть адрес и нажать кнопку") == ""
    bar = report_html("s", {"status": "partial", "question": "Q?", "answer": "6 из 8.",
                            "fake": "Две задачи упали. Нужно export KEY=1 и sh bench.sh",
                            "at": "2026-11-28T20:43:29+00:00"})
    assert "export" not in bar and "bench.sh" not in bar and "Две задачи упали." in bar
    assert "отчёт от 28 нояб." in bar
