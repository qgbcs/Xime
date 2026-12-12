#!/usr/bin/env python3
"""pip 依赖锁的统一实现：同主版本沿用锁定的精确版本，主版本跃迁才升级。

三处调用共用一套规则，不再各写一份：
  * resolve    在线解析 APK 内 python 依赖 -> build/pip-app-requirements.txt
  * writeback  以 APK 内实际安装的 dist-info 为准回写 pip-app-lock.json
  * apk_sign.py 直接 import merge_packages / read_lock，处理签名依赖锁

任何网络/解析失败都只降级（沿用旧清单或回退无版本依赖），不阻断构建。
"""

import argparse
import json
import subprocess
import sys
import tempfile
from pathlib import Path


LOCK_NAME = "pip-app-lock.json"
REQUIREMENTS_REL = Path("build") / "pip-app-requirements.txt"
DEFAULT_DIRECT = ["pip", "wheel", "setuptools", "paho-mqtt", "ecdsa", "requests"]
INDEXES = ["https://pypi.org/simple", "https://pypi.tuna.tsinghua.edu.cn/simple"]
LOCK_NOTE = (
    "APK 内 pip 依赖锁：同主版本沿用已锁精确版本，仅主版本跃迁时升级；"
    "由 scripts/apk/pip_lock.py 生成/刷新。"
)


def major(version) -> str:
    return str(version).split(".")[0]


def version_of(info) -> str:
    """兼容两种锁结构：{"version": "1.2"} 与裸字符串 "1.2"。"""
    if isinstance(info, dict):
        return str(info.get("version", ""))
    return str(info)


def merge_packages(previous, latest):
    """按主版本合并：同主版本保留 previous 里的条目，新包/主版本跃迁取 latest。

    返回 (targets, added, jumps)，其中 targets 的 value 保留各自原结构，
    以便签名锁保留 sha256、应用锁保留版本字符串。
    """
    targets, added, jumps = {}, [], []
    for name, info in latest.items():
        old = previous.get(name)
        if old is None:
            targets[name] = info
            added.append(name)
            continue
        old_version, new_version = version_of(old), version_of(info)
        if major(old_version) == major(new_version):
            targets[name] = old
        else:
            targets[name] = info
            jumps.append((name, old_version, new_version))
    return targets, added, jumps


def read_lock(path: Path) -> dict:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def write_text_if_changed(path: Path, payload: str) -> bool:
    """内容相同就不写，避免无谓的 mtime 变动。"""
    if path.is_file() and path.read_text(encoding="utf-8") == payload:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload, encoding="utf-8")
    return True


def pip_dry_run(specs, index_url):
    """只解析不安装，从 --report 拿完整依赖图；任何异常都视为失败。"""
    handle, name = tempfile.mkstemp(prefix="xime-pip-app-", suffix=".json")
    report_path = Path(name)
    try:
        command = [
            sys.executable, "-m", "pip", "install",
            "--dry-run", "--ignore-installed", "--disable-pip-version-check",
            "--no-input", "--quiet", "--report", str(report_path),
            "-i", index_url,
        ]
        if "tuna" in index_url:
            command += ["--trusted-host", "pypi.tuna.tsinghua.edu.cn"]
        command += specs
        result = subprocess.run(command, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            return False, {}
        report = json.loads(report_path.read_text(encoding="utf-8"))
        packages = {}
        for item in report.get("install", []):
            metadata = item.get("metadata", {})
            package = str(metadata.get("name", "")).strip().lower().replace("_", "-")
            version = str(metadata.get("version", "")).strip()
            if package and version:
                packages[package] = version
        return bool(packages), packages
    except (OSError, ValueError, subprocess.SubprocessError):
        return False, {}
    finally:
        report_path.unlink(missing_ok=True)


def resolve(project_dir: Path) -> int:
    lock_path = project_dir / LOCK_NAME
    out_path = project_dir / REQUIREMENTS_REL
    lock = read_lock(lock_path)
    locked = {name: version_of(info) for name, info in (lock.get("packages") or {}).items()}
    direct = lock.get("direct") or DEFAULT_DIRECT

    latest = {}
    for index in INDEXES:
        ok, packages = pip_dry_run(list(direct), index)
        if ok:
            latest = packages
            break
    if not latest:
        if out_path.is_file():
            print("[pip] 包索引不可用，沿用上一份精确依赖清单（离线构建）。")
        else:
            print("[pip] 包索引不可用且无历史清单，回退无版本依赖。")
        return 0

    targets, added, jumps = merge_packages(locked, latest)
    specs = [f"{name}=={version_of(info)}" for name, info in sorted(targets.items())]

    installable = False
    for index in INDEXES:
        installable, _ = pip_dry_run(specs, index)
        if installable:
            break
    if not installable:
        # 例如直接依赖的新主版本与传递依赖上界冲突：放开全图重新解析。
        print("[pip] 锁定集合无法同时安装，放开全图重新解析。")
        targets = dict(latest)

    lines = [f"{name}=={version_of(info)}" for name, info in sorted(targets.items())]
    payload = "\n".join(lines) + "\n"
    if not write_text_if_changed(out_path, payload):
        print("[pip] 精确依赖未变化: " + ", ".join(lines))
        return 0
    print("[pip] 精确依赖: " + ", ".join(lines))
    if added:
        print("[pip] 新增: " + ", ".join(sorted(added)))
    for name, old, new in jumps:
        print(f"[pip] 主版本跃迁: {name} {old} -> {new}")
    return 0


def collect_from_apk(apk: Path) -> dict:
    """从 APK 内 Chaquopy 的 requirements-*.imy 读实际安装的 dist-info。"""
    import io
    import re
    import zipfile

    packages = {}
    with zipfile.ZipFile(apk) as archive:
        for name in archive.namelist():
            if not (name.startswith("assets/chaquopy/requirements-") and name.endswith(".imy")):
                continue
            with zipfile.ZipFile(io.BytesIO(archive.read(name))) as imy:
                for entry in imy.namelist():
                    if not re.match(r"[^/]+\.dist-info/METADATA$", entry):
                        continue
                    text = imy.read(entry).decode("utf-8", "replace")
                    meta_name = meta_version = ""
                    for line in text.splitlines():
                        if line.startswith("Name: "):
                            meta_name = line[6:].strip()
                        elif line.startswith("Version: "):
                            meta_version = line[9:].strip()
                    if meta_name and meta_version:
                        key = meta_name.lower().replace("_", "-")
                        packages[key] = {"version": meta_version}
    return packages


def writeback(apk: Path, project_dir: Path) -> int:
    packages = collect_from_apk(apk)
    if not packages:
        print("[pip] APK 内未找到 dist-info，跳过锁回写。")
        return 0

    lock_path = project_dir / LOCK_NAME
    lock = read_lock(lock_path)
    previous = lock.get("packages") or {}
    for name in sorted(set(previous) | set(packages)):
        before = version_of(previous.get(name) or {}) or "-"
        after = version_of(packages.get(name) or {}) or "-"
        if before != after:
            print(f"[pip] 锁刷新: {name} {before} -> {after}")

    lock.setdefault("schema", 1)
    lock.setdefault("policy", "same-major-reuse")
    lock.setdefault("note", LOCK_NOTE)
    lock.setdefault("python", "")
    lock.setdefault("direct", DEFAULT_DIRECT)
    lock["packages"] = {name: packages[name] for name in sorted(packages)}
    payload = json.dumps(lock, indent=2, ensure_ascii=False) + "\n"
    if write_text_if_changed(lock_path, payload):
        print(f"[pip] 已更新 APK pip 锁: {lock_path}")
    else:
        print("[pip] APK pip 锁未变化。")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="APK 内 pip 依赖锁（同主版本复用）")
    sub = parser.add_subparsers(dest="command", required=True)

    resolve_parser = sub.add_parser("resolve", help="在线解析并生成 requirements.txt")
    resolve_parser.add_argument("project_dir", type=Path)

    writeback_parser = sub.add_parser("writeback", help="以 APK 内实际安装版本回写锁")
    writeback_parser.add_argument("apk", type=Path)
    writeback_parser.add_argument("project_dir", type=Path)

    args = parser.parse_args(argv)
    if args.command == "resolve":
        return resolve(args.project_dir)
    return writeback(args.apk, args.project_dir)


if __name__ == "__main__":
    raise SystemExit(main())
