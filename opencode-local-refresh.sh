#!/bin/sh
# opencode-local-refresh: standalone Linux installer and refresh command
set -eu

name=opencode-local-refresh
destination=/usr/local/bin/$name
usage() {
    echo "用法：$name [--install | --help]"
    echo "无参数：刷新当前用户的 OpenCode local provider；--install：仅安装或升级命令。"
}
case "$#:${1-}" in
    0:|1:--install) ;;
    1:--help|1:-h) usage; exit 0 ;;
    *) usage >&2; exit 2 ;;
esac
if ! command -v python3 >/dev/null 2>&1; then
    echo "需要 Python 3 标准库；未安装命令或修改配置。" >&2
    exit 1
fi

install_command() (
    dir=${destination%/*}
    case ":$PATH:" in
        *:"$dir":*) ;;
        *) echo "/usr/local/bin 不在 PATH 中，无法注册全局命令。" >&2; exit 1 ;;
    esac
    source_path=$0
    if [ ! -f "$source_path" ]; then source_path=$(command -v "$0"); fi
    source_path=$(realpath -e -- "$source_path")
    elevate() {
        if [ -w "$dir" ]; then "$@"; else sudo -- "$@"; fi
    }
    # Lock the directory, not the destination inode which is replaced on upgrade.
    exec 9<"$dir"
    flock -x 9
    registered=$(command -v "$name" || :)
    if [ -n "$registered" ] && ! [ "$registered" -ef "$destination" ]; then
        echo "PATH 中有另一个 $name：$registered。未安装。" >&2
        exit 1
    fi
    if [ -e "$destination" ] || [ -L "$destination" ]; then
        if [ -L "$destination" ] || [ ! -f "$destination" ] ||
            [ "$(sed -n '2{p;q;}' "$destination")" != "$(sed -n '2{p;q;}' "$source_path")" ]; then
            echo "目标不是此工具的普通文件：$destination。未覆盖。" >&2
            exit 1
        fi
        if [ -x "$destination" ] && cmp -s -- "$source_path" "$destination"; then
            echo "已安装相同版本：$destination"
            exit 0
        fi
    fi
    stage=$(elevate mktemp -- "$dir/.$name.XXXXXXXX")
    trap 'elevate rm -f -- "$stage"' EXIT
    trap 'exit 1' HUP INT TERM
    elevate install -m 0755 -- "$source_path" "$stage"
    elevate mv -fT -- "$stage" "$destination"
    trap - EXIT HUP INT TERM
    echo "已安装：$destination"
)

if [ "${1-}" = --install ]; then
    install_command
    exit 0
fi

# The here-document supplies the program; fd 3 keeps the caller's input.
exec python3 -IB - 3<&0 <<'PYTHON'
import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import signal
import stat
import sys
import tempfile
import termios

sys.stdin = os.fdopen(3, "r", encoding="utf-8")
DEFAULT_LEVELS = ("off", "low", "medium", "xhigh")


def endpoint():
    host = input("服务主机或 IP [host.orb.internal]: ").strip() or "host.orb.internal"
    scheme, sep, tail = host.partition("://")
    scheme, host = (scheme.lower(), tail) if sep else ("http", host)
    if scheme not in ("http", "https"):
        raise ValueError("服务地址仅支持 http:// 或 https://。")
    port = input("服务端口 [5555]: ").strip() or "5555"
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if ":" in host:
        ip = ipaddress.IPv6Address(host)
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
            raise ValueError(f"JSON 字段重复：{name!r}")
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
            except (OSError, http.client.HTTPException) as exc:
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
            raise ValueError(f"{source}[{index}].id 无效：{model!r}。")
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
        raise ValueError(f"{field} 应为数组，实际为 {levels!r}。")
    seen = set()
    for level in levels:
        if not valid_id(level) or level.startswith("*") or level in seen:
            raise ValueError(f"{field} 含有无效或重复的档位：{level!r}。")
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
            raise ValueError(f"/v1/models/status 声明 model_count={count!r}，实际有 {len(details)} 条状态。")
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
        # Python considers True == 1; OpenCode requires the JSON types to match.
        if json.dumps(obj, sort_keys=True) == json.dumps(value, sort_keys=True):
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


def has_local_provider(doc):
    legacy = doc.root.get("provider")
    if isinstance(legacy, dict) and "local" in legacy:
        raise ValueError("发现旧版 provider.local 配置；请先迁移该条目到 V2 的 providers。")
    providers = doc.root.get("providers", {})
    if not isinstance(providers, dict):
        raise ValueError("配置中的 providers 必须是对象。")
    return "local" in providers


def update(text, url, models):
    doc = Jsonc(text)
    path = ("providers", "local")
    if not has_local_provider(doc):
        return doc.put(path, {
            "name": "local",
            "package": "@opencode/ai/providers/openai-compatible",
            "env": ["LOCAL_API_KEY"],
            "settings": {"baseURL": url},
            "models": models,
        })
    text = doc.put(path + ("settings", "baseURL"), url)
    return Jsonc(text).put(path + ("models",), models)


def save(url, models):
    directory = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "opencode"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        candidates = [directory / name for name in ("opencode.json", "opencode.jsonc")]
        existing = [p for p in candidates if p.exists() or p.is_symlink()]
        path = existing[0] if existing else candidates[0]
        if len(existing) > 1:
            owners = [p for p in existing if has_local_provider(Jsonc(p.read_text(encoding="utf-8-sig")))]
            # Replacing a pathname updates its symlink aliases, not hard links.
            if len(owners) > 1 and owners[0].resolve() != owners[1].resolve():
                raise ValueError("opencode.json 和 opencode.jsonc 都定义了 local，无法只替换一份模型列表。")
            if owners:
                path = owners[0]
        if existing:
            path = path.resolve(strict=True)
        before = path.read_bytes() if existing else None
        encoding = "utf-8-sig" if before and before.startswith(b"\xef\xbb\xbf") else "utf-8"
        text = before.decode(encoding) if before is not None else "{}\n"
        result = update(text, url, models).encode(encoding)
        if result != before:
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".opencode-local-refresh-", delete=False) as tmp:
                temp_path = Path(tmp.name)
                try:
                    if existing:
                        os.fchmod(tmp.fileno(), stat.S_IMODE(path.stat().st_mode))
                    tmp.write(result)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                    if (path.read_bytes() if path.exists() else None) != before:
                        raise ValueError("配置在刷新期间已被其他程序修改，请重新运行。")
                    os.replace(temp_path, path)
                finally:
                    if temp_path.exists():
                        temp_path.unlink()
        return path
    finally:
        os.close(lock)


def cancel(signum, frame):
    raise KeyboardInterrupt


try:
    for signum in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, cancel)
    server = Server(*endpoint())
    try:
        models = inventory(server)
    except ValueError as exc:
        sys.exit(f"刷新失败，未修改配置（目标 {server.origin}）：{exc}")
    config = save(server.origin + "/v1", models)
    print(f"已同步 {len(models)} 个模型：{config}")
    for model, entry in models.items():
        levels = [v["id"] for v in entry["variants"]]
        note = "（服务端未提供思考档位，已写入脚本默认档位）" if levels[0].startswith("*") else ""
        print(f"  {model}: {', '.join(levels)}{note}")
except (KeyboardInterrupt, EOFError):
    sys.exit("已取消刷新。")
except (OSError, ValueError, http.client.HTTPException, RecursionError) as exc:
    sys.exit(f"刷新失败：{exc}")
PYTHON
