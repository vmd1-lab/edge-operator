import hashlib
import io
import json
import os
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "runtime"))
os.environ.setdefault("EDGE_ROOT", "/tmp/edge-agent-test")
import edge_agent as ea  # noqa: E402


def make_tar(files: dict, extra=()):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, data in files.items():
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        for ti in extra:
            tf.addfile(ti)
    return buf.getvalue()


def extract(data: bytes, dest: Path, budget=1 << 20):
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        ea.safe_extract(tf, dest, [budget])


def test_extracts_regular_files(tmp_path):
    extract(make_tar({"sites/a.dev/index.html": b"hi", "edge/a/meta.json": b"{}"}), tmp_path)
    assert (tmp_path / "sites/a.dev/index.html").read_bytes() == b"hi"


@pytest.mark.parametrize("name", ["../evil", "a/../../evil"])
def test_rejects_traversal(tmp_path, name):
    with pytest.raises(ValueError):
        extract(make_tar({name: b"x"}), tmp_path / "d")


def test_absolute_names_are_confined_to_the_store(tmp_path):
    extract(make_tar({"/abs/ok": b"x"}), tmp_path / "d")
    assert (tmp_path / "d/abs/ok").exists()


def test_symlinks_and_devices_are_ignored(tmp_path):
    link = tarfile.TarInfo("sites/link")
    link.type = tarfile.SYMTYPE
    link.linkname = "/etc/passwd"
    extract(make_tar({"ok": b"1"}, extra=[link]), tmp_path)
    assert (tmp_path / "ok").exists() and not (tmp_path / "sites/link").exists()


def test_size_budget(tmp_path):
    with pytest.raises(ValueError, match="size limit"):
        extract(make_tar({"big": b"x" * 100}), tmp_path, budget=10)


def test_build_generation_and_nginx_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(ea, "ROOT", tmp_path)
    monkeypatch.setattr(ea, "BASE_NGINX", tmp_path / "base.conf")
    (tmp_path / "base.conf").write_text("include /srv/edge/current/nginx/*.conf;\n")
    store = tmp_path / "store" / "docs@sha256-aa"
    (store / "sites/docs.dev").mkdir(parents=True)
    (store / "sites/docs.dev/index.html").write_text("x")
    (store / "edge/docs").mkdir(parents=True)
    (store / "edge/docs/meta.json").write_text(json.dumps(
        {"name": "docs", "type": "static", "domain": "docs.dev", "aliases": []}))
    (store / "edge/docs/server.conf").write_text("server {}\n")
    manifest = {"version": "v1", "registry": "", "sites": [{"name": "docs", "type": "static", "digest": "sha256:aa"}]}
    gen = ea.build_generation(manifest, {"docs": store})
    assert (gen / "sites/docs.dev/index.html").read_text() == "x"
    assert (gen / "nginx/docs.conf").exists()
    assert f"include {gen}/nginx/*.conf;" in (gen / "nginx.conf").read_text()
    assert (gen / "workers/workerd.capnp").read_text() == ""
    ea.swap_current(gen)
    assert (tmp_path / "current").resolve() == gen.resolve()


def test_worker_signature_only_tracks_workers():
    m = {"sites": [{"name": "a", "type": "static", "digest": "d1"}, {"name": "w", "type": "worker", "digest": "d2"}]}
    assert json.loads(ea.worker_signature(m)) == [["w", "d2"]]
    assert hashlib.sha256  # silence unused import
