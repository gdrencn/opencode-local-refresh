"""Single refresh workflow. Only the final commit is conditional on mode."""
import http.client
import os
import signal
import sys
import termios

from .client import Server, endpoint
from .config import Config, plan, save
from .environment import environment
from .models import inventory, render_model
from .output import ask_endpoint, masked_key, show_config, show_environment, show_models, show_result


def cancel(signum, frame):
    raise KeyboardInterrupt


def refresh(preview):
    env = environment(preview)
    show_environment(env, preview)
    config = Config(env.directory)
    if preview:
        show_config(config, env.xdg)
    host, port = ask_endpoint(env.default_host)
    scheme, address = endpoint(host, port)
    server = Server(scheme, address, masked_key)
    url = server.origin + "/v1"
    try:
        catalog = inventory(server)
    except ValueError as exc:
        raise ValueError(f"{exc}\n未修改配置。") from exc
    if preview:
        print("  认证通过（API Key）" if server.key else f"  {url} · 匿名访问成功")
    models = {model.name: render_model(model) for model in catalog}
    result, changes, base = plan(config, url, models)
    config.check_current()
    if not preview:
        save(config, result)
    show_models(catalog, changes)
    show_result(config, result != config.before, changes, base, preview)


def run(version, args):
    # Do not let Python's HTTPS context create a TLS key log in read-only mode.
    os.environ.pop("SSLKEYLOGFILE", None)
    preview = args == ["--dry-run"]
    mode = "只读预演" if preview else "刷新模型"
    print(f"opencode-local-refresh {version} · {mode}", flush=True)
    try:
        for signum in (signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, cancel)
        refresh(preview)
    except (KeyboardInterrupt, EOFError):
        sys.exit("\n[取消] 已停止预演。" if preview else "\n[取消] 已停止刷新。")
    except (OSError, ValueError, http.client.HTTPException, RecursionError, termios.error) as exc:
        sys.stdout.flush()
        sys.exit(f"\n[错误] {exc}")
