#!/usr/bin/env python3
"""edge-services builder: clone a repo, build it, emit a site image context.

Runs as the init container of a build Job (on uk-home nodes only). Output layout:

    <out>/ctx/Dockerfile            FROM scratch + COPY rootfs/ /
    <out>/ctx/rootfs/sites/<domain>/...                 static assets
    <out>/ctx/rootfs/workers/<name>/{entry,user}.js     bundled Worker
    <out>/ctx/rootfs/edge/<name>/{meta.json,server.conf,service.capnp,socket.capnp}
"""
import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import schema
from render import render_server, worker_service, worker_socket, workerd_config

HERE = Path(__file__).resolve().parent
BUILD_TIMEOUT = int(os.environ.get("EDGE_BUILD_TIMEOUT", "900"))


def log(msg: str):
    print(f"[builder] {msg}", flush=True)


def run(cmd, cwd: Path, env: dict, timeout: int = BUILD_TIMEOUT, shell: bool = True):
    log(f"$ {cmd if isinstance(cmd, str) else ' '.join(cmd)}  (cwd={cwd})")
    proc = subprocess.run(cmd, cwd=cwd, env=env, shell=shell, timeout=timeout)
    if proc.returncode != 0:
        raise schema.ConfigError(f"command failed with exit code {proc.returncode}: {cmd}")


def clean_env(work: Path) -> dict:
    home = work / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if k in ("PATH", "LANG", "LC_ALL", "TZ", "NODE_OPTIONS")}  # no GIT_TOKEN etc.
    env.update(HOME=str(home), CI="true", WRANGLER_SEND_METRICS="false", HUGO_ENVIRONMENT="production",
               npm_config_cache=str(home / ".npm"), NO_UPDATE_NOTIFIER="1")
    return env


def clone(repo: str, branch: str, dest: Path, token: str | None = None) -> str:
    cmd = ["git"]
    if token:
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        cmd += ["-c", f"http.extraHeader=Authorization: Basic {basic}"]
    cmd += ["clone", "--depth", "1", "--branch", branch, "--single-branch", repo, str(dest)]
    log(f"cloning {repo}@{branch}")
    subprocess.run(cmd, check=True, timeout=300, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    return subprocess.check_output(["git", "-C", str(dest), "rev-parse", "HEAD"], text=True).strip()


def contained(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def copy_tree(src: Path, dst: Path, root: Path, skip=(".git",)):
    """Copy src to dst, dereferencing symlinks but never following any outside `root`."""
    dst.mkdir(parents=True, exist_ok=True)
    for entry in sorted(src.iterdir()):
        if entry.name in skip:
            continue
        if not contained(entry, root):
            log(f"skipping {entry} (symlink escapes the repository)")
            continue
        target = dst / entry.name
        if entry.is_dir():
            copy_tree(entry, target, root, skip=())
        elif entry.is_file():
            shutil.copy2(entry, target)


def validate_nginx(conf: str, work: Path):
    """`nginx -t` over the rendered server block (inside a minimal http{} wrapper)."""
    binary = shutil.which("nginx") or "/usr/sbin/nginx"
    if not os.path.exists(binary):
        log("nginx not found; skipping config validation")
        return
    d = work / "nginx-test"
    d.mkdir(parents=True, exist_ok=True)
    # `nginx -t` really binds listen sockets; use a unix socket so it needs no privileges and no free port
    (d / "site.conf").write_text(re.sub(r"listen\s+80\s*;", f"listen unix:{d}/nginx.sock;", conf))
    (d / "nginx.conf").write_text(
        f"pid {d}/nginx.pid;\nerror_log stderr;\nevents {{}}\n"
        f"http {{\n  access_log off;\n  geo $dollar {{ default \"$\"; }}\n"
        f"  client_body_temp_path {d}/b; proxy_temp_path {d}/p; fastcgi_temp_path {d}/f;\n"
        f"  uwsgi_temp_path {d}/u; scgi_temp_path {d}/s;\n  include {d}/site.conf;\n}}\n")
    res = subprocess.run([binary, "-t", "-c", str(d / "nginx.conf")], capture_output=True, text=True, timeout=60)
    if res.returncode != 0:
        raise schema.ConfigError("nginx rejected the generated config: " + (res.stderr or res.stdout)[-1200:])
    log("nginx validated site config")


def workerd_date(binary: str) -> str | None:
    try:
        out = subprocess.check_output([binary, "--version"], text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", out)
    if m:
        return m.group(0)
    m = re.search(r"\b1\.(\d{4})(\d{2})(\d{2})\.", out)
    return f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None


# ----------------------------------------------------------------------------- static

def find_serve_file(proj: Path) -> Path | None:
    for name in ("edge-serve.yml", "edge-serve.yaml"):
        if (proj / name).is_file():
            return proj / name
    return None


def load_serve(inline: dict | None, proj: Path) -> tuple[dict, str]:
    """The serve config: `spec.serve` on the EdgeSite is the default source; the repo's edge-serve.yml is the fallback."""
    if inline is not None:
        return schema.parse_edge_serve_obj(inline, "spec.serve"), "spec.serve (EdgeSite)"
    f = find_serve_file(proj)
    if f is None:
        raise schema.ConfigError("no serve config: set spec.serve on the EdgeSite or add edge-serve.yml to the repo")
    return schema.parse_edge_serve(f.read_text()), f"{f.name} (repo)"


def build_static(a, proj: Path, repo: Path, cfg: dict, env: dict, rootfs: Path,
                 allow_commands: bool = True) -> dict:
    b = cfg["build"]
    if not allow_commands and (b["install"] or b["command"]):
        raise schema.ConfigError("this build runs commands and cannot use the no-command fast path")
    workdir = proj / b["working_dir"]
    if not workdir.is_dir() or not contained(workdir, repo):
        raise schema.ConfigError(f"build.working_dir '{b['working_dir']}' not found in repo")
    for key in ("install", "command"):
        if b[key]:
            run(b[key], workdir, env)
    outdir = workdir / b["output_dir"]
    if not outdir.is_dir() or not contained(outdir, repo):
        raise schema.ConfigError(f"build.output_dir '{b['output_dir']}' was not produced (looked in {outdir})")
    dest = rootfs / "sites" / a.domain
    copy_tree(outdir, dest, repo)
    if not any(dest.iterdir()):
        raise schema.ConfigError("output directory is empty")
    for page in cfg["serving"]["error_pages"].values():
        if not (dest / page.lstrip("/")).exists():
            log(f"warning: error page {page} does not exist in output")
    conf = render_server("static", a.name, a.domain, a.aliases, cfg["serving"])
    validate_nginx(conf, Path(a.work))
    (rootfs / "edge" / a.name / "server.conf").write_text(conf)
    return {"crons": []}


# ----------------------------------------------------------------------------- worker

def find_wrangler(proj: Path) -> Path:
    found = [proj / f for f in schema.WRANGLER_FILES if (proj / f).is_file()]
    if not found:
        raise schema.ConfigError("no wrangler config found")
    return found[0]


def bundle_worker(a, proj: Path, wrangler_cfg: Path, norm: dict, env: dict, work: Path) -> Path:
    if (proj / "package.json").is_file():
        if (proj / "bun.lock").is_file() or (proj / "bun.lockb").is_file():
            run("bun install --frozen-lockfile", proj, env)
        elif (proj / "package-lock.json").is_file():
            run("npm ci", proj, env)
        else:
            run("npm install --no-audit --no-fund", proj, env)
    local = proj / "node_modules" / ".bin" / "wrangler"
    wrangler = str(local) if local.exists() else "wrangler"
    outdir = work / "wrangler-out"
    cmd = [wrangler, "deploy", "--dry-run", "--outdir", str(outdir), "--config", str(wrangler_cfg)]
    if a.env:
        cmd += ["--env", a.env]
    run(cmd, proj, env, shell=False)
    files = sorted(p for p in outdir.rglob("*") if p.is_file() and p.suffix not in (".map", ".md"))
    js = [p for p in files if p.suffix in (".js", ".mjs")]
    stem = Path(norm["main"] or "index").stem
    chosen = next((p for p in js if p.stem == stem), js[0] if len(js) == 1 else None)
    extra = [p.name for p in files if p != chosen]
    if chosen is None or extra:
        raise schema.ConfigError(
            "Worker bundle must be a single JS module; wrangler produced: " + ", ".join(p.name for p in files))
    return chosen


def build_worker(a, proj: Path, repo: Path, env: dict, rootfs: Path, work: Path) -> dict:
    wr = find_wrangler(proj)
    norm = schema.normalise_wrangler(schema.load_wrangler(wr.name, wr.read_text()), a.env or None)
    bundled = bundle_worker(a, proj, wr, norm, env, work)
    wdir = rootfs / "workers" / a.name
    wdir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bundled, wdir / "user.js")
    shutil.copy2(HERE / "worker_wrapper.js", wdir / "entry.js")

    date = norm["compatibility_date"]
    supported = workerd_date(os.environ.get("WORKERD_BIN", "workerd"))
    if supported and date > supported:
        log(f"warning: compatibility_date {date} is newer than workerd ({supported}); clamping")
        date = supported
    secret_keys = [k for k in a.secret_keys.split(",") if k]
    service = worker_service(a.name, norm, secret_keys, date)
    socket = worker_socket(a.name)
    edge = rootfs / "edge" / a.name
    (edge / "service.capnp").write_text(service)
    (edge / "socket.capnp").write_text(socket)
    conf = render_server("worker", a.name, a.domain, a.aliases)
    validate_nginx(conf, Path(a.work))
    (edge / "server.conf").write_text(conf)
    validate_worker(a.name, norm, secret_keys, date, wdir, work)
    return {"crons": norm["crons"]}


def validate_worker(name, norm, secret_keys, date, wdir: Path, work: Path):
    """Compile the generated workerd config against the real binary, if present."""
    binary = shutil.which(os.environ.get("WORKERD_BIN", "workerd"))
    if not binary:
        log("workerd not found; skipping config validation")
        return
    root = work / "validate"
    (root / name).mkdir(parents=True, exist_ok=True)
    for f in ("entry.js", "user.js"):
        shutil.copy2(wdir / f, root / name / f)
    svc = worker_service(name, norm, secret_keys, date)
    cfg = workerd_config([svc], [worker_socket(name)])
    cfg_file = root / "config.capnp"
    cfg_file.write_text(cfg)
    res = subprocess.run([binary, "compile", str(cfg_file)], capture_output=True, timeout=120)
    if res.returncode != 0:  # compile writes the binary to stdout; only stderr is text
        raise schema.ConfigError("workerd rejected the Worker config: " + res.stderr.decode(errors="replace")[-1500:])
    log("workerd validated Worker config")


# ----------------------------------------------------------------------------- main

def detect_type(proj: Path, requested: str, inline_serve: bool = False) -> str:
    has_static = inline_serve or find_serve_file(proj) is not None
    has_worker = any((proj / f).is_file() for f in schema.WRANGLER_FILES)
    if requested != "auto":
        return requested
    if has_static and has_worker:
        raise schema.ConfigError("both a serve config and a wrangler config exist; set spec.type explicitly")
    if has_static:
        return "static"
    if has_worker:
        return "worker"
    raise schema.ConfigError("no serve config (spec.serve or edge-serve.yml) and no wrangler config found")


def make_rootfs(out: Path, name: str) -> tuple[Path, Path]:
    """Create the site image context (`ctx/Dockerfile` + `ctx/rootfs/{sites,workers,edge/<name>}`)."""
    ctx = out / "ctx"
    rootfs = ctx / "rootfs"
    for d in ("sites", "workers", f"edge/{name}"):
        (rootfs / d).mkdir(parents=True, exist_ok=True)
        (rootfs / d / ".keep").touch()
    (ctx / "Dockerfile").write_text("FROM scratch\nCOPY rootfs/ /\n")
    return ctx, rootfs


def write_meta(rootfs: Path, a, kind: str, sha: str, crons: list):
    meta = {"name": a.name, "type": kind, "domain": a.domain, "aliases": a.aliases, "sha": sha, "crons": crons}
    (rootfs / "edge" / a.name / "meta.json").write_text(json.dumps(meta, indent=1))


def cmd_build(a) -> dict:
    out = Path(a.out)
    work = Path(a.work)
    work.mkdir(parents=True, exist_ok=True)
    repo = work / "repo"
    sha = clone(a.repo, a.branch, repo, os.environ.get("GIT_TOKEN"))
    proj = repo / schema.safe_relpath(a.path or ".", "spec.path")
    if not proj.is_dir() or not contained(proj, repo):
        raise schema.ConfigError(f"path '{a.path}' does not exist in the repository")
    env = clean_env(work)
    inline = json.loads(a.serve_config) if a.serve_config else None
    kind = detect_type(proj, a.type, inline is not None)

    ctx, rootfs = make_rootfs(out, a.name)

    if kind == "static":
        cfg, source = load_serve(inline, proj)
        log(f"serve config: {source}")
        info = build_static(a, proj, repo, cfg, env, rootfs)
    else:
        info = build_worker(a, proj, repo, env, rootfs, work)

    write_meta(rootfs, a, kind, sha, info["crons"])
    log(f"built {a.name} ({kind}) at {sha[:8]}")
    return {"sha": sha, "type": kind, "crons": info["crons"]}


def main():
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--name", required=True)
    b.add_argument("--domain", required=True)
    b.add_argument("--aliases", default="", type=lambda s: [x for x in s.split(",") if x])
    b.add_argument("--repo", required=True)
    b.add_argument("--branch", default="main")
    b.add_argument("--path", default="")
    b.add_argument("--type", default="auto", choices=["auto", "static", "worker"])
    b.add_argument("--env", default="")
    b.add_argument("--secret-keys", default="")
    b.add_argument("--serve-config", default=os.environ.get("EDGE_SERVE_CONFIG", ""),
                   help="JSON of spec.serve (default source of the serve config); empty = use the repo's edge-serve.yml")
    b.add_argument("--out", default="/out")
    b.add_argument("--work", default="/work")
    b.add_argument("--termination-file", default="/dev/termination-log")
    a = p.parse_args()
    try:
        result = cmd_build(a)
    except (schema.ConfigError, subprocess.SubprocessError) as exc:
        msg = f"ERROR: {exc}"
        log(msg)
        _terminate(a.termination_file, {"error": str(exc)[:3000]})
        sys.exit(1)
    _terminate(a.termination_file, result)


def _terminate(path: str, payload: dict):
    try:
        Path(path).write_text(json.dumps(payload)[:3800])
    except OSError:
        print(json.dumps(payload))


if __name__ == "__main__":
    main()
