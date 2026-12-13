#!/bin/sh
set -eu
cd "$(dirname "$0")"

if [ -x .tools/uv ]; then
    uv_bin="$PWD/.tools/uv"
elif command -v uv >/dev/null 2>&1; then
    uv_bin=uv
else
    echo '首次启动，正在为本项目下载 uv…'
    setup=$(mktemp)
    trap 'rm -f "$setup"' EXIT
    curl -fsSL https://astral.sh/uv/0.12.23/install.sh -o "$setup"
    if command -v sha256sum >/dev/null 2>&1; then
        digest=$(sha256sum "$setup")
    else
        digest=$(shasum -a 256 "$setup")
    fi
    if [ "${digest%% *}" != b8e6c43099ee9f9a550984d3ad56948457c689e7a99c090b35377234ac241491 ]; then
        echo 'uv 安装脚本校验失败，请按 README 手动安装 uv。' >&2
        exit 1
    fi
    UV_UNMANAGED_INSTALL="$PWD/.tools" sh "$setup"
    rm -f "$setup"
    trap - EXIT
    uv_bin="$PWD/.tools/uv"
fi

if [ "$#" -eq 0 ]; then set -- --start; fi
exec "$uv_bin" run --locked --no-dev --python 3.13 trip-assistant "$@"
