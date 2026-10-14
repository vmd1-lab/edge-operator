"""Minimal Docker Registry HTTP API v2 client with token auth (stdlib only).

The registry (registry.example.com) delegates auth to a token server (docker_auth backed by lldap): a 401 carries
`WWW-Authenticate: Bearer realm=...,service=...`; the client exchanges its username/password (HTTP basic) at the
realm for a short-lived bearer token. Tokens are requested per repository (`pull,push`) and cached until expiry.
"""
import base64
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request

_REPO = re.compile(r"^/v2/(.+?)/(?:blobs|manifests|tags)/")
_PARAM = re.compile(r'(\w+)="([^"]*)"')


class RegistryClient:
    def __init__(self, base_url: str, username: str | None = None, password: str | None = None,
                 timeout: int = 120):
        self.base = base_url.rstrip("/")
        self.username, self.password = username, password
        self.timeout = timeout
        self._tokens: dict[str, tuple[str, float]] = {}
        self._realm: tuple[str, str] | None = None  # (realm, service) discovered from the first challenge

    # -- auth
    def _basic(self) -> dict:
        if not self.username:
            return {}
        raw = f"{self.username}:{self.password or ''}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode()}

    def _fetch_token(self, realm: str, service: str, scope: str) -> str:
        query = urllib.parse.urlencode({"service": service, "scope": scope})
        req = urllib.request.Request(f"{realm}?{query}", headers=self._basic())
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = json.loads(resp.read())
        token = body.get("token") or body.get("access_token")
        if not token:
            raise urllib.error.URLError("token server returned no token")
        self._tokens[scope] = (token, time.time() + max(30, int(body.get("expires_in", 60)) - 20))
        return token

    def _discover(self):
        if self._realm:
            return
        try:
            urllib.request.urlopen(f"{self.base}/v2/", timeout=self.timeout).close()
        except urllib.error.HTTPError as exc:
            if exc.code != 401:
                raise
            self._learn(exc.headers.get("WWW-Authenticate", ""))

    def _learn(self, challenge: str) -> dict:
        params = dict(_PARAM.findall(challenge))
        if challenge.lower().startswith("bearer") and "realm" in params:
            self._realm = (params["realm"], params.get("service", ""))
        return params

    def _auth_headers(self, path: str, method: str, challenge_scope: str | None = None) -> dict:
        m = _REPO.match(path)
        scope = challenge_scope or (f"repository:{m.group(1)}:pull,push" if m else None)
        if not self.username:
            return {}
        if scope is None:  # e.g. /v2/ ping
            return self._basic()
        cached = self._tokens.get(scope)
        if cached and cached[1] > time.time():
            return {"Authorization": "Bearer " + cached[0]}
        self._discover()
        if not self._realm:  # registry uses basic auth
            return self._basic()
        return {"Authorization": "Bearer " + self._fetch_token(*self._realm, scope)}

    # -- requests
    def open(self, method: str, path: str, data=None, headers: dict | None = None):
        """Open `path` (relative to the registry, or an absolute URL such as an upload Location)."""
        url = path if path.startswith("http") else self.base + path
        url_path = urllib.parse.urlparse(url).path
        challenge_scope = None
        for attempt in (0, 1):
            h = {**(headers or {}), **self._auth_headers(url_path, method, challenge_scope)}
            req = urllib.request.Request(url, data=data, method=method, headers=h)
            try:
                return urllib.request.urlopen(req, timeout=self.timeout)
            except urllib.error.HTTPError as exc:
                if exc.code != 401 or attempt == 1:
                    raise
                # token missing/expired/insufficient: learn the scope the registry wants and retry once
                params = self._learn(exc.headers.get("WWW-Authenticate", ""))
                self._tokens.clear()
                challenge_scope = params.get("scope")
                if hasattr(data, "seek"):
                    data.seek(0)
        raise AssertionError("unreachable")  # pragma: no cover

    def read(self, method: str, path: str, data=None, headers: dict | None = None) -> bytes:
        with self.open(method, path, data, headers) as resp:
            return resp.read()
