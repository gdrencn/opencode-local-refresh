# opencode-local-refresh

从本地 OpenAI 兼容聊天服务读取模型和思考档位，刷新当前用户的 OpenCode V2 `local` provider。工具是单个 `.sh` 文件，使用 Python 3 标准库，不需要 `pip` 或 `jq`。

## 一行安装或升级（Linux）

下面的命令下载固定版本，校验 SHA-256 后安装到 `/usr/local/bin/opencode-local-refresh`，并清理下载文件。安装不会访问模型服务、要求 API Key 或修改 OpenCode 配置。

```sh
(set -eu; f=$(mktemp); trap 'rm -f -- "$f"' EXIT; trap 'exit 1' HUP INT TERM; curl -fsSL --proto '=https' --proto-redir '=https' --retry 2 'https://github.com/gdrencn/opencode-local-refresh/releases/download/v1.0.0/opencode-local-refresh.sh' -o "$f"; printf '%s  %s\n' '0a9438c5270084bf8cd2e6084689749c159116eba651de84657373cb97774301' "$f" | sha256sum -c -; sh "$f" --install)
```

需要 `/bin/sh`、Python 3.7+、GNU coreutils、`flock`、`sed`、`cmp`；下载安装还需 `curl`。`/usr/local/bin` 应在 `PATH` 中，目录不可写时安装命令使用 `sudo`。重复安装相同内容会跳过；安装新版时原子替换，不覆盖其他同名程序。已下载脚本也可以直接用 `sh ./opencode-local-refresh.sh` 运行一次刷新。

## 刷新模型

```sh
opencode-local-refresh
```

1. 输入主机和端口。两次回车使用 `http://host.orb.internal:5555`（OrbStack 宿主）；其他机器请输入自己的地址。支持 IPv4、IPv6 和主机名；使用 TLS 时在主机前加 `https://`，端口仍单独填写。
2. 工具先匿名读取。仅在收到 `401` 或 `403` 时提示输入 API Key，逐字符显示 `*`，支持粘贴和退格。密钥只用于本次刷新，不写入文件。刷新不需要 `sudo`。
3. 成功后，每行输出一个模型及其档位。可在 OpenCode 的 `/models` 中选择 `local/<模型 ID>`。如果**推理**也需要认证，请单独为 `local` 连接凭据，或让 OpenCode 服务进程能读取 `LOCAL_API_KEY`。

## 如何确定档位

- 模型目录来自 `GET /v1/models`。优先使用模型记录中的 `reasoning_levels` 数组；如有记录未携带该字段，再查询扩展接口 `GET /v1/models/status`。
- 服务明确返回空数组，或有效模型列表没有档位信息且扩展接口不存在（`404/405`）时，写入 `*off`、`*low`、`*medium`、`*xhigh`。星号标明**本地默认选项**，不会发送给服务，也不代表后端已确认支持该选项。
- 通用接口使用 `reasoning_effort`，其中本地默认 `*off` 发送 `none`。使用状态扩展接口时沿用其 `enable_thinking` 开关，有具体强度时同时发送 `reasoning_effort`。
- 空模型列表、未取全的分页结果、认证失败、网络错误、响应格式错误或两份模型数据矛盾时，报错并保留原配置。

配置位于 `${XDG_CONFIG_HOME:-~/.config}/opencode/opencode.json` 或已有的 `opencode.jsonc`。首次创建 `providers.local`；之后只更新它的 `settings.baseURL` 和 `models`。旧模型会移除，其他 provider、默认模型和周边 JSONC 注释保持原样。内容相同不重写文件。

## 开发验证

```sh
sh -n opencode-local-refresh.sh
shellcheck -s sh opencode-local-refresh.sh
python3 -IB tests/test_refresh.py
```

测试使用回环 HTTP 服务和临时配置，不需要真实模型、密钥或管理员权限。
