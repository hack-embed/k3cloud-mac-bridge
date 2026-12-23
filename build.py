"""Build the app locally and register its k3cloud URL handler."""
import argparse
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import sys


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Output .app path (default: next to this script)")
    parser.add_argument("--no-register", action="store_true", help="Build without registering the URL handler")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("请在 macOS 上构建。")
    if sys.version_info < (3, 10):
        parser.error("需要 Python 3.10 或更新版本。")
    compiler = shutil.which("swiftc")
    if not compiler:
        parser.error("未找到 Swift 编译器，请先安装 Xcode Command Line Tools。")

    root = Path(__file__).resolve().parent
    app = (args.output or root / "K3Cloud Mac Bridge.app").expanduser().absolute()
    if app.suffix != ".app":
        parser.error("输出路径必须以 .app 结尾。")
    contents = app / "Contents"
    (contents / "MacOS").mkdir(parents=True, exist_ok=True)
    (contents / "Resources").mkdir(exist_ok=True)
    info = {
        "CFBundleName": "K3Cloud Mac Bridge", "CFBundleDisplayName": "金蝶文档下载助手",
        "CFBundleIdentifier": "local.ycl.k3cloud-mac-bridge", "CFBundleVersion": "0.8",
        "CFBundleShortVersionString": "0.8", "CFBundleExecutable": "K3CloudMacBridge",
        "CFBundlePackageType": "APPL", "NSHighResolutionCapable": True,
        # Preserve stable symlinks instead of resolving Homebrew's version directory.
        "K3CloudPythonExecutable": os.path.abspath(sys.executable),
        "CFBundleURLTypes": [{"CFBundleURLName": "K3Cloud File Download", "CFBundleURLSchemes": ["k3cloud"], "CFBundleTypeRole": "Viewer"}],
    }
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    shutil.copyfile(root / "src/bridge.py", contents / "Resources/bridge.py")
    subprocess.run([compiler, str(root / "src/main.swift"), "-o", str(contents / "MacOS/K3CloudMacBridge"), "-framework", "AppKit"], check=True)
    subprocess.run(["/usr/bin/codesign", "--force", "--sign", "-", str(app)], check=True)
    if not args.no_register:
        subprocess.run(["/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister", "-f", str(app)], check=True)
    print("构建完成：", app)


if __name__ == "__main__":
    main()
