from pathlib import Path

import yaml

import schema

SITES = Path(__file__).resolve().parents[2] / "kubernetes/resources/applications/edge-sites/sites"


def _walk(node, path=""):
    if isinstance(node, dict):
        for k, v in node.items():
            assert isinstance(k, str), (
                f"{path}/{k!r}: non-string YAML key; quote it (\"404\":). Flux's kustomize cannot convert "
                "integer-keyed maps and the whole applications layer stops reconciling")
            _walk(v, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            _walk(v, f"{path}[{i}]")


def test_edgesite_manifests_are_kustomize_safe_and_valid():
    files = sorted(SITES.glob("*.yaml"))
    assert files, "no EdgeSite manifests found"
    for f in files:
        doc = yaml.safe_load(f.read_text())
        _walk(doc, f.name)
        assert doc["kind"] == "EdgeSite" and doc["metadata"]["namespace"] == "vmd1-web"
        if "serve" in doc["spec"]:
            schema.parse_edge_serve_obj(doc["spec"]["serve"], f"{f.name}: spec.serve")
