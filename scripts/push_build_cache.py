#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Xime 构建缓存搬运：push / restore（xime 仓库的 build_cache 分支）。

为什么需要这个脚本：
  首次构建实测约 29 分钟，其中
    * 约 25 分钟在 Gradle：artifact transforms 重跑、Kotlin/KSP/资源/Chaquopy 全量重编
    * 约 4 分钟在 NDK 交叉编译（CMake/ninja）
    * 少量在 boost/onnx 源码与 AAR 的下载解压
  这些目录都被 xime/.gitignore 挡在版本库外，所以每台新机器都要重算一遍。

本脚本把“热态”构建目录打包成分卷，推到 xime 仓库独立的 build_cache 分支：
  * 与 qgb 分支完全隔离，只放缓存，不放源码
  * 每次 force push 只保留一个提交，clone 一律 --depth 1，不累积历史
  * 分卷 90MB，避开 GitHub 单文件 100MB 硬限制
  * 采集 .gradle/caches/<版本>/transforms 整个目录（含每个 <hash>/metadata.bin、
    results.bin）：Gradle 9.x 没有顶层 transforms/metadata.bin，只收元数据或只靠
    build_xime_home 仓库里被 *.bin 忽略的残缺目录，Gradle 都认不出，AGP artifact
    transforms 会全部重跑
  * tar 保留/重置 mtime，解包时统一取当前时间，让 ninja 看到的产物比源码新
  * 恢复成功后写 .xime_build_cache_restored 标记，debug_build_secexp.sh 在
    clone 完 snappy/librime 等原生依赖源码后刷新 .cxx 产物 mtime，避免新 clone
    的源码比缓存产物新导致 ninja 全量重编

用法：
    python3 scripts/push_build_cache.py push       # 在热态机器上采集并推送缓存
    python3 scripts/push_build_cache.py restore    # 新机器在构建前恢复缓存
    python3 scripts/push_build_cache.py status     # 查看远端缓存清单

凭据：自动从当前仓库 origin 的 https://<user>:ghp_xxx@github.com/<owner>/<repo>
      中提取，也可用环境变量 GHP 或 --token 覆盖；不写入任何文件。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

BRANCH = "build_cache"
CACHE_DIR = "cache"
MANIFEST = f"{CACHE_DIR}/manifest.json"
PART_SIZE = 90 * 1024 * 1024  # GitHub 单文件上限 100MB，留余量
RAW_HOST = "https://raw.githubusercontent.com"
CACHE_MARKER = ".xime_build_cache_restored"


def log(message: str) -> None:
    print(message, flush=True)

def fail(message: str) -> "None":
    raise SystemExit(f"错误: {message}")

def run(cmd, cwd=None, check=True, capture=True):
    result = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        stdout=subprocess.PIPE if capture else None,
        stderr=subprocess.PIPE if capture else None,
    )
    if check and result.returncode != 0:
        sys.stderr.write((result.stdout or "") + (result.stderr or ""))
        fail(f"命令失败 rc={result.returncode}: {' '.join(str(c) for c in cmd)}")
    return result


# ---------------------------------------------------------------- 仓库与凭据

def project_dir() -> Path:
    return Path(__file__).resolve().parent.parent


def git_output(args, cwd):
    result = run(["git", "-C", str(cwd), *args], check=False)
    return result.stdout.strip() if result.returncode == 0 else ""


def resolve_remote(project: Path, token_arg: str | None):
    """返回 (host, owner, repo, token)：token 优先命令行，其次环境变量，最后 origin。"""
    url = git_output(["remote", "get-url", "origin"], project)
    host, owner, repo, url_token = "github.com", "", "", ""
    if url:
        parsed = urllib.parse.urlsplit(url if "://" in url else "https://" + url)
        host = parsed.hostname or "github.com"
        segments = [s for s in parsed.path.split("/") if s]
        if len(segments) >= 2:
            owner, repo = segments[0], segments[1]
            if repo.endswith(".git"):
                repo = repo[:-4]
        url_token = urllib.parse.unquote(parsed.password or "")
    if not owner or not repo:
        fail("无法从 git origin 解析 owner/repo，请在 xime 仓库内执行")
    token = (token_arg or os.environ.get("GHP") or url_token or "").strip()
    if token.startswith("token "):
        token = token[6:].strip()
    if not token:
        fail("没有可用的 GitHub 凭据：请在 origin 里带 https://<user>:ghp_xxx@github.com/... 或用 GHP 环境变量")
    return host, owner, repo, token


def auth_header(token: str) -> str:
    return base64.b64encode(f"x-access-token:{token}".encode()).decode()


# ---------------------------------------------------------------- 采集范围

def collect_items(project: Path):
    """返回相对“构建根目录”（project 的上级）的待打包路径。"""
    home = project.parent
    name = project.name
    items = [
        f"{name}/app/build",
        f"{name}/app/.cxx",
        f"{name}/app/src/main/jni/boost",
        f"{name}/app/src/main/jni/onnxruntime",
        f"{name}/app/src/main/jniLibs",
        f"{name}/app/src/main/jni/third_party/knf",
        f"{name}/.gradle",  # 项目级 fileHashes/executionHistory：Gradle up-to-date 的账本
    ]
    gradle_caches = home / ".gradle" / "caches"
    if gradle_caches.is_dir():
        for version_dir in sorted(p for p in gradle_caches.iterdir() if p.is_dir()):
            # artifact transforms 的产物与元数据必须整目录收：Gradle 9.x 的
            # metadata.bin/results.bin 在各自 <hash>/ 目录下，顶层没有 metadata.bin
            transforms_dir = version_dir / "transforms"
            if transforms_dir.is_dir():
                items.append(str(transforms_dir.relative_to(home)))
            for sub in (
                "fileHashes",
                "executionHistory",
                "checksums",
                "kotlin-dsl",
                "javaCompile",
                "file-changes",
                "dependencies-accessors",
            ):
                candidate = version_dir / sub
                if candidate.exists():
                    items.append(str(candidate.relative_to(home)))
    return [item for item in items if (home / item).exists()]


def collect_excludes(project: Path):
    name = project.name
    return [
        # 下面这些能从缓存里的 jni/onnxruntime、jniLibs 还原，重复打包只是白占体积
        f"{name}/app/build/onnxruntime-aar",
        f"{name}/app/build/onnxruntime-android-*.aar",
        f"{name}/app/build/*.zip",
        # 脚本每次构建都会删掉重建的目录
        f"{name}/app/build/intermediates/merged_res",
        f"{name}/app/build/intermediates/packaged_res",
        # boost 的下载 tarball 在 .cxx 里，源码已在 jni/boost
        f"{name}/app/.cxx/*boost-*.tar.xz",
        f"{name}/app/.cxx/*/*/*/boost-*.tar.xz",
        # transforms 的进程锁与内部 GC 状态由目标机器自行重建
        ".gradle/caches/*/transforms/.internal",
    ]


# ---------------------------------------------------------------- 压缩与分卷

def pick_codec():
    if shutil.which("zstd"):
        return "zstd", ["zstd", "-3", "-T0", "-q", "-c"], ["zstd", "-d", "-q", "-c"]
    return "gzip", ["gzip", "-1", "-c"], ["gzip", "-d", "-c"]


def make_archive(home: Path, items, excludes, out_path: Path, compress_cmd):
    tar_cmd = ["tar", "-C", str(home), "--ignore-failed-read", "-cf", "-"]
    for pattern in excludes:
        tar_cmd += ["--exclude", pattern]
    tar_cmd += items
    with open(out_path, "wb") as sink:
        tar_proc = subprocess.Popen(tar_cmd, stdout=subprocess.PIPE)
        zip_proc = subprocess.Popen(compress_cmd, stdin=tar_proc.stdout, stdout=sink)
        assert tar_proc.stdout is not None
        tar_proc.stdout.close()
        rc_zip = zip_proc.wait()
        rc_tar = tar_proc.wait()
    if rc_zip != 0 or rc_tar not in (0, 1):
        fail(f"打包失败 tar_rc={rc_tar} zip_rc={rc_zip}")


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def split_archive(archive: Path, target_dir: Path):
    target_dir.mkdir(parents=True, exist_ok=True)
    parts = []
    with open(archive, "rb") as handle:
        index = 0
        while True:
            chunk = handle.read(PART_SIZE)
            if not chunk:
                break
            index += 1
            name = f"cache-{index:03d}.part"
            part_path = target_dir / name
            part_path.write_bytes(chunk)
            parts.append({"name": name, "bytes": len(chunk), "sha256": sha256_of(part_path)})
    return parts


# ---------------------------------------------------------------- push

def command_push(args):
    project = project_dir()
    home = project.parent
    host, owner, repo, token = resolve_remote(project, args.token)
    commit = git_output(["rev-parse", "HEAD"], project) or "unknown"
    branch = git_output(["rev-parse", "--abbrev-ref", "HEAD"], project) or "unknown"

    items = collect_items(project)
    if not items:
        fail("没有可采集的缓存目录（先在同一路径完整构建一次）")
    log(f"采集 {len(items)} 项，构建根目录: {home}")

    codec, compress_cmd, _ = pick_codec()
    work = Path(tempfile.mkdtemp(prefix="xime-cache-", dir=os.environ.get("TMPDIR", "/tmp")))
    try:
        archive = work / "cache.tar.tmp"
        started = time.time()
        log(f"[1/4] 打包（{codec}）...")
        make_archive(home, items, collect_excludes(project), archive, compress_cmd)
        archive_bytes = archive.stat().st_size
        log(f"      完成 {archive_bytes / 1048576:.0f} MB，用时 {time.time() - started:.1f}s")

        log("[2/4] 分卷（90MB/卷）...")
        payload = work / CACHE_DIR
        parts = split_archive(archive, payload)
        archive.unlink()
        log(f"      {len(parts)} 卷")

        manifest = {
            "version": 1,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "source_branch": branch,
            "source_commit": commit,
            "build_home": str(home),
            "project": project.name,
            "codec": codec,
            "items": items,
            "parts": parts,
            "total_bytes": sum(p["bytes"] for p in parts),
        }
        (payload / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

        log("[3/4] 提交到孤立分支...")
        seed = work / "repo"
        seed.mkdir()
        run(["git", "init", "-q", "-b", BRANCH, str(seed)])
        run(["git", "-C", str(seed), "config", "user.email", "cache@local"])
        run(["git", "-C", str(seed), "config", "user.name", "xime-cache"])
        shutil.copytree(payload, seed / CACHE_DIR)
        run(["git", "-C", str(seed), "add", "-A"])
        message = f"build cache {manifest['created_at']} from {commit[:12]} ({codec}, {manifest['total_bytes'] / 1048576:.0f}MB)"
        run(["git", "-C", str(seed), "commit", "-q", "-m", message])

        log(f"[4/4] force push 到 {owner}/{repo}:{BRANCH} ...")
        started = time.time()
        push = run(
            [
                "git",
                "-c", f"http.extraHeader=Authorization: Basic {auth_header(token)}",
                "-C", str(seed),
                "push", "--force", f"https://{host}/{owner}/{repo}", f"HEAD:refs/heads/{BRANCH}",
            ],
            check=False,
        )
        if push.returncode != 0:
            sys.stderr.write((push.stdout or "") + (push.stderr or ""))
            fail(f"推送失败 rc={push.returncode}")
        seconds = time.time() - started
        log(f"完成：{manifest['total_bytes'] / 1048576:.0f} MB，推送 {seconds:.1f}s")
        log(f"PUSH_SPEED_MBPS={manifest['total_bytes'] / seconds / 1048576:.2f}" if seconds > 0 else "")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ---------------------------------------------------------------- restore

def http_get(url: str, token: str, timeout=120):
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"token {token}", "User-Agent": "xime-cache"},
    )
    return urllib.request.urlopen(request, timeout=timeout)


def download_manifest(owner, repo, token):
    url = f"{RAW_HOST}/{owner}/{repo}/{BRANCH}/{MANIFEST}"
    try:
        with http_get(url, token, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            fail(f"远端没有 {BRANCH} 分支缓存（{owner}/{repo}），先在热态机器上执行 push")
        fail(f"读取缓存清单失败: HTTP {exc.code}")
    except Exception as exc:  # 网络/解析都要给明确提示
        fail(f"读取缓存清单失败: {exc}")


def download_part(owner, repo, token, part, target: Path):
    url = f"{RAW_HOST}/{owner}/{repo}/{BRANCH}/{CACHE_DIR}/{part['name']}"
    for attempt in range(4):
        try:
            with http_get(url, token) as response, open(target, "wb") as sink:
                shutil.copyfileobj(response, sink, 4 * 1024 * 1024)
            digest = sha256_of(target)
            if digest == part["sha256"]:
                return
            target.unlink(missing_ok=True)
            raise RuntimeError(f"sha256 不匹配: {part['name']}")
        except Exception:
            if attempt == 3:
                raise
            time.sleep(2)
    raise RuntimeError(part["name"])


def relocate(home: Path, old_home: str) -> int:
    """构建根目录变了：改写文本文件里的绝对路径，并丢弃 ninja 的依赖日志。"""
    replacement = str(home).encode()
    needle = old_home.encode()
    if not needle:
        return 0
    touched = 0
    for root, _dirs, files in os.walk(home):
        if ".git" in root or "node_modules" in root:
            continue
        for name in files:
            path = Path(root) / name
            if name in (".ninja_deps", ".ninja_log"):
                path.unlink(missing_ok=True)
                continue
            if path.suffix not in (".ninja", ".txt", ".cmake", ".json", ".mk", ".rules", ""):
                continue
            try:
                if path.stat().st_size > 8 * 1024 * 1024:
                    continue
                data = path.read_bytes()
            except OSError:
                continue
            if b"\0" in data[:8192] or needle not in data:
                continue
            path.write_bytes(data.replace(needle, replacement))
            touched += 1
    return touched


def command_restore(args):
    project = project_dir()
    home = project.parent
    host, owner, repo, token = resolve_remote(project, args.token)

    started = time.time()
    manifest = download_manifest(owner, repo, token)
    total = manifest.get("total_bytes", 0)
    log(
        f"缓存清单: {manifest.get('created_at')} / {manifest.get('source_commit', '')[:12]} "
        f"/ {total / 1048576:.0f} MB / {len(manifest.get('parts', []))} 卷 / {manifest.get('codec')}"
    )
    parts = manifest.get("parts") or []
    if not parts:
        fail("缓存清单里没有分卷")

    work = Path(tempfile.mkdtemp(prefix="xime-restore-", dir=os.environ.get("TMPDIR", "/tmp")))
    try:
        log(f"[1/3] 并行下载 {len(parts)} 卷...")
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = [
                pool.submit(download_part, owner, repo, token, part, work / part["name"])
                for part in parts
            ]
            for future in futures:
                future.result()
        download_seconds = time.time() - started
        log(f"      下载完成 {download_seconds:.1f}s（{total / download_seconds / 1048576:.1f} MB/s）")

        archive = work / "cache.tar"
        with open(archive, "wb") as sink:
            for part in parts:
                with open(work / part["name"], "rb") as source:
                    shutil.copyfileobj(source, sink, 4 * 1024 * 1024)
                (work / part["name"]).unlink()

        codec = manifest.get("codec", "gzip")
        if codec == "zstd" and not shutil.which("zstd"):
            log("警告: 缺少 zstd，缓存是 zstd 压缩的，尝试 apt 安装")
            run(["apt-get", "install", "-y", "zstd"], check=False)
        decompress = ["zstd", "-d", "-q", "-c"] if codec == "zstd" else ["gzip", "-d", "-c"]
        log(f"[2/3] 解包到 {home} ...")
        unpack_started = time.time()
        decomp = subprocess.Popen(decompress + [str(archive)], stdout=subprocess.PIPE)
        untar = subprocess.Popen(
            ["tar", "-x", "-m", "-C", str(home), "-f", "-"],
            stdin=decomp.stdout,
        )
        assert decomp.stdout is not None
        decomp.stdout.close()
        rc_untar = untar.wait()
        decomp.wait()
        if rc_untar != 0:
            fail(f"解包失败 rc={rc_untar}")
        log(f"      解包完成 {time.time() - unpack_started:.1f}s")

        old_home = manifest.get("build_home", "")
        if old_home and str(home) != old_home:
            log(f"[3/3] 构建根目录变了（{old_home} -> {home}），改写绝对路径")
            log(f"      改写 {relocate(home, old_home)} 个文本文件；原生产物会重新编译")
        else:
            log("[3/3] 构建根目录一致，原生产物与 Gradle 状态直接复用")

        cached_commit = manifest.get("source_commit", "")
        head_commit = git_output(["rev-parse", "HEAD"], project)
        if cached_commit and head_commit and cached_commit != head_commit:
            log(
                f"      注意: 缓存来自提交 {cached_commit[:12]}，当前 HEAD 为 {head_commit[:12]}，"
                "源码有差异的任务会重新编译"
            )

        # 写恢复标记：debug_build_secexp.sh 在 clone 完原生依赖源码后据此刷新
        # app/.cxx、app/build/intermediates/cxx 的 mtime；写失败只影响速度
        try:
            (home / CACHE_MARKER).write_text(time.strftime("%Y-%m-%d %H:%M:%S"), encoding="utf-8")
        except OSError as exc:
            log(f"      警告: 写入缓存恢复标记失败（不影响构建）: {exc}")

        log(f"恢复完成，总用时 {time.time() - started:.1f}s")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def command_status(args):
    project = project_dir()
    host, owner, repo, token = resolve_remote(project, args.token)
    manifest = download_manifest(owner, repo, token)
    log(json.dumps(manifest, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description="Xime 构建缓存搬运（build_cache 分支）")
    parser.add_argument("action", choices=["push", "restore", "status"])
    parser.add_argument("--token", default=None, help="GitHub token；默认取 origin 里的 ghp_xxx 或环境变量 GHP")
    parser.add_argument("--jobs", type=int, default=8, help="restore 并行下载线程数")
    args = parser.parse_args()
    {"push": command_push, "restore": command_restore, "status": command_status}[args.action](args)


if __name__ == "__main__":
    main()
