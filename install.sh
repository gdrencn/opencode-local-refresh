#!/bin/sh
# With curl | sh, wait for the whole command before starting the installation.
(
    set -eu
    version=v1.0.0
    sha256=0a9438c5270084bf8cd2e6084689749c159116eba651de84657373cb97774301
    url="https://github.com/gdrencn/opencode-local-refresh/releases/download/$version/opencode-local-refresh.sh"

    file=$(mktemp)
    trap 'rm -f -- "$file"' EXIT
    trap 'exit 1' HUP INT TERM
    curl -fsSL --proto '=https' --proto-redir '=https' --retry 2 -o "$file" "$url"
    digest=$(sha256sum < "$file")
    if [ "${digest%% *}" != "$sha256" ]; then
        echo "$version 下载文件的 SHA-256 校验失败，未安装。" >&2
        exit 1
    fi
    sh "$file" --install
)
