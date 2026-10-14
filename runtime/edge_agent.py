#!/usr/bin/env python3
"""edge-agent: PID 1 of the edge pod. Supervises nginx (+ workerd) and keeps site content in sync.

The desired state is a small manifest (ConfigMap volume, written by the edge-operator):

    {"version": "ab12cd34", "registry": "https://registry.example.com",
     "sites": [{"name": "docs", "repo": "edge/site-docs", "digest": "sha256:...", "type": "static", ...}]}

For every site the agent fetches the (single-layer) site image straight from the registry over HTTPS (token auth with the
credentials in EDGE_REGISTRY_USERNAME / EDGE_REGISTRY_PASSWORD), verifies it by digest, unpacks it into a content-addressed store, assembles a new "generation"
(symlinks + nginx/workerd config), validates it with `nginx -t`, atomically swaps /srv/edge/current and
reloads nginx. Nothing is pulled by the kubelet and no pod restarts. A failed update keeps serving the
previous generation.
"""
import hashlib
import http.server
import json
import os
import posixpath
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from bundle import assemble  # noqa: E402
from registry_client import RegistryClient  # noqa: E402

ROOT = Path(os.environ.get("EDGE_ROOT", "/srv/edge"))
MANIFEST = Path(os.environ.get("EDGE_MANIFEST", "/etc/edge-manifest/manifest.json"))
BASE_NGINX = Path(os.environ.get("EDGE_BASE_NGINX", "/etc/nginx/nginx.conf"))
NGINX_BIN = os.environ.get("NGINX_BIN", "nginx")
WORKERD_BIN = os.environ.get("WORKERD_BIN", "/usr/local/bin/workerd")
STATUS_PORT = int(os.environ.get("EDGE_STATUS_PORT", "9100"))
MAX_BYTES = int(os.environ.get("EDGE_MAX_BYTES", str(1 << 30)))
POLL = float(os.environ.get("EDGE_POLL_SECONDS", "2"))
RETRY = float(os.environ.get("EDGE_RETRY_SECONDS", "20"))
ACCEPT = ", ".join(["application/vnd.oci.image.manifest.v1+json",
                    "application/vnd.docker.distribution.manifest.v2+json"])
EMPTY = {"version": "0", "registry": "", "sites": []}


def log(msg: str):
    print(f"[edge-agent] {msg}", flush=True)


# ------------------------------------------------------------------ fetching and unpacking

def safe_extract(tf: tarfile.TarFile, dest: Path, budget: list):
    """Extract regular files and directories only; never write outside `dest`."""
    dest = dest.resolve()
    for m in tf:
        name = posixpath.normpath(m.name).lstrip("/")
        if name in ("", "."):
            continue
        if name == ".." or name.startswith("../") or "\x00" in name:
            raise ValueError(f"unsafe path in layer: {m.name!r}")
        target = (dest / name).resolve()
        if dest != target and dest not in target.parents:
            raise ValueError(f"path escapes the store: {m.name!r}")
        if m.isdir():
            target.mkdir(parents=True, exist_ok=True)
            os.chmod(target, 0o755)
        elif m.isfile():
            budget[0] -= m.size
            if budget[0] < 0:
                raise ValueError("layer exceeds the size limit")
            target.parent.mkdir(parents=True, exist_ok=True)
            with tf.extractfile(m) as src, open(target, "wb") as out:
                shutil.copyfileobj(src, out)
            os.chmod(target, 0o755 if m.mode & 0o111 else 0o644)
        # symlinks, hardlinks and device nodes are ignored


def fetch_site(client: RegistryClient, site: dict) -> Path:
    """Return the store directory for site@digest, downloading it if needed."""
    digest = site["digest"]
    store = ROOT / "store" / f"{site['name']}@{digest.replace(':', '-')}"
    if store.is_dir():
        return store
    base = f"/v2/{site['repo']}"
    body = client.read("GET", f"{base}/manifests/{digest}", headers={"Accept": ACCEPT})
    if "sha256:" + hashlib.sha256(body).hexdigest() != digest:
        raise ValueError(f"manifest digest mismatch for {site['name']}")
    layers = json.loads(body).get("layers", [])
    staging = Path(tempfile.mkdtemp(prefix=f".{site['name']}-", dir=ROOT / "store"))
    try:
        budget = [MAX_BYTES]
        for layer in layers:
            with tempfile.NamedTemporaryFile(dir=ROOT / "tmp") as blob:
                h = hashlib.sha256()
                with client.open("GET", f"{base}/blobs/{layer['digest']}") as resp:
                    for chunk in iter(lambda: resp.read(1 << 20), b""):
                        h.update(chunk)
                        blob.write(chunk)
                if "sha256:" + h.hexdigest() != layer["digest"]:
                    raise ValueError(f"layer digest mismatch for {site['name']}")
                blob.flush()
                with tarfile.open(blob.name, "r:*") as tf:
                    safe_extract(tf, staging, budget)
        os.chmod(staging, 0o755)
        os.rename(staging, store)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    log(f"fetched {site['name']}@{digest[:19]}")
    return store


# ------------------------------------------------------------------ generations

def build_generation(manifest: dict, stores: dict) -> Path:
    gen = ROOT / "gens" / manifest["version"]
    shutil.rmtree(gen, ignore_errors=True)
    for d in ("in", "sites", "workers"):
        (gen / d).mkdir(parents=True)
    for name, store in stores.items():
        (gen / "in" / name).symlink_to(store / "edge" / name)
        sites_dir = store / "sites"
        for d in sorted(sites_dir.iterdir()) if sites_dir.is_dir() else []:
            if d.is_dir():
                (gen / "sites" / d.name).symlink_to(d)
        worker_dir = store / "workers" / name
        if worker_dir.is_dir():
            (gen / "workers" / name).symlink_to(worker_dir)
    out = gen / "_out"
    assemble(gen / "in", out)
    shutil.move(str(out / "nginx"), gen / "nginx")
    shutil.move(str(out / "workerd.capnp"), gen / "workers" / "workerd.capnp")
    shutil.rmtree(out)
    conf = BASE_NGINX.read_text().replace("/srv/edge/current/", f"{gen}/")
    (gen / "nginx.conf").write_text(conf)
    return gen


def check_nginx(gen: Path):
    res = subprocess.run([NGINX_BIN, "-t", "-c", str(gen / "nginx.conf")], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError("nginx -t failed: " + (res.stderr or res.stdout)[-800:])


def swap_current(gen: Path):
    tmp = ROOT / "current.tmp"
    if tmp.is_symlink() or tmp.exists():
        tmp.unlink()
    tmp.symlink_to(gen)
    os.replace(tmp, ROOT / "current")


def worker_signature(manifest: dict) -> str:
    return json.dumps(sorted((s["name"], s["digest"]) for s in manifest["sites"] if s.get("type") == "worker"))


# ------------------------------------------------------------------ supervisor

class Agent:
    def __init__(self):
        self.nginx: subprocess.Popen | None = None
        self.workerd: subprocess.Popen | None = None
        self.client: RegistryClient | None = None
        self.applied = EMPTY
        self.previous = EMPTY
        self.attempting = ""
        self.error = ""
        self.worker_sig = "[]"
        self.last_raw = None
        self.next_try = 0.0
        self.stopping = False

    # -- manifest
    def read_manifest(self):
        try:
            raw = MANIFEST.read_text()
        except OSError:  # no manifest published yet: serve nothing (404s + /health)
            return "", EMPTY
        try:
            data = json.loads(raw)
            if not isinstance(data.get("sites", []), list) or not data.get("version"):
                raise ValueError("missing version/sites")
            return raw, data
        except ValueError as exc:
            self.error = f"invalid manifest: {exc}"
            return raw, None

    def registry_client(self, url: str) -> RegistryClient:
        if self.client is None or self.client.base != url.rstrip("/"):
            self.client = RegistryClient(url, os.environ.get("EDGE_REGISTRY_USERNAME"),
                                         os.environ.get("EDGE_REGISTRY_PASSWORD"))
        return self.client

    # -- apply
    def apply(self, manifest: dict):
        self.attempting = manifest["version"]
        client = self.registry_client(manifest["registry"])
        stores = {s["name"]: fetch_site(client, s) for s in manifest["sites"]}
        gen = build_generation(manifest, stores)
        check_nginx(gen)
        swap_current(gen)
        if self.nginx and self.nginx.poll() is None:
            self.nginx.send_signal(signal.SIGHUP)
        self.previous, self.applied = self.applied, manifest
        self.sync_workerd(manifest)
        self.gc()
        self.error = ""
        log(f"applied manifest {manifest['version']} ({len(manifest['sites'])} site(s))")

    def gc(self):
        keep_stores = {f"{s['name']}@{s['digest'].replace(':', '-')}"
                       for m in (self.applied, self.previous) for s in m["sites"]}
        for d in (ROOT / "store").iterdir():
            if d.name not in keep_stores:
                shutil.rmtree(d, ignore_errors=True)
        keep_gens = {self.applied["version"], self.previous["version"]}
        for d in (ROOT / "gens").iterdir():
            if d.name not in keep_gens:
                shutil.rmtree(d, ignore_errors=True)

    # -- processes
    def start_nginx(self):
        self.nginx = subprocess.Popen([NGINX_BIN, "-g", "daemon off;", "-c", str(ROOT / "current" / "nginx.conf")])

    def sync_workerd(self, manifest: dict, force: bool = False):
        sig = worker_signature(manifest)
        if sig == self.worker_sig and not force and (self.workerd is None) == (sig == "[]"):
            return
        self.stop_workerd()
        self.worker_sig = sig
        if sig != "[]":
            cfg = ROOT / "current" / "workers" / "workerd.capnp"
            self.workerd = subprocess.Popen([WORKERD_BIN, "serve", str(cfg)], user=65534, group=65534, umask=0,
                                            cwd=str(cfg.parent))
            log("workerd (re)started")

    def stop_workerd(self):
        if self.workerd and self.workerd.poll() is None:
            self.workerd.terminate()
            try:
                self.workerd.wait(10)
            except subprocess.TimeoutExpired:
                self.workerd.kill()
        self.workerd = None

    def status(self) -> dict:
        return {"version": self.applied["version"], "attempting": self.attempting, "error": self.error,
                "sites": [s["name"] for s in self.applied["sites"]]}

    # -- main loop
    def run(self):
        for d in ("store", "gens", "tmp"):
            (ROOT / d).mkdir(parents=True, exist_ok=True)
        Path("/run/edge").mkdir(parents=True, exist_ok=True)
        os.chmod("/run/edge", 0o1777)
        signal.signal(signal.SIGTERM, self.stop)
        signal.signal(signal.SIGINT, self.stop)
        threading.Thread(target=self.serve_status, daemon=True).start()

        while not self.stopping:
            raw, manifest = self.read_manifest()
            first = not (ROOT / "current").is_symlink()
            if manifest is not None and (manifest["version"] != self.applied["version"] or first) \
                    and time.time() >= self.next_try:
                try:
                    self.apply(manifest)
                except Exception as exc:  # noqa: BLE001 - keep serving the previous generation
                    self.error = f"{type(exc).__name__}: {exc}"[:500]
                    self.next_try = time.time() + RETRY
                    log(f"apply {manifest['version']} failed: {self.error}")
            if self.nginx is None and (ROOT / "current").is_symlink():
                self.start_nginx()  # readiness (/health) only turns true once a generation is live
            if self.nginx and self.nginx.poll() is not None:
                log(f"nginx exited with {self.nginx.returncode}")
                self.stop_workerd()
                sys.exit(self.nginx.returncode or 1)
            if self.workerd and self.workerd.poll() is not None:
                log(f"workerd exited with {self.workerd.returncode}; restarting")
                time.sleep(1)
                self.sync_workerd(self.applied, force=True)
            time.sleep(POLL)
        self.shutdown()

    def stop(self, *_):
        self.stopping = True

    def shutdown(self):
        for p in (self.nginx, self.workerd):
            if p and p.poll() is None:
                p.terminate()
        for p in (self.nginx, self.workerd):
            if p:
                try:
                    p.wait(15)
                except subprocess.TimeoutExpired:
                    p.kill()

    def serve_status(self):
        agent = self

        class H(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                body = json.dumps(agent.status()).encode()
                self.send_response(200 if self.path.startswith("/status") else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        http.server.ThreadingHTTPServer(("0.0.0.0", STATUS_PORT), H).serve_forever()


if __name__ == "__main__":
    Agent().run()
