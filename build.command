#!/bin/zsh
# Build in this folder, including when Finder launches the script.
cd -- "${0:A:h}" || exit 1
task_python=''
for candidate in "$(command -v python3.12)" /opt/homebrew/bin/python3.12 "$(command -v python3)" /opt/homebrew/bin/python3 /usr/local/bin/python3; do
    if [[ -x "$candidate" ]] && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
        task_python="$candidate"
        break
    fi
done
if [[ -z "$task_python" ]]; then
    print '未找到 Python 3.10 或更新版本，请先安装 Python 3.12。'
    read -r '?按回车退出。'
    exit 1
fi
if ! "$task_python" -c 'import PyInstaller, certifi, olefile' 2>/dev/null; then
    print '构建依赖不完整。请在终端运行：'
    print "\"$task_python\" -m pip install -r requirements-build.txt"
    read -r '?按回车退出。'
    exit 1
fi
"$task_python" build.py
task_status=$?
if (( task_status == 0 )); then
    print '现在可以回到金蝶网页，勾选多份 PDF、ZIP、XLSX、PPT 或 PPTX 并点击“下载文档”。'
else
    print '构建未完成，请按照上方错误提示和 README.md 检查依赖。'
fi
read -r '?按回车退出。'
exit "$task_status"
