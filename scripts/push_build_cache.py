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
  * 内容寻址分卷：按条目路径哈希锚定分卷边界 + 单卷大小上限（大文件单独
    成卷，ninja 日志/Gradle 账本等易变小文件单独走小卷），每个分卷 zstd
    压缩后以 sha256 命名存入 cache/chunks/，清单 cache/manifest.json 记录
    顺序与校验值；不变的分卷文件名和内容都不变
  * 普通 fast-forward 提交（不 force push）：push 前用 --filter=blob:none
    浅拉取远端提交/树，只提交新增或变化的分卷；git 只上传新分卷，旧分卷复用
  * 单卷远小于 GitHub 100MB 限制；restore 兼容旧的分卷 parts 清单格式
  * 采集 .gradle/caches/<版本>/transforms 整个目录（含每个 <hash>/metadata.bin、
    results.bin）：Gradle 9.x 没有顶层 transforms/metadata.bin，只收元数据或只靠
    build_xime_home 仓库里被 *.bin 忽略的残缺目录，Gradle 都认不出，AGP artifact
    transforms 会全部重跑
  * tar 使用 pax 格式打包并保留纳秒 mtime，解包时不重置 mtime：AGP 的
    configure_fingerprint.bin 记录 size+mtime，ninja 的 .ninja_deps 记录产物
    mtime，只有原样保留这些时间戳才能让 configure/ninja 认为无需重配重编
  * 恢复成功后写 .xime_build_cache_restored 标记（1=缓存提交与 HEAD 一致，或
    提交不同但原生输入指纹一致，且构建根目录未变）；提交不同不代表原生代码
    变了，只要 app/src/main/jni、CMake 配置、原生构建参数与固定提交号没动就
    继续复用缓存里的 .o/.a。debug_build_secexp.sh 在 clone 完 snappy/librime 等源码后
    把原生源码 mtime 统一调旧，再按 configure_fingerprint.bin 还原 CMake 配置
    相关文件的 mtime，避免 ninja 全量重编和 AGP 判定 LAST_MODIFIED_CHANGED
  * 恢复时跳过 CMake configure，Rime.cmake 在 configure 阶段生成的源码补丁
    （liolib.c/syllabifier.cc）随缓存放在 .xime_cache_overrides，由 debug 脚本
    覆盖回源码树；librime-lua/thirdparty 缺失时同样由 debug 脚本补齐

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
import fnmatch
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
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
CHUNK_DIR = "chunks"
CHUNK_HASH_BITS = 9  # 约 1/512 个条目一个路径哈希锚点
CHUNK_TARGET_BYTES = 8 * 1024 * 1024  # 常规分卷原始大小软上限，避免小改动重传几十 MB 的大卷
LARGE_FILE_BYTES = 16 * 1024 * 1024  # 大文件单独成卷，避免单卷超过 GitHub 100MB 限制
VOLATILE_TARGET_BYTES = 2 * 1024 * 1024  # 易变小文件分卷的原始大小软上限

# 这些文件几乎每次构建都会重写（时间戳/账本/生成的元数据），但体积很小。
# 依据 build_cache 历史：旧 chunk 42（Gradle 账本）在 12 次推送中变了 10 次，
# chunk 44（仅 .ninja_log）变了 6 次且每次重传 22MB，chunk 4 仅目录 mtime 变化
# 也触发 8MB 重传。这里把它们从常规分卷拆成独立小卷：变化时只重传自己的
# 小卷，不会带着同目录下几十 MB 未变化的 .o/.a/jar/资源文件一起重传。
# 注意不要把所有易变文件合成一个卷：实测合并后约 9MB，任何一个小变化都会
# 重传整卷；按 2MB 原始大小上限拆开后单次只传 0.1~0.5MB 的小卷。
VOLATILE_PATTERNS = [
    "*/.ninja_log",
    ".gradle/caches/*/fileHashes/*",
    ".gradle/caches/*/file-changes/*",
    ".gradle/caches/*/javaCompile/*",
    ".gradle/caches/*/executionHistory/*",
    ".gradle/caches/*/checksums/*",
    "xime/.gradle/*/fileHashes/*",
    "xime/.gradle/*/file-changes/*",
    "xime/.gradle/*/executionHistory/*",
    "xime/.gradle/*/checksums/*",
    "xime/.gradle/buildOutputCleanup/*",
    ".gradle/caches/*/transforms/*/metadata.bin",
    ".gradle/caches/*/transforms/*/results.bin",
    ".gradle/caches/*/transforms/*/transformed/output.bin",
    ".gradle/caches/*/transforms/*/transformed/R_jar-snapshot.bin",
    "xime/app/build/generated/*",
    "xime/app/build/intermediates/cxx/*/*/logs/*/*",
    "xime/app/build/python/check_build_python.py",
    "xime/app/build/python/proguard-rules.pro",
    "xime/app/build/intermediates/android_res_source_set_path_map/*/*/file-map.txt",
    "xime/app/build/intermediates/local_only_symbol_list/*/*/R-def.txt",
    "xime/app/build/intermediates/runtime_symbol_list/*/*/R.txt",
    "xime/app/build/intermediates/stable_resource_ids_file/*/*/stableIds.txt",
    "xime/app/build/intermediates/compile_and_runtime_r_class_jar/*/*/R.jar",
    "xime/app/build/tmp/compileDebugJavaWithJavac/*",
]
RAW_HOST = "https://raw.githubusercontent.com"
CACHE_MARKER = ".xime_build_cache_restored"
# 缓存恢复时跳过了 CMake configure，但 Rime.cmake 会在 configure 时修补两份源码：
# liolib.c 的 Android 兼容补丁、syllabifier.cc 的简拼候选补丁。这里把它们打进
# 缓存，debug_build_secexp.sh 在 marker=1 时覆盖回源码树，保证源码与 .o 一致。
OVERRIDE_DIR = ".xime_cache_overrides"
OVERRIDE_FILES = [
    "app/src/main/jni/librime-lua-deps/lua5.4/liolib.c",
    "app/src/main/jni/librime/src/rime/algo/syllabifier.cc",
]

# ------------------------------------------------- 原生输入指纹（提交不同也能复用）
# 提交不同不等于原生代码变了：xime 的多数提交只动 Kotlin/资源。缓存里的 .o/.a
# 与 CMake 配置只有在原生输入变化时才必须重编，所以给“原生输入”算一个指纹：
# push 时写进清单，restore 时按当前 HEAD 重算，一致就仍然写 marker=1 复用。
#   覆盖范围：
#     * app/src/main/jni 下全部受版本控制的文件；librime / librime-lua /
#       librime-lua-deps / octagram / predict 的版本以子模块指针形式包含在内
#     * app/CMakeLists.txt 与 app/src/main/cpp（存在时）
#     * app/build.gradle.kts 里与原生构建相关的行（ndk / abi / cpp / cmake）
#     * debug_build_secexp.sh、scripts/*.sh、scripts/*.py 里出现的 40 位提交号
#       （librime 等源码在构建时才按提交号重新拉取，改号即原生代码变了）
NATIVE_TREE_PATHS = ["app/src/main/jni", "app/CMakeLists.txt", "app/src/main/cpp"]
NATIVE_GRADLE_FILE = "app/build.gradle.kts"
NATIVE_GRADLE_PATTERN = re.compile(
    r"ndk|abi|cpp|[Cc]make|CMAKE|externalNativeBuild|arguments"
)
NATIVE_PIN_GLOBS = ["debug_build_secexp.sh", "scripts/*.sh", "scripts/*.py"]
COMMIT_SHA_PATTERN = re.compile(r"(?<![0-9a-zA-Z])[0-9a-f]{40}(?![0-9a-zA-Z])")


def native_fingerprint(project: Path) -> dict:
    """算原生输入指纹；git 信息读不到时返回 {}（调用方按“不一致”保守处理）。

    工作区里原生源码有未提交修改时带上 DIRTY 标记，让别处的缓存不会误判复用。
    """
    tree = git_output(["ls-tree", "-r", "HEAD", "--", *NATIVE_TREE_PATHS], project)
    if not tree:
        return {}
    dirty = git_output(
        ["status", "--porcelain", "--untracked-files=no", "--", *NATIVE_TREE_PATHS],
        project,
    )
    gradle_lines = []
    gradle_path = project / NATIVE_GRADLE_FILE
    if gradle_path.is_file():
        text = gradle_path.read_text(encoding="utf-8", errors="replace")
        gradle_lines = [
            line.strip() for line in text.splitlines() if NATIVE_GRADLE_PATTERN.search(line)
        ]
    pins = set()
    for pattern in NATIVE_PIN_GLOBS:
        for path in sorted(project.glob(pattern)):
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
                pins.update(COMMIT_SHA_PATTERN.findall(text))
    payload = "\n".join([tree, "DIRTY" if dirty else "CLEAN", *gradle_lines, *sorted(pins)])
    return {
        "digest": hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        "git_files": len(tree.splitlines()),
        "pins": len(pins),
    }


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
        modules_dir = gradle_caches / "modules-2"
        if modules_dir.is_dir():
            # 依赖缓存（files-2.1 的 jar + metadata-* 描述符）：不收它，新机器就要
            # 重下 1GB 依赖并逐个 module 联网探测，实测能把依赖解析拖到 13 分钟
            items.append(str(modules_dir.relative_to(home)))
    if (project / OVERRIDE_DIR).is_dir():
        items.append(f"{name}/{OVERRIDE_DIR}")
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
        # 依赖缓存的进程锁同理
        ".gradle/caches/modules-2/*.lock",
    ]


# ---------------------------------------------------------------- 压缩与分卷

TOOLS_DIR = Path(__file__).resolve().parent.parent.parent / "tools"


def zstd_path():
    """优先用构建首页仓库自带的静态 zstd（tools/zstd），其次系统 PATH。

    新机器常常没有可用 apt 源，或者系统 zstd 依赖的 glibc 比镜像新，装不上/
    跑不起来；等到解包那一步才发现缺 zstd，就只能退化成全量编译。静态二进制
    随 build_xime_home 一起分发，不再依赖目标机器的包管理器。
    """
    candidates = [os.environ.get("XIME_ZSTD"), TOOLS_DIR / "zstd", TOOLS_DIR / "zstd.exe"]
    for candidate in candidates:
        if not candidate or not Path(candidate).is_file():
            continue
        path = Path(candidate)
        try:
            # git 克隆可能丢掉执行位（目标机器 core.fileMode=false 时）
            path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        except OSError:
            pass
        return str(path)
    return shutil.which("zstd")


def pick_codec():
    zstd = zstd_path()
    if zstd:
        return "zstd", [zstd, "-3", "-T0", "-q", "-c"], [zstd, "-d", "-q", "-c"]
    return "gzip", ["gzip", "-1", "-c"], ["gzip", "-d", "-c"]


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_excluded(rel: str, excludes) -> bool:
    return any(fnmatch.fnmatch(rel, pattern) for pattern in excludes)


def collect_entries(home: Path, items, excludes):
    """按稳定字典序返回待缓存条目（含目录/软链），排除规则与旧 tar --exclude 一致。"""
    entries = []
    for item in items:
        root = home / item
        if root.is_symlink() or root.is_file():
            if not _is_excluded(item, excludes):
                entries.append(item)
            continue
        if not root.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(root):
            rel_dir = os.path.relpath(dirpath, home).replace(os.sep, "/")
            dirnames.sort()
            filenames.sort()
            kept_dirs = []
            for name in dirnames:
                rel = f"{rel_dir}/{name}"
                if _is_excluded(rel, excludes):
                    continue
                if (Path(dirpath) / name).is_symlink():
                    entries.append(rel)
                else:
                    kept_dirs.append(name)
            dirnames[:] = kept_dirs
            in_override = OVERRIDE_DIR in rel_dir.split("/")
            if not in_override and not _is_excluded(rel_dir, excludes):
                entries.append(rel_dir)
            for name in filenames:
                rel = f"{rel_dir}/{name}"
                if not _is_excluded(rel, excludes):
                    entries.append(rel)
    entries.sort()
    return entries


def _is_volatile(rel: str) -> bool:
    return any(fnmatch.fnmatch(rel, pattern) for pattern in VOLATILE_PATTERNS)


def group_entries(home: Path, entries):
    """内容寻址分卷：路径哈希锚点 + 单卷原始大小软上限；易变小文件单独成卷。

    边界由条目路径哈希决定，增删文件不会移动其他文件所在分卷；软上限只负责
    切分超大卷，避免几十 KB 的小改动重传整卷。易变小文件（ninja 日志、
    Gradle 账本、生成的元数据等）单独走小卷，不会拖累同目录的大文件。
    """
    volatile = [rel for rel in entries if _is_volatile(rel)]
    normal = [rel for rel in entries if not _is_volatile(rel)]
    return (
        _group_stream(home, normal, CHUNK_TARGET_BYTES)
        + _group_stream(home, volatile, VOLATILE_TARGET_BYTES)
    )


def _group_stream(home: Path, entries, target_bytes: int):
    chunks = []
    current = []
    current_bytes = 0
    mask = (1 << CHUNK_HASH_BITS) - 1

    def flush():
        nonlocal current, current_bytes
        if current:
            chunks.append(current)
            current = []
            current_bytes = 0

    for rel in entries:
        size = 0
        try:
            st = (home / rel).lstat()
            if stat.S_ISREG(st.st_mode):
                size = st.st_size
        except OSError:
            pass
        if size >= LARGE_FILE_BYTES:
            flush()
            chunks.append([rel])
            continue
        if current and current_bytes + size > target_bytes:
            flush()
        current.append(rel)
        current_bytes += size
        digest = hashlib.sha256(rel.encode("utf-8")).digest()
        if int.from_bytes(digest[:4], "big") & mask == 0:
            flush()
    flush()
    return chunks


def make_chunk_archive(home: Path, chunk_entries, list_path: Path, out_path: Path, compress_cmd):
    """用 pax tar 流式打包一个分卷并压缩。

    目录/软链的 mtime 统一写成 0：目录 mtime 会随子项增删变化，但构建工具
    只看文件 mtime，把它固定下来可避免“只多了/少了文件就把整卷判为变化”。
    普通文件保留纳秒级 mtime（通过 pax mtime 记录），AGP configure 指纹和
    ninja deps 依赖这些时间戳判断是否需要重配/重编。
    """
    with open(out_path, "wb") as sink:
        zip_proc = subprocess.Popen(compress_cmd, stdin=subprocess.PIPE, stdout=sink)
        assert zip_proc.stdin is not None
        try:
            with tarfile.open(fileobj=zip_proc.stdin, mode="w|", format=tarfile.PAX_FORMAT) as tar:
                for rel in chunk_entries:
                    path = home / rel
                    try:
                        st = path.lstat()
                    except OSError:
                        continue
                    info = tarfile.TarInfo(rel)
                    info.uid = 0
                    info.gid = 0
                    info.uname = "root"
                    info.gname = "root"
                    info.mode = stat.S_IMODE(st.st_mode)
                    if stat.S_ISDIR(st.st_mode):
                        info.type = tarfile.DIRTYPE
                        info.size = 0
                        info.mtime = 0
                    elif stat.S_ISLNK(st.st_mode):
                        info.type = tarfile.SYMTYPE
                        info.linkname = os.readlink(path)
                        info.size = 0
                        info.mtime = 0
                    elif stat.S_ISREG(st.st_mode):
                        info.type = tarfile.REGTYPE
                        info.size = st.st_size
                        seconds, nanoseconds = divmod(st.st_mtime_ns, 1000000000)
                        info.mtime = seconds
                        if nanoseconds:
                            info.pax_headers = {"mtime": f"{seconds}.{nanoseconds:09d}"}
                        with open(path, "rb") as source:
                            tar.addfile(info, source)
                        continue
                    else:
                        continue
                    tar.addfile(info)
        finally:
            zip_proc.stdin.close()
            rc_zip = zip_proc.wait()
    if rc_zip != 0:
        raise RuntimeError(f"分卷打包失败 zip_rc={rc_zip}")


def chunk_compress_cmd(codec: str):
    if codec == "zstd":
        return [zstd_path() or "zstd", "-3", "-T1", "-q", "-c"]
    return ["gzip", "-1", "-c"]


def build_chunks(home: Path, chunk_groups, codec: str, work: Path, workers: int):
    payload_dir = work / "payload" / CACHE_DIR / CHUNK_DIR
    payload_dir.mkdir(parents=True, exist_ok=True)
    raw_dir = work / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    compress_cmd = chunk_compress_cmd(codec)

    def build_one(index: int):
        entries = chunk_groups[index]
        list_path = raw_dir / f"chunk-{index:04d}.list"
        tmp_path = raw_dir / f"chunk-{index:04d}.tar.zst"
        raw_bytes = 0
        for rel in entries:
            try:
                st = (home / rel).lstat()
                if stat.S_ISREG(st.st_mode):
                    raw_bytes += st.st_size
            except OSError:
                pass
        make_chunk_archive(home, entries, list_path, tmp_path, compress_cmd)
        digest = sha256_of(tmp_path)
        size = tmp_path.stat().st_size
        os.replace(tmp_path, payload_dir / f"{digest}.zst")
        list_path.unlink(missing_ok=True)
        return {
            "index": index,
            "name": f"{CHUNK_DIR}/{digest}.zst",
            "bytes": size,
            "sha256": digest,
            "raw_bytes": raw_bytes,
            "entries": len(entries),
        }

    results = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(build_one, index) for index in range(len(chunk_groups))]
        for future in futures:
            results.append(future.result())
    results.sort(key=lambda item: item["index"])
    return results


def git_mktree(seed: Path, lines) -> str:
    proc = subprocess.run(
        ["git", "-C", str(seed), "mktree", "--missing"],
        input="\n".join(lines) + "\n", text=True,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    if proc.returncode != 0:
        sys.stderr.write(proc.stderr or "")
        fail(f"git mktree 失败 rc={proc.returncode}")
    return proc.stdout.strip()


def stream_command(cmd):
    process = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    assert process.stdout is not None
    while True:
        data = process.stdout.read(4096)
        if not data:
            break
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    return process.wait()


# ---------------------------------------------------------------- push

def command_push(args):
    project = project_dir()
    home = project.parent
    host, owner, repo, token = resolve_remote(project, args.token)
    commit = git_output(["rev-parse", "HEAD"], project) or "unknown"
    branch = git_output(["rev-parse", "--abbrev-ref", "HEAD"], project) or "unknown"

    override_root = project / OVERRIDE_DIR
    shutil.rmtree(override_root, ignore_errors=True)
    for rel in OVERRIDE_FILES:
        src = project / rel
        if src.is_file():
            dst = override_root / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)

    items = collect_items(project)
    if not items:
        fail("没有可采集的缓存目录（先在同一路径完整构建一次）")
    log(f"采集 {len(items)} 项，构建根目录: {home}")

    codec, _, _ = pick_codec()
    work = Path(tempfile.mkdtemp(prefix="xime-cache-", dir=os.environ.get("TMPDIR", "/tmp")))
    try:
        log(f"[1/4] 扫描并打包分卷（{codec}，路径哈希锚点 + 大小上限 + 易变文件单独成卷）...")
        started = time.time()
        excludes = collect_excludes(project)
        entries = collect_entries(home, items, excludes)
        chunk_groups = group_entries(home, entries)
        workers = max(1, min(4, args.jobs))
        chunks = build_chunks(home, chunk_groups, codec, work, workers)
        shutil.rmtree(override_root, ignore_errors=True)
        total_bytes = sum(chunk["bytes"] for chunk in chunks)
        total_raw_bytes = sum(chunk["raw_bytes"] for chunk in chunks)
        log(
            f"      {len(entries)} 个条目 -> {len(chunks)} 个分卷，"
            f"{total_bytes / 1048576:.1f} MB（原始 {total_raw_bytes / 1048576:.0f} MB），"
            f"用时 {time.time() - started:.1f}s"
        )

        log("[2/4] 生成缓存清单...")
        native = native_fingerprint(project)
        if not list((project / "app" / ".cxx").glob("**/.ninja_log")):
            # 没有 .ninja_log，ninja 会认为每条命令都没跑过，对端会把原生全量重编；
            # 缓存看着正常但实际白存，必须显式告警
            log("警告: app/.cxx 下没有 .ninja_log，这份缓存的原生产物不会被复用")
        manifest = {
            "version": 2,
            "format": "chunked",
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "source_branch": branch,
            "source_commit": commit,
            "native": native,
            "build_home": str(home),
            "project": project.name,
            "codec": codec,
            "items": items,
            "chunks": chunks,
            "total_bytes": total_bytes,
            "total_raw_bytes": total_raw_bytes,
        }
        manifest_path = work / "payload" / CACHE_DIR / "manifest.json"
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
        if native:
            log(
                f"      原生输入指纹: {native['digest'][:12]}"
                f"（{native['git_files']} 个受控原生文件 / {native['pins']} 个固定提交号）"
            )
        else:
            log("      警告: 读不到 git 信息，原生输入指纹缺失；restore 只能按提交号判断复用。")

        log(f"[3/4] 提交到 {BRANCH} 分支（fast-forward，不 force push）...")
        seed = work / "repo"
        seed.mkdir()
        run(["git", "init", "-q", "-b", BRANCH, str(seed)])
        run(["git", "-C", str(seed), "config", "user.email", "cache@local"])
        run(["git", "-C", str(seed), "config", "user.name", "xime-cache"])
        remote_url = f"https://{host}/{owner}/{repo}"
        run(["git", "-C", str(seed), "remote", "add", "origin", remote_url])
        auth_config = f"http.extraHeader=Authorization: Basic {auth_header(token)}"
        fetch = subprocess.run(
            [
                "git", "-c", auth_config, "-C", str(seed),
                "fetch", "-q", "--depth=1", "--filter=blob:none",
                "origin", f"refs/heads/{BRANCH}",
            ],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        old_blobs = {}
        old_commit = ""
        if fetch.returncode == 0:
            old_commit = git_output(["rev-parse", "FETCH_HEAD"], seed)
            for line in git_output(["ls-tree", "-r", "FETCH_HEAD"], seed).splitlines():
                if "\t" not in line:
                    continue
                meta, path = line.split("\t", 1)
                fields = meta.split()
                if len(fields) >= 3 and fields[1] == "blob":
                    old_blobs[path] = fields[2]
            log(f"      远端已有 {BRANCH} 分支，将基于它增量提交")
        else:
            log(f"      远端没有可用的 {BRANCH} 分支，将创建首个提交")

        new_chunks = []
        reused_chunks = []
        chunk_tree_lines = []
        payload_cache = work / "payload" / CACHE_DIR
        for chunk in chunks:
            rel_path = f"{CACHE_DIR}/{chunk['name']}"
            blob_sha = old_blobs.get(rel_path)
            if blob_sha is None:
                new_chunks.append(chunk)
                chunk_file = payload_cache / chunk["name"]
                blob_sha = run(
                    ["git", "-C", str(seed), "hash-object", "-w", str(chunk_file)]
                ).stdout.strip()
            else:
                reused_chunks.append(chunk)
            basename = chunk["name"].split("/")[-1]
            chunk_tree_lines.append(f"100644 blob {blob_sha}\t{basename}")
        manifest_blob = run(
            ["git", "-C", str(seed), "hash-object", "-w", str(manifest_path)]
        ).stdout.strip()
        # 复用分卷的 blob 在远端存在但本地是 partial clone 缺失状态；mktree --missing
        # 允许直接引用它们，避免 write-tree/update-index 触发懒加载把整包缓存下载回来
        chunks_tree = git_mktree(seed, chunk_tree_lines)
        cache_tree = git_mktree(
            seed,
            [
                f"040000 tree {chunks_tree}\t{CHUNK_DIR}",
                f"100644 blob {manifest_blob}\tmanifest.json",
            ],
        )
        tree_sha = git_mktree(seed, [f"040000 tree {cache_tree}\t{CACHE_DIR}"])
        message = (
            f"build cache {manifest['created_at']} from {commit[:12]} "
            f"({codec}, {total_bytes / 1048576:.0f}MB, {len(chunks)} chunks)"
        )
        commit_cmd = ["git", "-C", str(seed), "commit-tree", tree_sha]
        if old_commit:
            commit_cmd += ["-p", old_commit]
        commit_cmd += ["-m", message]
        new_commit = run(commit_cmd).stdout.strip()
        run(["git", "-C", str(seed), "update-ref", f"refs/heads/{BRANCH}", new_commit])

        new_bytes = sum(c["bytes"] for c in new_chunks)
        reused_bytes = sum(c["bytes"] for c in reused_chunks)

        log(
            f"[4/4] 推送到 {owner}/{repo}:{BRANCH}：新增 {len(new_chunks)} 个分卷 / "
            f"{new_bytes / 1048576:.1f} MB，复用 {len(reused_chunks)} 个 / "
            f"{reused_bytes / 1048576:.1f} MB"
        )
        for chunk in new_chunks:
            log(
                f"      + cache/{chunk['name']}  {chunk['bytes'] / 1048576:.2f} MB  "
                f"条目 {chunk['entries']}  sha256={chunk['sha256'][:12]}"
            )
        if not new_chunks:
            log("      所有分卷都已存在于远端，本次只需推送清单更新")

        push_started = time.time()
        push_rc = stream_command(
            [
                "git", "-c", auth_config, "-C", str(seed),
                "push", "--progress", "origin", f"HEAD:refs/heads/{BRANCH}",
            ]
        )
        if push_rc != 0:
            fail(f"推送失败 rc={push_rc}（如远端分支被他人更新，请先拉取后重试）")
        seconds = time.time() - push_started
        log(f"完成：新增 {new_bytes / 1048576:.1f} MB，总缓存 {total_bytes / 1048576:.0f} MB，推送 {seconds:.1f}s")
        if new_bytes > 0 and seconds > 0:
            log(f"PUSH_SPEED_MBPS={new_bytes / seconds / 1048576:.2f}")
    finally:
        shutil.rmtree(work, ignore_errors=True)
        shutil.rmtree(override_root, ignore_errors=True)

# ---------------------------------------------------------------- restore

def http_get(url: str, token: str, timeout=120):
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"token {token}", "User-Agent": "xime-cache"},
    )
    return urllib.request.urlopen(request, timeout=timeout)


def download_manifest(owner, repo, token):
    """读取远端缓存清单。

    raw.githubusercontent.com 按分支路径缓存约 5 分钟，刚 push 完立即 restore
    会读到旧清单（旧 parts 格式/旧 source_commit）。这里先通过 GitHub API 取
    build_cache 最新提交 SHA，再按不可变 SHA 路径读取清单；API 不可用时再回退
    到 contents API 和分支 raw 路径。
    """
    api_headers = {
        "Authorization": f"token {token}",
        "User-Agent": "xime-cache",
        "Accept": "application/vnd.github+json",
    }
    raw_headers = {
        "Authorization": f"token {token}",
        "User-Agent": "xime-cache",
    }
    ref_url = f"https://api.github.com/repos/{owner}/{repo}/git/ref/heads/{BRANCH}"
    try:
        request = urllib.request.Request(ref_url, headers=api_headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            commit_sha = json.loads(response.read().decode("utf-8"))["object"]["sha"]
        manifest_url = f"{RAW_HOST}/{owner}/{repo}/{commit_sha}/{MANIFEST}"
        request = urllib.request.Request(manifest_url, headers=raw_headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            fail(f"远端没有 {BRANCH} 分支缓存（{owner}/{repo}），先在热态机器上执行 push")
    except Exception:
        pass

    contents_url = f"https://api.github.com/repos/{owner}/{repo}/contents/{MANIFEST}?ref={BRANCH}"
    try:
        headers = dict(raw_headers)
        headers["Accept"] = "application/vnd.github.raw"
        request = urllib.request.Request(contents_url, headers=headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            fail(f"远端没有 {BRANCH} 分支缓存（{owner}/{repo}），先在热态机器上执行 push")
    except Exception:
        pass

    url = f"{RAW_HOST}/{owner}/{repo}/{BRANCH}/{MANIFEST}"
    try:
        with http_get(url, token, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            fail(f"远端没有 {BRANCH} 分支缓存（{owner}/{repo}），先在热态机器上执行 push")
        fail(f"读取缓存清单失败: HTTP {exc.code}")
    except Exception as exc:
        fail(f"读取缓存清单失败: {exc}")


def download_part(owner, repo, token, part, target: Path):
    url = f"{RAW_HOST}/{owner}/{repo}/{BRANCH}/{CACHE_DIR}/{part['name']}"
    target.parent.mkdir(parents=True, exist_ok=True)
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


# ---------------------------------------------------------------- AGP 配置指纹

def _read_varint(buf, pos):
    value = 0
    shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return value, pos
        shift += 7


def _parse_proto(buf):
    fields = []
    pos = 0
    while pos < len(buf):
        key, pos = _read_varint(buf, pos)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, pos = _read_varint(buf, pos)
            fields.append((field, value))
        elif wire == 2:
            length, pos = _read_varint(buf, pos)
            fields.append((field, buf[pos:pos + length]))
            pos += length
        else:
            break
    return fields


def _fingerprint_path(msg):
    fields = _parse_proto(msg)
    if len(fields) != 1 or fields[0][0] != 1 or not isinstance(fields[0][1], bytes):
        return None
    value = fields[0][1]
    if value.startswith(b"/"):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    try:
        sub = _parse_proto(value)
        if sub and isinstance(sub[0][1], bytes) and sub[0][1].startswith(b"/"):
            return sub[0][1].decode("utf-8")
    except Exception:
        return None
    return None


def parse_configure_fingerprint(path: Path):
    """解析 AGP 的 configure_fingerprint.bin，返回 [(文件路径, size, mtime_ms), ...]。"""
    data = path.read_bytes()
    newline = data.find(bytes([10]))
    if newline < 0:
        return []
    pos = newline + 1
    messages = []
    while pos < len(data):
        length, pos = _read_varint(data, pos)
        messages.append(data[pos:pos + length])
        pos += length
    entries = []
    index = 0
    while index < len(messages):
        file_path = _fingerprint_path(messages[index])
        if file_path is None:
            index += 1
            continue
        fingerprint = None
        cursor = index + 1
        while cursor < min(len(messages), index + 5):
            fields = _parse_proto(messages[cursor])
            if [f for f, _ in fields] == [1, 2, 3, 4] and all(isinstance(v, int) for _, v in fields):
                fingerprint = {f: v for f, v in fields}
                break
            if _fingerprint_path(messages[cursor]) is not None:
                break
            cursor += 1
        if fingerprint is None:
            index += 1
            continue
        entries.append((file_path, fingerprint[3], fingerprint[4]))
        index = cursor + 1
    return entries


def apply_fingerprint_mtimes(home: Path):
    """按 configure_fingerprint.bin 还原文件 mtime，让 AGP 认为 CMake 配置未变化。

    snappy/librime 等原生源码在 restore 之后 clone，mtime 是当前时间，而指纹记录
    的是缓存构建时的时间；AGP 的 configureCMake 任务据此判定 LAST_MODIFIED_CHANGED，
    会清空 .cxx 配置目录并重新 cmake/ninja。按指纹记录的 size+mtime 还原
    （size 不一致说明源码确实变了，跳过让 AGP 重配）。只还原指纹列出的配置相关
    文件（CMakeLists.txt/.cmake 等），.cc/.h 和 .o/.so 等产物不在此列。
    """
    changed = 0
    skipped = 0
    cxx_root = home / "xime" / "app" / ".cxx"
    if not cxx_root.is_dir():
        return changed, skipped
    for fingerprint_file in sorted(cxx_root.rglob("configure_fingerprint.bin")):
        try:
            entries = parse_configure_fingerprint(fingerprint_file)
        except Exception:
            continue
        for file_path, size, mtime_ms in entries:
            path = Path(file_path)
            try:
                stat = path.stat()
            except OSError:
                continue
            if stat.st_size != size:
                skipped += 1
                continue
            nanoseconds = mtime_ms * 1000000
            try:
                os.utime(path, ns=(nanoseconds, nanoseconds))
                changed += 1
            except OSError:
                skipped += 1
    return changed, skipped


def command_restore(args):
    project = project_dir()
    home = project.parent
    host, owner, repo, token = resolve_remote(project, args.token)

    started = time.time()
    manifest = download_manifest(owner, repo, token)
    total = manifest.get("total_bytes", 0)
    chunks = manifest.get("chunks")
    parts = chunks if chunks is not None else (manifest.get("parts") or [])
    log(
        f"缓存清单: {manifest.get('created_at')} / {manifest.get('source_commit', '')[:12]} "
        f"/ {total / 1048576:.0f} MB / {len(parts)} 个分卷 / {manifest.get('codec')}"
    )
    if not parts:
        fail("缓存清单里没有分卷")

    work = Path(tempfile.mkdtemp(prefix="xime-restore-", dir=os.environ.get("TMPDIR", "/tmp")))
    try:
        log(f"[1/3] 并行下载 {len(parts)} 个分卷...")
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            futures = [
                pool.submit(download_part, owner, repo, token, part, work / part["name"])
                for part in parts
            ]
            for future in futures:
                future.result()
        download_seconds = time.time() - started
        log(f"      下载完成 {download_seconds:.1f}s（{total / download_seconds / 1048576:.1f} MB/s）")

        codec = manifest.get("codec", "gzip")
        zstd = zstd_path()
        if codec == "zstd" and not zstd:
            log("警告: 仓库 tools/zstd 与系统 PATH 都没有 zstd，尝试 apt 安装")
            run(["apt-get", "install", "-y", "zstd"], check=False)
            zstd = zstd_path()
        if codec == "zstd" and not zstd:
            fail("缺少 zstd，无法解包缓存：把静态 zstd 放到 build_xime_home/tools/zstd 即可")
        decompress = [zstd, "-d", "-q", "-c"] if codec == "zstd" else ["gzip", "-d", "-c"]
        log(f"[2/3] 解包到 {home} ...")
        unpack_started = time.time()
        if chunks is not None:
            # 每个分卷都是独立 tar，拼接解压后用 tar -i 连续解包
            chunk_paths = [str(work / part["name"]) for part in parts]
            decomp = subprocess.Popen(decompress + chunk_paths, stdout=subprocess.PIPE)
            untar = subprocess.Popen(
                ["tar", "-x", "-p", "-i", "--delay-directory-restore", "-C", str(home), "-f", "-"],
                stdin=decomp.stdout,
            )
            assert decomp.stdout is not None
            decomp.stdout.close()
            rc_untar = untar.wait()
            rc_decomp = decomp.wait()
            if rc_untar != 0 or rc_decomp != 0:
                fail(f"解包失败 rc_untar={rc_untar} rc_decomp={rc_decomp}")
        else:
            archive = work / "cache.tar"
            with open(archive, "wb") as sink:
                for part in parts:
                    with open(work / part["name"], "rb") as source:
                        shutil.copyfileobj(source, sink, 4 * 1024 * 1024)
                    (work / part["name"]).unlink()
            decomp = subprocess.Popen(decompress + [str(archive)], stdout=subprocess.PIPE)
            untar = subprocess.Popen(
                ["tar", "-x", "-p", "--delay-directory-restore", "-C", str(home), "-f", "-"],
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
        commit_match = bool(cached_commit and head_commit and cached_commit == head_commit)
        # 提交不同不等于原生代码变了：只有 app/src/main/jni（含 librime 等子模块
        # 指针）、CMake 配置、原生构建参数或脚本里固定拉取的提交号变了，才必须
        # 重编 .o/.a；否则继续复用缓存里的原生产物。
        native_match = False
        if cached_commit and head_commit and not commit_match:
            cached_native = manifest.get("native") or {}
            current_native = native_fingerprint(project)
            native_match = bool(
                cached_native.get("digest")
                and cached_native.get("digest") == current_native.get("digest")
            )
            if native_match:
                log(
                    f"      提交 {cached_commit[:12]} -> {head_commit[:12]} 未动原生代码"
                    f"（指纹 {current_native.get('digest', '')[:12]}，"
                    f"{current_native.get('git_files', 0)} 个受控原生文件），复用原生产物"
                )
            else:
                log(
                    f"      注意: 缓存来自提交 {cached_commit[:12]}，当前 HEAD 为 {head_commit[:12]}，"
                    "原生输入指纹不一致，相关任务会重新编译"
                )

        home_match = not old_home or str(home) == old_home
        # 写恢复标记（1=提交一致或原生输入指纹一致，且根目录未变，可复用原生产物；
        # 否则只复用其他产物）。
        # debug_build_secexp.sh 在 clone 完原生依赖源码后据此把源码 mtime 调旧，
        # 并按 configure_fingerprint.bin 还原配置相关文件 mtime；写失败只影响速度
        try:
            marker_value = "1" if (commit_match or native_match) and home_match else "0"
            (home / CACHE_MARKER).write_text(marker_value, encoding="utf-8")
        except OSError as exc:
            log(f"      警告: 写入缓存恢复标记失败（不影响构建）: {exc}")

        log(f"恢复完成，总用时 {time.time() - started:.1f}s")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def command_apply_mtimes(args):
    project = project_dir()
    home = project.parent
    changed, skipped = apply_fingerprint_mtimes(home)
    log(f"按 configure_fingerprint.bin 还原 {changed} 个文件 mtime（size 不匹配跳过 {skipped} 个）")


def command_status(args):
    project = project_dir()
    host, owner, repo, token = resolve_remote(project, args.token)
    manifest = download_manifest(owner, repo, token)
    log(json.dumps(manifest, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser(description="Xime 构建缓存搬运（build_cache 分支）")
    parser.add_argument("action", choices=["push", "restore", "status", "apply-mtimes"])
    parser.add_argument("--token", default=None, help="GitHub token；默认取 origin 里的 ghp_xxx 或环境变量 GHP")
    parser.add_argument("--jobs", type=int, default=16, help="restore 并行下载线程数（push 压缩并行数上限 4）")
    args = parser.parse_args()
    {
        "push": command_push,
        "restore": command_restore,
        "status": command_status,
        "apply-mtimes": command_apply_mtimes,
    }[args.action](args)


if __name__ == "__main__":
    main()
