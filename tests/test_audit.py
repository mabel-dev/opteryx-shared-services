"""Every request is audited once, after the response has really been sent.

The payload shape is a contract with xb500's `transform_audit_logs`, so the
field set is asserted directly. The truncation cases exist because
`BaseHTTPMiddleware.call_next()` returns as soon as status and headers are
captured -- seven of the eight implementations this replaces audited a response
that died mid-stream as a clean "200 okay".
"""

import base64
import json

import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.responses import StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from opteryx_shared_services.audit import AuditMiddleware
from opteryx_shared_services.audit import ip_hash
from opteryx_shared_services.audit import resolve_client_ip
from opteryx_shared_services.audit import unverified_claims

CORE_FIELDS = {"method", "path", "status", "duration_ms", "from", "timestamp"}


@pytest.fixture
def audited(monkeypatch):
    """Build a client over an app wrapped in the middleware, capturing records."""
    records = []

    def _build(handler, path="/thing", extra_fields=None, middleware_state=None):
        from opteryx_shared_services import audit as audit_module

        class _Recorder:
            def audit(self, payload):
                records.append(payload)

            def warning(self, message):
                records.append({"_warning": message})

        monkeypatch.setattr(audit_module, "logger", _Recorder())

        app = Starlette(routes=[Route(path, handler, methods=["GET", "POST"])])
        wrapped = AuditMiddleware(app, extra_fields=extra_fields)
        return TestClient(wrapped, raise_server_exceptions=False), records

    return _build


def _ok(request):
    return PlainTextResponse("fine")


# --- the payload contract ---------------------------------------------------


def test_the_core_fields_are_always_present(audited):
    client, records = audited(_ok)

    client.get("/thing")

    assert CORE_FIELDS <= set(records[0])


def test_the_payload_is_the_agreed_shape(audited):
    client, records = audited(_ok)

    client.get("/thing")

    assert set(records[0]) == CORE_FIELDS | {
        "detail",
        "client_ip",
        "peer_ip",
        "ip_hash",
        "user_agent",
        "host",
        "referer",
    }


def test_a_clean_response_is_recorded_as_okay(audited):
    client, records = audited(_ok)

    client.get("/thing")

    assert records[0]["status"] == 200
    assert records[0]["detail"] == "okay"
    assert records[0]["path"] == "/thing"
    assert records[0]["method"] == "GET"


def test_the_proxy_header_and_the_real_peer_are_both_recorded(audited):
    """`from` is the raw claim, `peer_ip` the socket peer, `client_ip` the
    resolved originator. A request through one trusted hop carries the peer
    that hop saw as the last entry."""
    client, records = audited(_ok)

    client.get("/thing", headers={"x-forwarded-for": "203.0.113.9"})

    assert records[0]["from"] == "203.0.113.9"
    assert records[0]["client_ip"] == "203.0.113.9"
    assert records[0]["peer_ip"] != "203.0.113.9"


def test_a_spoofed_leading_entry_is_not_the_client(audited):
    client, records = audited(_ok)

    client.get("/thing", headers={"x-forwarded-for": "1.2.3.4, 203.0.113.9"})

    assert records[0]["from"] == "1.2.3.4, 203.0.113.9"
    assert records[0]["client_ip"] == "203.0.113.9"


def test_referer_is_recorded_without_query_or_fragment(audited):
    client, records = audited(_ok)

    client.get("/thing", headers={"referer": "https://x.example/p/q?token=abc#frag"})

    assert records[0]["referer"] == "https://x.example/p/q"


def test_no_referer_is_null(audited):
    client, records = audited(_ok)
    client.get("/thing")
    assert records[0]["referer"] is None


def test_resolve_client_ip():
    r = resolve_client_ip
    assert r("10.0.0.1", None) == "10.0.0.1"
    assert r("10.0.0.1", "") == "10.0.0.1"
    assert r("10.0.0.1", "203.0.113.9") == "203.0.113.9"
    assert r("10.0.0.1", "1.1.1.1, 203.0.113.9") == "203.0.113.9"
    # hops=0: the header is not trusted at all
    assert r("10.0.0.1", "203.0.113.9", trusted_hops=0) == "10.0.0.1"
    # two trusted hops
    assert r("10.0.0.1", "9.9.9.9, 203.0.113.9, 198.51.100.7", trusted_hops=2) == "203.0.113.9"
    # fewer entries than hops: fall back to the peer
    assert r("10.0.0.1", "203.0.113.9", trusted_hops=2) == "10.0.0.1"
    # malformed chosen entry: the peer, never the garbage
    assert r("10.0.0.1", "1.1.1.1, not-an-ip") == "10.0.0.1"
    # IPv6, canonicalised; ports and brackets; IPv4-mapped
    assert r(None, "2A06:98C0:3600:0:0:0:0:103") == "2a06:98c0:3600::103"
    assert r(None, "[2001:db8::1]:443") == "2001:db8::1"
    assert r(None, "203.0.113.9:5555") == "203.0.113.9"
    assert r(None, "::ffff:203.0.113.9") == "203.0.113.9"
    # no peer, no header
    assert r(None, None) is None


def test_trusted_cidrs_are_skipped_leftward():
    cf = ["172.64.0.0/13"]
    # client, cloudflare edge (the peer Google saw)
    assert resolve_client_ip("x", "203.0.113.9, 172.71.126.219", 1, cf) == "203.0.113.9"
    # an untrusted last entry is never skipped
    assert resolve_client_ip("x", "172.71.1.1, 203.0.113.9", 1, cf) == "203.0.113.9"
    # a spoofed trusted-range address left of the real client does not win
    assert resolve_client_ip("x", "172.71.1.1, 203.0.113.9, 172.71.126.219", 1, cf) == "203.0.113.9"


def test_the_environment_configures_trust(monkeypatch):
    monkeypatch.setenv("OPTERYX_TRUSTED_PROXY_HOPS", "0")
    assert AuditMiddleware(None).trusted_proxy_hops == 0
    monkeypatch.setenv("OPTERYX_TRUSTED_PROXY_HOPS", "junk")
    assert AuditMiddleware(None).trusted_proxy_hops == 1


def test_one_record_per_request(audited):
    client, records = audited(_ok)

    client.get("/thing")
    client.get("/thing")

    assert len([r for r in records if "_warning" not in r]) == 2


# --- what BaseHTTPMiddleware could not see ----------------------------------


def test_a_response_that_dies_mid_stream_is_not_recorded_as_a_clean_200(audited):
    """The defect in seven of the eight implementations this replaces."""

    async def body_then_boom(request):
        async def stream():
            yield b"partial"
            raise RuntimeError("the compressor died")

        return StreamingResponse(stream())

    client, records = audited(body_then_boom)

    client.get("/thing")

    record = records[0]
    assert record["detail"] != "okay"
    assert "transport failure after 7 bytes sent" in record["detail"]
    assert "the compressor died" in record["detail"]


# --- an error response says why ---------------------------------------------
# A route's HTTPException reaches the middleware as an ordinary rendered
# response, so the reason is only in the body. A 400 audited as "okay" left a
# first-time user's refused submissions with no reason anywhere.


def _json(status, document):
    from starlette.responses import JSONResponse

    return lambda request: JSONResponse(document, status_code=status)


def test_an_error_response_records_its_detail_not_okay(audited):
    client, records = audited(_json(400, {"detail": "Column 'date' does not exist"}))

    client.post("/thing")

    assert records[0]["status"] == 400
    assert records[0]["detail"] == "Column 'date' does not exist"


def test_a_validation_error_list_never_quotes_its_input(audited):
    secret = "AKIA-SHOULD-NEVER-BE-LOGGED"
    errors = [
        {
            "type": "string_type",
            "loc": ["body", "parameters", "key"],
            "msg": "Input should be a valid string",
            "input": secret,
        },
        {
            "type": "missing",
            "loc": ["body", "sql_text"],
            "msg": "Field required",
            "input": {"k": secret},
        },
    ]
    client, records = audited(_json(422, {"detail": errors}))

    client.post("/thing")

    detail = records[0]["detail"]
    assert secret not in detail
    assert (
        detail
        == "body.parameters.key: Input should be a valid string; body.sql_text: Field required"
    )


def test_a_plain_text_error_body_is_its_reason(audited):
    client, records = audited(lambda request: PlainTextResponse("Not Found", status_code=404))

    client.get("/thing")

    assert records[0]["detail"] == "Not Found"


@pytest.mark.parametrize(
    "response",
    [
        lambda request: PlainTextResponse("", status_code=403),
        lambda request: PlainTextResponse("<html/>", status_code=502, media_type="text/html"),
        lambda request: PlainTextResponse(
            "{not json", status_code=400, media_type="application/json"
        ),
        lambda request: PlainTextResponse(
            '{"error": "x"}', status_code=409, media_type="application/json"
        ),
    ],
)
def test_an_error_without_a_readable_reason_is_its_status_never_okay(audited, response):
    client, records = audited(response)

    resp = client.get("/thing")

    assert records[0]["detail"] == f"HTTP {resp.status_code}"


def test_a_long_reason_is_truncated(audited):
    from opteryx_shared_services.audit import DETAIL_LIMIT

    client, records = audited(_json(400, {"detail": "x" * 5000}))

    client.post("/thing")

    assert len(records[0]["detail"]) == DETAIL_LIMIT
    assert records[0]["detail"].endswith("\u2026")


def test_an_oversized_error_body_is_not_parsed(audited):
    from opteryx_shared_services.audit import ERROR_BODY_LIMIT

    client, records = audited(_json(400, {"detail": "y" * (ERROR_BODY_LIMIT * 2)}))

    client.post("/thing")

    assert records[0]["detail"] == "HTTP 400"


def test_a_streamed_error_body_is_assembled(audited):
    async def chunks():
        yield b'{"detail": "split '
        yield b'across chunks"}'

    client, records = audited(
        lambda request: StreamingResponse(chunks(), status_code=400, media_type="application/json")
    )

    client.get("/thing")

    assert records[0]["detail"] == "split across chunks"


def test_a_handled_exception_reports_the_exception_not_a_truncation(audited):
    """Starlette's ServerErrorMiddleware renders a complete 500 and re-raises,
    so an exception reaching us does NOT imply the client got a broken response.
    Reporting that as a transport failure would misdescribe a client that
    received a whole, correct error page."""

    def boom(request):
        raise RuntimeError("never started")

    client, records = audited(boom)

    client.get("/thing")

    assert records[0]["status"] == 500
    assert records[0]["detail"] == "RuntimeError: never started"
    assert "transport failure" not in records[0]["detail"]


def test_the_exception_is_re_raised_not_swallowed(audited):
    """Swallowing it into a synthetic empty Response would deny Starlette's
    ServerErrorMiddleware the chance to produce a real error response."""

    def boom(request):
        raise RuntimeError("never started")

    client, _ = audited(boom)

    # `raise_server_exceptions=False` means the test client renders the 500 the
    # error middleware produced -- which only exists because we re-raised.
    assert client.get("/thing").status_code == 500


# --- identity ---------------------------------------------------------------


def _bearer(claims):
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=").decode()
    return f"Bearer header.{body}.signature"


def test_the_subject_is_recorded_from_an_unverified_token(audited):
    """Audit must not require a key fetch; the claims only attribute the
    request, they never make an access decision."""
    client, records = audited(_ok)

    client.get("/thing", headers={"authorization": _bearer({"sub": "user-42"})})

    assert records[0]["jwt_present"] is True
    assert records[0]["jwt_sub"] == "user-42"


def test_verified_claims_on_request_state_are_preferred(audited):
    """An auth dependency has already decoded the token; a second decode per
    request is waste."""

    async def handler(request):
        request.state.claims = {"sub": "verified-user"}
        return PlainTextResponse("fine")

    client, records = audited(handler)

    client.get("/thing", headers={"authorization": _bearer({"sub": "unverified-user"})})

    assert records[0]["jwt_sub"] == "verified-user"


def test_no_token_means_no_identity_fields(audited):
    client, records = audited(_ok)

    client.get("/thing")

    assert "jwt_present" not in records[0]
    assert "jwt_sub" not in records[0]


def test_a_malformed_token_does_not_break_the_record(audited):
    client, records = audited(_ok)

    client.get("/thing", headers={"authorization": "Bearer not-a-jwt"})

    assert records[0]["jwt_present"] is True
    assert "jwt_sub" not in records[0]


@pytest.mark.parametrize("token", ["", "a", "a.b", "a.!!!.c", "a." + "x" * 5 + ".c"])
def test_unverified_claims_never_raises(token):
    assert unverified_claims(token) is None or isinstance(unverified_claims(token), dict)


# --- extension points -------------------------------------------------------


def test_a_handler_can_add_fields_via_request_state(audited):
    """How a route reports what it did, without the middleware knowing the route."""

    async def handler(request):
        request.state.audit_extra = {"rows_written": 12}
        return PlainTextResponse("fine")

    client, records = audited(handler)

    client.get("/thing")

    assert records[0]["rows_written"] == 12


def test_extra_fields_may_add_but_never_overwrite(audited):
    """An extension must not rewrite the fields the ingestion selects on."""
    client, records = audited(
        _ok, extra_fields=lambda request: {"status": 999, "www_authenticate": "Bearer"}
    )

    client.get("/thing")

    assert records[0]["status"] == 200
    assert records[0]["www_authenticate"] == "Bearer"


def test_a_raising_extension_does_not_lose_the_record(audited):
    """An incomplete audit record beats no record, and beats a 500 caused by
    the auditing itself."""

    def broken(request):
        raise RuntimeError("bad hook")

    client, records = audited(_ok, extra_fields=broken)

    response = client.get("/thing")

    assert response.status_code == 200
    assert [r for r in records if "_warning" not in r][0]["detail"] == "okay"


def test_non_http_traffic_is_passed_through_unaudited(audited):
    """Lifespan and websocket scopes are not requests."""
    client, records = audited(_ok)

    with client:  # runs the lifespan
        client.get("/thing")

    assert len([r for r in records if "_warning" not in r]) == 1


KEY = b"0123456789abcdef-test-key"


def test_ip_hash_is_stable_keyed_and_128_bits():
    a = ip_hash("203.0.113.9", KEY)
    assert a == ip_hash("203.0.113.9", KEY)
    assert len(a) == 32 and int(a, 16) >= 0
    assert a != ip_hash("203.0.113.10", KEY)
    assert a != ip_hash("203.0.113.9", KEY + b"x")


def test_ip_hash_has_no_unkeyed_fallback():
    assert ip_hash("203.0.113.9", None) is None
    assert ip_hash("203.0.113.9", b"") is None
    assert ip_hash(None, KEY) is None


def test_the_record_carries_ip_hash_when_a_key_is_configured(audited, monkeypatch):
    monkeypatch.setenv("OPTERYX_IP_HASH_KEY", KEY.decode())
    client, records = audited(_ok)
    client.get("/thing", headers={"x-forwarded-for": "1.2.3.4,203.0.113.9"})
    assert records[0]["client_ip"] == "203.0.113.9"
    assert records[0]["ip_hash"] == ip_hash("203.0.113.9", KEY)
    assert KEY.decode() not in str(records[0])


def test_no_key_means_a_null_ip_hash(audited, monkeypatch):
    monkeypatch.delenv("OPTERYX_IP_HASH_KEY", raising=False)
    client, records = audited(_ok)
    client.get("/thing")
    assert records[0]["ip_hash"] is None


def test_a_short_key_is_ignored(audited, monkeypatch):
    monkeypatch.setenv("OPTERYX_IP_HASH_KEY", "short")
    client, records = audited(_ok)
    client.get("/thing")
    assert records[-1]["ip_hash"] is None


def test_ipv6_is_hashed_by_its_slash_64():
    # Privacy extensions rotate the interface identifier within one /64.
    a = ip_hash("2a02:6ea0:e606:3591::24", KEY)
    assert a == ip_hash("2a02:6ea0:e606:3591:dead:beef:1234:5678", KEY)
    assert a == ip_hash("2a02:6ea0:e606:3591::", KEY)
    # A different /64, even one bit away, is a different subnet.
    assert a != ip_hash("2a02:6ea0:e606:3590::24", KEY)
    assert a != ip_hash("2a02:6ea0:e607:3591::24", KEY)


def test_ipv4_is_hashed_whole_and_unchanged():
    import hashlib
    import hmac

    expected = hmac.new(KEY, b"203.0.113.9", hashlib.sha256).hexdigest()[:32]
    assert ip_hash("203.0.113.9", KEY) == expected
    assert ip_hash("203.0.113.9", KEY) != ip_hash("203.0.113.10", KEY)


def test_an_unparseable_address_is_hashed_as_given_not_dropped():
    assert ip_hash("not-an-ip", KEY) == ip_hash("not-an-ip", KEY) is not None
