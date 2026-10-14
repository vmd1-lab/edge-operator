"""Fast path: build plain static sites inside the operator (no Job, no Kaniko).

Only for sites whose edge-serve.yml runs no commands (`engine: static` without install/command). The operator
clones the repo, validates the config with the same code as the builder, packs the site into a single
deterministic layer and pushes it to the in-cluster registry over its HTTP API. Nothing from the repo is executed.
Anything else raises NotEligible and falls back to the build Job.
"""
import gzip
import hashlib
import json
import os
import shutil
import tarfile
import tempfile
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import builder
import schema

MAX_BYTES = int(os.environ.get("FAST_PATH_MAX_BYTES", str(200 << 20)))
MANIFEST_TYPE = "application/vnd.docker.distribution.manifest.v2+json"
CONFIG_TYPE = "application/vnd.docker.container.image.v1+json"
LAYER_TYPE = "application/vnd.docker.image.rootfs.diff.tar.gzip"


class NotEligible(Exception):
    """The site needs the full build Job (commands, Worker, ...)."""


def prepare(spec: dict, name: str, token: str | None, workdir: Path) -> tuple[Path, str]:
    """Clone and render the site into <workdir>/out/ctx/rootfs. Returns (rootfs, commit sha)."""
    work = workdir / "work"
    work.mkdir(parents=True)
    repo = work / "repo"
    sha = builder.clone(spec["repo"], spec.get("branch") or "main", repo, token)
    proj = repo / schema.safe_relpath(spec.get("path") or ".", "spec.path")
    if not proj.is_dir() or not builder.contained(proj, repo):
        raise schema.ConfigError(f"path '{spec.get('path')}' does not exist in the repository")
    kind = builder.detect_type(proj, spec.get("type") or "auto")
    if kind != "static":
        raise NotEligible("Worker sites use the build Job")
    cfg_path = proj / "edge-serve.yml"
    if not cfg_path.is_file():
        cfg_path = proj / "edge-serve.yaml"
    if not cfg_path.is_file():
        raise schema.ConfigError("edge-serve.yml not found in the project directory")
    cfg = schema.parse_edge_serve(cfg_path.read_text())
    if cfg["build"]["install"] or cfg["build"]["command"]:
        raise NotEligible("build runs commands")
    a = SimpleNamespace(name=name, domain=spec["domain"], aliases=spec.get("aliases") or [], work=str(work))
    _, rootfs = builder.make_rootfs(workdir / "out", name)
    builder.build_static(a, proj, repo, cfg_path, builder.clean_env(work), rootfs, allow_commands=False)
    builder.write_meta(rootfs, a, "static", sha, [])
    return rootfs, sha


def pack(rootfs: Path, dest: Path) -> tuple[str, str, int]:
    """Deterministic gzip'd tar of rootfs. Returns (layer digest, diff_id, uncompressed size)."""
    raw = hashlib.sha256()
    total = 0

    with open(dest, "wb") as out:
        gz = gzip.GzipFile(fileobj=out, mode="wb", mtime=0, compresslevel=6)
        class Both:  # hashes the uncompressed stream (diff_id) while feeding gzip
            pos = 0

            def write(self, b):
                raw.update(b)
                self.pos += len(b)
                return gz.write(b)

            def tell(self):
                return self.pos

            def flush(self):
                pass

        try:
            with tarfile.open(fileobj=Both(), mode="w", format=tarfile.GNU_FORMAT) as tf:
                for path in sorted(rootfs.rglob("*")):
                    rel = path.relative_to(rootfs).as_posix()
                    info = tarfile.TarInfo(rel)
                    info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
                    if path.is_dir():
                        info.type, info.mode = tarfile.DIRTYPE, 0o755
                        tf.addfile(info)
                    elif path.is_file():
                        info.size = path.stat().st_size
                        total += info.size
                        if total > MAX_BYTES:
                            raise schema.ConfigError(f"site exceeds the {MAX_BYTES >> 20}MiB fast-path limit")
                        info.mode = 0o755 if path.stat().st_mode & 0o111 else 0o644
                        with open(path, "rb") as f:
                            tf.addfile(info, f)
        finally:
            gz.close()
    h = hashlib.sha256()
    with open(dest, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return "sha256:" + h.hexdigest(), "sha256:" + raw.hexdigest(), total


# ---------------------------------------------------------------- registry push (Docker Registry HTTP API v2)

def _blob_exists(client, repo: str, digest: str) -> bool:
    try:
        client.open("HEAD", f"/v2/{repo}/blobs/{digest}").close()
        return True
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def _upload_blob(client, repo: str, digest: str, data):
    """data: bytes or an open binary file."""
    if _blob_exists(client, repo, digest):
        return
    with client.open("POST", f"/v2/{repo}/blobs/uploads/", data=b"", headers={"Content-Length": "0"}) as resp:
        location = resp.headers["Location"]
    sep = "&" if "?" in location else "?"
    size = len(data) if isinstance(data, bytes) else os.fstat(data.fileno()).st_size
    client.open("PUT", f"{location}{sep}digest={digest}", data=data,
                headers={"Content-Type": "application/octet-stream", "Content-Length": str(size)}).close()


def push(client, repo: str, tag: str, layer_path: Path, layer_digest: str, diff_id: str) -> str:
    """Push a single-layer image; returns the manifest digest."""
    config = json.dumps({"architecture": "amd64", "os": "linux", "config": {},
                         "rootfs": {"type": "layers", "diff_ids": [diff_id]}}, sort_keys=True).encode()
    config_digest = "sha256:" + hashlib.sha256(config).hexdigest()
    with open(layer_path, "rb") as f:
        _upload_blob(client, repo, layer_digest, f)
    _upload_blob(client, repo, config_digest, config)
    manifest = json.dumps({
        "schemaVersion": 2, "mediaType": MANIFEST_TYPE,
        "config": {"mediaType": CONFIG_TYPE, "size": len(config), "digest": config_digest},
        "layers": [{"mediaType": LAYER_TYPE, "size": layer_path.stat().st_size, "digest": layer_digest}],
    }, sort_keys=True).encode()
    client.open("PUT", f"/v2/{repo}/manifests/{tag}", data=manifest,
                headers={"Content-Type": MANIFEST_TYPE, "Content-Length": str(len(manifest))}).close()
    return "sha256:" + hashlib.sha256(manifest).hexdigest()


def build_and_push(spec: dict, name: str, tag: str, token: str | None, client) -> dict:
    """`client` is a registry_client.RegistryClient (token auth)."""
    """Returns {"sha", "digest"}; raises NotEligible or schema.ConfigError."""
    tmp = Path(tempfile.mkdtemp(prefix=f"fast-{name}-"))
    try:
        rootfs, sha = prepare(spec, name, token, tmp)
        layer = tmp / "layer.tar.gz"
        layer_digest, diff_id, _ = pack(rootfs, layer)
        digest = push(client, f"edge/site-{name}", tag, layer, layer_digest, diff_id)
        return {"sha": sha, "digest": digest}
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
