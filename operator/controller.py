"""edge-operator: reconciles EdgeSite resources into built site images, a published manifest, and routing.

Flow
  EdgeSite --(timer)--> build Job (uk-home only) --> site image in the in-cluster registry
  built sites      --> ConfigMap/edge-manifest; the edge agents in every edge pod fetch only the changed
                       site layers from the registry and hot-swap them (no image pull, no pod restart)
  applied on every pod --> IngressRoute/edge-sites, Worker cron CronJobs, Secret/edge-worker-secrets
"""
import asyncio
import base64
import datetime as dt
import json
import logging
import os
import re
import secrets as pysecrets
import subprocess
import threading
import urllib.request

import kopf
from croniter import croniter
from kubernetes import client, config
from kubernetes.client.rest import ApiException

import fastbuild
import jobs
import schema
from registry_client import RegistryClient

NS = jobs.NAMESPACE
GROUP, VERSION, PLURAL = "edge.vmd1.dev", "v1alpha1", "edgesites"
DS_NAME, DS_CONTAINER = "edge-sites", "edge"
STATE_CM = "edge-bundle-state"  # operator bookkeeping: published/served manifest versions
MANIFEST_CM = "edge-manifest"
AGENT_PORT = 9100
SECRETS_NAME = "edge-worker-secrets"
ANN_REBUILD = "edge.vmd1.dev/rebuild"
ANN_SECRETS_HASH = "edge.vmd1.dev/secrets-hash"
JSON_MERGE = "application/merge-patch+json"

CFG = {
    "builder_image": os.environ.get("BUILDER_IMAGE", "ghcr.io/vmd1-lab/edge-builder:latest@sha256:522c873ea7e8d5bedfc381457a1f527bc52a8ecc932860da4b36d04d8cb0793f"),
    "runtime_image": os.environ.get("RUNTIME_IMAGE", "ghcr.io/vmd1-lab/edge-runtime:latest@sha256:568070514e707456b882faf33d518b819d736a35692d0930b151eb87f0ce8826"),
    "kaniko_image": os.environ.get("KANIKO_IMAGE", "ghcr.io/osscontainertools/kaniko:v1.24.1@sha256:aea05989e15579f504568962631c4d018660bdfa658d827d95aa666b109bdf7e"),
    "curl_image": os.environ.get("CURL_IMAGE", "curlimages/curl:8.24.0@sha256:7e4453d5b75226300a567e6b7b865d8c0da503d1550bbf5cd57849d69c8d9d4c"),
    # Domains that have an oauth2-proxy-<domain-slug> middleware (Authelia login) usable by `spec.auth`.
    "auth_domains": tuple(d for d in os.environ.get("EDGE_AUTH_DOMAINS", ",".join(jobs.DEFAULT_AUTH_DOMAINS)).split(",") if d),
    # One registry for everything: Kaniko and the fast path push to it, the edge agents pull from it (token auth).
    "registry_host": os.environ.get("REGISTRY_HOST", "registry.example.com"),
    "registry_url": os.environ.get("REGISTRY_URL", "https://registry.example.com"),
}
MAX_JOBS = int(os.environ.get("MAX_CONCURRENT_JOBS", "1"))
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "300"))
FAST_PATH = os.environ.get("EDGE_FAST_PATH", "1") != "0"
FAST_LOCK = threading.Lock()
RETRY_FAILED_SECONDS = int(os.environ.get("RETRY_FAILED_SECONDS", "900"))
ALLOWLIST = [re.compile(p) for p in
             os.environ.get("EDGE_REPO_ALLOWLIST", r"^https://github\.com/vmd1/").split(",") if p]
log = logging.getLogger("edge-operator")

_loaded = False


def apis():
    global _loaded
    if not _loaded:
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        _loaded = True
    return client.CustomObjectsApi(), client.CoreV1Api(), client.BatchV1Api(), client.AppsV1Api()


def now() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso(t: dt.datetime | None = None) -> str:
    return (t or now()).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> dt.datetime:
    return dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)


def ignore_404(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except ApiException as exc:
        if exc.status == 404:
            return None
        raise


# ----------------------------------------------------------------------------- site helpers

def list_sites() -> list[dict]:
    custom, *_ = apis()
    return custom.list_namespaced_custom_object(GROUP, VERSION, NS, PLURAL)["items"]


def merge_patch(path: str, body: dict, query: list | None = None):
    """JSON merge patch for custom resources. The generated `*_status` method does not accept a content type and
    the default for a dict body is a strategic merge patch, which CRs reject, so call the API client directly."""
    custom, *_ = apis()
    return custom.api_client.call_api(
        path, "PATCH", header_params={"Accept": "application/json", "Content-Type": JSON_MERGE}, body=body,
        query_params=query or [], response_type="object", auth_settings=["BearerToken"],
        _return_http_data_only=True)


def set_status(name: str, **fields):
    merge_patch(f"/apis/{GROUP}/{VERSION}/namespaces/{NS}/{PLURAL}/{name}/status", {"status": fields})


def hosts_of(site: dict) -> list[str]:
    spec = site["spec"]
    return [spec["domain"], *(spec.get("aliases") or [])]


def validate_site(site: dict, all_sites: list[dict]) -> str | None:
    spec = site["spec"]
    if not any(p.search(spec["repo"]) for p in ALLOWLIST):
        return f"repo {spec['repo']} is not allowed by the operator's repo allowlist"
    mine = site["metadata"]["name"]
    order = lambda s: (s["metadata"]["creationTimestamp"], s["metadata"]["name"])  # noqa: E731
    for other in all_sites:
        if other["metadata"]["name"] == mine or order(other) > order(site):
            continue
        clash = set(hosts_of(site)) & set(hosts_of(other))
        if clash:
            return f"hostname(s) {sorted(clash)} already claimed by EdgeSite {other['metadata']['name']}"
    if spec.get("schedule") and not croniter.is_valid(spec["schedule"]):
        return f"invalid schedule {spec['schedule']!r}"
    err = jobs.auth_error(spec, CFG["auth_domains"]) or jobs.tailnet_error(spec)
    if err:
        return err
    if spec.get("serve") is not None:
        if spec.get("type") == "worker":
            return "spec.serve is for static sites; remove it or set type: static"
        try:
            schema.parse_edge_serve_obj(spec["serve"], "spec.serve")
        except schema.ConfigError as exc:
            return str(exc)
    return None


def secret_key_names(secret_name: str | None) -> list[str]:
    if not secret_name:
        return []
    _, core, *_ = apis()
    sec = ignore_404(core.read_namespaced_secret, secret_name, NS)
    return sorted((sec.data or {}).keys()) if sec else []


def active_job_count() -> int:
    _, _, batch, _ = apis()
    items = batch.list_namespaced_job(NS, label_selector=f"{jobs.LABEL_MANAGED}={jobs.MANAGER}").items
    return sum(1 for j in items if (j.status.active or 0) > 0 or not (j.status.succeeded or j.status.failed))


def remote_head(spec: dict) -> str | None:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    cmd = ["git"]
    if spec.get("repoSecretRef"):
        _, core, *_ = apis()
        sec = ignore_404(core.read_namespaced_secret, spec["repoSecretRef"], NS)
        if sec and sec.data and "token" in sec.data:
            token = base64.b64decode(sec.data["token"]).decode()
            basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
            cmd += ["-c", f"http.extraHeader=Authorization: Basic {basic}"]
    cmd += ["ls-remote", spec["repo"], f"refs/heads/{spec.get('branch') or 'main'}"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=30, env=env)
    except subprocess.SubprocessError:
        return None
    return out.stdout.split()[0] if out.returncode == 0 and out.stdout.strip() else None


def pod_messages(job_name: str) -> tuple[dict, str]:
    """(builder termination JSON, kaniko digest) from the Job's pod."""
    _, core, *_ = apis()
    pods = core.list_namespaced_pod(NS, label_selector=f"job-name={job_name}").items
    build, digest = {}, ""
    for pod in pods:
        for cs in pod.status.init_container_statuses or []:
            if cs.name == "build" and cs.state.terminated and cs.state.terminated.message:
                try:
                    build = json.loads(cs.state.terminated.message)
                except ValueError:
                    pass
        for cs in pod.status.container_statuses or []:
            if cs.name == "kaniko" and cs.state.terminated and cs.state.terminated.message:
                digest = cs.state.terminated.message.strip()
    return build, digest


def job_state(job) -> str:
    if job.status.succeeded:
        return "succeeded"
    if job.status.failed:
        return "failed"
    return "active"


# ----------------------------------------------------------------------------- per-site reconcile

def site_tick(site: dict, all_sites: list[dict]):
    name = site["metadata"]["name"]
    spec = site["spec"]
    st = site.get("status") or {}
    _, _, batch, _ = apis()

    err = validate_site(site, all_sites)
    if err:
        if st.get("message") != err or st.get("phase") != "Invalid":
            set_status(name, phase="Invalid", message=err)
        return

    if st.get("buildJob"):
        job = ignore_404(batch.read_namespaced_job, st["buildJob"], NS)
        if job is None:
            set_status(name, buildJob=None, phase="Failed", message="build job disappeared",
                       failedHash=st.get("buildHash"), failedAt=iso())
            return
        state = job_state(job)
        if state == "active":
            if st.get("phase") != "Building":
                set_status(name, phase="Building")
            return
        built, digest = pod_messages(st["buildJob"])
        if state == "succeeded" and digest and "error" not in built:
            set_status(name, buildJob=None, phase="Built", message="", imageRef=
                       f"{CFG['registry_host']}/edge/site-{name}@{digest}", builtHash=st["buildHash"],
                       lastBuildSha=built.get("sha"), lastBuildTime=iso(), type=built.get("type"),
                       crons=built.get("crons", []), failedHash=None, observedGeneration=site["metadata"]["generation"])
        else:
            msg = built.get("error") or "build job failed (see `kubectl logs job/%s -c build`)" % st["buildJob"]
            set_status(name, buildJob=None, phase="Failed", message=msg[:1000], failedHash=st.get("buildHash"),
                       failedAt=iso())
        return

    keys = secret_key_names(spec.get("secretRef"))
    rebuild = (site["metadata"].get("annotations") or {}).get(ANN_REBUILD, "")
    desired = jobs.site_hash(spec, keys, rebuild)

    if st.get("failedHash") == desired and st.get("failedAt") and \
            (now() - parse_iso(st["failedAt"])).total_seconds() < RETRY_FAILED_SECONDS:
        return

    reason = None
    if not st.get("imageRef") or st.get("builtHash") != desired:
        reason = "spec changed or never built"
    else:
        last_poll = parse_iso(st["lastPoll"]) if st.get("lastPoll") else None
        if last_poll is None or (now() - last_poll).total_seconds() >= POLL_SECONDS:
            head = remote_head(spec)
            set_status(name, lastPoll=iso())
            if head and head != st.get("lastBuildSha"):
                reason = f"new commit {head[:8]}"
        if not reason and spec.get("schedule") and st.get("lastBuildTime"):
            nxt = croniter(spec["schedule"], parse_iso(st["lastBuildTime"])).get_next(dt.datetime)
            if nxt.replace(tzinfo=dt.timezone.utc) <= now():
                reason = "scheduled rebuild"
    if not reason:
        # A spec change that is not part of site_hash (e.g. spec.auth) needs no rebuild, but the status must still
        # report the generation as observed or Flux/kstatus reads the site as InProgress forever.
        if st.get("observedGeneration") != site["metadata"]["generation"]:
            set_status(name, observedGeneration=site["metadata"]["generation"])
        return
    seq = int(st.get("buildSeq", 0)) + 1
    if FAST_PATH and try_fast_build(site, seq, desired, reason):
        return
    if active_job_count() >= MAX_JOBS:
        if st.get("phase") not in ("Pending", "Building"):
            set_status(name, phase="Pending", message="waiting for a free build slot")
        return

    job = jobs.build_job(site, seq, keys, CFG)
    batch.create_namespaced_job(NS, job)
    log.info("site %s: started %s (%s)", name, job["metadata"]["name"], reason)
    set_status(name, buildJob=job["metadata"]["name"], buildSeq=seq, buildHash=desired, phase="Building",
               message=reason)


_registry = None


def registry_client() -> RegistryClient:
    global _registry
    if _registry is None:
        _registry = RegistryClient(CFG["registry_url"], os.environ.get("REGISTRY_USERNAME"),
                                   os.environ.get("REGISTRY_PASSWORD"))
    return _registry


def try_fast_build(site: dict, seq: int, desired: str, reason: str) -> bool:
    """Plain static sites (no install/command) are built in-process. False = use the build Job."""
    name = site["metadata"]["name"]
    spec = site["spec"]
    token = None
    if spec.get("repoSecretRef"):
        _, core, *_ = apis()
        sec = ignore_404(core.read_namespaced_secret, spec["repoSecretRef"], NS)
        if sec and sec.data and "token" in sec.data:
            token = base64.b64decode(sec.data["token"]).decode()
    tag = f"{seq}-{jobs.sha8(name, seq, spec.get('repo'))}"
    with FAST_LOCK:  # one at a time keeps memory and disk use flat
        set_status(name, phase="Building", message=f"fast path: {reason}")
        try:
            res = fastbuild.build_and_push(spec, name, tag, token, registry_client())
        except fastbuild.NotEligible:
            return False
        except (schema.ConfigError, subprocess.SubprocessError, OSError) as exc:
            set_status(name, phase="Failed", message=str(exc)[:1000], failedHash=desired, failedAt=iso(),
                       buildSeq=seq)
            return True
        set_status(name, buildJob=None, buildSeq=seq, phase="Built", message="",
                   imageRef=f"{CFG['registry_host']}/edge/site-{name}@{res['digest']}", builtHash=desired,
                   lastBuildSha=res["sha"], lastBuildTime=iso(), type="static", crons=[], failedHash=None,
                   observedGeneration=site["metadata"]["generation"])
        log.info("site %s: fast-path build %s (%s)", name, res["sha"][:8], reason)
        return True


# ----------------------------------------------------------------------------- bundle loop

def read_state() -> dict:
    _, core, *_ = apis()
    cm = ignore_404(core.read_namespaced_config_map, STATE_CM, NS)
    return dict(cm.data or {}) if cm else {}


def write_state(state: dict):
    _, core, *_ = apis()
    body = {"metadata": {"name": STATE_CM, "namespace": NS, "labels": {jobs.LABEL_MANAGED: jobs.MANAGER}},
            "data": {k: v for k, v in state.items() if v is not None}}
    if ignore_404(core.read_namespaced_config_map, STATE_CM, NS) is None:
        core.create_namespaced_config_map(NS, body)
    else:
        core.replace_namespaced_config_map(STATE_CM, NS, body)


def sync_worker_secrets(sites: list[dict]) -> str:
    """Aggregate Worker secrets into Secret/edge-worker-secrets; returns a content hash."""
    _, core, *_ = apis()
    existing = ignore_404(core.read_namespaced_secret, SECRETS_NAME, NS)
    cur = dict(existing.data or {}) if existing else {}
    token = cur.get("EDGE_CRON_TOKEN") or base64.b64encode(pysecrets.token_urlsafe(32).encode()).decode()
    data = {"EDGE_CRON_TOKEN": token}
    for s in sites:
        ref = s["spec"].get("secretRef")
        if not ref or s.get("status", {}).get("type") != "worker":
            continue
        src = ignore_404(core.read_namespaced_secret, ref, NS)
        for key, val in ((src.data or {}) if src else {}).items():
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
                data[re.sub(r"[^A-Za-z0-9]", "_", s["metadata"]["name"]).upper() + "__" + key] = val
    if data != cur:
        body = client.V1Secret(metadata=client.V1ObjectMeta(name=SECRETS_NAME, namespace=NS,
                               labels={jobs.LABEL_MANAGED: jobs.MANAGER}), data=data)
        if existing is None:
            core.create_namespaced_secret(NS, body)
        else:
            core.replace_namespaced_secret(SECRETS_NAME, NS, body)
    return jobs.sha8(sorted(data.items()))


def patch_daemonset(image: str | None, secrets_hash: str):
    _, _, _, apps = apis()
    container = {"name": DS_CONTAINER}
    if image:
        container["image"] = image
    body = {"spec": {"template": {"metadata": {"annotations": {ANN_SECRETS_HASH: secrets_hash}},
                                  "spec": {"containers": [container]}}}}
    apps.patch_namespaced_daemon_set(DS_NAME, NS, body)  # dict body -> strategic merge patch


def daemonset():
    _, _, _, apps = apis()
    return apps.read_namespaced_daemon_set(DS_NAME, NS)


def agent_statuses() -> list[dict | None]:
    """/status of every *Ready* edge pod (None when unreachable). Pods that are not Ready receive no traffic (a
    down node, a pod still starting), so they must not hold up a rollout."""
    _, core, *_ = apis()
    out = []
    for pod in core.list_namespaced_pod(NS, label_selector="app=edge-sites").items:
        ready = any(c.type == "Ready" and c.status == "True" for c in (pod.status.conditions or []))
        if pod.status.phase != "Running" or not pod.status.pod_ip or not ready:
            continue
        try:
            with urllib.request.urlopen(f"http://{pod.status.pod_ip}:{AGENT_PORT}/status", timeout=3) as r:
                out.append(json.loads(r.read()))
        except (OSError, ValueError):
            out.append(None)
    return out


def rollout_applied(statuses: list[dict | None], version: str) -> bool:
    """True when at least one pod is serving and every Ready pod reports `version`."""
    return bool(statuses) and all(s is not None and s["version"] == version for s in statuses)


def publish_manifest(man: dict):
    _, core, *_ = apis()
    body = client.V1ConfigMap(metadata=client.V1ObjectMeta(name=MANIFEST_CM, namespace=NS,
                              labels={jobs.LABEL_MANAGED: jobs.MANAGER}),
                              data={"manifest.json": json.dumps(man, sort_keys=True)})
    if ignore_404(core.read_namespaced_config_map, MANIFEST_CM, NS) is None:
        core.create_namespaced_config_map(NS, body)
    else:
        core.replace_namespaced_config_map(MANIFEST_CM, NS, body)


def published_version() -> str | None:
    _, core, *_ = apis()
    cm = ignore_404(core.read_namespaced_config_map, MANIFEST_CM, NS)
    if not cm or not cm.data or "manifest.json" not in cm.data:
        return None
    return json.loads(cm.data["manifest.json"]).get("version")


def mark_sites(entries: list[dict], **fields):
    for e in entries:
        try:
            set_status(e["name"], **fields)
        except ApiException as exc:
            if exc.status != 404:
                raise


def reconcile_routing(served: list[dict], sites: list[dict]):
    """IngressRoute + Worker cron CronJobs for what is actually being served."""
    custom, _, batch, _ = apis()
    live = {s["metadata"]["name"]: s for s in sites}
    # Routing always uses the current `auth` and `tailnetOnly` of the live EdgeSite (changing them does not republish
    # the manifest). A site whose auth block or tailnetOnly value is invalid is dropped from routing: fail closed,
    # never keep serving it ungated or reachable from outside the tailnet.
    routed = []
    for e in served:
        site = live.get(e["name"])
        if site is None:
            continue
        auth = site["spec"].get("auth")
        if auth is not None and jobs.auth_error(site["spec"], CFG["auth_domains"]):
            continue
        if jobs.tailnet_error(site["spec"]):
            continue
        entry = {k: v for k, v in e.items() if k not in ("auth", "tailnetOnly")}
        if auth is not None:
            entry["auth"] = auth
        if site["spec"].get("tailnetOnly") is not None:
            entry["tailnetOnly"] = site["spec"]["tailnetOnly"]
        routed.append(entry)
    if routed:
        body = jobs.ingress_route(routed, CFG["auth_domains"])
        if ignore_404(custom.get_namespaced_custom_object, "traefik.io", "v1alpha1", NS, "ingressroutes",
                      "edge-sites") is None:
            custom.create_namespaced_custom_object("traefik.io", "v1alpha1", NS, "ingressroutes", body)
        else:
            merge_patch(f"/apis/traefik.io/v1alpha1/namespaces/{NS}/ingressroutes/edge-sites", body)
    else:
        ignore_404(custom.delete_namespaced_custom_object, "traefik.io", "v1alpha1", NS, "ingressroutes",
                   "edge-sites")

    by_name = {s["metadata"]["name"]: s for s in sites}
    desired = {}
    for e in served:
        site = by_name.get(e["name"])
        if site and e.get("type") == "worker":
            for i, expr in enumerate(e.get("crons", [])):
                cj = jobs.cron_job(e["name"], e["domain"], i, expr, site, CFG)
                desired[cj["metadata"]["name"]] = cj
    existing = {c.metadata.name for c in batch.list_namespaced_cron_job(
        NS, label_selector=f"{jobs.LABEL_MANAGED}={jobs.MANAGER},{jobs.LABEL_KIND}=cron").items}
    for name, cj in desired.items():
        if name in existing:
            batch.replace_namespaced_cron_job(name, NS, cj)
        else:
            batch.create_namespaced_cron_job(NS, cj)
    for name in existing - set(desired):
        ignore_404(batch.delete_namespaced_cron_job, name, NS)


def already_served(sites: list[dict], served: list[dict]) -> list[dict]:
    """Served entries whose site still says Built. A rebuild that yields the same image changes no manifest, so no
    rollout would ever move those sites on to Ready."""
    by_name = {e["name"]: e for e in served}
    return [by_name[n] for s in sites
            if (st := s.get("status") or {}).get("phase") == "Built"
            and (n := s["metadata"]["name"]) in by_name and st.get("imageRef") == by_name[n]["imageRef"]]


def manifest_tick():
    """Publish the desired site set and wait until every edge pod has applied it."""
    sites = list_sites()
    secrets_hash = sync_worker_secrets(sites)
    entries = sorted(({"name": s["metadata"]["name"], "imageRef": s["status"]["imageRef"],
                       "domain": s["spec"]["domain"], "aliases": s["spec"].get("aliases") or [],
                       "type": s["status"].get("type"), "crons": s["status"].get("crons", [])}
                      for s in sites if (s.get("status") or {}).get("imageRef")
                      and validate_site(s, sites) is None), key=lambda e: e["name"])
    man = jobs.manifest(entries, CFG)
    want = man["version"]
    state = read_state()
    served = json.loads(state.get("served", "[]"))

    if want != state.get("rolling") and want != state.get("servedHash") and \
            not (not entries and not served and published_version() is None):
        publish_manifest(man)
        state.update(rolling=want, rollingSince=iso(), rollingEntries=json.dumps(entries))
        write_state(state)
        served_images = {e["name"]: e["imageRef"] for e in served}
        mark_sites([e for e in entries if served_images.get(e["name"]) != e["imageRef"]],
                   phase="Syncing", message="")
        log.info("published manifest %s (%d site(s))", want, len(entries))
    elif want == state.get("servedHash") and state.get("rolling"):
        state.update(rolling="")  # the desired set went back to what is already served
        write_state(state)

    if state.get("rolling"):
        statuses = agent_statuses()
        ok = [s for s in statuses if s and s["version"] == state["rolling"]]
        flight = json.loads(state.get("rollingEntries", "[]"))
        if rollout_applied(statuses, state["rolling"]):
            state.update(servedHash=state["rolling"], served=state["rollingEntries"], rolling="")
            write_state(state)
            served = flight
            for e in flight:
                mark_sites([e], phase="Ready", message="", servedImage=e["imageRef"])
            log.info("manifest %s applied on %d pod(s)", state["servedHash"], len(ok))
        else:
            errs = sorted({s["error"] for s in statuses if s and s.get("error")
                           and s.get("attempting") == state["rolling"]})
            if errs:
                mark_sites(flight, phase="Syncing", message=("edge pod error: " + "; ".join(errs))[:500])
            elif (now() - parse_iso(state["rollingSince"])).total_seconds() > 900:
                mark_sites(flight, phase="Syncing",
                           message=f"{len(ok)}/{len(statuses)} ready edge pods have applied the update")

    if not state.get("rolling"):
        for e in already_served(sites, served):
            mark_sites([e], phase="Ready", message="", servedImage=e["imageRef"])

    reconcile_routing(served, sites)

    # Worker secrets changed: bump the pod-template annotation (rolling restart picks up the new env)
    ds = daemonset()
    if (ds.spec.template.metadata.annotations or {}).get(ANN_SECRETS_HASH) != secrets_hash:
        patch_daemonset(None, secrets_hash)
        log.info("worker secrets changed; restarting edge pods")


async def bundle_loop():
    while True:
        try:
            await asyncio.to_thread(manifest_tick)
        except Exception:  # noqa: BLE001 - keep the loop alive
            log.exception("manifest tick failed")
        await asyncio.sleep(15)


# ----------------------------------------------------------------------------- kopf wiring

@kopf.on.startup()
async def startup(settings: kopf.OperatorSettings, **_):
    settings.posting.level = logging.WARNING
    # The operator has namespaced permissions only and watches one namespace: do not watch namespaces or CRDs.
    settings.scanning.disabled = True
    settings.persistence.progress_storage = kopf.AnnotationsProgressStorage(prefix="edge.vmd1.dev")
    asyncio.get_running_loop().create_task(bundle_loop())


@kopf.timer(GROUP, VERSION, PLURAL, interval=15, idle=5, initial_delay=3)
def tick(body, logger, **_):
    site = dict(body)
    try:
        site_tick(site, list_sites())
    except Exception:  # noqa: BLE001
        logger.exception("site tick failed for %s", site["metadata"]["name"])
