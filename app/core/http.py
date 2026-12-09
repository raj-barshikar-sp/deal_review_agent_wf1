"""Shared HTTP helpers: a TLS context, and one outbound exchange that retries transient failures."""

import http.client
import os
import random
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request

from app.core.log import clean, logger

IDEMPOTENT_METHODS = {"GET", "HEAD", "PUT", "DELETE", "OPTIONS"}
RETRY_STATUSES = {408, 429, 500, 502, 503, 504}
# The server is saying it did not act on the request, so even a POST may be sent again.
UNPROCESSED_STATUSES = {429, 503}
TRANSPORT_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, http.client.HTTPException)
BASE_DELAY_SECONDS = 1.0
MAX_WAIT_SECONDS = 30.0


def ssl_context() -> ssl.SSLContext:
    """TLS context that prefers certifi's CA bundle when it is installed."""
    try:
        import certifi

        return ssl.create_default_context(cafile=certifi.where())
    except ImportError:
        return ssl.create_default_context()


def _retry_after(headers) -> float | None:
    try:
        return max(0.0, float(headers.get("Retry-After")))
    except (AttributeError, TypeError, ValueError):
        return None


def _body(error: urllib.error.HTTPError) -> bytes:
    try:
        return error.read()
    except TRANSPORT_ERRORS:
        return b""


def _worth_repeating(error: BaseException, idempotent: bool) -> bool:
    reason = getattr(error, "reason", error)
    if isinstance(reason, ssl.SSLCertVerificationError):
        return False  # a bad certificate does not fix itself
    # A connection that was never made cannot have changed anything, so any method may try again.
    return idempotent or isinstance(reason, (ConnectionRefusedError, socket.gaierror))


def fetch(request: urllib.request.Request, *, timeout: float, context: ssl.SSLContext | None = None, idempotent: bool | None = None):
    """One HTTP exchange, returned as (status, body, headers). Error statuses are returned, not raised.

    Transient failures are retried with exponential backoff and jitter, and Retry-After is honoured:
    timeouts, dropped connections, and 408/429/500/502/503/504. A request that is not safe to repeat
    (a POST that creates something) is only retried when the server cannot have acted on it: 429, 503,
    or a connection that was never made. `idempotent` overrides the guess made from the method.

    HTTP_RETRY_ATTEMPTS (default 3) is the total number of tries, and HTTP_RETRY_BUDGET_SECONDS
    (default 60) stops a new try from starting once that long has passed since the first one. After
    the last try the final error response is returned, or a transport failure is raised as URLError.
    """
    if idempotent is None:
        idempotent = request.get_method() in IDEMPOTENT_METHODS
    attempts = max(1, int(os.environ.get("HTTP_RETRY_ATTEMPTS", "3")))
    budget = float(os.environ.get("HTTP_RETRY_BUDGET_SECONDS", "60"))
    started = time.monotonic()
    for attempt in range(1, attempts + 1):
        response = error = None
        try:
            with urllib.request.urlopen(request, context=context or ssl_context(), timeout=timeout) as reply:
                return reply.status, reply.read(), reply.headers
        except urllib.error.HTTPError as exc:
            response = (exc.code, _body(exc), exc.headers)
            again = exc.code in (RETRY_STATUSES if idempotent else UNPROCESSED_STATUSES)
            hint, reason = _retry_after(exc.headers), f"HTTP {exc.code}"
        except TRANSPORT_ERRORS as exc:
            error = exc
            again = _worth_repeating(exc, idempotent)
            hint, reason = None, clean(getattr(exc, "reason", exc) or type(exc).__name__, 120)
        backoff = BASE_DELAY_SECONDS * 2 ** (attempt - 1) * random.uniform(0.5, 1.5)
        wait = min(MAX_WAIT_SECONDS, backoff if hint is None else hint)
        if not again or attempt == attempts or time.monotonic() - started + wait > budget:
            break
        logger.warning(
            "Retrying %s %s in %.1fs (%s, try %d of %d)",
            request.get_method(), urllib.parse.urlsplit(request.full_url).netloc, wait, reason, attempt + 1, attempts,
        )
        time.sleep(wait)
    if error is not None:
        raise error if isinstance(error, urllib.error.URLError) else urllib.error.URLError(error)
    return response
