# opencode-local-refresh

从本地 OpenAI 兼容聊天服务读取模型和思考档位，刷新当前用户的 OpenCode V2 `local` provider。支持 Linux 和 macOS，安装后的命令是单个脚本，只依赖 `/bin/sh` 和 Python 3.7+ 标准库。生成的思考档位面向接受 `enable_thinking` 和 `reasoning_effort` 的服务。

## 一键安装并预演

```sh
curl -fsSL https://raw.githubusercontent.com/gdrencn/opencode-local-refresh/main/install.sh | sh -s -- --dry-run
```

[安装脚本](install.sh) 会实际安装或升级命令，然后以当前用户执行**只读预演**。安装需要 `curl` 和 Python 3.7+。安装位置固定为 `/usr/local/bin/opencode-local-refresh`，该目录应已在 `PATH` 中。工具不修改环境变量或 Shell 配置。

仅在实际写入或替换命令时使用 `sudo`，由 `/usr/bin/python3`（3.7+）执行写入。请以普通用户运行上面的命令。预演和刷新都不需要管理员权限。即使预演失败，安装仍会保留，可在终端中重试 `opencode-local-refresh --dry-run`。

如果已下载脚本，可以跳过安装，在脚本所在目录运行 `sh ./opencode-local-refresh.sh --dry-run`。要只安装本地脚本、不连接模型服务，运行 `sh ./opencode-local-refresh.sh --install`。

## 先检查，再刷新

```sh
opencode-local-refresh --dry-run
```

预演会实际访问你指定的模型服务，读取本地配置，在内存中生成并校验拟写入的配置。它会显示 OpenCode 安装线索、目标配置路径、模型及档位和预计变更。不会新建目录、配置或临时文件，也不会启动 OpenCode。

请先确认**目标路径、服务地址和将被移除的模型**。`[新增]`、`[更新]`、`[移除]`、`[不变]` 是相对当前 `local` 模型列表的变化。预演显示预计结果，正常刷新会重新读取配置和服务数据。预演不能证明最终写入一定成功，也不能确认正在运行的客户端已加载配置。

## 刷新模型

```sh
opencode-local-refresh
```

1. 输入主机和端口。macOS 上的默认地址为 `http://127.0.0.1:5555`，OrbStack Linux 中为 `http://host.orb.internal:5555`。服务不在默认位置时请输入实际地址。支持 IPv4、IPv6 和主机名；使用 TLS 时在主机前加 `https://`，端口仍单独填写。
2. 工具先匿名读取。仅在收到 `401` 或 `403` 时提示输入 API Key，逐字符显示 `*`，支持粘贴和退格。密钥只用于本次刷新，不写入文件。刷新不需要 `sudo`。
3. 刷新后查看逐项变更和写入结果。模型行末的「（默认）」表示档位由脚本补充，仅在终端显示。如果配置没有变化，脚本会提示「未重写文件」。
4. 在 OpenCode 的 `/models` 中选择 `local/<模型 ID>`。如果**推理**也需要认证，请单独为 `local` 连接凭据，或让 OpenCode 服务进程能读取 `LOCAL_API_KEY`。

## 更新脚本

```sh
opencode-local-refresh --version
opencode-local-refresh --update
```

`--update`（也可写作 `update`）仅允许从已安装的命令执行。下载目录或源码仓库中的脚本会在联网前拒绝更新；请先 `--install` 或使用一键安装命令。指向已安装命令的软链接可以使用。

更新检查 [GitHub 最新正式版](https://github.com/gdrencn/opencode-local-refresh/releases/latest)，跳过预发布版本。当前版本相同时提示已是最新版；本地版本更高时不降级。仅有更新时下载脚本，核对发布附件的 SHA-256 后原子替换。更新不会连接模型服务或刷新配置；日常刷新和预演也不会主动检查更新。

从 v1.0.0 升级请使用上面的一键安装命令，旧版没有 `--update`。

从 v1.2.0 或更早版本升级后，如配置中有 `*off`、`*low` 等旧档位 ID，先用 `--dry-run` 查看变更，再运行 `opencode-local-refresh` 正式刷新。刷新会去掉这些 ID 的星号，原有请求参数不受去星号影响。曾选中过旧 ID 的会话可能需要重新选择档位。

## 如何确定档位

- 模型目录来自 `GET /v1/models`。逐个模型读取 `reasoning_levels`，仅在有模型缺少该字段时统一查询 `GET /v1/models/status`。补充信息只用于缺失档位的模型；对已有档位的模型保留原有顺序和限制。
- 服务明确返回空数组，或模型缺少档位信息且扩展接口不存在（`404/405`）时，使用 `off`、`low`、`medium`、`xhigh`。这是本地默认选项，不代表服务端已确认支持。若服务明确返回这四档，则不标注「默认」。仅来源变化、生成内容相同时不会重写文件。
- 相同的档位生成相同的 `variants[].body`，与数据来源无关。`off` 只发送 `enable_thinking: false`，`on` 只发送 `enable_thinking: true`，具体强度（如 `high`）同时发送 `enable_thinking: true` 和 `reasoning_effort: "high"`。
- 从 1.1.x 升级后，原先只发送 `reasoning_effort` 的模型可能显示为 `[更新]`。预演验证的是模型列表和拟写入的配置，不发起推理请求。
- 模型列表和状态接口若提供 `model_count`，数量必须与该接口返回的记录数相符。数量不符、空模型列表、未取全的分页结果、认证失败、网络错误、响应格式错误或两份模型数据矛盾时，报错并保留原配置。

临时网络错误及 HTTP 502、503、504 最多重试两次。认证失败、响应格式错误不会触发自动重试。

## 配置写入范围

配置位于 `${XDG_CONFIG_HOME:-~/.config}/opencode/opencode.json` 或已有的 `opencode.jsonc`。首次创建 `providers.local`；之后只更新它的 `settings.baseURL` 和 `models`。`models` 全量生成，已下线的模型会移除，列表内部的手动改动和注释可能被覆盖。其他 provider、默认模型和周边 JSONC 注释保持原样。内容相同不重写文件。

每个配置文件读写上限为 16 MiB。预演与刷新使用相同的解析、校验及变更计算；刷新写入前再次检查两个候选文件，遇到并发变更会停止，请核对后重试。

同一用户的 Desktop 和 CLI 使用同一份用户配置时只需刷新一次。脚本根据文件和环境变量定位配置，不运行 `opencode`。如果桌面端、终端和后台服务的环境不同，或项目有更高优先级的配置，请在对应客户端核对实际生效的模型列表。

## 开发验证

修改 `src/` 下的源码，运行 `python3 -IB tools/build.py` 生成 `opencode-local-refresh.sh` 和 `install.sh`。两个入口共用安装逻辑和 Python 版本检查。版本号在 `src/command.sh.in`，运行时不需要 `src/` 或构建工具。`--check` 只检查版本库中的脚本是否与源码一致。

```sh
python3 -IB tools/build.py --check
sh -n opencode-local-refresh.sh && sh -n install.sh
shellcheck -s sh opencode-local-refresh.sh install.sh
python3 -IB -m unittest discover -s tests -v
```

GitHub Actions 在 Ubuntu、macOS 以及 Python 3.7 最低兼容环境中运行测试。测试使用回环服务、模拟发布数据和临时配置；只在测试副本中替换安装目录和提权命令，不需要真实模型、密钥或管理员权限。HTTPS 用例用 `openssl` 在隔离目录生成临时证书。
