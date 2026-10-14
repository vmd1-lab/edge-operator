import hashlib
import http.server
import json
import os
import re
import subprocess
import sys
import threading
from pathlib import Path

import pytest

import fastbuild
import schema

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "runtime"))
os.environ.setdefault("EDGE_ROOT", "/tmp/edge-agent-test")
import edge_agent as ea  # noqa: E402


class FakeRegistry(http.server.BaseHTTPRequestHandler):
    blobs: dict = {}
    manifests: dict = {}

    def log_message(self, *a):
        pass

    def _body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def do_HEAD(self):  # noqa: N802
        digest = self.path.rsplit("/", 1)[-1]
        self.send_response(200 if digest in self.blobs else 404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):  # noqa: N802
        self.send_response(202)
        self.send_header("Location", "/v2/upload/1")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_PUT(self):  # noqa: N802
        body = self._body()
        if "/upload/" in self.path:
            digest = re.search(r"digest=(sha256:\w+)", self.path).group(1)
            assert "sha256:" + hashlib.sha256(body).hexdigest() == digest
            self.blobs[digest] = body
        else:
            self.manifests[self.path.rsplit("/", 1)[-1]] = body
        self.send_response(201)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):  # noqa: N802
        key = self.path.rsplit("/", 1)[-1]
        data = self.blobs.get(key) or self.manifests.get(key)
        if key.startswith("sha256:") and key not in self.blobs:  # manifest by digest
            data = next((m for m in self.manifests.values() if "sha256:" + hashlib.sha256(m).hexdigest() == key), None)
        self.send_response(200 if data else 404)
        self.send_header("Content-Length", str(len(data or b"")))
        self.end_headers()
        self.wfile.write(data or b"")


@pytest.fixture
def registry():
    FakeRegistry.blobs, FakeRegistry.manifests = {}, {}
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeRegistry)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"127.0.0.1:{srv.server_port}"
    srv.shutdown()


def git_repo(tmp_path: Path, files: dict) -> str:
    repo = tmp_path / "repo"
    for rel, content in files.items():
        f = repo / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content)
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-qm", "x"]):
        subprocess.run(["git", "-C", str(repo), *cmd], check=True, env=env)
    return f"file://{repo}"


STATIC = "build: {engine: static, working_dir: web, output_dir: docs}\nserving: {error_pages: {404: /404.html}}\n"


def spec(url, **extra):
    return {"repo": url, "branch": "main", "domain": "docs.test", "aliases": ["www.docs.test"], **extra}


def test_fast_build_pushes_a_layer_the_agent_can_fetch(tmp_path, registry, monkeypatch):
    url = git_repo(tmp_path, {"edge-serve.yml": STATIC, "web/docs/index.html": "<h1>hi</h1>", "web/docs/404.html": "nf"})
    res = fastbuild.build_and_push(spec(url), "docs", "1-abc", None, registry)
    assert res["digest"].startswith("sha256:") and len(res["sha"]) == 40

    # the agent can fetch and unpack exactly what the operator pushed
    monkeypatch.setattr(ea, "ROOT", tmp_path / "edge")
    for d in ("store", "tmp"):
        (tmp_path / "edge" / d).mkdir(parents=True)
    store = ea.fetch_site(f"http://{registry}", {"name": "docs", "repo": "edge/site-docs", "digest": res["digest"]})
    assert (store / "sites/docs.test/index.html").read_text() == "<h1>hi</h1>"
    meta = json.loads((store / "edge/docs/meta.json").read_text())
    assert meta["type"] == "static" and meta["aliases"] == ["www.docs.test"]
    conf = (store / "edge/docs/server.conf").read_text()
    assert "server_name docs.test www.docs.test;" in conf and "error_page 404 /404.html;" in conf


def test_pack_is_deterministic(tmp_path, registry):
    url = git_repo(tmp_path, {"edge-serve.yml": STATIC, "web/docs/index.html": "x"})
    a = fastbuild.build_and_push(spec(url), "docs", "1", None, registry)
    b = fastbuild.build_and_push(spec(url), "docs", "2", None, registry)
    assert a["digest"] == b["digest"]


def test_commands_fall_back_to_the_job(tmp_path, registry):
    url = git_repo(tmp_path, {"edge-serve.yml": "build: {engine: custom, command: 'make'}\n"})
    with pytest.raises(fastbuild.NotEligible):
        fastbuild.build_and_push(spec(url), "docs", "1", None, registry)


def test_workers_fall_back_to_the_job(tmp_path, registry):
    url = git_repo(tmp_path, {"wrangler.toml": 'name="w"\nmain="a.js"\n', "a.js": "export default {}"})
    with pytest.raises(fastbuild.NotEligible):
        fastbuild.build_and_push(spec(url), "docs", "1", None, registry)


def test_invalid_config_is_an_error_not_a_fallback(tmp_path, registry):
    url = git_repo(tmp_path, {"edge-serve.yml": "build: {engine: static, output_dir: '../x'}\n"})
    with pytest.raises(schema.ConfigError):
        fastbuild.build_and_push(spec(url), "docs", "1", None, registry)


def test_size_limit(tmp_path, registry, monkeypatch):
    monkeypatch.setattr(fastbuild, "MAX_BYTES", 10)
    url = git_repo(tmp_path, {"edge-serve.yml": "build: {engine: static}\n", "big.txt": "x" * 100})
    with pytest.raises(schema.ConfigError, match="limit"):
        fastbuild.build_and_push(spec(url), "docs", "1", None, registry)
