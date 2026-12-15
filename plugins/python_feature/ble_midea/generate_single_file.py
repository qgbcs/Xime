#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 ble_midea/ 包的各个模块按序拼回单文件 feature_midea.py。

ble_midea/ 是**唯一编辑入口**：包里的源码就是线上单文件的原文，模块内部所有
为「包导入」而加的行（模块头注释、跨模块 import、函数内延迟 import）都带
``@pkg`` 标记；组装时把这些行剔除，剩下的就是与拆分前逐字节相同的单文件。

因此默认输出即正式单文件 ``plugins/python_feature/feature_midea.py``；目标是
它时必须加 ``--force`` 确认。

用法
====
    python3 ble_midea/generate_single_file.py --check    # 只比对：与 ../feature_midea.py
    python3 ble_midea/generate_single_file.py -f         # 生成：覆盖 ../feature_midea.py
    python3 ble_midea/generate_single_file.py -o 路径 -f # 生成：写到指定文件
    python3 ble_midea/generate_single_file.py --stdout   # 拼接到标准输出
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ORIG = HERE.parent / "feature_midea.py"
DEFAULT_OUTPUT = ORIG
MARKER = "@pkg"

# 组装顺序 = 原单文件里的书写顺序；调整顺序会改变模块级语句的执行次序。
MODULES = (
    "base.py",        # 基础工具
    "aes.py",         # AES-128
    "ccm.py",         # AES-128-CCM
    "kdf.py",         # HKDF + P-256 ECDH
    "frames.py",      # 三层帧 + 握手
    "ac.py",          # 空调业务帧
    "bridge.py",      # Java 桥
    "link.py",        # BleLink
    "engine.py",      # 协议引擎
    "ui.py",          # 界面公共资源
    "page.py",        # 原生界面
    "auto.py",        # 自动连接
    "api.py",         # 对外入口
)


def strip_package_lines(text: str) -> str:
    """剔除所有为包结构而新增、带 @pkg 标记的行。"""
    return "".join(line for line in text.splitlines(keepends=True) if MARKER not in line)


def assemble() -> bytes:
    chunks = []
    for name in MODULES:
        path = HERE / name
        if not path.is_file():
            raise SystemExit("缺少模块: %s" % path)
        chunks.append(strip_package_lines(path.read_text(encoding="utf-8")))
    data = "".join(chunks).encode("utf-8")
    ast.parse(data, filename="<assembled>")   # 输出必须是合法 Python 源码
    return data


def compare_with_orig(data: bytes) -> int:
    """与磁盘上的单文件比对：字节一致 -> 0；仅 AST 一致 -> 10；语义漂移 -> 20。"""
    if not ORIG.is_file():
        print("[MISS] 单文件不存在，无法比对: %s" % ORIG)
        return 20
    orig = ORIG.read_bytes()
    if orig == data:
        print("[OK] 与 %s 逐字节一致（%d bytes, sha256=%s）"
              % (ORIG.name, len(data), hashlib.sha256(data).hexdigest()))
        return 0
    same_ast = (ast.dump(ast.parse(orig, filename=str(ORIG)), include_attributes=False)
                == ast.dump(ast.parse(data, filename="<assembled>"), include_attributes=False))
    print("[%s] 字节不同（原 %d B / 生成 %d B）；AST %s"
          % ("WARN" if same_ast else "FAIL", len(orig), len(data),
             "一致（语义相同，仅注释/空白漂移）" if same_ast else "不同（语义已漂移！）"))
    return 10 if same_ast else 20


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把 ble_midea/ 各模块按序拼回单文件（剔除 @pkg 标记行）。")
    parser.add_argument("-o", "--output", type=Path, default=DEFAULT_OUTPUT,
                        help="输出路径（默认: %(default)s）")
    parser.add_argument("-f", "--force", action="store_true",
                        help="允许覆盖已存在的输出文件")
    parser.add_argument("--check", action="store_true",
                        help="不写文件：只与磁盘上的 feature_midea.py 比对（字节 + AST）")
    parser.add_argument("--stdout", action="store_true",
                        help="拼接到标准输出（不比对、不写文件）")
    args = parser.parse_args(argv)

    data = assemble()
    if args.stdout:
        sys.stdout.buffer.write(data)
        return 0
    if args.check:
        return compare_with_orig(data)

    output = args.output.expanduser().resolve()
    if output == ORIG.resolve() and not args.force:
        print("[REFUSED] 目标是正式单文件 %s；确认写回请加 --force" % output)
        return 2
    if output.exists() and not args.force:
        print("[SKIP] 输出已存在，如确认覆盖请加 --force: %s" % output)
        return 2
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(data)
    print("Generated: %s (%d bytes)" % (output, len(data)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
