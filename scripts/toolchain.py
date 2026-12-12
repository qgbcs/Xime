#!/usr/bin/env python3
"""构建环境探测：Android SDK 定位 + 工具链指纹（可重复构建）。

  toolchain.py sdk [--project-dir DIR]
      打印 SDK 根路径（存在 platforms/android-36/android.jar），找不到静默退出 1
  toolchain.py fingerprint --project-dir DIR --sdk DIR --python PATH
      采集工具链指纹，与 repro_env_baseline.json 比对；不一致只告警，永不阻断构建
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path


REQUIRED_PLATFORM = "android-36"
BASELINE_NAME = "repro_env_baseline.json"


def version_key(text: str):
    return tuple(int(part) for part in re.findall(r"\d+", str(text)))


def latest_subdir(path: Path) -> str:
    """等价于 find + sort -V + tail -1。"""
    if not path.is_dir():
        return ""
    try:
        names = [entry.name for entry in path.iterdir() if entry.is_dir()]
    except OSError:
        return ""
    if not names:
        return ""
    names.sort(key=version_key)
    return names[-1]


def find_sdk(project_dir: Path):
    platform_rel = Path("platforms") / REQUIRED_PLATFORM / "android.jar"
    candidates = [
        os.environ.get("ANDROID_HOME", ""),
        os.environ.get("ANDROID_SDK_ROOT", ""),
        str(project_dir.parent / ".cache" / "briefcase" / "tools" / "android_sdk"),
        str(project_dir.parent / ".buildozer" / "android" / "platform" / "android-sdk"),
        str(project_dir.parent / "sdk"),
    ]
    for candidate in candidates:
        if candidate and (Path(candidate) / platform_rel).is_file():
            return Path(candidate).resolve()

    try:
        found = subprocess.run(
            ["find", "/", "-type", "f", "-path", f"*/{platform_rel}", "-print", "-quit"],
            capture_output=True, text=True,
        ).stdout.strip()
    except OSError:
        found = ""
    if found:
        # <sdk>/platforms/<platform>/android.jar
        return Path(found).parent.parent.parent.resolve()
    return None


def sha256_16(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


def read_toml_value(path: Path, key: str) -> str:
    """等价于 sed -n 's/^key = "(.*)"/\1/p' | head -1。"""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    pattern = re.compile(rf'^\s*{re.escape(key)}\s*=\s*"(.*)"')
    for line in text.splitlines():
        match = pattern.match(line)
        if match:
            return match.group(1)
    return ""


def read_gradle_version(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return ""
    match = re.search(r"^distributionUrl=.*gradle-([0-9.]+)-bin\.zip", text, re.MULTILINE)
    return match.group(1) if match else ""


def command_output(command, default: str = "") -> str:
    try:
        result = subprocess.run(command, capture_output=True, text=True)
    except OSError:
        return default
    if result.returncode != 0 and not result.stdout and not result.stderr:
        return default
    lines = (result.stdout or result.stderr).replace("\r", "").splitlines()
    return lines[0].strip() if lines else default


def collect(project_dir: Path, sdk: Path, python_path: str) -> dict:
    build_tools = latest_subdir(sdk / "build-tools")
    d8_jar = sdk / "build-tools" / build_tools / "lib" / "d8.jar" if build_tools else None

    python = Path(python_path)
    resolved_python = python.resolve() if python.exists() else python
    python_version = "missing"
    python_sha = ""
    if python.exists():
        python_version = command_output([str(python), "-V"], "missing")
        python_sha = sha256_16(resolved_python)

    return {
        "project_dir": str(project_dir),
        "jdk": command_output(["java", "-version"]),
        "agp": read_toml_value(project_dir / "gradle" / "libs.versions.toml", "agp"),
        "kotlin": read_toml_value(project_dir / "gradle" / "libs.versions.toml", "kotlin"),
        "gradle": read_gradle_version(
            project_dir / "gradle" / "wrapper" / "gradle-wrapper.properties"
        ),
        "build_tools": build_tools,
        "platform": latest_subdir(sdk / "platforms"),
        "ndk": latest_subdir(sdk / "ndk"),
        "cmake": latest_subdir(sdk / "cmake"),
        "d8_sha256_16": sha256_16(d8_jar) if d8_jar else "",
        "python_path": str(resolved_python),
        "python_version": python_version,
        "python_sha256_16": python_sha,
    }


def fingerprint(project_dir: Path, sdk: Path, python_path: str) -> int:
    baseline_path = project_dir / BASELINE_NAME
    current = collect(project_dir, sdk, python_path)

    if not baseline_path.exists():
        baseline_path.write_text(
            json.dumps(current, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"[可重复构建] 已写入工具链基线: {baseline_path}")
        return 0

    try:
        baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        print("[可重复构建][警告] 基线文件无法解析，跳过比对（仅告警）。")
        return 0

    diffs = [(key, baseline.get(key), value) for key, value in current.items()
             if baseline.get(key) != value]
    if not diffs:
        print("[可重复构建] 工具链与基线一致")
        return 0
    print("[可重复构建][警告] 工具链与基线不一致（仅告警，继续构建）:")
    for key, old, new in diffs:
        print(f"  - {key}: 基线={old!r} 当前={new!r}")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="构建环境探测（SDK 定位 / 工具链指纹）")
    sub = parser.add_subparsers(dest="command", required=True)

    sdk_parser = sub.add_parser("sdk", help="打印 Android SDK 根路径")
    sdk_parser.add_argument("--project-dir", type=Path, default=Path.cwd())

    fp_parser = sub.add_parser("fingerprint", help="工具链指纹比对")
    fp_parser.add_argument("--project-dir", type=Path, required=True)
    fp_parser.add_argument("--sdk", type=Path, required=True)
    fp_parser.add_argument("--python", dest="python_path", required=True)

    args = parser.parse_args(argv)
    if args.command == "sdk":
        sdk = find_sdk(args.project_dir.resolve())
        if sdk is None:
            return 1
        print(sdk)
        return 0
    return fingerprint(args.project_dir.resolve(), args.sdk.resolve(), args.python_path)


if __name__ == "__main__":
    raise SystemExit(main())
