"""Request audit logging, and the payload shape the fleet's ingestion reads.

Every service audits every request. The record goes out through
`logger.audit(...)` as a raw JSON stdout line, and `xb500.opteryx`'s
`transform_audit_logs` ingests it into `ops.audit_log` -- so the payload shape
is a cross-service contract in the same way the wire format is. See
`opteryx_shared_services.logging` for the wire format itself.

THE PAYLOAD
-----------
The same fields for every service::

    method, path, status, duration_ms, from, timestamp   -- the core
    detail                                               -- why, when not "okay"
    jwt_present, jwt_sub                                 -- who
    client_ip, peer_ip, user_agent, host, referer        -- from where, really

`from` is the raw `x-forwarded-for` header: what the caller and each proxy
CLAIM, kept verbatim for forensics and never to be trusted. `peer_ip` is the
socket peer the server saw (behind Cloud Run, Google's link-local proxy).
`client_ip` is the originating client, resolved by `resolve_client_ip` from the
right-hand end of `from` using the trusted-proxy configuration, or `None` when
it cannot be established. `referer` is the Referer with query and fragment
removed.

CLIENT IP AND SPOOFING
----------------------
A caller may send any `X-Forwarded-For` it likes, but every proxy APPENDS the
peer it saw, so only the entries to the right, written by infrastructure we
operate or trust, are reliable. Cloud Run's front end appends exactly one entry
(verified against `odata-opteryx-app-git` logs, 2026-12-12): a request sent
with `X-Forwarded-For: 1.2.3.4` is logged as `1.2.3.4,<address Google saw>`.
So the default is ONE trusted hop: `client_ip` is the last entry. Configure with
`OPTERYX_TRUSTED_PROXY_HOPS` (0 disables header trust, `client_ip` is then the
peer) and, for a known proxy in front of Google such as Cloudflare,
`OPTERYX_TRUSTED_PROXY_CIDRS` (comma separated): after the hops, entries inside
those ranges are skipped leftward until the first address that is not. The
header is never read from the left.

`ip_hash` is a keyed pseudonym of `client_ip` (HMAC-SHA256, truncated to 128 bits;
IPv6 is hashed by its /64, IPv4 whole),
for long-term statistics once raw addresses are deleted. The key comes from
`OPTERYX_IP_HASH_KEY` (at least 16 bytes; never logged). With no key the field is
null: there is no unkeyed fallback. Rotating the key breaks continuity, so rotate
only deliberately.

Anything else a service needs goes through the extension points below rather
than into a fork of this file: the eight implementations this replaces had
diverged into eight payload shapes, of which only the first six fields were
common.

WHY PURE ASGI, NOT BaseHTTPMiddleware
-------------------------------------
`BaseHTTPMiddleware.call_next()` returns a Response as soon as the status and
headers are captured. It has no visibility into whether the body actually
finished streaming to the client. So a response that started as a clean 200 and
then died mid-stream -- a compression middleware crash, a worker OOM, a dropped
connection -- was audited as a plain "200 okay", indistinguishable from one that
fully succeeded, because the record was written before the body was ever sent.
Seven of the eight services this replaces had that defect.

This wraps `send` directly instead, tracking the bytes actually written and
whether the stream was cleanly terminated (a final message with
`more_body=False`), and reports a distinct status and detail when it was not.
That is the signal a "200 but the client got nothing" incident needs.

WHY AN ERROR RESPONSE CARRIES ITS REASON
----------------------------------------
A route's `HTTPException` is rendered into an ordinary response by FastAPI
before it ever reaches here, so for a 4xx/5xx the only place the reason exists
is the response body. Until 0.3.8 such a response was audited as "okay" -- a
400 that said "okay", with nothing anywhere saying why it was refused. So for a
status of 400 or more the first `ERROR_BODY_LIMIT` bytes of the body are kept
and the reason read out of them (see `_reason_from_body`): a string `detail`
verbatim, a validation-error list as `loc: msg` pairs WITHOUT the `input` each
entry quotes (that input can be a credential), anything else as `HTTP <status>`.
The client was sent that body anyway; this only keeps it for the audit record.

It also does not swallow exceptions into a synthetic empty Response: anything
that reaches here is recorded and then RE-RAISED, so Starlette's own
`ServerErrorMiddleware` (which wraps this entire stack) turns it into a real
error response instead of a blank one going out to the client.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import time
from urllib.parse import urlsplit
from typing import Any
from typing import Callable
from typing import Dict
from typing import Optional

from starlette.requests import Request

from opteryx_shared_services.logging import get_logger

logger = get_logger()

# How much of an error response's body is kept to find its reason, and how long
# the reason may be once found. Error bodies are small; a body over the limit is
# not parsed, its reason is just "HTTP <status>".
ERROR_BODY_LIMIT = 8192
DETAIL_LIMIT = 500


def _reason_from_body(status: int, content_type: str, body: bytes) -> str:
    """Why an error response was an error, read from what the client was sent.

    Never quotes a validation error's `input`: pydantic echoes the offending
    value there, and request bodies carry credentials (CREATE SECRET binds
    through `parameters`).
    """
    fallback = f"HTTP {status}"
    if not body or len(body) > ERROR_BODY_LIMIT:
        return fallback
    if "json" in content_type:
        try:
            document = json.loads(body)
        except (ValueError, UnicodeDecodeError):
            return fallback
        detail = document.get("detail") if isinstance(document, dict) else None
        if isinstance(detail, str) and detail.strip():
            reason = detail.strip()
        elif isinstance(detail, list) and detail:
            parts = []
            for item in detail:
                if not isinstance(item, dict):
                    continue
                loc = ".".join(str(x) for x in item.get("loc") or ())
                msg = str(item.get("msg") or "")
                parts.append(f"{loc}: {msg}" if loc else msg)
            reason = "; ".join(p for p in parts if p)
        else:
            reason = ""
    elif content_type.startswith("text/plain"):
        try:
            reason = body.decode("utf-8").strip()
        except UnicodeDecodeError:
            reason = ""
    else:
        reason = ""
    if not reason:
        return fallback
    if len(reason) > DETAIL_LIMIT:
        reason = reason[: DETAIL_LIMIT - 1] + "\u2026"
    return reason


__all__ = ["AuditMiddleware", "resolve_client_ip", "sanitize_referer", "unverified_claims"]

USER_AGENT_LIMIT = 4096
REFERER_LIMIT = 2048


def _parse_ip(text: str) -> Optional[str]:
    """Canonical text of an IPv4/IPv6 address, or None. Tolerates a port and
    brackets; unwraps IPv4-mapped IPv6 so one client is one string."""
    text = (text or "").strip()
    if not text:
        return None
    if text.startswith("["):
        text = text[1:].split("]", 1)[0]
    elif text.count(":") == 1:  # ipv4:port
        text = text.split(":", 1)[0]
    text = text.split("%", 1)[0]  # zone id
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return str(ip)


def _env_hops() -> int:
    try:
        return max(0, int(os.environ.get("OPTERYX_TRUSTED_PROXY_HOPS", "1")))
    except ValueError:
        return 1


IP_HASH_KEY_ENV = "OPTERYX_IP_HASH_KEY"
IP_HASH_MIN_KEY_BYTES = 16


def _hash_subject(ip: str) -> str:
    """What is hashed for `ip`: an IPv4 address as is, an IPv6 address as its /64.

    A /64 is one subnet, which is what one household or site holds, and a host
    inside it rotates its interface identifier (privacy extensions) every day or
    so. Hashing the whole address would count each rotation as a new visitor.
    """
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if address.version == 6:
        return str(ipaddress.ip_network((address, 64), strict=False))
    return ip


def ip_hash(ip: Optional[str], key: Optional[bytes]) -> Optional[str]:
    """A keyed, stable pseudonym for a client address: HMAC-SHA256, 128 bits, hex.

    Stable so that long-term statistics (unique and returning clients) survive the
    raw address being deleted; keyed so that the 2**32 IPv4 space cannot be
    enumerated to reverse it. IPv6 is hashed by its /64 (see `_hash_subject`), so
    every address in one subnet has the same hash; IPv4 is hashed whole.
    Returns None without a key: there is deliberately no unkeyed fallback,
    because an unsalted hash of an address is the address. The input is the
    canonical address `resolve_client_ip` produced.
    """
    if not ip or not key:
        return None
    return hmac.new(key, _hash_subject(ip).encode("ascii", "ignore"), hashlib.sha256).hexdigest()[:32]


def _env_ip_hash_key() -> Optional[bytes]:
    raw = os.environ.get(IP_HASH_KEY_ENV, "").strip().encode("utf-8")
    if not raw:
        return None
    if len(raw) < IP_HASH_MIN_KEY_BYTES:
        logger.warning(f"{IP_HASH_KEY_ENV} is shorter than {IP_HASH_MIN_KEY_BYTES} bytes: ignored")
        return None
    return raw


def _env_cidrs() -> list:
    return [c for c in os.environ.get("OPTERYX_TRUSTED_PROXY_CIDRS", "").split(",") if c.strip()]


def _networks(cidrs) -> list:
    nets = []
    for cidr in cidrs or ():
        try:
            nets.append(ipaddress.ip_network(str(cidr).strip(), strict=False))
        except ValueError:
            logger.warning(f"ignoring invalid trusted proxy CIDR {cidr!r}")
    return nets


def resolve_client_ip(
    peer: Optional[str],
    forwarded_for: Optional[str],
    trusted_hops: int = 1,
    trusted_cidrs=(),
) -> Optional[str]:
    """The originating client IP, without trusting what the caller wrote.

    Reads `X-Forwarded-For` from the RIGHT. `trusted_hops` entries are
    appended by proxies we operate (Cloud Run's front end appends one, the peer
    it saw), so the entry just beyond them is the first address no trusted
    proxy vouches for being anything but the real peer. With `trusted_cidrs`,
    entries inside those networks (a CDN in front of the platform) are skipped
    leftward until one that is not. Anything malformed, or a header shorter than
    the hop count, falls back to the socket peer. Never raises.
    """
    peer_ip = _parse_ip(peer or "")
    if trusted_hops <= 0 or not forwarded_for:
        return peer_ip
    entries = [e for e in forwarded_for.split(",")]
    if len(entries) < trusted_hops:
        return peer_ip
    nets = _networks(trusted_cidrs)
    index = len(entries) - trusted_hops
    while True:
        candidate = _parse_ip(entries[index])
        if candidate is None:
            return peer_ip
        address = ipaddress.ip_address(candidate)
        if index > 0 and any(address in net for net in nets):
            index -= 1
            continue
        return candidate


def sanitize_referer(value: Optional[str]) -> Optional[str]:
    """A Referer with its query string, fragment and userinfo removed.

    Those are where tokens and personal data end up. Not a URL (or not http/s)
    is not kept.
    """
    if not value:
        return None
    try:
        parts = urlsplit(value.strip())
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        host = parts.hostname
        if ":" in host:
            host = f"[{host}]"
        if parts.port:
            host = f"{host}:{parts.port}"
        return f"{parts.scheme}://{host}{parts.path}"[:REFERER_LIMIT]
    except ValueError:
        return None


def unverified_claims(token: str) -> Optional[Dict[str, Any]]:
    """Decode a JWT's claims WITHOUT verifying the signature.

    Audit must not require a key fetch -- a JWKS round trip on the audit path
    would put an outbound HTTP call in every request's teardown, and a failure
    there would lose the record entirely. The claims are used only to attribute
    the request in the log, never to make an access decision, and by the time
    this runs the request has already been allowed or refused on a verified
    path.

    Decoded here rather than with `python-jose`, which xb500 does not depend on:
    the claims segment is just base64url JSON, so reading it needs no library
    and no dependency this package would otherwise not have.
    """
    try:
        segment = token.split(".")[1]
        # base64url without padding; `binascii` rejects the wrong amount, so
        # pad it back up to a multiple of four.
        padded = segment + "=" * (-len(segment) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (IndexError, ValueError, binascii.Error, UnicodeDecodeError):
        return None
    return claims if isinstance(claims, dict) else None


class AuditMiddleware:
    """Audit every HTTP request, once, after the response has really been sent.

    Added like any other middleware::

        service.add_middleware(AuditMiddleware)

    Two extension points, so a service can record something specific without
    forking the payload:

    - ``request.state.audit_extra`` -- a dict any route may set while handling
      the request. Merged into the payload. This is how a handler reports what
      it did (the result of the work, a failure reason) without the middleware
      having to know anything about that route.
    - ``extra_fields`` -- a callable taking the `Request` and returning a dict,
      run after the response completes. For things derived from the request or
      the environment rather than from the handler.

    Neither may overwrite a standard field, and a raising `extra_fields` is
    logged and ignored: an audit record that is merely incomplete is better than
    no audit record, and far better than a 500 caused by the auditing itself.
    """

    def __init__(
        self,
        app,
        extra_fields: Optional[Callable[[Request], Dict[str, Any]]] = None,
        trusted_proxy_hops: Optional[int] = None,
        trusted_proxy_cidrs=None,
        ip_hash_key: Optional[bytes] = None,
    ):
        self.app = app
        # Keyed pseudonym of the client address; None (no key) means no `ip_hash`.
        self.ip_hash_key = ip_hash_key if ip_hash_key is not None else _env_ip_hash_key()
        self.extra_fields = extra_fields
        # Default from the environment, so a fleet service needs no code change.
        self.trusted_proxy_hops = _env_hops() if trusted_proxy_hops is None else trusted_proxy_hops
        self.trusted_proxy_cidrs = (
            _env_cidrs() if trusted_proxy_cidrs is None else list(trusted_proxy_cidrs)
        )

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive=receive)
        start = time.time()
        state = {
            "status": None,
            "bytes_sent": 0,
            "body_started": False,
            "completed": False,
            "content_type": "",
            # The start of an error response's body, for its reason; None
            # unless the status is an error.
            "error_body": None,
        }

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                state["status"] = message["status"]
                state["body_started"] = True
                if message["status"] >= 400:
                    state["error_body"] = bytearray()
                    for name, value in message.get("headers") or ():
                        if name.lower() == b"content-type":
                            state["content_type"] = value.decode("latin-1").lower()
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                state["bytes_sent"] += len(chunk)
                kept = state["error_body"]
                if kept is not None and len(kept) <= ERROR_BODY_LIMIT:
                    # One byte past the limit is enough to know it was over.
                    kept += chunk[: ERROR_BODY_LIMIT + 1 - len(kept)]
                if not message.get("more_body", False):
                    state["completed"] = True
            await send(message)

        transport_error = None
        try:
            await self.app(scope, receive, send_wrapper)
        except Exception as exc:
            transport_error = exc
        finally:
            self._record(request, scope, state, transport_error, start)

        if transport_error is not None:
            # Re-raised, NOT swallowed into a synthetic empty Response, so
            # Starlette's ServerErrorMiddleware can produce a real error.
            raise transport_error

    # -- the record --------------------------------------------------------

    @staticmethod
    def _status_and_detail(state, transport_error) -> tuple:
        """What happened, and how the client experienced it."""
        if transport_error is not None:
            status = state["status"] or getattr(transport_error, "status_code", 500)
            if state["body_started"] and not state["completed"]:
                # Headers (possibly a 2xx) already went out before the chain
                # died, and the body never finished -- the client received a
                # truncated response despite the "successful" status. This is
                # the case BaseHTTPMiddleware cannot see.
                return status, (
                    f"transport failure after {state['bytes_sent']} bytes sent: "
                    f"{type(transport_error).__name__}: {transport_error}"
                )
            # Either nothing went out at all, or a complete response did before
            # the exception propagated -- which is the normal path when
            # Starlette's ServerErrorMiddleware renders a 500 and re-raises.
            # Calling that a transport failure would misreport a client that
            # got a whole, correct error response.
            return status, f"{type(transport_error).__name__}: {transport_error}"

        if state["body_started"] and not state["completed"]:
            # No exception, but the stream was never cleanly terminated: the app
            # returned without a final more_body=False chunk.
            return state["status"] or 0, (
                f"incomplete response: only {state['bytes_sent']} bytes sent, stream not terminated"
            )

        status = state["status"] or 0
        if status >= 400:
            body = bytes(state["error_body"] or b"")
            return status, _reason_from_body(status, state["content_type"], body)
        return status, "okay"

    def _record(self, request: Request, scope, state, transport_error, start) -> None:
        duration_ms = int((time.time() - start) * 1000)
        status, detail = self._status_and_detail(state, transport_error)
        peer_ip = request.client.host if request.client else None

        client_ip = self._client_ip(request, peer_ip)
        payload: Dict[str, Any] = {
            "method": request.method,
            "path": request.url.path,
            "status": status,
            "duration_ms": duration_ms,
            # What the caller and proxies claim, verbatim. Not to be trusted.
            "from": request.headers.get("x-forwarded-for", "-"),
            # The peer the server actually saw...
            "peer_ip": peer_ip,
            # ...and the originating client, resolved from the trusted end.
            "client_ip": client_ip,
            # ...and its keyed, stable pseudonym, which outlives the raw address.
            "ip_hash": self._ip_hash(client_ip),
            "user_agent": request.headers.get("user-agent", "")[:USER_AGENT_LIMIT],
            "host": request.headers.get("host", ""),
            "referer": sanitize_referer(request.headers.get("referer")),
            "timestamp": int(time.time()),
            "detail": detail,
        }
        payload.update(self._identity(request, scope))

        for extra in (self._state_extra(scope), self._callable_extra(request)):
            for key, value in extra.items():
                # `setdefault`: an extension may add fields, never rewrite the
                # ones the ingestion selects and joins on.
                payload.setdefault(key, value)

        logger.audit(payload)

    def _ip_hash(self, client_ip: Optional[str]) -> Optional[str]:
        try:
            return ip_hash(client_ip, self.ip_hash_key)
        except Exception as exc:  # auditing must never break a request
            logger.warning(f"ip hash failed: {type(exc).__name__}")
            return None

    def _client_ip(self, request: Request, peer_ip: Optional[str]) -> Optional[str]:
        try:
            return resolve_client_ip(
                peer_ip,
                request.headers.get("x-forwarded-for"),
                self.trusted_proxy_hops,
                self.trusted_proxy_cidrs,
            )
        except Exception as exc:  # auditing must never break a request
            logger.warning(f"client ip resolution failed: {type(exc).__name__}: {exc}")
            return None

    @staticmethod
    def _identity(request: Request, scope) -> Dict[str, Any]:
        """Who made the request, if a bearer token says so.

        Prefers claims an auth dependency has already verified and stashed on
        `request.state` -- that is backed by the ASGI scope and so is visible
        here once the app has run, which avoids a second decode per request.
        Falls back to an unverified read only when the request never reached
        that dependency (refused upstream, no matching route), where there is
        nothing on state to read.
        """
        auth = request.headers.get("authorization")
        if not auth or not auth.lower().startswith("bearer "):
            return {}

        identity: Dict[str, Any] = {"jwt_present": True}
        claims = scope.get("state", {}).get("claims")
        if not isinstance(claims, dict):
            claims = unverified_claims(auth.split(" ", 1)[1])
        if isinstance(claims, dict) and claims.get("sub"):
            identity["jwt_sub"] = claims["sub"]
        return identity

    @staticmethod
    def _state_extra(scope) -> Dict[str, Any]:
        extra = scope.get("state", {}).get("audit_extra")
        return extra if isinstance(extra, dict) else {}

    def _callable_extra(self, request: Request) -> Dict[str, Any]:
        if self.extra_fields is None:
            return {}
        try:
            extra = self.extra_fields(request)
        except Exception as exc:
            logger.warning(f"audit extra_fields failed: {type(exc).__name__}: {exc}")
            return {}
        return extra if isinstance(extra, dict) else {}
