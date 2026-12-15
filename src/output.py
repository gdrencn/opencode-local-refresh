"""Terminal prompts and reports, shared by preview and refresh."""
import sys
import termios

from .config import local_provider
from .models import valid_id


def show_environment(env, preview):
    if preview:
        print("\n环境与配置")
        print(f"  系统     {env.system} {env.machine} · Python {sys.version.split()[0]}")
        print("  CLI      " + (env.cli or "PATH 中未发现"))
        if env.system == "macOS":
            print("  Desktop  " + ("、".join(env.apps) or "未发现"))
        if not (env.cli or env.apps):
            print("  [警告] 未检测到 OpenCode，请核对配置路径。")
    if env.custom:
        indent = "  " if preview else ""
        print(indent + "[警告] 已设置 " + "、".join(env.custom) + "，本工具只处理用户级配置。",
              file=sys.stdout if preview else sys.stderr)


def show_config(config, xdg):
    if config.before is None:
        source = "将新建文件"
    elif local_provider(config.doc) is None:
        source = "将添加 local"
    else:
        source = "已有 local"
    if xdg:
        source += " · XDG_CONFIG_HOME"
    print(f"  配置     {config.path}（{source}）")
    print("  检查     配置解析与权限预检通过")


def prompt(label, default):
    value = input(f"  {label} [{default}]: ").strip()
    if not sys.stdin.isatty():
        print()
    return value or default


def ask_endpoint(default_host):
    print("\n模型服务")
    return prompt("主机或 IP", default_host), prompt("端口", "5555")


def masked_key(origin):
    try:
        terminal = open("/dev/tty", "r+b", buffering=0)
    except OSError as exc:
        raise ValueError(f"{origin} 需要 API Key，请在交互式终端中运行。") from exc
    with terminal as tty:
        fd = tty.fileno()
        original = termios.tcgetattr(fd)
        mode = termios.tcgetattr(fd)
        mode[3] &= ~(termios.ECHO | termios.ICANON)
        mode[6][termios.VMIN] = 1
        mode[6][termios.VTIME] = 0
        key = bytearray()
        try:
            termios.tcsetattr(fd, termios.TCSANOW, mode)
            tty.write(f"  {origin} 需要认证，请输入 API Key: ".encode())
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


def show_models(models, changes):
    print(f"\n模型与思考档位（服务端 {len(models)} 个模型）")
    defaults = False
    for model, entry in models.items():
        levels = [v["id"] for v in entry["variants"]]
        defaults = defaults or levels[0].startswith("*")
        kind = next(kind for kind, ids in changes.items() if model in ids)
        print(f"  [{kind}] {model}: {', '.join(levels)}")
    for model in sorted(changes["移除"]):
        print("  [移除] " + (model if valid_id(model) else "（已隐藏无效 ID）"))
    if defaults:
        print("  * 为脚本默认档位，服务端未确认支持。")


def show_result(config, changed, changes, base, preview):
    print()
    if not changed:
        if preview:
            print("[完成] 配置无变化，无需刷新。")
        else:
            print(f"[完成] 配置无变化，未重写文件：{config.path}")
        return
    counts = [f"{kind} {len(ids)}" for kind, ids in changes.items() if ids]
    counts.append({"新增": "新增服务地址", "更新": "更新服务地址", "不变": "服务地址不变"}[base])
    print(("预计变更：" if preview else "本次变更：") + " · ".join(counts))
    if preview:
        print("[完成] 预演通过，未写入配置。")
        print("正式刷新：opencode-local-refresh")
    else:
        action = "新建" if config.before is None else "更新"
        print(f"[完成] 已{action}配置：{config.path}")
