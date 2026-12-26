#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 rtc_call/ 的各模块按序拼回单文件 feature_rtc.py。

rtc_call/ 是**唯一编辑入口**：模块里为「包导入」新增的行都带 ``@pkg`` 标记，
组装时整行剔除，剩下的就是单文件原文。

dex.py 由 build_dex.py 生成（内含 Java 引擎的 base64 dex），也参与组装，
所以最终单文件自带可执行引擎，不需要额外丢 dex 文件。

用法
====
    python3 rtc_call/generate_single_file.py --check    # 只比对
    python3 rtc_call/generate_single_file.py -f         # 生成到 ../feature_rtc.py
    python3 rtc_call/generate_single_file.py --stdout   # 拼接到标准输出
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ORIG = HERE.parent / "feature_rtc.py"
DEFAULT_OUTPUT = ORIG
MARKER = "@pkg"

# 组装顺序 = 单文件书写顺序；调换会改变模块级语句的执行次序。
MODULES = (
    "base.py",        # 基础工具
    "dex.py",         # Java 引擎 dex（build_dex.py 生成）
    "bridge.py",      # Java 反射桥
    "discovery.py",   # UDP 广播发现
    "mqttlink.py",    # 复用进程内 MQTT 发 RPC（按 topic 直连）
    "call.py",        # 通话状态机
    "ui.py",          # 界面公共资源
    "page.py",        # 原生界面
    "api.py",         # 对外入口
)


def strip_package_lines(text: str) -> str:
    return "".join(line for line in text.splitlines(keepends=True) if MARKER not in line)


def assemble() -> bytes:
    chunks = []
    for name in MODULES:
        path = HERE / name
        if not path.is_file():
            raise SystemExit("缺少模块: %s" % path)
        chunks.append(strip_package_lines(path.read_text(encoding="utf-8")))
    data = "".join(chunks).encode("utf-8")
    ast.parse(data, filename="<assembled>")
    return data


def compare_with_orig(data: bytes) -> int:
    if not ORIG.is_file():
        print("[MISS] 单文件不存在: %s" % ORIG)
        return 20
    orig = ORIG.read_bytes()
    if orig == data:
        print("[OK] 与 %s 逐字节一致（%d bytes, sha256=%s）"
              % (ORIG.name, len(data), hashlib.sha256(data).hexdigest()))
        return 0
    same_ast = (ast.dump(ast.parse(orig, filename=str(ORIG)), include_attributes=False)
                == ast.dump(ast.parse(data, filename="<assembled>"), include_attributes=False))
    if same_ast:
        print("[AST] 与 %s 语法树一致，仅空白/注释不同" % ORIG.name)
        return 10
    print("[DIFF] 与 %s 不一致（%d vs %d bytes）" % (ORIG.name, len(orig), len(data)))
    return 20


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("-f", "--force", action="store_true",
                        help="覆盖目标文件（写到默认单文件时必须加）")
    parser.add_argument("-o", "--output", default=str(DEFAULT_OUTPUT))
    parser.add_argument("--check", action="store_true", help="只比对，不写入")
    parser.add_argument("--stdout", action="store_true", help="输出到标准输出")
    args = parser.parse_args()

    data = assemble()
    if args.stdout:
        sys.stdout.write(data.decode("utf-8"))
        return 0
    if args.check:
        return compare_with_orig(data)

    out = Path(args.output).resolve()
    if out == ORIG and not args.force:
        print("目标就是正式单文件 %s，确认覆盖请加 -f" % ORIG)
        return 2
    out.write_bytes(data)
    print("写入 %s（%d bytes, sha256=%s）"
          % (out, len(data), hashlib.sha256(data).hexdigest()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
