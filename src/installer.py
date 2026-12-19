"""Shared installer for the standalone command and curl | sh bootstrap."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from urllib.parse import urlsplit

from .network import retry_get, RetryableStatus

NAME = "opencode-local-refresh"
REPO = "gdrencn/" + NAME
LATEST = f"https://api.github.com/repos/{REPO}/releases/latest"
LIMIT = 2 * 1024 * 1024
BIN = Path("/usr/local/bin")
SYSTEM_PYTHON = "/usr/bin/python3"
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
    # Start each attempt at the trusted URL, including after a CDN failure.
    return retry_get(lambda: fetch(url))


def fetch(url):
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
                message = f"GitHub 请求失败：HTTP {response.status}。"
                if response.status in (502, 503, 504):
                    raise RetryableStatus(message)
                raise ValueError(message)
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
import errno, fcntl, hashlib, os, signal, stat, sys, tempfile, time

sys.tracebacklimit = 0
LOCK_TIMEOUT = 3.0
directory, expected, digest = sys.argv[1:]
name = "opencode-local-refresh"
data = sys.stdin.buffer.read()
if hashlib.sha256(data).hexdigest() != digest:
    sys.exit("[错误] 安装数据传输不完整。")
os.makedirs(directory, mode=0o755, exist_ok=True)
os.chdir(directory)
lock = os.open(".", os.O_RDONLY | os.O_DIRECTORY)
deadline = time.monotonic() + LOCK_TIMEOUT
while True:
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        break
    except BlockingIOError:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            sys.exit("[错误] 等待安装目录锁超时，请稍后重试。")
        time.sleep(min(0.05, remaining))
try:
    mode = os.lstat(name).st_mode
except FileNotFoundError:
    current = "-"
else:
    if not stat.S_ISREG(mode):
        sys.exit("[错误] 目标不是普通文件，拒绝覆盖。")
    with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        old = file.read(2 * 1024 * 1024 + 1)
    if old == data and mode & 0o111 == 0o111:
        sys.exit(0)
    current = hashlib.sha256(old).hexdigest()
if current != expected:
    sys.exit("[错误] 安装期间目标已改变，请重试。")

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
except BaseException:
    try:
        os.unlink(stage)
    except FileNotFoundError:
        pass
    raise
try:
    os.fsync(lock)
except OSError as exc:
    # Some macOS filesystems don't support syncing a directory descriptor.
    if sys.platform != "darwin" or exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
        print(f"[错误] 已安装到 {directory}/{name}，但同步安装目录失败：{exc}", file=sys.stderr)
        sys.exit(3)
'''


def commit(old, data):
    if not shutil.which("sudo"):
        raise ValueError("找不到 sudo，请先安装 sudo 并确认它在 PATH 中。")
    probe = "import sys; sys.exit(sys.version_info < (3, 7))"
    try:
        subprocess.run([SYSTEM_PYTHON, "-IBS", "-c", probe], check=True,
                       stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.CalledProcessError) as exc:
        raise ValueError(f"请确认系统 Python {SYSTEM_PYTHON} 可用且版本为 3.7 或更高。") from exc
    expected = "-" if old is None else hashlib.sha256(old).hexdigest()
    digest = hashlib.sha256(data).hexdigest()
    print(f"[提示] 写入 {BIN} 需要管理员权限（sudo）。", flush=True)
    subprocess.run(["sudo", "--", SYSTEM_PYTHON, "-IBS", "-c", COMMIT, str(BIN), expected, digest],
                   input=data, check=True)


def destination():
    path = BIN / NAME
    resolved = BIN.resolve()
    shadow = None
    for entry in os.get_exec_path():
        if Path(entry).resolve() == resolved:
            if shadow:
                raise ValueError(f"PATH 中有另一个优先的 {NAME}：{shadow}。")
            break
        other = Path(entry) / NAME
        if (not shadow and other.is_file() and os.access(other, os.X_OK)
                and other.resolve() != path.resolve()):
            shadow = other
    else:
        raise ValueError(f"{BIN} 不在 PATH 中，无法注册全局命令。")
    return path


def read_script(file, label):
    data = file.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError(f"{label}超过 2 MiB 限制，拒绝安装或覆盖。")
    return data


def installed(path):
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise ValueError(f"目标不是普通文件：{path}。拒绝覆盖。")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        return read_script(file, "目标文件")


def main(action, source, running):
    title = "安装" if action in ("bootstrap", "--install") else "检查更新"
    command = f"{NAME} {running}" if running else NAME
    print(f"{command} · {title}", flush=True)
    path = destination()
    old = installed(path)
    current = script_tag(old) if old is not None else None
    if action in ("--update", "update"):
        if (not current or not os.access(path, os.X_OK)
                or Path(source).resolve(strict=True) != path.resolve(strict=True)):
            raise ValueError(f"仅可通过已安装的命令 {path} 更新，请先使用 --install 安装。")
        if current != running:
            raise ValueError("已安装的脚本版本与当前命令不符，请重新运行。")
    preview = action == "bootstrap" and source == "--dry-run"
    if action == "--install":
        tag = running
        with open(source, "rb") as file:
            data = read_script(file, "本地脚本")
        if script_tag(data) != tag:
            raise ValueError("本地安装文件与当前版本不符。")
    else:
        tag, assets = latest()
        if running and version(tag) < version(running):
            raise ValueError(f"当前命令 {running}，拒绝降级到 {tag}。")
        if running == tag:
            print("[提示] 已是最新版本。")
            return
    if current and version(tag) < version(current):
        raise ValueError(f"已安装 {current}，拒绝降级到 {tag}。")
    same = current == tag and os.access(path, os.X_OK)
    if action == "--install":
        same = same and old == data
    if action != "--install" and (not same or preview):
        url, digest = asset(tag, assets)
        data = old if same else get(url)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"{tag} 的 SHA-256 校验失败。")
        if script_tag(data) != tag:
            raise ValueError(f"脚本版本与发布版本 {tag} 不符。")
        print("[完成] SHA-256 校验通过。", flush=True)
    if same:
        print(f"[提示] 已安装相同版本 {tag}。")
    else:
        commit(old, data)
        if not current:
            print(f"[完成] 已安装 {tag}")
        elif current == tag:
            print(f"[完成] 已重新安装 {tag}")
        else:
            print(f"[完成] 已更新：{current} → {tag}")
    print(f"安装路径：{path}")
    if preview:
        print(flush=True)
        try:
            tty = os.open("/dev/tty", os.O_RDONLY)
        except OSError:
            sys.exit(f"[错误] 无法预演：没有可用终端，已保留安装。\n[提示] 请在终端运行：{NAME} --dry-run")
        os.dup2(tty, 0)
        os.execv(str(path), [str(path), "--dry-run"])


if __name__ == "__main__":
    try:
        main(*sys.argv[1:])
    except subprocess.CalledProcessError as exc:
        if exc.returncode == 3:  # COMMIT already reported an error after replacement.
            sys.exit(1)
        sys.exit("[错误] 写入安装目录失败。")
    except (OSError, ValueError, http.client.HTTPException, RuntimeError) as exc:
        operation = "更新" if sys.argv[1] in ("--update", "update") else "安装"
        sys.exit(f"[错误] {operation}失败：{exc}")
