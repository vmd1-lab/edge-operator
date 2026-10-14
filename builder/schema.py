"""Validation and normalisation of edge-serve.yml and wrangler configs.

Everything that ends up in generated nginx / workerd config passes through here
first, so repo content can never inject directives.
"""
import json
import posixpath
import re
from typing import Any

import yaml

ENGINES = {"hugo", "node", "bun", "static", "custom"}
ENGINE_DEFAULTS = {
    "hugo": {"install": None, "command": "hugo --gc --minify", "output_dir": "public"},
    "node": {"install": "npm ci", "command": "npm run build", "output_dir": "dist"},
    "bun": {"install": "bun install", "command": "bun run build", "output_dir": "dist"},
    "static": {"install": None, "command": None, "output_dir": "."},
    "custom": {"install": None, "command": None, "output_dir": "."},
}
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
MAX_BODY = 16 * 1024

HEADER_NAME = re.compile(r"^[A-Za-z0-9-]+$")
SAFE_PATH = re.compile(r"^/[^\s\"';{}$\\]*$")
ERROR_PATH = re.compile(r"^/[A-Za-z0-9._~/-]*$")
CONTENT_TYPE = re.compile(r"^[\w.+-]+/[\w.+-]+(;\s*[\w.=-]+)*$")
ROUTE_PATH = re.compile(r"^(=|\^~|~\*?)?\s*(/[^\s\"';{}$]*)$")
EXTENSION = re.compile(r"^\.[A-Za-z0-9]+$")
INDEX_NAME = re.compile(r"^[A-Za-z0-9._-]+$")


class ConfigError(ValueError):
    pass


def _check_keys(obj: dict, allowed: set, where: str):
    if not isinstance(obj, dict):
        raise ConfigError(f"{where} must be a mapping")
    extra = set(obj) - allowed
    if extra:
        raise ConfigError(f"{where}: unknown key(s) {sorted(extra)}")


def _no_control(value: str, where: str):
    if re.search(r"[\x00-\x08\x0a-\x1f\x7f]", value):
        raise ConfigError(f"{where} contains control characters")


def safe_relpath(value: str, where: str) -> str:
    """A repo-relative directory that cannot escape the repo."""
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where} must be a non-empty string")
    if value.startswith("/") or "\\" in value or "\x00" in value:
        raise ConfigError(f"{where} must be a relative path inside the repo")
    norm = posixpath.normpath(value)
    if norm == ".." or norm.startswith("../"):
        raise ConfigError(f"{where} must not escape the repo")
    return norm


def parse_edge_serve(text: str) -> dict:
    """Parse the contents of an edge-serve.yml file."""
    try:
        raw = yaml.safe_load(text) or {}
    except yaml.YAMLError as exc:
        raise ConfigError(f"edge-serve.yml is not valid YAML: {exc}") from exc
    return parse_edge_serve_obj(raw, "edge-serve.yml")


def parse_edge_serve_obj(raw: dict, where: str = "spec.serve") -> dict:
    """Validate an already-parsed serve config (the same schema as edge-serve.yml; `spec.serve` on an EdgeSite)."""
    _check_keys(raw, {"version", "build", "serving"}, where)
    if str(raw.get("version", "1")) != "1":
        raise ConfigError(f"{where}: only version \"1\" is supported")
    return {"version": "1", "build": _build(raw.get("build") or {}),
            "serving": _serving(raw.get("serving") or {})}


def _build(b: dict) -> dict:
    _check_keys(b, {"engine", "install", "command", "output_dir", "working_dir"}, "build")
    engine = b.get("engine", "static")
    if engine not in ENGINES:
        raise ConfigError(f"build.engine must be one of {sorted(ENGINES)}")
    d = ENGINE_DEFAULTS[engine]
    out = {"engine": engine}
    for key in ("install", "command"):
        val = b.get(key, d[key])
        if val is not None and not isinstance(val, str):
            raise ConfigError(f"build.{key} must be a string")
        out[key] = val
    if engine == "custom" and not out["command"]:
        raise ConfigError("build.command is required for engine 'custom'")
    out["working_dir"] = safe_relpath(b.get("working_dir", "."), "build.working_dir")
    out["output_dir"] = safe_relpath(b.get("output_dir", d["output_dir"]), "build.output_dir")
    return out


def _serving(s: dict) -> dict:
    _check_keys(s, {"clean_urls", "index", "extensions", "error_pages", "headers",
                    "redirects", "routes"}, "serving")
    out: dict[str, Any] = {}
    out["clean_urls"] = bool(s.get("clean_urls", True))
    out["index"] = s.get("index", "index.html")
    if not isinstance(out["index"], str) or not INDEX_NAME.match(out["index"]):
        raise ConfigError("serving.index must be a plain file name")
    exts = s.get("extensions", [])
    if not isinstance(exts, list) or not all(isinstance(e, str) and EXTENSION.match(e) for e in exts):
        raise ConfigError("serving.extensions must be a list like ['.json']")
    out["extensions"] = exts

    pages = s.get("error_pages", {}) or {}
    if not isinstance(pages, dict):
        raise ConfigError("serving.error_pages must be a mapping")
    out["error_pages"] = {}
    for code, path in pages.items():
        try:
            code = int(code)
        except (TypeError, ValueError):
            raise ConfigError(f"serving.error_pages: bad status {code!r}") from None
        if not 400 <= code <= 599:
            raise ConfigError(f"serving.error_pages: {code} must be 400-599")
        if not isinstance(path, str) or not ERROR_PATH.match(path):
            raise ConfigError(f"serving.error_pages[{code}] must be an absolute path")
        out["error_pages"][code] = path

    out["headers"] = []
    for i, rule in enumerate(s.get("headers", []) or []):
        _check_keys(rule, {"pattern", "headers"}, f"serving.headers[{i}]")
        out["headers"].append({"pattern": _regex(rule.get("pattern"), f"serving.headers[{i}].pattern"),
                               "headers": _headers(rule.get("headers"), f"serving.headers[{i}].headers")})

    out["redirects"] = []
    for i, r in enumerate(s.get("redirects", []) or []):
        _check_keys(r, {"from", "to", "status"}, f"serving.redirects[{i}]")
        src, dst = r.get("from"), r.get("to")
        if not isinstance(src, str) or not SAFE_PATH.match(src):
            raise ConfigError(f"serving.redirects[{i}].from must be an absolute path")
        if not isinstance(dst, str) or not (SAFE_PATH.match(dst) or re.match(r"^https?://[^\s\"';{}$\\]+$", dst)):
            raise ConfigError(f"serving.redirects[{i}].to must be a path or http(s) URL")
        status = int(r.get("status", 301))
        if status not in REDIRECT_STATUSES:
            raise ConfigError(f"serving.redirects[{i}].status must be one of {sorted(REDIRECT_STATUSES)}")
        out["redirects"].append({"from": src, "to": dst, "status": status})

    out["routes"] = []
    for i, r in enumerate(s.get("routes", []) or []):
        _check_keys(r, {"path", "content_type", "cors", "return", "headers"}, f"serving.routes[{i}]")
        m = ROUTE_PATH.match(str(r.get("path", "")).strip())
        if not m:
            raise ConfigError(f"serving.routes[{i}].path must look like '= /path' or '/prefix'")
        ret = r.get("return")
        _check_keys(ret, {"status", "body"}, f"serving.routes[{i}].return")
        status = int(ret.get("status", 200))
        if not 100 <= status <= 599:
            raise ConfigError(f"serving.routes[{i}].return.status out of range")
        body = ret.get("body", "")
        if not isinstance(body, str):
            body = json.dumps(body, separators=(",", ":"))
        if len(body.encode()) > MAX_BODY:
            raise ConfigError(f"serving.routes[{i}].return.body exceeds {MAX_BODY} bytes")
        _no_control(body.replace("\n", " ").replace("\t", " "), f"serving.routes[{i}].return.body")
        ctype = r.get("content_type", "text/plain")
        if not isinstance(ctype, str) or not CONTENT_TYPE.match(ctype):
            raise ConfigError(f"serving.routes[{i}].content_type is not a valid media type")
        out["routes"].append({
            "modifier": m.group(1) or "", "path": m.group(2), "content_type": ctype,
            "cors": bool(r.get("cors", False)), "status": status, "body": body,
            "headers": _headers(r.get("headers", {}) or {}, f"serving.routes[{i}].headers", allow_empty=True),
        })
    return out


def _regex(value, where: str) -> str:
    if not isinstance(value, str) or not value:
        raise ConfigError(f"{where} must be a non-empty regex string")
    if re.search(r"[\"'\x00-\x1f\x7f]", value):
        raise ConfigError(f"{where} contains forbidden characters")
    try:
        re.compile(value)
    except re.error as exc:
        raise ConfigError(f"{where} is not a valid regex: {exc}") from exc
    return value


def _headers(h, where: str, allow_empty: bool = False) -> dict:
    if not isinstance(h, dict) or (not h and not allow_empty):
        raise ConfigError(f"{where} must be a non-empty mapping")
    out = {}
    for name, value in h.items():
        if not isinstance(name, str) or not HEADER_NAME.match(name):
            raise ConfigError(f"{where}: invalid header name {name!r}")
        value = str(value)
        _no_control(value, f"{where}[{name}]")
        out[name] = value
    return out


# --------------------------------------------------------------------------- wrangler

WRANGLER_FILES = ("wrangler.toml", "wrangler.json", "wrangler.jsonc", "wrangler.yaml", "wrangler.yml")

# Bindings / features with no self-hosted equivalent (yet). Presence is a build error.
UNSUPPORTED_KEYS = {
    "kv_namespaces": "KV", "d1_databases": "D1", "r2_buckets": "R2", "durable_objects": "Durable Objects",
    "queues": "Queues", "services": "service bindings", "ai": "Workers AI", "vectorize": "Vectorize",
    "hyperdrive": "Hyperdrive", "browser": "Browser Rendering", "analytics_engine_datasets": "Analytics Engine",
    "send_email": "Email", "assets": "static assets binding", "dispatch_namespaces": "Dispatch namespaces",
    "mtls_certificates": "mTLS", "pipelines": "Pipelines", "images": "Images", "version_metadata": "version_metadata",
    "unsafe": "unsafe bindings", "rules": "module rules", "tail_consumers": "tail consumers",
    "workflows": "Workflows", "migrations": "Durable Object migrations", "containers": "Containers",
}
ENV_NONINHERITABLE = {"vars"}


def strip_jsonc(text: str) -> str:
    """Remove // and /* */ comments and trailing commas outside of strings."""
    out, i, n, in_str = [], 0, len(text), False
    while i < n:
        c = text[i]
        if in_str:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 1
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
            out.append(c)
        elif text.startswith("//", i):
            while i < n and text[i] != "\n":
                i += 1
            continue
        elif text.startswith("/*", i):
            end = text.find("*/", i + 2)
            i = n if end < 0 else end + 1
        else:
            out.append(c)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def load_wrangler(filename: str, text: str) -> dict:
    try:
        if filename.endswith(".toml"):
            import tomllib
            return tomllib.loads(text)
        if filename.endswith((".yaml", ".yml")):
            return yaml.safe_load(text) or {}
        return json.loads(strip_jsonc(text))
    except Exception as exc:  # noqa: BLE001 - surface any parse error as a config error
        raise ConfigError(f"{filename} could not be parsed: {exc}") from exc


def normalise_wrangler(raw: dict, env: str | None = None) -> dict:
    """Resolve [env.x] and return the subset the self-hosted runtime understands."""
    cfg = dict(raw)
    envs = cfg.pop("env", {}) or {}
    if env:
        if env not in envs:
            raise ConfigError(f"wrangler config has no environment '{env}'")
        over = envs[env]
        for k in ENV_NONINHERITABLE:
            cfg.pop(k, None)
        cfg.update(over)
    problems = sorted(f"{UNSUPPORTED_KEYS[k]} ({k})" for k in cfg if k in UNSUPPORTED_KEYS and cfg[k])
    if problems:
        raise ConfigError("unsupported Worker features/bindings: " + ", ".join(problems))
    vars_ = cfg.get("vars", {}) or {}
    if not isinstance(vars_, dict):
        raise ConfigError("wrangler 'vars' must be a mapping")
    for k in vars_:
        if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k):
            raise ConfigError(f"wrangler var name {k!r} is not a valid binding name")
    crons = ((cfg.get("triggers") or {}).get("crons")) or []
    for c in crons:
        if not isinstance(c, str) or len(c.split()) != 5 or re.search(r"[^\w\s*/,\-?#]", c):
            raise ConfigError(f"invalid cron trigger {c!r} (need 5 fields)")
    flags = cfg.get("compatibility_flags", []) or []
    if not all(isinstance(f, str) and re.match(r"^[a-z0-9_]+$", f) for f in flags):
        raise ConfigError("invalid compatibility_flags")
    date = str(cfg.get("compatibility_date", "2024-01-01"))
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", date):
        raise ConfigError("compatibility_date must be YYYY-MM-DD")
    return {"name": cfg.get("name"), "main": cfg.get("main"), "compatibility_date": date,
            "compatibility_flags": flags, "vars": vars_, "crons": crons,
            "build_command": ((cfg.get("build") or {}).get("command"))}
