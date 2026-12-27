#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""编译 java/ 下的二维码扫描引擎（Camera2 + ZXing），把 classes.dex 以 base64 写进 qrscan_dex.py。

工具链（ecj / r8 / android.jar）复用 rtc_tools 分支，ZXing core 从 Maven 拉取。

例：
    python3 qrscan/build_dex.py
"""
import argparse
import base64
import os
import re
import shutil
import subprocess
import sys
from urllib.request import urlopen

ROOT = os.path.dirname(os.path.abspath(__file__))
JAVA_SRC = os.path.join(ROOT, "java")
PY_TARGET = os.path.join(ROOT, "qrscan_dex.py")
TOOLS = os.path.join(ROOT, "qr_tools")
DEFAULT_ECJ = os.path.join(TOOLS, "ecj-3.33.0.jar")
DEFAULT_R8 = os.path.join(TOOLS, "r8-8.7.18.jar")
DEFAULT_ANDROID_JAR = os.path.join(TOOLS, "android.jar")
DEFAULT_ZXING = os.path.join(TOOLS, "core-3.5.3.jar")

TOOL_REPO = "qgbcs/Xime"
TOOL_BRANCH = "rtc_tools"
TOOL_DIR = "plugins/python_feature/rtc_call/rtc_tools"
TOOL_MIRRORS = (
    "https://raw.githubusercontent.com/{repo}/{branch}/{path}",
    "https://ghfast.top/https://raw.githubusercontent.com/{repo}/{branch}/{path}",
)
ZXING_VERSION = "3.5.3"
ZXING_URLS = (
    "https://repo1.maven.org/maven2/com/google/zxing/core/%s/core-%s.jar" % (ZXING_VERSION, ZXING_VERSION),
    "https://maven.aliyun.com/repository/public/com/google/zxing/core/%s/core-%s.jar"
    % (ZXING_VERSION, ZXING_VERSION),
)


def fetch(path, urls):
    """本地缺文件时按 urls 顺序下载。"""
    name = os.path.basename(path)
    if os.path.isfile(path) and os.path.getsize(path) > 1024:
        return path
    os.makedirs(os.path.dirname(path), exist_ok=True)
    last = None
    for url in urls:
        tmp = path + ".part"
        try:
            print("拉取 %s <- %s" % (name, url.split("/")[2]))
            with urlopen(url, timeout=120) as resp, open(tmp, "wb") as out:
                shutil.copyfileobj(resp, out)
            if os.path.getsize(tmp) <= 1024:
                raise OSError("下载内容过小")
            os.replace(tmp, path)
            print("  ok %s (%.1f MB)" % (name, os.path.getsize(path) / 1048576.0))
            return path
        except Exception as error:
            last = error
            print("  失败：%s" % error)
            try:
                os.remove(tmp)
            except OSError:
                pass
    sys.exit("%s 下载失败（%s），可手动放到 %s" % (name, last, path))


def ensure_tool(path):
    name = os.path.basename(path)
    urls = [tpl.format(repo=TOOL_REPO, branch=TOOL_BRANCH, path=TOOL_DIR + "/" + name)
            for tpl in TOOL_MIRRORS]
    return fetch(path, urls)


def run(cmd):
    print("+ " + " ".join(cmd))
    subprocess.run(cmd, check=True)


def collect(root, suffix):
    out = []
    for base, _, files in os.walk(root):
        for name in files:
            if name.endswith(suffix):
                out.append(os.path.join(base, name))
    return sorted(out)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--ecj", default=os.environ.get("ECJ_JAR") or DEFAULT_ECJ)
    parser.add_argument("--r8", default=os.environ.get("R8_JAR") or DEFAULT_R8)
    parser.add_argument("--android-jar", default=os.environ.get("ANDROID_JAR") or DEFAULT_ANDROID_JAR)
    parser.add_argument("--zxing", default=os.environ.get("ZXING_JAR") or DEFAULT_ZXING)
    parser.add_argument("--java", default=os.environ.get("JAVA", "java"))
    parser.add_argument("--min-api", type=int, default=24)
    parser.add_argument("--out", default=os.path.join(ROOT, "build"))
    args = parser.parse_args()

    for path, default in ((args.ecj, DEFAULT_ECJ), (args.r8, DEFAULT_R8),
                          (args.android_jar, DEFAULT_ANDROID_JAR)):
        if path == default and not os.path.isfile(path):
            ensure_tool(path)
    if args.zxing == DEFAULT_ZXING and not os.path.isfile(args.zxing):
        fetch(args.zxing, ZXING_URLS)

    for label, path in (("--ecj", args.ecj), ("--r8", args.r8),
                        ("--android-jar", args.android_jar), ("--zxing", args.zxing)):
        if not path or not os.path.isfile(path):
            sys.exit("缺少 %s（或对应环境变量）" % label)

    classes = os.path.join(args.out, "classes")
    dex_dir = os.path.join(args.out, "dex")
    shutil.rmtree(classes, ignore_errors=True)
    shutil.rmtree(dex_dir, ignore_errors=True)
    os.makedirs(classes)
    os.makedirs(dex_dir)

    sources = collect(JAVA_SRC, ".java")
    if not sources:
        sys.exit("找不到 Java 源文件")
    run([args.java, "-jar", args.ecj, "-source", "1.8", "-target", "1.8",
         "-bootclasspath", args.android_jar, "-cp", args.zxing,
         "-nowarn", "-d", classes] + sources)

    # ZXing 也打进同一个 dex：宿主 APK 里没有 zxing，必须自带。
    run([args.java, "-cp", args.r8, "com.android.tools.r8.D8",
         "--min-api", str(args.min_api), "--lib", args.android_jar,
         "--output", dex_dir] + collect(classes, ".class") + [args.zxing])

    dex_path = os.path.join(dex_dir, "classes.dex")
    with open(dex_path, "rb") as handle:
        dex = handle.read()
    b64 = base64.b64encode(dex).decode()
    lines = [b64[i:i + 76] for i in range(0, len(b64), 76)]
    block = "".join('    "%s"\n' % line for line in lines)

    with open(PY_TARGET, encoding="utf-8") as handle:
        src = handle.read()
    new, count = re.subn(r"# DEX_B64_BEGIN\n.*?# DEX_B64_END",
                         "# DEX_B64_BEGIN\n_DEX_B64 = (\n" + block + ")# DEX_B64_END",
                         src, flags=re.S)
    if count != 1:
        sys.exit("qrscan_dex.py 里 DEX_B64 标记不唯一")
    with open(PY_TARGET, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(new)
    print("dex %d bytes, base64 %d chars -> %s" % (len(dex), len(b64), PY_TARGET))
    print("classes.dex: %s" % dex_path)


if __name__ == "__main__":
    main()
