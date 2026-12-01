#!/usr/bin/env bash
# 双击在 macOS 上运行科研绘图工具箱（Lab Plot Toolbox）。
# 首次运行会自动查找带 Tkinter 的 Python 3.9+、创建 .venv 并安装依赖。
set -e
cd "$(dirname "$0")"

find_python() {
    for cand in \
        /Library/Frameworks/Python.framework/Versions/3.13/bin/python3 \
        /Library/Frameworks/Python.framework/Versions/3.12/bin/python3 \
        /Library/Frameworks/Python.framework/Versions/3.11/bin/python3 \
        /Library/Frameworks/Python.framework/Versions/3.10/bin/python3 \
        /opt/homebrew/bin/python3 \
        /usr/local/bin/python3 \
        python3; do
        if command -v "$cand" >/dev/null 2>&1; then
            if "$cand" -c "import sys, tkinter; raise SystemExit(0 if sys.version_info >= (3, 9) else 1)" >/dev/null 2>&1; then
                echo "$cand"
                return 0
            fi
        fi
    done
    return 1
}

if [ ! -x ".venv/bin/python" ]; then
    echo "首次运行：正在检查 Python (Tkinter) 环境..."
    if ! PY=$(find_python); then
        echo "未找到包含 Tkinter 的 Python 3.9+。"
        echo "请从 https://www.python.org/downloads/macos/ 安装官方 macOS Python 安装包，或执行 brew install python-tk 后重试。"
        read -r -p "按回车键关闭..." _
        exit 1
    fi
    echo "使用 Python: $PY"
    rm -f ".venv/.deps-installed"
    "$PY" -m venv .venv
fi

if [ ! -f ".venv/.deps-installed" ]; then
    echo "正在安装依赖..."
    ".venv/bin/python" -m pip install --upgrade pip
    if ! ".venv/bin/python" -m pip install -r requirements.txt; then
        echo "依赖安装失败，请检查网络后重试。"
        read -r -p "按回车键关闭..." _
        exit 1
    fi
    touch ".venv/.deps-installed"
fi

nohup ".venv/bin/python" main.py "$@" >/dev/null 2>&1 &
