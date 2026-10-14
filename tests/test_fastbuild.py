import base64
import hashlib
import http.server
import json
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

import fastbuild
import schema
from registry_client import RegistryClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "runtime"))
os.environ.setdefault("EDGE_ROOT", "/tmp/edge-agent-test")
import edge_agent as ea  # noqa: E402


USER, PASSWORD = "edge-services", "s3cret"


class FakeRegistry(http.server.BaseHTTPRequestHandler):
    """Registry with Docker token auth: 401 challenge -> /auth (basic) -> bearer token with granted scope."""
    blobs: dict = {}
    manifests: dict = {}
    tokens: dict = {}
    token_requests: list = []

    def log_message(self, *a):
        pass

    def _body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def _authorised(self, needs_push: bool) -> bool:
        auth = self.headers.get("Authorization", "")
        granted = self.tokens.get(auth.removeprefix("Bearer ")) if auth.startswith("Bearer ") else None
        if granted and (not needs_push or "push" in granted):
            return True
        scope = "repository:edge/site-docs:pull" + (",push" if needs_push else "")
        host = self.headers["Host"]
        self.send_response(401)
        self.send_header("WWW-Authenticate",
                         f'Bearer realm="http://{host}/auth",service="registry.test",scope="{scope}"')
        self.send_header("Content-Length", "0")
        self.end_headers()
        return False

    def _send(self, code, body=b"", headers=()):
        self.send_response(code)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        if self.path.startswith("/auth"):
            expect = "Basic " + base64.b64encode(f"{USER}:{PASSWORD}".encode()).decode()
            if self.headers.get("Authorization") != expect:
                return self._send(401, b"Auth failed.")
            scope = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)["scope"][0]
            self.token_requests.append(scope)
            token = f"tok{len(self.tokens)}"
            self.tokens[token] = scope.rsplit(":", 1)[1].split(",")
            return self._send(200, json.dumps({"token": token, "expires_in": 300}).encode())
        if self.path == "/v2/":
            return self._authorised(False) and self._send(200)
        if not self._authorised(False):
            return
        key = self.path.rsplit("/", 1)[-1]
        data = self.blobs.get(key)
        if data is None:  # manifest by tag or digest
            data = self.manifests.get(key) or next(
                (m for m in self.manifests.values() if "sha256:" + hashlib.sha256(m).hexdigest() == key), None)
        self._send(200 if data else 404, data or b"")

    def do_HEAD(self):  # noqa: N802
        if not self._authorised(False):
            return
        self._send(200 if self.path.rsplit("/", 1)[-1] in self.blobs else 404)

    def do_POST(self):  # noqa: N802
        if self._authorised(True):
            self._send(202, headers=[("Location", f"http://{self.headers['Host']}/v2/edge/site-docs/blobs/uploads/1")])

    def do_PUT(self):  # noqa: N802
        if not self._authorised(True):
            return
        body = self._body()
        if "/blobs/uploads/" in self.path:
            digest = re.search(r"digest=(sha256:\w+)", self.path).group(1)
            assert "sha256:" + hashlib.sha256(body).hexdigest() == digest
            self.blobs[digest] = body
        else:
            self.manifests[self.path.rsplit("/", 1)[-1]] = body
        self._send(201)


@pytest.fixture
def registry():
    FakeRegistry.blobs, FakeRegistry.manifests = {}, {}
    FakeRegistry.tokens, FakeRegistry.token_requests = {}, []
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeRegistry)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield RegistryClient(f"http://127.0.0.1:{srv.server_port}", USER, PASSWORD)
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
    store = ea.fetch_site(registry, {"name": "docs", "repo": "edge/site-docs", "digest": res["digest"]})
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


def test_push_and_pull_use_one_cached_token_per_repo(tmp_path, registry):
    url = git_repo(tmp_path, {"edge-serve.yml": "build: {engine: static}\n", "index.html": "x"})
    res = fastbuild.build_and_push(spec(url), "docs", "1", None, registry)
    assert FakeRegistry.token_requests == ["repository:edge/site-docs:pull,push"]  # requested up front, reused
    assert registry.read("GET", f"/v2/edge/site-docs/manifests/{res['digest']}")


def test_wrong_credentials_are_rejected(tmp_path, registry):
    bad = RegistryClient(registry.base, USER, "wrong")
    url = git_repo(tmp_path, {"edge-serve.yml": "build: {engine: static}\n", "index.html": "x"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        fastbuild.build_and_push(spec(url), "docs", "1", None, bad)
    assert exc.value.code == 401


def test_expired_token_is_refreshed_via_the_challenge(registry):
    try:
        registry.read("GET", "/v2/edge/site-docs/manifests/nope")
    except urllib.error.HTTPError as exc:
        assert exc.code == 404  # authenticated fine, the manifest just does not exist
    FakeRegistry.tokens.clear()  # the registry forgets every token (expiry/restart)
    registry._tokens.clear()
    try:
        registry.read("GET", "/v2/edge/site-docs/manifests/nope")
    except urllib.error.HTTPError as exc:
        assert exc.code == 404
    assert len(FakeRegistry.token_requests) == 2


INLINE = {"build": {"engine": "static", "output_dir": "docs"},
          "serving": {"error_pages": {404: "/404.html"}, "headers": [
              {"pattern": "^/img/", "headers": {"Cache-Control": "public, max-age=60"}}]}}


def _fetch(registry, res, tmp_path, monkeypatch):
    monkeypatch.setattr(ea, "ROOT", tmp_path / "edge")
    for d in ("store", "tmp"):
        (tmp_path / "edge" / d).mkdir(parents=True)
    return ea.fetch_site(registry, {"name": "docs", "repo": "edge/site-docs", "digest": res["digest"]})


def test_inline_serve_config_is_the_default_source(tmp_path, registry, monkeypatch):
    """No edge-serve.yml in the repo at all: spec.serve alone is enough."""
    url = git_repo(tmp_path, {"docs/index.html": "<h1>inline</h1>", "docs/404.html": "nf"})
    res = fastbuild.build_and_push(spec(url, serve=INLINE), "docs", "1", None, registry)
    store = _fetch(registry, res, tmp_path, monkeypatch)
    assert (store / "sites/docs.test/index.html").read_text() == "<h1>inline</h1>"
    conf = (store / "edge/docs/server.conf").read_text()
    assert "max-age=60" in conf and "error_page 404 /404.html;" in conf


def test_inline_serve_config_wins_over_the_repo_file(tmp_path, registry, monkeypatch):
    repo_file = "build: {engine: static, output_dir: other}\nserving: {headers: [{pattern: '^/x/', headers: {X-From: repo}}]}\n"
    url = git_repo(tmp_path, {"edge-serve.yml": repo_file, "docs/index.html": "a", "other/index.html": "b"})
    res = fastbuild.build_and_push(spec(url, serve=INLINE), "docs", "1", None, registry)
    store = _fetch(registry, res, tmp_path, monkeypatch)
    assert (store / "sites/docs.test/index.html").read_text() == "a"          # output_dir from spec.serve
    assert "X-From" not in (store / "edge/docs/server.conf").read_text()      # repo file ignored, not merged


def test_without_spec_serve_the_repo_file_is_the_fallback(tmp_path, registry, monkeypatch):
    url = git_repo(tmp_path, {"edge-serve.yml": STATIC, "web/docs/index.html": "fallback", "web/docs/404.html": "n"})
    res = fastbuild.build_and_push(spec(url), "docs", "1", None, registry)
    store = _fetch(registry, res, tmp_path, monkeypatch)
    assert (store / "sites/docs.test/index.html").read_text() == "fallback"


def test_no_serve_config_anywhere_is_an_error(tmp_path, registry):
    url = git_repo(tmp_path, {"index.html": "x"})
    with pytest.raises(schema.ConfigError, match="spec.serve"):
        fastbuild.build_and_push(spec(url), "docs", "1", None, registry)


def test_inline_config_with_commands_uses_the_job(tmp_path, registry):
    url = git_repo(tmp_path, {"index.html": "x"})
    with pytest.raises(fastbuild.NotEligible):
        fastbuild.build_and_push(spec(url, serve={"build": {"engine": "custom", "command": "make"}}),
                                 "docs", "1", None, registry)
