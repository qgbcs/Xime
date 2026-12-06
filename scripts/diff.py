#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
二进制文件差异对比：输出差异偏移、hex 字节、差异区域上下文 hex dump。

用法:
    diff.py <file_a> <file_b>
    diff.py <file_a>              # 自动从 out/*.apk 找唯一 apk 作为 file_b

示例:
    python3 scripts/diff.py /tmp/3.apk
    python3 scripts/diff.py /tmp/3.apk out/com.qgb.xime-xxx.apk
"""
import os
import sys
from pathlib import Path

CHUNK = 1 << 20          # 1 MiB 分块读取
CTX = 16                 # 差异点前后各显示的字节数
MAX_DIFFS = 2000         # 最多记录多少差异字节
MAX_REGIONS = 50         # 最多输出多少个差异区域
HEX_COLS = 16            # hex dump 每行字节数


def find_out_dir():
    """找 out 目录：优先 cwd/out，其次脚本所在项目根的 out。"""
    cands = []
    cwd_out = Path.cwd() / "out"
    if cwd_out.is_dir():
        cands.append(cwd_out)
    try:
        script_out = Path(__file__).resolve().parent.parent / "out"
        if script_out.is_dir() and script_out not in cands:
            cands.append(script_out)
    except NameError:
        pass
    return cands


def resolve_second_file(first):
    """只给一个参数时，从 out/*.apk 里找唯一的 apk 作为第二个文件。"""
    for out_dir in find_out_dir():
        apks = sorted(p for p in out_dir.glob("*.apk") if p.is_file())
        if len(apks) == 1:
            return apks[0]
        if len(apks) > 1:
            print(f"错误: {out_dir} 下有多个 apk，无法自动选择：", file=sys.stderr)
            for p in apks:
                print(f"  {p}", file=sys.stderr)
            print("请显式指定第二个参数。", file=sys.stderr)
            sys.exit(2)
    print(f"错误: 只给了一个文件 {first}，但没有找到唯一的 out/*.apk 作为对比。",
          file=sys.stderr)
    print("请显式指定第二个参数。", file=sys.stderr)
    sys.exit(2)


def fmt_byte(b):
    if 32 <= b < 127:
        return f"{b:02x} '{chr(b)}'"
    return f"{b:02x}"


def scan_diffs(fa, fb):
    """流式扫描，返回 (diffs, truncated, size_a, size_b, eof_note)。"""
    size_a = os.path.getsize(fa)
    size_b = os.path.getsize(fb)
    diffs = []
    truncated = False
    eof_note = None

    with open(fa, "rb") as f1, open(fb, "rb") as f2:
        off = 0
        while True:
            ba = f1.read(CHUNK)
            bb = f2.read(CHUNK)
            if not ba and not bb:
                break

            n = min(len(ba), len(bb))
            # 整块相同则快速跳过
            if n > 0 and ba[:n] != bb[:n]:
                for i in range(n):
                    if ba[i] != bb[i]:
                        diffs.append((off + i, ba[i], bb[i]))
                        if len(diffs) >= MAX_DIFFS:
                            truncated = True
                            break

            if truncated:
                break

            if len(ba) != len(bb):
                common_end = off + n
                eof_note = (common_end, size_a, size_b)
                break

            off += n

    return diffs, truncated, size_a, size_b, eof_note


def merge_regions(diffs, ctx):
    """把相邻差异合并成区域，返回 [[start, end, [(off, va, vb), ...]], ...]。"""
    regions = []
    for off, va, vb in diffs:
        start = max(0, off - ctx)
        end = off + 1 + ctx
        if regions and start <= regions[-1][1]:
            regions[-1][1] = max(regions[-1][1], end)
            regions[-1][2].append((off, va, vb))
        else:
            regions.append([start, end, [(off, va, vb)]])
    return regions


def read_region(path, start, end):
    with open(path, "rb") as f:
        f.seek(start)
        return f.read(end - start)


def hex_dump(data, base_off):
    """输出 xxd 风格 hex dump，每行 16 字节，前 8 字节后分组。"""
    if not data:
        return
    for row_start in range(0, len(data), HEX_COLS):
        chunk = data[row_start:row_start + HEX_COLS]
        addr = base_off + row_start
        if len(chunk) > 8:
            left = ' '.join(f"{b:02x}" for b in chunk[:8])
            right = ' '.join(f"{b:02x}" for b in chunk[8:])
            hex_part = f"{left}  {right}"
        else:
            hex_part = ' '.join(f"{b:02x}" for b in chunk)
        ascii_part = ''.join(chr(b) if 32 <= b < 127 else '.' for b in chunk)
        print(f"  {addr:08x}  {hex_part:<49}  |{ascii_part}|")


def main():
    args = sys.argv[1:]
    if len(args) == 0:
        print(__doc__, file=sys.stderr)
        sys.exit(1)
    if len(args) == 1:
        fa = args[0]
        fb = resolve_second_file(fa)
    elif len(args) == 2:
        fa, fb = args
    else:
        print("错误: 参数过多。", file=sys.stderr)
        print(__doc__, file=sys.stderr)
        sys.exit(1)

    if not os.path.isfile(fa):
        print(f"错误: 文件不存在: {fa}", file=sys.stderr)
        sys.exit(1)
    if not os.path.isfile(fb):
        print(f"错误: 文件不存在: {fb}", file=sys.stderr)
        sys.exit(1)

    size_a = os.path.getsize(fa)
    size_b = os.path.getsize(fb)
    print(f"A: {fa} ({size_a} bytes)")
    print(f"B: {fb} ({size_b} bytes)")

    diffs, truncated, sa, sb, eof_note = scan_diffs(fa, fb)

    if not diffs and eof_note is None:
        print("文件完全相同。")
        return

    print(f"差异字节数: {len(diffs)}{'（已截断）' if truncated else ''}")

    if eof_note is not None:
        common_end, size_a, size_b = eof_note
        extra_a = max(0, size_a - common_end)
        extra_b = max(0, size_b - common_end)
        print(f"文件长度不同: 公共部分结束于 0x{common_end:08x}，"
              f"A 多 {extra_a} 字节，B 多 {extra_b} 字节")

    regions = merge_regions(diffs, CTX)
    if len(regions) > MAX_REGIONS:
        print(f"差异区域过多（{len(regions)}），只显示前 {MAX_REGIONS} 个。")
        regions = regions[:MAX_REGIONS]

    for idx, (start, end, rdiffs) in enumerate(regions, 1):
        print()
        print(f"=== 区域 {idx}: 0x{start:08x} - 0x{end:08x} ({end - start} bytes) ===")
        print("差异:")
        for off, va, vb in rdiffs:
            print(f"  0x{off:08x}  A={fmt_byte(va)}  B={fmt_byte(vb)}")

        print(f"A ({fa}):")
        hex_dump(read_region(fa, start, end), start)
        print(f"B ({fb}):")
        hex_dump(read_region(fb, start, end), start)

    if truncated:
        print()
        print(f"提示: 差异数达到 {MAX_DIFFS} 上限，已停止扫描，实际差异可能更多。")


if __name__ == "__main__":
    main()
