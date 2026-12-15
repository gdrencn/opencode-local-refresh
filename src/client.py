"""OpenAI-compatible model discovery transport. No terminal or config access."""
import http.client
import ipaddress
import json
import re
import socket

from .network import invalid_constant, retry_get, RetryableStatus


def endpoint(host, port):
    scheme, sep, tail = host.partition("://")
    scheme, host = (scheme.lower(), tail) if sep else ("http", host)
    if scheme not in ("http", "https"):
        raise ValueError("服务地址仅支持 http:// 或 https://。")
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if ":" in host:
        try:
            ip = ipaddress.IPv6Address(host)
        except ValueError as exc:
            # The supplied text may contain URL credentials.
            raise ValueError("IPv6 地址无效，请只填写主机或 IP，端口单独填写。") from exc
        if "%" in host and not re.fullmatch(r"[A-Za-z0-9_.-]+", host.partition("%")[2]):
            raise ValueError("IPv6 接口名称无效。")
        host = "[" + str(ip) + "]"
    elif len(host) > 254 or not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in (host[:-1] if host.endswith(".") else host).split(".")):
        raise ValueError("请输入主机名或 IP，端口在下一项填写。")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("端口必须是 1–65535 之间的整数。")
    return scheme, f"{host}:{int(port)}"


def unique_fields(pairs):
    fields = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError("JSON 字段重复。")
        fields[name] = value
    return fields


def read_response(reply, url):
    size_limit = 32 * 1024 * 1024
    expected = reply.length
    if expected is not None and expected > size_limit:
        raise ValueError(f"GET {url} 响应超过 32 MiB。")
    raw = reply.read(size_limit + 1)
    if len(raw) > size_limit or (expected is not None and len(raw) != expected):
        raise ValueError(f"GET {url} 响应过大或传输不完整。")
    try:
        data = json.loads(raw, object_pairs_hook=unique_fields, parse_constant=invalid_constant)
    except ValueError as exc:
        raise ValueError(f"GET {url} 返回 HTTP 200，但不是有效的 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"GET {url} 没有返回 JSON 对象。")
    if "error" in data:
        raise ValueError(f"GET {url} 返回 HTTP 200，但响应包含 error 字段。")
    return data


class Server:
    def __init__(self, scheme, address, ask_key):
        self.address = address
        self.origin = f"{scheme}://{address}"
        self.connect = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        self.ask_key = ask_key
        self.key = None

    def _request(self, path):
        url = self.origin + path
        conn = self.connect(self.address, timeout=10)
        try:
            headers = {"Accept": "application/json"}
            if self.key:
                headers["Authorization"] = "Bearer " + self.key
            conn.request("GET", path, headers=headers)
            reply = conn.getresponse()
            if reply.status in (502, 503, 504):
                raise RetryableStatus(f"GET {url} 返回 HTTP {reply.status}，请稍后重试。")
            return reply.status, read_response(reply, url) if reply.status == 200 else None
        finally:
            conn.close()

    def get(self, path, optional=False):
        url = self.origin + path
        while True:
            try:
                status, data = retry_get(lambda: self._request(path))
            except ConnectionRefusedError as exc:
                raise ValueError(f"无法连接 {self.origin}，请检查服务是否启动、端口是否正确。") from exc
            except (TimeoutError, socket.timeout) as exc:
                raise ValueError(f"请求超时：{url}") from exc
            except http.client.HTTPException as exc:
                # Malformed status lines may contain arbitrary response data.
                raise ValueError(f"GET {url} 失败：{type(exc).__name__}") from exc
            except OSError as exc:
                raise ValueError(f"GET {url} 失败：{exc}") from exc
            if status == 200 or (optional and status in (404, 405)):
                return data
            if status not in (401, 403):
                reason = http.client.responses.get(status, "")
                raise ValueError(f"GET {url} 返回 HTTP {status} {reason}。")
            if self.key:
                raise ValueError(f"认证失败（HTTP {status}），请检查 API Key 和访问权限。")
            self.key = self.ask_key(self.origin)
