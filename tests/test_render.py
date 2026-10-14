import schema
from render import capnp_str, nginx_quote, render_server, secret_env_name, worker_service


def test_quote_neutralises_dollar_and_quotes():
    assert nginx_quote("a$b'c\\d") == "'a${dollar}b\\'c\\\\d'"


def test_static_server_block():
    cfg = schema.parse_edge_serve("""
build: {engine: static, output_dir: public}
serving:
  extensions: ['.json']
  redirects: [{from: /old, to: /new}]
  headers: [{pattern: "^/assets/", headers: {Cache-Control: "x"}}]
  routes:
    - {path: '= /.well-known/x', content_type: application/json, cors: true,
       return: {status: 200, body: '{"a":"$1 it''s"}'}}
""")
    out = render_server("static", "site", "example.com", ["www.example.com"], cfg["serving"])
    assert "server_name example.com www.example.com;" in out
    assert "root /srv/edge/current/sites/example.com;" in out
    assert "location = /old {\n        return 301 '/new';" in out
    assert "location = /.well-known/x" in out and "${dollar}1 it\\'s" in out
    assert "Access-Control-Allow-Origin" in out
    assert "try_files $uri $uri/ $uri.html $uri.json =404;" in out
    assert 'location ~ "^/assets/"' in out and "location = /health" in out


def test_clean_urls_off():
    cfg = schema.parse_edge_serve("serving: {clean_urls: false}")
    out = render_server("static", "s", "a.dev", [], cfg["serving"])
    assert "try_files $uri $uri/ =404;" in out


def test_worker_server_proxies_to_socket():
    out = render_server("worker", "hello", "hello.dev", [])
    assert "proxy_pass http://unix:/run/edge/hello.sock;" in out and "location = /health" in out


def test_capnp_escaping_and_service():
    assert capnp_str('a"b\\c\n') == '"a\\"b\\\\c\\n"'
    svc = worker_service("hello", {"vars": {"A": "x", "J": {"k": 1}}, "compatibility_flags": ["nodejs_compat"]},
                         ["TOKEN"], "2025-01-01")
    assert 'embed "hello/entry.js"' in svc
    assert '(name = "A", text = "x")' in svc and 'json = "{\\"k\\": 1}"' in svc
    assert f'fromEnvironment = "{secret_env_name("hello", "TOKEN")}"' in svc
    assert secret_env_name("my-site", "K") == "MY_SITE__K"
