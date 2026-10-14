"""Render per-site nginx server blocks and workerd config fragments."""
import json
import os
import re

HERE = os.path.dirname(os.path.abspath(__file__))


def nginx_quote(value: str) -> str:
    """Single-quoted nginx string. `$` is neutralised through the `$dollar` geo variable."""
    value = str(value).replace("\\", "\\\\").replace("'", "\\'").replace("$", "${dollar}")
    return "'" + value + "'"


def _env():
    from jinja2 import Environment, FileSystemLoader, StrictUndefined

    env = Environment(loader=FileSystemLoader(HERE), undefined=StrictUndefined,
                      trim_blocks=False, lstrip_blocks=False, keep_trailing_newline=True)
    env.filters["q"] = nginx_quote
    return env


def try_files(serving: dict) -> str:
    parts = ["$uri", "$uri/"]
    if serving["clean_urls"]:
        parts.append("$uri.html")
    parts.extend("$uri" + ext for ext in serving["extensions"])
    return " ".join(parts) + " =404"


def render_server(kind: str, name: str, domain: str, aliases: list[str], serving: dict | None = None) -> str:
    tpl = _env().get_template("nginx_template.conf")
    out = tpl.render(kind=kind, name=name, domain=domain,
                     server_names=" ".join([domain, *aliases]),
                     s=serving or {}, try_files=try_files(serving) if serving else "")
    return re.sub(r"\n{3,}", "\n\n", out).strip() + "\n"


# ------------------------------------------------------------------ workerd fragments

def capnp_str(value: str) -> str:
    out = ['"']
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append("\\x%02x" % ord(ch))
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def secret_env_name(site: str, key: str) -> str:
    return re.sub(r"[^A-Za-z0-9]", "_", site).upper() + "__" + key


# NB: embed paths are relative to the config file, which lives in /workers/ in the runtime image.
def worker_service(name: str, cfg: dict, secret_keys: list[str], compat_date: str) -> str:
    binds = []
    for k, v in sorted(cfg["vars"].items()):
        if isinstance(v, str):
            binds.append(f"(name = {capnp_str(k)}, text = {capnp_str(v)})")
        else:
            binds.append(f"(name = {capnp_str(k)}, json = {capnp_str(json.dumps(v))})")
    for k in sorted(secret_keys):
        binds.append(f"(name = {capnp_str(k)}, fromEnvironment = {capnp_str(secret_env_name(name, k))})")
    binds.append('(name = "__EDGE_CRON_TOKEN", fromEnvironment = "EDGE_CRON_TOKEN")')
    flags = ", ".join(capnp_str(f) for f in cfg["compatibility_flags"])
    return (
        f"(name = {capnp_str(name)}, worker = (\n"
        f"  modules = [\n"
        f"    (name = \"entry.js\", esModule = embed {capnp_str(name + '/entry.js')}),\n"
        f"    (name = \"user.js\", esModule = embed {capnp_str(name + '/user.js')}),\n"
        f"  ],\n"
        f"  compatibilityDate = {capnp_str(compat_date)},\n"
        f"  compatibilityFlags = [{flags}],\n"
        f"  bindings = [{', '.join(binds)}],\n"
        f"))"
    )


def worker_socket(name: str) -> str:
    return (f"(name = {capnp_str(name)}, address = {capnp_str('unix:/run/edge/' + name + '.sock')}, "
            f"http = (), service = {capnp_str(name)})")


def workerd_config(services: list[str], sockets: list[str]) -> str:
    return ('using Workerd = import "/workerd/workerd.capnp";\n\n'
            "const config :Workerd.Config = (\n"
            "  services = [\n    " + ",\n    ".join(services) + ",\n  ],\n"
            "  sockets = [\n    " + ",\n    ".join(sockets) + ",\n  ],\n"
            ");\n")
