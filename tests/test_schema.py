import pytest
import schema

FULL = """
version: "1"
build:
  engine: hugo
  working_dir: site
  output_dir: public
serving:
  clean_urls: true
  index: index.html
  error_pages: {404: /404.html, 500: /50x.html}
  headers:
    - pattern: "^/assets/"
      headers: {Cache-Control: "public, max-age=31536000, immutable"}
  redirects:
    - {from: /old-path, to: /new-path, status: 301}
  routes:
    - path: = /.well-known/webfinger
      content_type: application/jrd+json
      cors: true
      return: {status: 200, body: '{"subject":"acct:viv@vmd1.dev"}'}
"""


def test_full_example_parses():
    cfg = schema.parse_edge_serve(FULL)
    assert cfg["build"]["command"] == "hugo --gc --minify"
    assert cfg["build"]["working_dir"] == "site"
    assert cfg["serving"]["routes"][0]["modifier"] == "="
    assert cfg["serving"]["error_pages"][404] == "/404.html"


def test_static_defaults_serve_whole_folder():
    cfg = schema.parse_edge_serve("build: {engine: static, output_dir: docs/site}")
    assert cfg["build"]["output_dir"] == "docs/site" and cfg["build"]["command"] is None


@pytest.mark.parametrize("bad", ["../x", "/etc", "a/../../b", "a\\b"])
def test_paths_cannot_escape(bad):
    with pytest.raises(schema.ConfigError):
        schema.parse_edge_serve(f"build: {{engine: static, output_dir: '{bad}'}}")
    with pytest.raises(schema.ConfigError):
        schema.parse_edge_serve(f"build: {{engine: static, working_dir: '{bad}'}}")


@pytest.mark.parametrize("snippet", [
    "build: {engine: nope}",
    "build: {engine: custom}",
    "unknown: 1",
    "serving: {clean_urls: true, wat: 1}",
    "serving: {error_pages: {200: /x.html}}",
    "serving: {headers: [{pattern: '^/(', headers: {A: b}}]}",
    "serving: {headers: [{pattern: '^/', headers: {'Bad Name': b}}]}",
    "serving: {redirects: [{from: '/a b', to: /c}]}",
    "serving: {redirects: [{from: /a, to: /c, status: 200}]}",
    "serving: {routes: [{path: nope, return: {status: 200}}]}",
    "serving: {routes: [{path: = /x, content_type: 'bad type', return: {status: 200}}]}",
    "serving: {extensions: ['json']}",
])
def test_rejects_invalid(snippet):
    with pytest.raises(schema.ConfigError):
        schema.parse_edge_serve(snippet)


def test_header_value_newline_rejected():
    with pytest.raises(schema.ConfigError):
        schema.parse_edge_serve('serving: {headers: [{pattern: "^/", headers: {A: "x\\ny"}}]}')


WR = """
// comment
{
  "name": "w", "main": "src/index.ts", "compatibility_date": "2025-01-01",
  "vars": {"A": "1",},
  "triggers": {"crons": ["*/5 * * * *"]},
  "env": {"prod": {"vars": {"A": "prod"}}}, /* trailing */
}
"""


def test_wrangler_jsonc_and_env():
    raw = schema.load_wrangler("wrangler.jsonc", WR)
    assert schema.normalise_wrangler(raw)["vars"] == {"A": "1"}
    assert schema.normalise_wrangler(raw, "prod")["vars"] == {"A": "prod"}
    assert schema.normalise_wrangler(raw)["crons"] == ["*/5 * * * *"]


def test_wrangler_toml_and_yaml():
    t = schema.load_wrangler("wrangler.toml", 'name="x"\nmain="a.js"\n[vars]\nB="2"\n')
    assert schema.normalise_wrangler(t)["vars"] == {"B": "2"}
    y = schema.load_wrangler("wrangler.yaml", "name: x\nvars: {B: '2'}\n")
    assert schema.normalise_wrangler(y)["vars"] == {"B": "2"}


@pytest.mark.parametrize("key", ["kv_namespaces", "d1_databases", "r2_buckets", "durable_objects", "ai"])
def test_unsupported_bindings_fail(key):
    with pytest.raises(schema.ConfigError, match="unsupported"):
        schema.normalise_wrangler({"name": "x", key: [{"binding": "B"}] if key != "ai" else {"binding": "AI"}})


def test_unknown_env_and_bad_cron():
    with pytest.raises(schema.ConfigError):
        schema.normalise_wrangler({"name": "x"}, "nope")
    with pytest.raises(schema.ConfigError):
        schema.normalise_wrangler({"triggers": {"crons": ["* * *"]}})
