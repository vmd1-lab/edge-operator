#!/usr/bin/env python3
"""Assemble the per-site fragments into one nginx + workerd configuration.

Used by the edge-agent to build a generation from the unpacked site images:
    assemble(in_dir, out_dir)
`/in/<site>/` holds meta.json, server.conf and (workers) service.capnp / socket.capnp.
"""
import argparse
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

from render import workerd_config


def assemble(src: Path, out: Path) -> list[dict]:
    sites = []
    seen: dict[str, str] = {}
    for d in sorted(p for p in src.iterdir() if p.is_dir()):
        meta_f = d / "meta.json"
        if not meta_f.is_file():
            continue
        meta = json.loads(meta_f.read_text())
        for host in [meta["domain"], *meta.get("aliases", [])]:
            if host in seen:
                raise SystemExit(f"hostname {host} is claimed by both {seen[host]} and {meta['name']}")
            seen[host] = meta["name"]
        sites.append({**meta, "dir": d})

    nginx_dir = out / "nginx"
    nginx_dir.mkdir(parents=True, exist_ok=True)
    services, sockets = [], []
    for s in sites:
        if not re.match(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$", s["name"]):
            raise SystemExit(f"bad site name {s['name']!r}")
        shutil.copy2(s["dir"] / "server.conf", nginx_dir / f"{s['name']}.conf")
        if s["type"] == "worker":
            services.append((s["dir"] / "service.capnp").read_text())
            sockets.append((s["dir"] / "socket.capnp").read_text())
    # always present (empty when there are no Workers) so the bundle Dockerfile can COPY it
    (out / "workerd.capnp").write_text(workerd_config(services, sockets) if services else "")
    (out / "manifest.json").write_text(json.dumps(
        [{k: v for k, v in s.items() if k != "dir"} for s in sites], indent=1))
    return sites


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--in", dest="src", required=True)
    p.add_argument("--out", required=True)
    p.add_argument("--nginx-test", action="store_true", help="run `nginx -t` against the assembled config")
    a = p.parse_args()
    sites = assemble(Path(a.src), Path(a.out))
    print(f"[bundle] assembled {len(sites)} site(s): {', '.join(s['name'] for s in sites) or '-'}")
    if a.nginx_test:
        res = subprocess.run(["nginx", "-t"], capture_output=True, text=True)
        sys.stdout.write(res.stdout + res.stderr)
        if res.returncode != 0:
            raise SystemExit("nginx rejected the assembled configuration")


if __name__ == "__main__":
    main()
