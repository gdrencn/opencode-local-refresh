#!/bin/sh
# opencode-local-refresh: standalone installer and refresh command
version=v1.1.0
set -eu

name=opencode-local-refresh
usage() {
    echo "用法：$name [--dry-run | --install | --update | --version | --help]"
    echo "无参数：刷新当前用户的 OpenCode local provider；--dry-run：仅预演刷新。"
    echo "--install：仅安装本地脚本；--update：仅检查并安装 GitHub 最新正式版。"
}
case "$#:${1-}" in
    0:|1:--dry-run|1:--install|1:--update|1:update) ;;
    1:--version) echo "$name $version"; exit 0 ;;
    1:--help|1:-h) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac
if ! command -v python3 >/dev/null 2>&1; then
    echo "需要 Python 3.7+ 标准库；未安装命令或修改配置。" >&2
    exit 1
fi

case "${1-}" in
--install|--update|update)
    exec python3 -IB - "$1" "$0" "$version" <<'INSTALL'
# Shared installer: regenerate install.sh with python3 -IB tests/test_install.py --sync.
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from urllib.parse import urlsplit

NAME = "opencode-local-refresh"
REPO = "gdrencn/" + NAME
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
LIMIT = 2 * 1024 * 1024
BIN = "OPENCODE_LOCAL_REFRESH_BIN_DIR"
os.environ.pop("SSLKEYLOGFILE", None)


def version(tag):
    if not isinstance(tag, str) or not re.fullmatch(r"v(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*)){2}", tag):
        raise ValueError("版本号必须是正式版 vX.Y.Z。")
    return tuple(map(int, tag[1:].split(".")))


def script_tag(data):
    lines = data.split(b"\n", 3)
    legacy = b"# opencode-local-refresh: standalone Linux installer and refresh command"
    marker = b"# opencode-local-refresh: standalone installer and refresh command"
    if lines[:2] == [b"#!/bin/sh", legacy]:
        return "v1.0.0"
    if (len(lines) != 4 or lines[:2] != [b"#!/bin/sh", marker]
            or not lines[2].startswith(b"version=")):
        raise ValueError("文件不是 opencode-local-refresh，拒绝覆盖或安装。")
    tag = lines[2][8:].decode("ascii")
    version(tag)
    return tag


def get(url):
    for attempt in range(4):
        parts = urlsplit(url)
        if attempt and (parts.scheme != "https" or parts.fragment or parts.netloc not in (
                "release-assets.githubusercontent.com", "objects.githubusercontent.com")):
            raise ValueError("拒绝非 GitHub 发布资产的重定向。")
        conn = http.client.HTTPSConnection(parts.netloc, timeout=20)
        try:
            conn.request("GET", parts.path + ("?" + parts.query if parts.query else ""),
                         headers={"User-Agent": NAME})
            response = conn.getresponse()
            if response.status in (301, 302, 303, 307, 308) and url != LATEST:
                url = response.getheader("Location", "")
                continue
            if response.status != 200:
                raise ValueError(f"GitHub 请求失败：HTTP {response.status}。")
            size = response.length
            data = response.read(LIMIT + 1)
            if len(data) > LIMIT or (size is not None and len(data) != size):
                raise ValueError("GitHub 响应过大或传输不完整。")
            return data
        finally:
            conn.close()
    raise ValueError("GitHub 重定向次数过多。")


def latest():
    release = json.loads(get(LATEST))
    if (not isinstance(release, dict) or release.get("draft") is not False
            or release.get("prerelease") is not False):
        raise ValueError("GitHub 返回的不是正式发布版。")
    tag = release.get("tag_name")
    version(tag)
    return tag, release.get("assets")


def asset(tag, assets):
    filename = NAME + ".sh"
    url = f"https://github.com/{REPO}/releases/download/{tag}/{filename}"
    if not isinstance(assets, list):
        raise ValueError("GitHub 发布资产列表无效。")
    matches = [a for a in assets if isinstance(a, dict) and a.get("name") == filename]
    if len(matches) != 1 or matches[0].get("browser_download_url") != url:
        raise ValueError("GitHub 发布资产缺失、重复或来源不正确。")
    digest = matches[0].get("digest")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("GitHub 未提供有效的 SHA-256 校验值。")
    return url, digest[7:]


# Only this fixed transaction may run under sudo. File contents travel as data
# over stdin. Recheck the pre-download snapshot under a directory-wide lock.
COMMIT = r'''
import fcntl, hashlib, os, signal, stat, sys, tempfile

sys.tracebacklimit = 0
directory, expected, digest = sys.argv[1:]
name = "opencode-local-refresh"
data = sys.stdin.buffer.read()
if hashlib.sha256(data).hexdigest() != digest:
    sys.exit("安装数据传输不完整。")
os.makedirs(directory, mode=0o755, exist_ok=True)
os.chdir(directory)
lock = os.open(".", os.O_RDONLY)
fcntl.flock(lock, fcntl.LOCK_EX)
try:
    mode = os.lstat(name).st_mode
except FileNotFoundError:
    current = "-"
else:
    if not stat.S_ISREG(mode):
        sys.exit("目标不是普通文件，拒绝覆盖。")
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        old = file.read(2 * 1024 * 1024 + 1)
    if old == data and mode & 0o111 == 0o111:
        sys.exit(0)
    current = hashlib.sha256(old).hexdigest()
if current != expected:
    sys.exit("安装期间目标已改变，请重试。")

def stop(*_):
    sys.exit(1)

for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
    signal.signal(sig, stop)
fd, stage = tempfile.mkstemp(prefix="." + name + ".", dir=".")
try:
    with os.fdopen(fd, "wb") as file:
        file.write(data)
        file.flush()
        os.fchmod(fd, 0o755)
        os.fsync(fd)
    os.replace(stage, name)
finally:
    try:
        os.unlink(stage)
    except FileNotFoundError:
        pass
'''


def commit(directory, old, data):
    parent = directory
    while not parent.exists():
        parent = parent.parent
    command = [sys.executable]
    if BIN not in os.environ and not os.access(parent, os.W_OK | os.X_OK):
        command = ["sudo", "--", "/usr/bin/python3"]
    expected = "-" if old is None else hashlib.sha256(old).hexdigest()
    digest = hashlib.sha256(data).hexdigest()
    subprocess.run(command + ["-IBS", "-c", COMMIT, str(directory), expected, digest],
                   input=data, check=True)


def destination():
    directory = Path(os.environ.get(BIN, "/usr/local/bin"))
    if not directory.is_absolute():
        raise ValueError(f"{BIN} 必须为绝对路径。")
    path = directory / NAME
    resolved = directory.resolve()
    shadow = None
    for entry in os.get_exec_path():
        if Path(entry).resolve() == resolved:
            if shadow:
                raise ValueError(f"PATH 中有另一个优先的 {NAME}：{shadow}。")
            break
        other = Path(entry) / NAME
        if not shadow and other.is_file() and os.access(other, os.X_OK):
            shadow = other
    else:
        if BIN not in os.environ:
            raise ValueError(f"{directory} 不在 PATH 中，无法注册全局命令。")
        print(f"{directory} 不在 PATH 中，请使用完整路径。", file=sys.stderr)
    return path


def installed(path):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"目标不是普通文件：{path}。拒绝覆盖。")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        data = file.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("目标文件过大，拒绝覆盖。")
    return data


def main(action, source, running):
    path = destination()
    old = installed(path)
    current = script_tag(old) if old is not None else None
    preview = action == "bootstrap" and source == "--dry-run"
    if action == "--install":
        tag = running
        data = Path(source).read_bytes()
        if script_tag(data) != tag:
            raise ValueError("本地安装文件与当前版本不符。")
    else:
        tag, assets = latest()
        if running and version(tag) < version(running):
            raise ValueError(f"当前命令 {running}，拒绝降级到 {tag}。")
        if running == tag:
            print(f"当前命令 {running} 已是最新版本。")
            return
    if current and version(tag) < version(current):
        raise ValueError(f"已安装 {current}，拒绝降级到 {tag}。")
    same = current == tag and os.access(path, os.X_OK)
    if action == "--install":
        same = same and old == data
    if action != "--install" and (not same or preview):
        url, digest = asset(tag, assets)
        data = old if same else get(url)
        if hashlib.sha256(data).hexdigest() != digest or script_tag(data) != tag:
            raise ValueError(f"{tag} SHA-256 校验失败或脚本版本不符。")
    if same:
        print(f"已安装相同版本 {tag}：{path}")
    else:
        commit(path.parent, old, data)
        print(f"已安装 {tag}：{path}")
    if preview:
        sys.stdout.flush()
        try:
            tty = os.open("/dev/tty", os.O_RDONLY)
        except OSError:
            sys.exit(f"没有可用终端，已保留安装。请在终端运行：{NAME} --dry-run")
        os.dup2(tty, 0)
        os.execv(str(path), [str(path), "--dry-run"])


try:
    main(*sys.argv[1:])
except subprocess.CalledProcessError:
    sys.exit("写入安装目录失败。")
except (OSError, ValueError, http.client.HTTPException, RuntimeError) as exc:
    sys.exit(f"安装或更新失败：{exc}")
INSTALL
    ;;
esac

# Some /bin/sh implementations spool large here-documents to disk. Read the
# refresh body from this file instead, leaving stdin attached to the caller.
exec python3 -IBS -c '
import sys
sys.argv.pop(0)
with open(sys.argv[0], "rb") as script:
    body = script.read().split(b"\n# BEGIN REFRESH\n", 1)[1].rsplit(b"\nPYTHON", 1)[0]
exec(compile(body, sys.argv[0], "exec"))
' "$0" "$@"
: <<'PYTHON'
# BEGIN REFRESH
import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import sys
import tempfile
import termios
from typing import NamedTuple

# Python's default HTTPS context can otherwise create a TLS key log.
os.environ.pop("SSLKEYLOGFILE", None)
DEFAULT_LEVELS = ("off", "low", "medium", "xhigh")


def desktop_apps():
    for directory in (Path("/Applications"), Path.home() / "Applications"):
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.casefold() in ("opencode.app", "opencode desktop.app") and entry.is_dir():
                        yield entry.path
        except OSError:
            continue


def environment(preview):
    system = os.uname()
    mac = system.sysname == "Darwin"
    cli = shutil.which("opencode")
    apps = list(desktop_apps()) if mac else []
    xdg = os.environ.get("XDG_CONFIG_HOME")
    directory = (Path(xdg) if xdg else Path.home() / ".config") / "opencode"
    custom = [key for key in ("OPENCODE_CONFIG", "OPENCODE_CONFIG_DIR", "OPENCODE_CONFIG_CONTENT")
              if os.environ.get(key)]
    if preview:
        print("只读预演（--dry-run）：不写入任何文件，不启动 OpenCode。")
        print(f"平台：{'macOS' if mac else system.sysname}；架构：{system.machine}；"
              f"Python：{sys.version.split()[0]}（{sys.executable}）")
        print("OpenCode CLI：" + (os.path.abspath(cli) if cli else "PATH 中未发现"))
        print("macOS Desktop：" + (("、".join(apps) or "未发现") if mac else "不适用"))
        if not (cli or apps):
            print("警告：未发现 OpenCode 安装证据，仍可独立刷新用户级配置。")
        source = "XDG_CONFIG_HOME" if xdg else "默认 ~/.config"
        print(f"V2 用户级配置目录：{directory}（来源：{source}）")
        print("按用户级路径推定；无法确认 OpenCode 运行时实际加载的配置，项目或系统设置可能覆盖。")
    if custom:
        print("警告：检测到自定义配置变量 " + "、".join(custom) + "，本工具仅处理 V2 用户级路径。",
              file=sys.stdout if preview else sys.stderr)
    return directory, "127.0.0.1" if mac else "host.orb.internal"


def endpoint(default_host):
    host = input(f"服务主机或 IP [{default_host}]: ").strip() or default_host
    scheme, sep, tail = host.partition("://")
    scheme, host = (scheme.lower(), tail) if sep else ("http", host)
    if scheme not in ("http", "https"):
        raise ValueError("服务地址仅支持 http:// 或 https://。")
    port = input("服务端口 [5555]: ").strip() or "5555"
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
    elif not all(re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
                 for label in (host[:-1] if host.endswith(".") else host).split(".")) or len(host) > 254:
        raise ValueError("请输入主机名或 IP，端口在下一项填写。")
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1 <= int(port) <= 65535:
        raise ValueError("端口必须是 1–65535 之间的整数。")
    return scheme, f"{host}:{int(port)}"


def masked_key(origin):
    with open("/dev/tty", "r+b", buffering=0) as tty:
        fd = tty.fileno()
        original = termios.tcgetattr(fd)
        mode = termios.tcgetattr(fd)
        mode[3] &= ~(termios.ECHO | termios.ICANON)
        mode[6][termios.VMIN] = 1
        mode[6][termios.VTIME] = 0
        key = bytearray()
        try:
            termios.tcsetattr(fd, termios.TCSANOW, mode)
            tty.write(f"{origin} 要求鉴权。API Key: ".encode())
            while True:
                char = tty.read(1)
                if char in (b"\r", b"\n"):
                    break
                if char in (b"", b"\x04"):
                    raise EOFError
                if char in (b"\x7f", b"\x08"):
                    if key:
                        key.pop()
                        tty.write(b"\b \b")
                elif b"!" <= char <= b"~":
                    key.extend(char)
                    tty.write(b"*")
        finally:
            termios.tcsetattr(fd, termios.TCSANOW, original)
            tty.write(b"\n")
    if not key:
        raise ValueError("API Key 为空。")
    return key.decode("ascii")


def unique_fields(pairs):
    fields = {}
    for name, value in pairs:
        if name in fields:
            raise ValueError("JSON 字段重复。")
        fields[name] = value
    return fields


def invalid_constant(token):
    raise ValueError(f"无效的 JSON 数值：{token}")


class Server:
    def __init__(self, scheme, address):
        self.address = address
        self.origin = f"{scheme}://{address}"
        self.connect = http.client.HTTPSConnection if scheme == "https" else http.client.HTTPConnection
        self.key = None

    def get(self, path, optional=False):
        url = self.origin + path
        while True:
            conn = self.connect(self.address, timeout=10)
            try:
                headers = {"Accept": "application/json"}
                if self.key:
                    headers["Authorization"] = "Bearer " + self.key
                conn.request("GET", path, headers=headers)
                reply = conn.getresponse()
                if reply.status == 200:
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
                if optional and reply.status in (404, 405):
                    return None
                if reply.status not in (401, 403) or self.key:
                    hint = " 请检查 API Key 和访问权限。" if self.key and reply.status in (401, 403) else ""
                    reason = http.client.responses.get(reply.status, "")
                    raise ValueError(f"GET {url} 返回 HTTP {reply.status} {reason}。{hint}")
            except http.client.HTTPException as exc:
                # Malformed status lines may contain arbitrary response data.
                raise ValueError(f"GET {url} 失败：{type(exc).__name__}") from exc
            except OSError as exc:
                raise ValueError(f"GET {url} 失败：{exc}") from exc
            finally:
                conn.close()
            try:
                self.key = masked_key(self.origin)
            except OSError as exc:
                raise ValueError(f"GET {url} 需要 API Key，请在交互式终端中运行：{exc}") from exc


def valid_id(value):
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and value.isprintable() and not any(t in value for t in ("#", "{env:", "{file:", "${")))


def by_id(rows, source):
    if not isinstance(rows, list):
        raise ValueError(f"{source} 缺少模型列表。")
    indexed = {}
    for index, row in enumerate(rows):
        model = row.get("id") if isinstance(row, dict) else None
        if not valid_id(model):
            raise ValueError(f"{source}[{index}].id 无效。")
        if model in indexed:
            raise ValueError(f"{source}[{index}].id 重复：{model!r}。")
        indexed[model] = row
    return indexed


def reported_levels(row, source):
    field = f"{source}：模型 {row['id']} 的 reasoning_levels"
    if "reasoning_levels" not in row:
        raise ValueError(f"{field} 字段缺失，无法确认档位。")
    levels = row["reasoning_levels"]
    if not isinstance(levels, list):
        raise ValueError(f"{field} 应为数组。")
    seen = set()
    for level in levels:
        if not valid_id(level) or level.startswith("*") or level in seen:
            raise ValueError(f"{field} 含有无效或重复的档位。")
        seen.add(level)
    return levels


def reasoning_variants(levels, status_extension):
    variants = []
    for level in levels or DEFAULT_LEVELS:
        if status_extension:
            body = {"enable_thinking": level != "off"}
            if level not in ("off", "on"):
                body["reasoning_effort"] = level
        else:
            # Generic Chat Completions has an effort field, no thinking toggle.
            effort = "none" if not levels and level == "off" else level
            body = {"reasoning_effort": effort}
        variants.append({"id": level if levels else "*" + level, "body": body})
    return variants


def status_details(server, visible):
    status = server.get("/v1/models/status", optional=True)
    if status is None:
        return {}
    # Some servers route this path to /v1/models/{id}.
    if status.get("object") == "model" and status.get("id") == "status" and "status" in visible:
        return {}
    details = by_id(status.get("models"), "/v1/models/status.models")
    if "model_count" in status:
        count = status["model_count"]
        if type(count) is not int or count != len(details):
            raise ValueError(f"/v1/models/status 的 model_count 与实际 {len(details)} 条状态不符。")
    missing = visible.keys() - details.keys()
    if missing:
        raise ValueError("/v1/models/status 缺少模型状态：" + ", ".join(sorted(missing)))
    unlisted = [model for model in details.keys() - visible.keys()
                if not (details[model].get("is_hidden") is True or details[model].get("is_helper") is True)]
    if unlisted:
        raise ValueError("/v1/models 未列出状态接口中的可见模型：" + ", ".join(sorted(unlisted)))
    return details


def inventory(server):
    public = server.get("/v1/models")
    if public.get("object") != "list":
        raise ValueError("/v1/models 响应的 object 字段不是 list。")
    if public.get("has_more") or public.get("next"):
        raise ValueError("/v1/models 返回了分页结果，无法用单页覆盖完整模型列表。")
    visible = by_id(public.get("data"), "/v1/models.data")
    if not visible:
        raise ValueError("/v1/models.data 为空，无法确认有可同步的模型。")
    inline = {}
    for model, card in visible.items():
        if card.get("object") != "model":
            raise ValueError(f"/v1/models.data：{model} 的 object 字段不是 model。")
        if "reasoning_levels" in card:
            inline[model] = reported_levels(card, "/v1/models")
    details = status_details(server, visible) if inline.keys() != visible.keys() else {}
    models = {}
    for model, card in visible.items():
        detail = details.get(model, {})
        levels = inline.get(model, [])
        if detail:
            observed = reported_levels(detail, "/v1/models/status")
            if model in inline and set(levels) != set(observed):
                raise ValueError(f"{model} 的模型列表和状态接口返回了不同的思考档位。")
            levels = observed
        entry = {
            "name": model,
            "capabilities": {"reasoning": {"supported": True}},
            "variants": reasoning_variants(levels, bool(detail)),
        }
        limit = {}
        for field, value in (("context", card.get("max_model_len")),
                             ("output", detail.get("max_tokens", card.get("max_tokens")))):
            if type(value) is int and value > 0:
                limit[field] = value
        if limit:
            entry["limit"] = limit
        models[model] = entry
    return models


def same_json(left, right):
    # Python considers True == 1; OpenCode requires the JSON types to match.
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


# Track JSONC value spans so a refresh preserves comments, whitespace and
# unrelated settings byte-for-byte, including trailing commas and CRLF.
class Jsonc:
    trivia = re.compile(r"(?:\s+|//[^\r\n]*|/\*[\s\S]*?\*/)*")
    decoder = json.JSONDecoder(parse_constant=invalid_constant)

    def __init__(self, text):
        self.text = text
        self.spans = {}
        self.pos = 0
        self.root = self.value(())
        if self.peek() or not isinstance(self.root, dict):
            raise ValueError("OpenCode 配置必须是一个 JSON/JSONC 对象。")

    def peek(self):
        self.pos = self.trivia.match(self.text, self.pos).end()
        return self.text[self.pos:self.pos + 1]

    def value(self, path):
        token = self.peek()
        start = self.pos
        if token in ("{", "["):
            obj = token == "{"
            value = {} if obj else []
            end = "}" if obj else "]"
            self.pos += 1
            while self.peek() != end:
                if obj:
                    key, self.pos = self.decoder.raw_decode(self.text, self.pos)
                    if not isinstance(key, str) or key in value or self.peek() != ":":
                        raise ValueError(f"配置第 {self.pos} 字符附近的对象键无效或重复。")
                    self.pos += 1
                    value[key] = self.value(path + (key,))
                else:
                    value.append(self.value(path + (len(value),)))
                if self.peek() == end:
                    break
                if self.peek() != ",":
                    raise ValueError(f"配置第 {self.pos} 字符附近缺少逗号。")
                self.pos += 1
            self.pos += 1
        else:
            value, self.pos = self.decoder.raw_decode(self.text, self.pos)
        self.spans[path] = (start, self.pos)
        return value

    def put(self, path, value):
        obj = self.root
        for depth, key in enumerate(path):
            if not isinstance(obj, dict):
                raise ValueError(f"配置中的 {'.'.join(path[:depth])} 必须是对象。")
            if key not in obj:
                for child in reversed(path[depth + 1:]):
                    value = {child: value}
                start = self.spans[path[:depth]][0]
                prefix = self.indent(start)
                indent = prefix + "  "
                new = self.newline + indent + json.dumps(key) + ": " + self.format(value, indent)
                if obj:
                    new += ","
                elif self.text[start + 1:start + 2] == "}":
                    new += self.newline + prefix
                return self.text[:start + 1] + new + self.text[start + 1:]
            obj = obj[key]
        if same_json(obj, value):
            return self.text
        start, end = self.spans[path]
        return self.text[:start] + self.format(value, self.indent(start)) + self.text[end:]

    @property
    def newline(self):
        return "\r\n" if "\r\n" in self.text else "\n"

    def indent(self, pos):
        return re.match(r"[ \t]*", self.text[self.text.rfind("\n", 0, pos) + 1:pos]).group()

    def format(self, value, indent):
        return json.dumps(value, indent=2, ensure_ascii=False).replace("\n", self.newline + indent)


def local_provider(doc):
    legacy = doc.root.get("provider")
    if isinstance(legacy, dict) and "local" in legacy:
        raise ValueError("发现旧版 provider.local 配置；请先迁移该条目到 V2 的 providers。")
    providers = doc.root.get("providers", {})
    if not isinstance(providers, dict):
        raise ValueError("配置中的 providers 必须是对象。")
    if "local" not in providers:
        return None
    local = providers["local"]
    if not isinstance(local, dict):
        raise ValueError("配置中的 providers.local 必须是对象。")
    for key in ("settings", "models"):
        if not isinstance(local.get(key, {}), dict):
            raise ValueError(f"配置中的 providers.local.{key} 必须是对象。")
    return local


def update(doc, url, models):
    path = ("providers", "local")
    if local_provider(doc) is None:
        return doc.put(path, {
            "name": "local",
            "package": "@opencode/ai/providers/openai-compatible",
            "env": ["LOCAL_API_KEY"],
            "settings": {"baseURL": url},
            "models": models,
        })
    text = doc.put(path + ("settings", "baseURL"), url)
    return Jsonc(text).put(path + ("models",), models)


def require_access(path, flags):
    mode = path.stat().st_mode
    for flag, bits, label in ((os.R_OK, 0o444, "读"), (os.W_OK, 0o222, "写"), (os.X_OK, 0o111, "进入")):
        if flags & flag and (not mode & bits or not os.access(path, flag)):
            raise ValueError(f"权限预检失败，配置路径不可{label}：{path}")


def resolve_existing(path):
    try:
        return path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"无法解析配置路径，请检查软链接和权限：{path}") from exc


def resolve_directory(directory):
    if not directory.is_absolute() or ".." in directory.parts:
        raise ValueError("配置目录必须是安全的绝对路径，请检查 XDG_CONFIG_HOME 和 HOME。")
    # Walk up only through absent components. Never treat a broken link as absent.
    ancestor = directory
    while True:
        try:
            ancestor.lstat()
            break
        except FileNotFoundError:
            ancestor = ancestor.parent
        except NotADirectoryError as exc:
            raise ValueError(f"配置路径中包含非目录项：{ancestor}") from exc
        except PermissionError as exc:
            raise ValueError(f"权限预检失败，无法访问配置目录：{ancestor}") from exc
    base = resolve_existing(ancestor)
    if not base.is_dir():
        raise ValueError(f"配置路径不是目录：{ancestor}")
    # A real refresh locks the existing directory or creates it under this ancestor.
    require_access(base, os.X_OK | (os.R_OK if ancestor == directory else os.W_OK))
    return base / directory.relative_to(ancestor)


class Snapshot(NamedTuple):
    path: Path
    data: bytes
    mode: int
    links: int
    identity: tuple


def read_candidate(name):
    try:
        name.lstat()
    except FileNotFoundError:
        return None
    path = resolve_existing(name)
    if not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError(f"配置目标不是普通文件：{path}")
    require_access(path, os.R_OK)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as src:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"配置目标不是普通文件：{path}")
        return Snapshot(path, src.read(), stat.S_IMODE(info.st_mode), info.st_nlink,
                        (info.st_dev, info.st_ino, info.st_ctime_ns))


class Config:
    def __init__(self, directory):
        self.directory = directory
        self.resolved = resolve_directory(directory)
        self.files = {}
        docs = {}
        owners = []
        for name in ("opencode.json", "opencode.jsonc"):
            snapshot = read_candidate(directory / name)
            if snapshot is None:
                continue
            self.files[name] = snapshot
            try:
                docs[name] = Jsonc(snapshot.data.decode("utf-8-sig"))
                if local_provider(docs[name]) is not None:
                    owners.append(name)
            except ValueError as exc:
                raise ValueError(f"配置解析失败（{snapshot.path}）：{exc}") from exc
        if len(owners) > 1 and self.files[owners[0]].path != self.files[owners[1]].path:
            raise ValueError("opencode.json 和 opencode.jsonc 都定义了 local，无法只替换一份模型列表。")
        self.name = owners[0] if owners else next(iter(self.files), "opencode.json")
        selected = self.files.get(self.name)
        self.path = selected.path if selected else self.resolved / self.name
        self.before = selected.data if selected else None
        self.doc = docs[self.name] if selected else Jsonc("{}\n")
        if selected:
            if selected.links > 1:
                raise ValueError(f"配置目标存在多个硬链接，无法安全替换：{self.path}")
            require_access(self.path, os.W_OK)
        if self.files or self.resolved.is_dir():
            require_access(self.path.parent, os.W_OK | os.X_OK)

    def check_current(self):
        # Recheck both candidates, including symlink destinations and ownership of local.
        current = Config(self.directory)
        if current.resolved != self.resolved or current.files != self.files:
            raise ValueError("配置在刷新期间已被其他程序修改，请重新运行。")


def plan(config, url, models):
    encoding = "utf-8-sig" if config.before and config.before.startswith(b"\xef\xbb\xbf") else "utf-8"
    result = update(config.doc, url, models).encode(encoding)
    final = local_provider(Jsonc(result.decode(encoding)))
    if (final is None or final.get("settings", {}).get("baseURL") != url
            or not same_json(final.get("models"), models)):
        raise ValueError("生成的配置校验失败。")
    local = local_provider(config.doc) or {}
    previous = local.get("models", {})
    settings = local.get("settings", {})
    common = models.keys() & previous.keys()
    changed = {key for key in common if not same_json(models[key], previous[key])}
    changes = {"新增": models.keys() - previous.keys(), "更新": changed,
               "移除": previous.keys() - models.keys(), "不变": common - changed}
    base = "新增" if "baseURL" not in settings else ("不变" if settings["baseURL"] == url else "更新")
    return result, changes, base


def save(config, result):
    if result == config.before:
        return
    config.resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = os.open(config.resolved, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with tempfile.NamedTemporaryFile(dir=config.path.parent, prefix=".opencode-local-refresh-", delete=False) as tmp:
            temp_path = Path(tmp.name)
            try:
                if config.before is not None:
                    os.fchmod(tmp.fileno(), config.files[config.name].mode)
                tmp.write(result)
                tmp.flush()
                os.fsync(tmp.fileno())
                config.check_current()
                os.replace(temp_path, config.path)
            finally:
                if temp_path.exists():
                    temp_path.unlink()
    finally:
        os.close(lock)


def cancel(signum, frame):
    raise KeyboardInterrupt


try:
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, cancel)
    preview = sys.argv[1:] == ["--dry-run"]
    directory, default_host = environment(preview)
    config = Config(directory)
    if preview:
        source = "已有 providers.local" if local_provider(config.doc) is not None else (
            "已有配置" if config.before is not None else "默认新建")
        print(f"配置目标：{config.path}（{config.name}，{source}）")
        print("配置解析和权限预检通过（只读检查，未试写）。")
    server = Server(*endpoint(default_host))
    url = server.origin + "/v1"
    if preview:
        print(f"模型服务地址：{url}")
    try:
        models = inventory(server)
    except ValueError as exc:
        sys.exit(f"刷新失败，未修改配置（目标 {server.origin}）：{exc}")
    result, changes, base = plan(config, url, models)
    config.check_current()
    if preview:
        print("鉴权：" + ("已使用交互输入的 API Key" if server.key else "匿名访问成功"))
        print(f"模型列表及思考档位（{len(models)} 个）：")
    else:
        save(config, result)
        print(f"已同步 {len(models)} 个模型：{config.path}")
    verb = "预演使用" if preview else "已写入"
    for model, entry in models.items():
        levels = [v["id"] for v in entry["variants"]]
        note = f"（服务端未提供思考档位，{verb}脚本默认档位）" if levels[0].startswith("*") else ""
        label = next(f"[{kind}] " for kind, ids in changes.items() if model in ids) if preview else ""
        print(f"  {label}{model}: {', '.join(levels)}{note}")
    summary = "，".join(f"{kind} {len(ids)}" for kind, ids in changes.items())
    if preview:
        action = "新建配置文件" if config.before is None else (
            "配置内容不变" if result == config.before else "更新配置文件")
        if changes["移除"]:
            removed = (key if valid_id(key) else "（已隐藏无效 ID）" for key in sorted(changes["移除"]))
            print("  [移除] " + "、".join(removed))
        print(f"预计模型变更：{summary}；baseURL：{base}")
        print(f"最终配置校验通过，预计{action}。只读预演结束，未写入任何文件。")
        print("确认后运行 opencode-local-refresh 可正式刷新。")
    else:
        print(f"模型变更：{summary}；baseURL：{base}")
except (KeyboardInterrupt, EOFError):
    sys.exit("已取消刷新。")
except (OSError, ValueError, http.client.HTTPException, RecursionError) as exc:
    sys.exit(f"刷新失败：{exc}")
PYTHON
