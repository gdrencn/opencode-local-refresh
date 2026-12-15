"""Shared retry policy for idempotent reads, including GitHub releases."""
import socket
import time


class RetryableStatus(ValueError):
    """HTTP 502, 503 or 504."""


def retry_get(request):
    """At most two retries. Never retry bad data, auth or TLS validation errors."""
    for delay in (0.25, 0.5, None):
        try:
            return request()
        except socket.gaierror as exc:
            if exc.errno != socket.EAI_AGAIN or delay is None:
                raise
        except (RetryableStatus, ConnectionResetError, ConnectionAbortedError,
                BrokenPipeError, TimeoutError, socket.timeout):
            if delay is None:
                raise
        time.sleep(delay)


def invalid_constant(token):
    raise ValueError(f"无效的 JSON 数值：{token}")
