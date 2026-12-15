"""Select, plan and atomically refresh the user configuration."""
import errno
import fcntl
import os
from pathlib import Path
import stat
import sys
import tempfile
import time
from typing import NamedTuple

from .jsonc import CONFIG_LIMIT, Jsonc, same_json


CONFIG_LOCK_TIMEOUT = 3.0
LOCAL_PATH = ("providers", "local")
URL_PATH = LOCAL_PATH + ("settings", "baseURL")
MODELS_PATH = LOCAL_PATH + ("models",)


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
    require_access(base, os.X_OK | (os.R_OK if ancestor == directory else os.W_OK))
    return base / directory.relative_to(ancestor)


def check_config_size(size, path):
    if size > CONFIG_LIMIT:
        raise ValueError(f"配置文件超过 16 MiB 限制：{path}")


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
        check_config_size(info.st_size, path)
        data = src.read(CONFIG_LIMIT + 1)
        check_config_size(len(data), path)
        return Snapshot(path, data, stat.S_IMODE(info.st_mode), info.st_nlink,
                        (info.st_dev, info.st_ino, info.st_ctime_ns))


def config_files(directory):
    files = {}
    for name in ("opencode.json", "opencode.jsonc"):
        snapshot = read_candidate(directory / name)
        if snapshot is not None:
            files[name] = snapshot
    return files


class Config:
    def __init__(self, directory):
        self.directory = directory
        self.resolved = resolve_directory(directory)
        self.files = config_files(directory)
        docs = {}
        owners = []
        for name, snapshot in self.files.items():
            try:
                docs[name] = Jsonc(snapshot.data.decode("utf-8-sig"), (URL_PATH, MODELS_PATH))
                if local_provider(docs[name]) is not None:
                    owners.append(name)
            except ValueError as exc:
                raise ValueError(f"配置解析失败（{snapshot.path}）：{exc}") from exc
        if len(owners) > 1 and self.files[owners[0]].path != self.files[owners[1]].path:
            raise ValueError("opencode.json 和 opencode.jsonc 都定义了 local，请只保留一处定义。")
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
            require_access(self.path.parent, os.R_OK | os.W_OK | os.X_OK)

    def check_current(self):
        # Both candidates (including symlink destinations) must still match.
        if resolve_directory(self.directory) != self.resolved or config_files(self.directory) != self.files:
            raise ValueError("配置在刷新期间已被其他程序修改，请重新运行。")


def plan(config, url, models):
    doc = config.doc
    local = local_provider(doc)
    previous = (local or {}).get("models", {})
    settings = (local or {}).get("settings", {})
    common = models.keys() & previous.keys()
    changed = {key for key in common if not same_json(models[key], previous[key])}
    changes = {"新增": models.keys() - previous.keys(), "更新": changed,
               "移除": previous.keys() - models.keys(), "不变": common - changed}
    base = "新增" if "baseURL" not in settings else ("不变" if settings["baseURL"] == url else "更新")
    if local is None:
        text = doc.put(LOCAL_PATH, {
            "name": "local",
            "package": "@opencode/ai/providers/openai-compatible",
            "env": ["LOCAL_API_KEY"],
            "settings": {"baseURL": url},
            "models": models,
        })
    else:
        text = doc.text if base == "不变" else doc.put(URL_PATH, url)
        if "models" not in local or changes["新增"] or changed or changes["移除"]:
            if text != doc.text:
                doc = Jsonc(text, (MODELS_PATH,))
            text = doc.put(MODELS_PATH, models)
        elif base == "不变":
            return config.before, changes, base
    encoding = "utf-8-sig" if config.before and config.before.startswith(b"\xef\xbb\xbf") else "utf-8"
    result = text.encode(encoding)
    check_config_size(len(result), config.path)
    final = local_provider(Jsonc(text, ()))
    if (final is None or final.get("settings", {}).get("baseURL") != url
            or not same_json(final.get("models"), models)):
        raise ValueError("生成的配置校验失败。")
    return result, changes, base


def lock_config_directory(fd):
    deadline = time.monotonic() + CONFIG_LOCK_TIMEOUT
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise ValueError("等待配置目录锁超时，请稍后重试。") from None
            time.sleep(min(0.05, remaining))


def preserve_config_metadata(snapshot, target):
    fd = os.open(snapshot.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb"):
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino, info.st_ctime_ns) != snapshot.identity:
            raise ValueError("配置在刷新期间已被其他程序修改，请重新运行。")
        staged = os.fstat(target)
        if (info.st_uid, info.st_gid) != (staged.st_uid, staged.st_gid):
            os.fchown(target, info.st_uid, info.st_gid)
        if sys.platform == "darwin":
            # Python's xattr API is Linux-only. Darwin's fcopyfile transfers
            # ACLs and extended attributes without copying the old data.
            import ctypes
            libc = ctypes.CDLL(None, use_errno=True)
            if libc.fcopyfile(fd, target, None, 0x01 | 0x04):  # COPYFILE_ACL | COPYFILE_XATTR
                raise OSError(ctypes.get_errno(), "无法保留配置文件的 ACL 或扩展属性。")
        elif hasattr(os, "listxattr"):
            # Linux exposes POSIX ACLs as xattrs. Refuse to lose or add one,
            # but allow identical filesystem defaults such as SELinux labels.
            attrs = set(os.listxattr(fd))
            if attrs != set(os.listxattr(target)) or any(
                    os.getxattr(fd, key) != os.getxattr(target, key) for key in attrs):
                raise ValueError("无法安全保留配置文件的 ACL 或扩展属性。")
        os.fchmod(target, snapshot.mode)
        if stat.S_IMODE(os.fstat(target).st_mode) != snapshot.mode:
            raise ValueError("无法保留配置文件的原始权限。")


def sync_config_directory(fd):
    try:
        os.fsync(fd)
    except OSError as exc:
        # Some macOS filesystems do not support fsync on directories.
        if sys.platform != "darwin" or exc.errno not in (errno.EINVAL, errno.ENOTSUP, errno.EOPNOTSUPP):
            raise OSError(f"配置已替换，但同步配置目录失败：{exc}") from exc


def save(config, result):
    if result == config.before:
        return
    check_config_size(len(result), config.path)
    config.resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    # Lock and sync the actual destination, which may be outside the config
    # directory when opencode.json is a symlink.
    parent = config.path.parent
    lock = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        lock_config_directory(lock)
        fd, stage = tempfile.mkstemp(dir=parent, prefix=".opencode-local-refresh-")
        try:
            with os.fdopen(fd, "wb") as tmp:
                tmp.write(result)
                tmp.flush()
                if config.before is not None:
                    preserve_config_metadata(config.files[config.name], fd)
                os.fsync(fd)
            config.check_current()
            os.replace(stage, config.path)
        except BaseException:
            try:
                os.unlink(stage)
            except FileNotFoundError:
                pass
            raise
        sync_config_directory(lock)
    finally:
        os.close(lock)
