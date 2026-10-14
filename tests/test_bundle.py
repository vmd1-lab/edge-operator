import json

import pytest
from bundle import assemble


def site(root, name, domain, kind="static", aliases=()):
    d = root / name
    d.mkdir(parents=True)
    (d / "meta.json").write_text(json.dumps({"name": name, "type": kind, "domain": domain, "aliases": list(aliases)}))
    (d / "server.conf").write_text(f"# {name}\n")
    if kind == "worker":
        (d / "service.capnp").write_text(f'(name = "{name}", worker = ())')
        (d / "socket.capnp").write_text(f'(name = "{name}", http = ())')


def test_assemble(tmp_path):
    src, out = tmp_path / "in", tmp_path / "out"
    site(src, "a", "a.dev", aliases=["www.a.dev"])
    site(src, "w", "w.dev", kind="worker")
    assemble(src, out)
    assert (out / "nginx" / "a.conf").exists() and (out / "nginx" / "w.conf").exists()
    cfg = (out / "workerd.capnp").read_text()
    assert 'name = "w"' in cfg and 'name = "a"' not in cfg


def test_no_workers_means_empty_workerd_config(tmp_path):
    src, out = tmp_path / "in", tmp_path / "out"
    site(src, "a", "a.dev")
    assemble(src, out)
    assert (out / "workerd.capnp").read_text() == ""


def test_duplicate_hostname_rejected(tmp_path):
    src = tmp_path / "in"
    site(src, "a", "a.dev")
    site(src, "b", "b.dev", aliases=["a.dev"])
    with pytest.raises(SystemExit, match="a.dev"):
        assemble(src, tmp_path / "out")
