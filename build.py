"""Build an Apple Silicon app bundle with its Python runtime included."""
import argparse
import importlib.util
import plistlib
import platform
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


def check_deployment(binary, name):
    output = subprocess.check_output(["otool", "-arch", "arm64", "-l", str(binary)], text=True)
    match = re.search(r"\bminos\s+([0-9.]+)", output)
    if not match or tuple(map(int, match[1].split("."))) > (15, 0, 0):
        version = match[1] if match else "未知"
        raise RuntimeError(f"{name} 的最低 macOS 版本为 {version}，请使用兼容 macOS 15 的构建环境。")


def check_runtime(runtime, work):
    from PyInstaller.archive.readers import CArchiveReader
    check_deployment(runtime, runtime.name)
    archive = CArchiveReader(str(runtime))
    binary = work / "embedded-binary"
    for name, entry in archive.toc.items():
        if entry[-1] == "b":
            contents = archive.extract(name)
            # Some PyInstaller versions classify certificate data as binaries.
            if contents[:4].hex() not in {"cffaedfe", "cafebabe", "cafebabf", "feedfacf"}:
                if name.endswith((".dylib", ".so", "/Python")):
                    raise RuntimeError(f"无法识别动态库格式：{name}")
                continue
            binary.write_bytes(contents)
            check_deployment(binary, name)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, help="Output .app path (default: next to this script)")
    parser.add_argument("--no-package", action="store_true", help="Do not also create a ZIP archive")
    parser.add_argument("--no-register", action="store_true", help="Build without registering the URL handler")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.error("请在 macOS 上构建。")
    if platform.machine() != "arm64":
        parser.error("此版本仅为 Apple Silicon（arm64）构建，请在 M 系列 Mac 上运行。")
    if sys.version_info < (3, 10):
        parser.error("构建需要 Python 3.10 或更新版本。")
    compiler = shutil.which("swiftc")
    if not compiler:
        parser.error("构建需要 Swift 编译器，请在构建用 Mac 上安装 Xcode Command Line Tools。")
    if any(importlib.util.find_spec(dep) is None for dep in ("PyInstaller", "certifi", "olefile")):
        parser.error("构建依赖不完整。请先运行 python3 -m pip install -r requirements-build.txt。")

    root = Path(__file__).resolve().parent
    app = (args.output or root / "K3Cloud Mac Bridge.app").expanduser().absolute()
    if app.suffix != ".app":
        parser.error("输出路径必须以 .app 结尾。")
    if app.exists():
        parser.error(f"输出应用已存在，请先移动或删除它：{app}")
    contents = app / "Contents"
    (contents / "MacOS").mkdir(parents=True)
    (contents / "Resources").mkdir()
    info = {
        "CFBundleName": "K3Cloud Mac Bridge", "CFBundleDisplayName": "金蝶文档下载助手",
        "CFBundleIdentifier": "local.ycl.k3cloud-mac-bridge", "CFBundleVersion": "0.16.1",
        "CFBundleShortVersionString": "0.16.1", "CFBundleExecutable": "K3CloudMacBridge",
        "CFBundlePackageType": "APPL", "CFBundleIconFile": "AppIcon.icns", "NSHighResolutionCapable": True,
        "LSMinimumSystemVersion": "15.0",
        "CFBundleURLTypes": [{"CFBundleURLName": "K3Cloud File Download", "CFBundleURLSchemes": ["k3cloud"], "CFBundleTypeRole": "Viewer"}],
    }
    (contents / "Info.plist").write_bytes(plistlib.dumps(info))
    try:
        import olefile
        shutil.copyfile(Path(olefile.__file__).with_name("LICENSE.txt"), contents / "Resources/olefile-LICENSE.txt")
        subprocess.run([
            compiler, "-target", "arm64-apple-macosx15.0", str(root / "src/main.swift"),
            "-o", str(contents / "MacOS/K3CloudMacBridge"), "-framework", "AppKit",
        ], check=True)
        with tempfile.TemporaryDirectory(prefix="k3cloud-build-") as temporary:
            work = Path(temporary)
            iconset = work / "AppIcon.iconset"
            iconset.mkdir()
            for points in (16, 32, 128, 256, 512):
                for scale in (1, 2):
                    size = points * scale
                    suffix = "@2x" if scale == 2 else ""
                    subprocess.run([
                        "/usr/bin/sips", "-z", str(size), str(size), str(root / "assets/AppIcon.png"),
                        "--out", str(iconset / f"icon_{points}x{points}{suffix}.png"),
                    ], check=True, stdout=subprocess.DEVNULL)
            subprocess.run(["/usr/bin/iconutil", "-c", "icns", "-o", str(contents / "Resources/AppIcon.icns"), str(iconset)], check=True)
            subprocess.run([
                sys.executable, "-m", "PyInstaller", "--clean", "--noconfirm", "--onefile",
                "--target-arch", "arm64", "--name", "K3CloudBridge",
                "--collect-data", "certifi",
                "--distpath", str(work / "dist"), "--workpath", str(work / "build"),
                "--specpath", str(work), str(root / "src/bridge.py"),
            ], check=True)
            runtime = work / "dist/K3CloudBridge"
            check_runtime(runtime, work)
            shutil.copy2(runtime, contents / "Resources/K3CloudBridge")
        subprocess.run(["/usr/bin/codesign", "--force", "--deep", "--sign", "-", str(app)], check=True)
        if not args.no_register:
            subprocess.run(["/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister", "-f", str(app)], check=True)
        if not args.no_package:
            archive = root / "K3Cloud Mac Bridge Apple Silicon.zip"
            if archive.exists():
                parser.error(f"输出压缩包已存在，请先移动或删除它：{archive}")
            subprocess.run(["/usr/bin/ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app), str(archive)], check=True)
            print("压缩包已生成：", archive)
        print("应用已构建：", app)
    except Exception:
        shutil.rmtree(app, ignore_errors=True)
        raise


if __name__ == "__main__":
    main()
