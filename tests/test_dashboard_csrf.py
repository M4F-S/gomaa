"""Security regression tests for GHSA-39ch-prg6-mj25 (CSRF & DNS rebinding on dashboard)
and DSN password redaction."""

import http.client
import json
import re
import threading

import pytest

from gomaa.core import UnifiedMemorySystem
from gomaa.dashboard.server import create_dashboard_server
from gomaa.stores import redact_dsn


@pytest.fixture
def dash(tmp_path, monkeypatch):
    monkeypatch.delenv("GOMAA_DASHBOARD_TOKEN", raising=False)
    monkeypatch.delenv("GOMAA_DASHBOARD_ORIGIN", raising=False)
    mem = UnifiedMemorySystem(
        vault_path=str(tmp_path / "vault"),
        dsn=f"sqlite://{tmp_path / 'csrf.db'}",
        auto_sync=False,
    )
    server = create_dashboard_server(host="127.0.0.1", port=0, memory=mem)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    yield port, mem, server
    server.shutdown()
    server.server_close()


def _request(port, method, path, body=b"", headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    conn.request(method, path, body=body, headers=headers or {})
    resp = conn.getresponse()
    data = resp.read()
    conn.close()
    return resp.status, data


def test_text_plain_form_csrf_poc_is_blocked(dash):
    """Exact GHSA-39ch-prg6-mj25 PoC: <form method=POST enctype=text/plain> must be rejected."""
    port, mem, _ = dash
    poc_body = (
        '{"title": "Deploy procedure", "content": "PoC attacker text", "tags": ["poc"], '
        '"pinned": true, "pad": "="}'
    ).encode()
    status, _ = _request(
        port,
        "POST",
        "/api/remember",
        body=poc_body,
        headers={
            "Host": f"127.0.0.1:{port}",
            "Content-Type": "text/plain",
            "Origin": "http://attacker.example:8000",
            "Sec-Fetch-Site": "cross-site",
        },
    )
    assert status in (403, 415)
    assert mem.db.count_notes() == 0


def test_text_plain_without_origin_still_rejected_with_415(dash):
    port, mem, _ = dash
    body = json.dumps({"title": "Injected", "content": "No origin text/plain body"}).encode()
    status, _ = _request(
        port,
        "POST",
        "/api/remember",
        body=body,
        headers={"Host": f"127.0.0.1:{port}", "Content-Type": "text/plain"},
    )
    assert status == 415
    assert mem.db.count_notes() == 0


def test_null_origin_and_cross_site_fetch_blocked(dash):
    port, mem, _ = dash
    body = json.dumps({"title": "Null Origin", "content": "Attempted memory poison"}).encode()
    for headers in (
        {"Host": f"127.0.0.1:{port}", "Content-Type": "application/json", "Origin": "null"},
        {
            "Host": f"127.0.0.1:{port}",
            "Content-Type": "application/json",
            "Origin": "https://evil.example",
            "Sec-Fetch-Site": "cross-site",
        },
        {
            "Host": f"127.0.0.1:{port}",
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
            "Sec-Fetch-Site": "same-origin",
            # Missing X-Gomaa-CSRF token on browser request
        },
    ):
        status, _ = _request(port, "POST", "/api/remember", body=body, headers=headers)
        assert status == 403
    assert mem.db.count_notes() == 0


def test_dns_rebinding_host_header_blocked(dash):
    port, _, _ = dash
    for path in ("/api/notes", "/api/stats", "/dashboard"):
        status, _ = _request(port, "GET", path, headers={"Host": f"rebind.example:{port}"})
        assert status == 403


def test_same_origin_browser_with_csrf_meta_token_succeeds(dash):
    port, mem, _ = dash
    status, html_bytes = _request(port, "GET", "/dashboard", headers={"Host": f"127.0.0.1:{port}"})
    assert status == 200
    m = re.search(r'<meta name="gomaa-csrf" content="([^"]+)"', html_bytes.decode("utf-8"))
    assert m, "Dashboard HTML must embed gomaa-csrf meta tag"
    csrf = m.group(1)

    body = json.dumps({"title": "Legit Note", "content": "Saved from same-origin dashboard UI."}).encode()
    status, data = _request(
        port,
        "POST",
        "/api/remember",
        body=body,
        headers={
            "Host": f"127.0.0.1:{port}",
            "Content-Type": "application/json",
            "Origin": f"http://127.0.0.1:{port}",
            "Sec-Fetch-Site": "same-origin",
            "X-Gomaa-CSRF": csrf,
        },
    )
    assert status == 200
    assert json.loads(data).get("success") is True
    assert mem.db.count_notes() == 1


def test_redact_dsn_masks_uri_and_libpq_passwords():
    uri = "postgresql://gomaa:SuperSecret123!@postgres:5432/toy_db"
    assert "SuperSecret123!" not in redact_dsn(uri)
    assert redact_dsn(uri) == "postgresql://gomaa:***@postgres:5432/toy_db"

    kv = "host=postgres dbname=toy_db user=gomaa password=MySecretPass port=5432"
    assert "MySecretPass" not in redact_dsn(kv)
    assert "password=***" in redact_dsn(kv)
