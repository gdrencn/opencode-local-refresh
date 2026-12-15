#!/bin/sh
# With curl | sh, wait for the whole command before starting the installation.
(
    set -eu
    case "$#:${1-}" in
        0:|1:--dry-run) ;;
        *) echo "用法：sh install.sh [--dry-run]" >&2; exit 2 ;;
    esac
    if ! command -v python3 >/dev/null 2>&1; then
        echo "需要 Python 3.7+ 标准库。" >&2
        exit 1
    fi
    exec python3 -IB - bootstrap "${1-}" "" <<'INSTALL'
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
)
