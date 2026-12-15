# opencode-local-refresh

从本地 OpenAI 兼容聊天服务读取模型和思考档位，刷新当前用户的 OpenCode V2 `local` provider。支持 Linux 和 macOS，安装后的命令是单个脚本，只依赖 `/bin/sh` 和 Python 3.7+ 标准库。

## 一键安装并预演

```sh
curl -fsSL https://raw.githubusercontent.com/gdrencn/opencode-local-refresh/main/install.sh | sh -s -- --dry-run
```

[安装脚本](install.sh) 会实际安装或升级命令，然后以当前用户执行**只读预演**。安装阶段需要 `curl` 和 Python 3，默认安装到 `/usr/local/bin/opencode-local-refresh`，必要时会用 `sudo`。预演阶段不使用 `sudo`。即使预演失败，命令也已安装，可直接重试。

如果已下载脚本，可以跳过安装，在脚本所在目录运行 `sh ./opencode-local-refresh.sh --dry-run`。要只安装本地脚本、不连接模型服务，运行 `sh ./opencode-local-refresh.sh --install`。

## 先检查，再刷新

```sh
opencode-local-refresh --dry-run
```

预演会实际访问你指定的模型服务，读取本地配置，在内存中生成并校验拟写入的配置。它会显示 OpenCode 安装线索、目标配置路径、模型及档位和预计变更。不会新建目录、配置或临时文件，也不会启动 OpenCode。

请先确认**目标路径、服务地址和将被移除的模型**。预演不能证明最终写入一定成功，也不能确认正在运行的客户端已加载配置。正常刷新会重新读取当时的配置和服务数据。

## 刷新模型

```sh
opencode-local-refresh
```

1. 输入主机和端口。macOS 上的默认地址为 `http://127.0.0.1:5555`，OrbStack Linux 中为 `http://host.orb.internal:5555`。服务不在默认位置时请输入实际地址。支持 IPv4、IPv6 和主机名；使用 TLS 时在主机前加 `https://`，端口仍单独填写。
2. 工具先匿名读取。仅在收到 `401` 或 `403` 时提示输入 API Key，逐字符显示 `*`，支持粘贴和退格。密钥只用于本次刷新，不写入文件。刷新不需要 `sudo`。
3. 成功后，每行输出一个模型及其档位。可在 OpenCode 的 `/models` 中选择 `local/<模型 ID>`。如果**推理**也需要认证，请单独为 `local` 连接凭据，或让 OpenCode 服务进程能读取 `LOCAL_API_KEY`。

## 更新脚本

```sh
opencode-local-refresh --version
opencode-local-refresh --update
```

`--update` 检查 [GitHub 最新正式版](https://github.com/gdrencn/opencode-local-refresh/releases/latest)，跳过预发布版本。当前版本相同时提示已是最新版；本地版本更高时不降级。仅有更新时下载脚本，核对发布附件的 SHA-256 后原子替换。更新不会连接模型服务或刷新配置；日常刷新和预演也不会主动检查更新。

从 v1.0.0 升级请使用上面的一键安装命令，旧版没有 `--update`。

## 如何确定档位

- 模型目录来自 `GET /v1/models`。优先使用模型记录中的 `reasoning_levels` 数组；如有记录未携带该字段，再查询扩展接口 `GET /v1/models/status`。
- 服务明确返回空数组，或有效模型列表没有档位信息且扩展接口不存在（`404/405`）时，写入 `*off`、`*low`、`*medium`、`*xhigh`。星号标明**本地默认选项**，不会发送给服务，也不代表后端已确认支持该选项。
- 通用接口使用 `reasoning_effort`，其中本地默认 `*off` 发送 `none`。使用状态扩展接口时沿用其 `enable_thinking` 开关，有具体强度时同时发送 `reasoning_effort`。
- 空模型列表、未取全的分页结果、认证失败、网络错误、响应格式错误或两份模型数据矛盾时，报错并保留原配置。

配置位于 `${XDG_CONFIG_HOME:-~/.config}/opencode/opencode.json` 或已有的 `opencode.jsonc`。首次创建 `providers.local`；之后只更新它的 `settings.baseURL` 和 `models`。旧模型会移除，其他 provider、默认模型和周边 JSONC 注释保持原样。内容相同不重写文件。

同一用户的 Desktop 和 CLI 使用同一份用户配置时只需刷新一次。脚本根据文件和环境变量定位配置，不运行 `opencode`。如果桌面端、终端和后台服务的环境不同，或项目有更高优先级的配置，请在对应客户端核对实际生效的模型列表。

## 开发验证

安装与更新共用 `opencode-local-refresh.sh` 内的安装逻辑。修改这部分后，运行 `python3 -IB tests/test_install.py --sync` 同步到 `install.sh`。要在单独的目录测试安装，可将 `OPENCODE_LOCAL_REFRESH_BIN_DIR` 设为该目录的绝对路径，指定后不会使用 `sudo`。

```sh
sh -n opencode-local-refresh.sh && sh -n install.sh
shellcheck -s sh opencode-local-refresh.sh install.sh
python3 -IB -m unittest discover -s tests -v
```

GitHub Actions 在 `ubuntu-latest`、`macos-latest` 上运行测试。测试使用回环 HTTP 服务、模拟发布数据和临时配置，不需要真实模型、密钥或管理员权限。
