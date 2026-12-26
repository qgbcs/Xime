#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""编译 java/ 下的实时音视频引擎，把 classes.dex 以 base64 写进 dex.py。

环境变量（或同名参数）：
    ECJ_JAR       Eclipse 编译器
    R8_JAR        r8.jar（内含 d8）
    ANDROID_JAR   Android SDK platforms/*/android.jar
    JAVA          java 可执行文件，默认 PATH 里的 java

例：
    python3 rtc_call/build_dex.py \
        --ecj ~/build_xime_home/rtc_tools/ecj-3.33.0.jar \
        --r8 ~/build_xime_home/rtc_tools/r8-8.7.18.jar \
        --android-jar ~/build_xime_home/rtc_tools/android.jar
"""
import argparse
import base64
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
JAVA_SRC = os.path.join(ROOT, "java")
PY_TARGET = os.path.join(ROOT, "dex.py")
# 编译器/工具链跟插件放一起（不在 PATH 里也不用改参数）
TOOLS = os.path.join(ROOT, "rtc_tools")
DEFAULT_ECJ = os.path.join(TOOLS, "ecj-3.33.0.jar")
DEFAULT_R8 = os.path.join(TOOLS, "r8-8.7.18.jar")
DEFAULT_ANDROID_JAR = os.path.join(TOOLS, "android.jar")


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
    parser.add_argument("--android-jar",
                        default=os.environ.get("ANDROID_JAR") or DEFAULT_ANDROID_JAR)
    parser.add_argument("--java", default=os.environ.get("JAVA", "java"))
    parser.add_argument("--min-api", type=int, default=24)
    parser.add_argument("--out", default=os.path.join(ROOT, "build"))
    args = parser.parse_args()

    for label, path in (("--ecj", args.ecj), ("--r8", args.r8),
                        ("--android-jar", args.android_jar)):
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
         "-bootclasspath", args.android_jar, "-nowarn", "-d", classes] + sources)

    run([args.java, "-cp", args.r8, "com.android.tools.r8.D8",
         "--min-api", str(args.min_api), "--lib", args.android_jar,
         "--output", dex_dir] + collect(classes, ".class"))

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
        sys.exit("dex.py 里 DEX_B64 标记不唯一")
    with open(PY_TARGET, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(new)
    print("dex %d bytes, base64 %d chars -> %s" % (len(dex), len(b64), PY_TARGET))
    print("classes.dex: %s" % dex_path)


if __name__ == "__main__":
    main()
