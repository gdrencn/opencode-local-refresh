if ! command -v python3 >/dev/null 2>&1; then
    echo "[错误] 找不到 python3，请先安装 Python 3.7 或更高版本。" >&2
    exit 1
fi
if ! python3 -IBS -c 'import sys; sys.exit(sys.version_info < (3, 7))'; then
    echo "[错误] 无法运行所需的 Python，请检查 python3 是否可用且版本不低于 3.7。" >&2
    exit 1
fi
