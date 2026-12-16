import copy

import pytest
import jobs

SITE = {"apiVersion": "edge.vmd1.dev/v1alpha1", "kind": "EdgeSite",
        "metadata": {"name": "docs", "namespace": "vmd1-web", "uid": "u-1"},
        "spec": {"domain": "docs.vmd1.dev", "aliases": ["www.docs.vmd1.dev"], "repo": "https://github.com/vmd1/docs",
                 "branch": "main", "path": "web"}}
CFG = {"builder_image": "ghcr.io/vmd1-lab/edge-builder:latest", "runtime_image": "ghcr.io/vmd1-lab/edge-runtime:latest",
       "kaniko_image": "gcr.io/kaniko-project/executor:v1.23.2", "curl_image": "curlimages/curl:8",
       "registry_host": "registry.example.com", "registry_url": "https://registry.example.com"}


def test_build_job_pinned_to_uk_home_amd64():
    job = jobs.build_job(SITE, 3, ["TOKEN"], CFG)
    pod = job["spec"]["template"]["spec"]
    assert pod["nodeSelector"] == {"topology.kubernetes.io/zone": "uk-home", "kubernetes.io/arch": "amd64"}
    assert "tolerations" not in pod
    assert "--path" in pod["initContainers"][0]["args"]
    kaniko = pod["containers"][0]
    assert any("--destination=registry.example.com/edge/site-docs:3-" in a for a in kaniko["args"])
    assert not any("insecure" in a for a in kaniko["args"])
    mount = next(m for m in kaniko["volumeMounts"] if m["name"] == "registry-auth")
    assert mount["mountPath"] == "/kaniko/.docker"
    vol = next(v for v in pod["volumes"] if v["name"] == "registry-auth")
    assert vol["secret"] == {"secretName": "edge-registry-creds", "items": [{"key": "config.json", "path": "config.json"}]}


@pytest.mark.parametrize("mutate", [
    lambda p: p.pop("nodeSelector"),
    lambda p: p.update(nodeSelector={"topology.kubernetes.io/zone": "uk-london-cloud"}),
    lambda p: p.update(nodeName="zeus-01"),
    lambda p: p.update(tolerations=[{"operator": "Exists"}]),
    lambda p: p.update(tolerations=[{"key": "node-role", "operator": "Equal", "value": "ingress"}]),
])
def test_assert_uk_home_rejects_edge_placement(mutate):
    job = copy.deepcopy(jobs.build_job(SITE, 1, [], CFG))
    mutate(job["spec"]["template"]["spec"])
    with pytest.raises(jobs.PlacementError):
        jobs.assert_uk_home(job)


def test_site_hash_changes_with_spec_secrets_and_trigger():
    base = jobs.site_hash(SITE["spec"], [])
    assert base == jobs.site_hash(SITE["spec"], [])
    assert base != jobs.site_hash({**SITE["spec"], "path": "x"}, [])
    assert base != jobs.site_hash(SITE["spec"], ["A"])
    assert base != jobs.site_hash(SITE["spec"], [], "123")


def test_manifest_lists_digests_and_is_deterministic():
    entries = [{"name": "docs", "imageRef": "registry.example.com/edge/site-docs@sha256:aa", "domain": "docs.dev",
                "aliases": ["www.docs.dev"], "type": "static", "crons": []}]
    m = jobs.manifest(entries, CFG)
    assert m["registry"] == "https://registry.example.com"
    assert m["sites"][0] == {"name": "docs", "repo": "edge/site-docs", "digest": "sha256:aa", "domain": "docs.dev",
                             "aliases": ["www.docs.dev"], "type": "static"}
    assert m["version"] == jobs.manifest(entries, CFG)["version"]
    entries[0]["imageRef"] = "registry.example.com/edge/site-docs@sha256:bb"
    assert m["version"] != jobs.manifest(entries, CFG)["version"]


def test_ingress_route_hosts_and_middlewares():
    r = jobs.ingress_route([
        {"name": "docs", "domain": "docs.vmd1.dev", "aliases": ["www.docs.vmd1.dev"], "type": "static"},
        {"name": "w", "domain": "w.vmd1.dev", "aliases": [], "type": "worker"}])
    a, b = r["spec"]["routes"]
    assert a["match"] == "Host(`docs.vmd1.dev`) || Host(`www.docs.vmd1.dev`)"
    assert {"name": "static-cache-headers"} in a["middlewares"]
    assert {"name": "static-cache-headers"} not in b["middlewares"]
    assert a["services"][0]["name"] == "edge-sites"


def test_cron_job():
    cj = jobs.cron_job("w", "w.vmd1.dev", 0, "*/5 * * * *", SITE, CFG)
    assert cj["spec"]["schedule"] == "*/5 * * * *"
    assert cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["nodeSelector"]["topology.kubernetes.io/zone"] == "uk-home"
    assert "cron=%2A%2F5%20%2A%20%2A%20%2A%20%2A" in cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["command"][2]


def test_patch_daemonset_uses_typed_client_defaults(monkeypatch):
    """The typed client rejects `_content_type`; a dict body is sent as a strategic merge patch."""
    import controller

    calls = []

    class Apps:
        def patch_namespaced_daemon_set(self, name, ns, body):  # no **kwargs: unknown kwargs must fail
            calls.append((name, ns, body))

    monkeypatch.setattr(controller, "apis", lambda: (None, None, None, Apps()))
    controller.patch_daemonset(None, "abc")
    name, ns, body = calls[0]
    assert (name, ns) == ("edge-sites", "vmd1-web")
    assert body["spec"]["template"]["metadata"]["annotations"]["edge.vmd1.dev/secrets-hash"] == "abc"
    assert body["spec"]["template"]["spec"]["containers"] == [{"name": "edge"}]


def test_set_status_sends_a_json_merge_patch_to_the_status_subresource(monkeypatch):
    """CRs reject strategic merge patches and the generated *_status method takes no content type."""
    import controller

    calls = []

    class ApiClient:
        def call_api(self, path, method, header_params=None, body=None, **kw):
            calls.append((path, method, header_params, body))

    class Custom:
        api_client = ApiClient()

    monkeypatch.setattr(controller, "apis", lambda: (Custom(), None, None, None))
    controller.set_status("gossip", phase="Building", message="x")
    path, method, headers, body = calls[0]
    assert path == "/apis/edge.vmd1.dev/v1alpha1/namespaces/vmd1-web/edgesites/gossip/status"
    assert method == "PATCH" and headers["Content-Type"] == "application/merge-patch+json"
    assert body == {"status": {"phase": "Building", "message": "x"}}


def test_rollout_waits_only_for_ready_pods():
    import controller

    ok = {"version": "v2"}
    old = {"version": "v1"}
    assert controller.rollout_applied([ok, ok], "v2")
    assert not controller.rollout_applied([ok, old], "v2")      # a ready pod still on the old version
    assert not controller.rollout_applied([ok, None], "v2")     # a ready pod that cannot be reached
    assert not controller.rollout_applied([], "v2")             # nothing is serving yet
    assert controller.rollout_applied([ok], "v2")               # NotReady pods are not in the list at all


def test_serve_config_reaches_the_build_job_and_the_hash():
    serve = {"build": {"engine": "hugo"}, "serving": {"clean_urls": False}}
    site = {**SITE, "spec": {**SITE["spec"], "serve": serve}}
    env = {e["name"]: e["value"] for e in jobs.build_job(site, 1, [], CFG)["spec"]["template"]["spec"]
           ["initContainers"][0]["env"]}
    import json
    assert json.loads(env["EDGE_SERVE_CONFIG"]) == serve
    assert "EDGE_SERVE_CONFIG" not in {e["name"] for e in jobs.build_job(SITE, 1, [], CFG)["spec"]["template"]["spec"]
                                       ["initContainers"][0]["env"]}
    assert jobs.site_hash(SITE["spec"], []) != jobs.site_hash(site["spec"], [])
    assert jobs.site_hash(site["spec"], []) != jobs.site_hash({**site["spec"], "serve": {"build": {"engine": "node"}}}, [])


def test_invalid_inline_serve_config_marks_the_site_invalid(monkeypatch):
    import controller
    monkeypatch.setattr(controller, "ALLOWLIST", [__import__("re").compile("github.com/vmd1/")])
    site = {**SITE, "metadata": {**SITE["metadata"], "creationTimestamp": "2026-01-01T00:00:00Z"}}
    ok = {**site, "spec": {**site["spec"], "serve": {"build": {"engine": "static"}}}}
    bad = {**site, "spec": {**site["spec"], "serve": {"build": {"engine": "nope"}}}}
    worker = {**site, "spec": {**site["spec"], "type": "worker", "serve": {"build": {"engine": "static"}}}}
    assert controller.validate_site(ok, [ok]) is None
    assert "build.engine" in controller.validate_site(bad, [bad])
    assert "static sites" in controller.validate_site(worker, [worker])

def test_no_unsupported_content_type_kwargs():
    """kubernetes client 31 rejects `_content_type` on the typed and generated custom-object patch methods (it has
    bitten the operator three times). All custom-resource patches must go through merge_patch()."""
    import pathlib
    import re
    src = (pathlib.Path(__file__).parents[1] / "operator" / "controller.py").read_text()
    assert not re.search(r"\b_content_type\s*=", src)


def test_ingressroute_is_updated_with_a_merge_patch(monkeypatch):
    import controller

    calls = []

    class ApiClient:
        def call_api(self, path, method, header_params=None, body=None, **kw):
            calls.append((path, method, header_params["Content-Type"], body))

    class Custom:
        api_client = ApiClient()

        def get_namespaced_custom_object(self, *a):
            return {"metadata": {"name": "edge-sites"}}  # already exists -> patch

    class Batch:
        def list_namespaced_cron_job(self, *a, **kw):
            return type("L", (), {"items": []})()

    monkeypatch.setattr(controller, "apis", lambda: (Custom(), None, Batch(), None))
    served = [{"name": "a", "domain": "a.vmd1.dev", "aliases": [], "type": "static"},
              {"name": "b", "domain": "b.vmd1.dev", "aliases": [], "type": "static"}]
    live = [{"metadata": {"name": n}, "spec": {"domain": f"{n}.vmd1.dev", "aliases": []}} for n in ("a", "b")]
    controller.reconcile_routing(served, live)
    path, method, ctype, body = calls[0]
    assert path == "/apis/traefik.io/v1alpha1/namespaces/vmd1-web/ingressroutes/edge-sites"
    assert method == "PATCH" and ctype == "application/merge-patch+json"
    assert [r["match"] for r in body["spec"]["routes"]] == ["Host(`a.vmd1.dev`)", "Host(`b.vmd1.dev`)"]


# ------------------------------------------------------------------ spec.auth (Authelia login)

def _site(name, domain, **kw):
    return {"name": name, "domain": domain, "aliases": kw.pop("aliases", []), "type": kw.pop("type", "static"), **kw}


def _mw(route):
    return [m["name"] for m in route["middlewares"]]


def test_no_auth_means_public_routes_unchanged():
    r = jobs.ingress_route([_site("a", "a.vmd1.dev")])["spec"]["routes"]
    assert len(r) == 1 and "oauth2-proxy-vmd1-dev" not in _mw(r[0]) and "priority" not in r[0]


def test_whole_site_auth_gates_every_path_and_never_caches():
    for auth in ({}, {"paths": ["/"]}, {"paths": ["/x", "/"]}):
        routes = jobs.ingress_route([_site("a", "a.vmd1.dev", aliases=["b.vmd1.dev"], auth=auth)])["spec"]["routes"]
        assert len(routes) == 1, auth
        r = routes[0]
        assert r["match"] == "Host(`a.vmd1.dev`) || Host(`b.vmd1.dev`)"
        mw = _mw(r)
        assert mw.index("oauth2-proxy-vmd1-dev") < mw.index("edge-retry")        # login before the backend
        assert "edge-no-store" in mw and "static-cache-headers" not in mw          # no cacheable public headers
        assert next(m for m in r["middlewares"] if m["name"] == "oauth2-proxy-vmd1-dev")["namespace"] == "oauth2-proxy"


def test_path_auth_adds_high_priority_rules_and_leaves_the_rest_public():
    routes = jobs.ingress_route([_site("a", "vmd1.dev", aliases=["www.vmd1.dev"],
                                       auth={"paths": ["/white-hat/", "/admin"]})])["spec"]["routes"]
    public, *gated = routes
    assert "oauth2-proxy-vmd1-dev" not in _mw(public) and "priority" not in public
    assert [g["match"] for g in gated] == [
        "(Host(`vmd1.dev`) || Host(`www.vmd1.dev`)) && (Path(`/admin`) || PathPrefix(`/admin/`))",
        "(Host(`vmd1.dev`) || Host(`www.vmd1.dev`)) && (Path(`/white-hat`) || PathPrefix(`/white-hat/`))"]
    assert all(g["priority"] == 10000 and "oauth2-proxy-vmd1-dev" in _mw(g) and "edge-no-store" in _mw(g) for g in gated)


def test_each_domain_uses_its_own_login_proxy():
    r = jobs.ingress_route([_site("k", "app.example.net", auth={})])["spec"]["routes"][0]
    assert "oauth2-proxy-example-net" in _mw(r)
    assert jobs.auth_middleware_name("example.edu") == "oauth2-proxy-example-edu"


@pytest.mark.parametrize("spec,msg", [
    ({"domain": "example.com", "auth": {}}, "no Authelia login"),
    ({"domain": "a.vmd1.dev", "aliases": ["x.example.com"], "auth": {}}, "no Authelia login"),
    ({"domain": "a.vmd1.dev", "aliases": ["b.example.net"], "auth": {}}, "same login domain"),
    ({"domain": "a.vmd1.dev", "auth": {"paths": ["admin"]}}, "not a valid absolute path"),
    ({"domain": "a.vmd1.dev", "auth": {"paths": ["/a/../b"]}}, "not a valid absolute path"),
    ({"domain": "a.vmd1.dev", "auth": {"paths": ["/x y"]}}, "not a valid absolute path"),
    ({"domain": "a.vmd1.dev", "auth": "yes"}, "must be an object"),
])
def test_invalid_auth_is_rejected(spec, msg):
    assert msg in jobs.auth_error(spec)


def test_valid_auth_and_absent_auth_have_no_error():
    assert jobs.auth_error({"domain": "a.vmd1.dev"}) is None
    assert jobs.auth_error({"domain": "vmd1.dev", "auth": {"paths": ["/white-hat"]}}) is None
    assert jobs.auth_error({"domain": "a.vmd1.dev", "auth": {}}) is None


def test_a_site_with_invalid_auth_is_never_routed_ungated():
    routes = jobs.ingress_route([_site("bad", "bad.example.com", auth={}), _site("ok", "ok.vmd1.dev")])["spec"]["routes"]
    assert [r["match"] for r in routes] == ["Host(`ok.vmd1.dev`)"]


def test_operator_marks_invalid_auth_sites_invalid(monkeypatch):
    import re
    import controller
    monkeypatch.setattr(controller, "ALLOWLIST", [re.compile("github.com/vmd1/")])
    site = {**SITE, "metadata": {**SITE["metadata"], "creationTimestamp": "2026-01-01T00:00:00Z"},
            "spec": {**SITE["spec"], "domain": "docs.example.com", "aliases": [], "auth": {}}}
    assert "no Authelia login" in controller.validate_site(site, [site])
    site["spec"]["domain"] = "docs.vmd1.dev"
    assert controller.validate_site(site, [site]) is None


def test_routing_uses_the_live_auth_and_fails_closed(monkeypatch):
    """auth edits take effect without a republish; an invalid auth block takes the site off the air."""
    import controller

    patched, deleted = [], []

    class ApiClient:
        def call_api(self, path, method, header_params=None, body=None, **kw):
            patched.append(body)

    class Custom:
        api_client = ApiClient()

        def get_namespaced_custom_object(self, *a):
            return {"metadata": {"name": "edge-sites"}}

        def delete_namespaced_custom_object(self, *a, **kw):
            deleted.append(a)

    class Batch:
        def list_namespaced_cron_job(self, *a, **kw):
            return type("L", (), {"items": []})()

    monkeypatch.setattr(controller, "apis", lambda: (Custom(), None, Batch(), None))
    served = [{"name": "s", "domain": "s.vmd1.dev", "aliases": [], "type": "static"}]

    def live(auth):
        spec = {"domain": "s.vmd1.dev", "aliases": []}
        if auth is not None:
            spec["auth"] = auth
        return [{"metadata": {"name": "s"}, "spec": spec}]

    controller.reconcile_routing(served, live(None))
    assert "oauth2-proxy-vmd1-dev" not in str(patched[-1])
    controller.reconcile_routing(served, live({}))                 # auth added later: gated without a new manifest
    assert "oauth2-proxy-vmd1-dev" in str(patched[-1])
    n = len(patched)
    controller.reconcile_routing(served, live({"paths": ["bad"]}))  # invalid: nothing routed, route removed
    assert len(patched) == n and deleted


def test_a_spec_change_that_needs_no_rebuild_still_marks_the_generation_observed(monkeypatch):
    """spec.auth is not in site_hash, so editing it bumps metadata.generation without a build; the status used to keep
    the old observedGeneration and Flux's health check reported the EdgeSite InProgress forever."""
    import controller
    import re
    from datetime import datetime, timezone

    spec = {**SITE["spec"], "auth": {"paths": ["/white-hat"]}}
    desired = jobs.site_hash(spec, [])
    status = {"imageRef": "r/x@sha256:1", "builtHash": desired, "lastBuildSha": "abc", "observedGeneration": 3,
              "lastPoll": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    site = {**SITE, "spec": spec, "status": status,
            "metadata": {**SITE["metadata"], "generation": 4, "creationTimestamp": "2026-01-01T00:00:00Z"}}
    calls = []
    monkeypatch.setattr(controller, "ALLOWLIST", [re.compile("github.com/vmd1/")])
    monkeypatch.setattr(controller, "apis", lambda: (None, None, None, None))
    monkeypatch.setattr(controller, "secret_key_names", lambda ref: [])
    monkeypatch.setattr(controller, "set_status", lambda name, **f: calls.append((name, f)))

    controller.site_tick(site, [site])
    assert calls == [(site["metadata"]["name"], {"observedGeneration": 4})]

    calls.clear()
    site["status"]["observedGeneration"] = 4
    controller.site_tick(site, [site])
    assert calls == []


# ------------------------------------------------------------------ spec.tailnetOnly

TAILNET = {"name": "tailnet-only", "namespace": "traefik"}


def test_tailnet_only_is_first_on_the_whole_site():
    r = jobs.ingress_route([_site("a", "a.vmd1.dev", aliases=["b.vmd1.dev"], tailnetOnly=True)])["spec"]["routes"]
    assert len(r) == 1 and r[0]["middlewares"][0] == TAILNET
    assert "edge-retry" in _mw(r[0]) and "static-cache-headers" in _mw(r[0])  # the rest of the public chain is unchanged


def test_tailnet_only_sits_in_front_of_the_login():
    r = jobs.ingress_route([_site("k", "app.example.net", auth={}, tailnetOnly=True)])["spec"]["routes"][0]
    mw = _mw(r)
    assert r["middlewares"][0] == TAILNET and mw.index("tailnet-only") < mw.index("oauth2-proxy-example-net")


def test_tailnet_only_covers_the_public_part_of_a_path_gated_site_too():
    routes = jobs.ingress_route([_site("a", "vmd1.dev", auth={"paths": ["/admin"]}, tailnetOnly=True)])["spec"]["routes"]
    assert len(routes) == 2 and all(r["middlewares"][0] == TAILNET for r in routes)


def test_workers_get_the_guard_without_the_static_cache_headers():
    r = jobs.ingress_route([_site("w", "w.vmd1.dev", type="worker", tailnetOnly=True)])["spec"]["routes"][0]
    assert r["middlewares"][0] == TAILNET and "static-cache-headers" not in _mw(r)


@pytest.mark.parametrize("extra", [{}, {"tailnetOnly": False}, {"tailnetOnly": None}])
def test_without_tailnet_only_routes_are_unchanged(extra):
    r = jobs.ingress_route([_site("a", "a.vmd1.dev", **extra)])["spec"]["routes"][0]
    assert "tailnet-only" not in _mw(r)


@pytest.mark.parametrize("value", ["true", 1, "yes", [], {}])
def test_an_invalid_tailnet_only_is_rejected_and_never_routed(value):
    assert "must be true or false" in jobs.tailnet_error({"domain": "a.vmd1.dev", "tailnetOnly": value})
    routes = jobs.ingress_route([_site("bad", "bad.vmd1.dev", tailnetOnly=value), _site("ok", "ok.vmd1.dev")])["spec"]["routes"]
    assert [r["match"] for r in routes] == ["Host(`ok.vmd1.dev`)"]


def test_valid_and_absent_tailnet_only_have_no_error():
    for spec in ({"domain": "a.vmd1.dev"}, {"domain": "a.vmd1.dev", "tailnetOnly": True},
                 {"domain": "a.vmd1.dev", "tailnetOnly": False}):
        assert jobs.tailnet_error(spec) is None


def _pod_templates():
    build = jobs.build_job(SITE, 1, [], CFG)["spec"]["template"]
    cron = jobs.cron_job("w", "w.vmd1.dev", 0, "*/5 * * * *", SITE, CFG)["spec"]["jobTemplate"]["spec"]["template"]
    return [build, cron]


def test_pods_satisfy_admission_policies():
    # vmd1-metadata and vmd1-app-hardening are in Deny; vmd1-web only exempts allow-root / allow-writable-rootfs.
    for tpl in _pod_templates():
        spec = tpl["spec"]
        assert tpl["metadata"]["labels"].get("app.kubernetes.io/name")
        for c in spec["containers"] + spec.get("initContainers", []):
            assert c["securityContext"]["allowPrivilegeEscalation"] is False, c["name"]
            seccomp = c["securityContext"].get("seccompProfile") or spec["securityContext"]["seccompProfile"]
            assert seccomp["type"] in ("RuntimeDefault", "Localhost"), c["name"]
