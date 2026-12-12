#!/usr/bin/env python3
"""APK ZIP 归一化重打包（可复现构建用）。

只做一件事：把 Gradle 产出的 debug APK 重写成字节稳定的包，供 apk_sign.py 签名。
  * 条目按文件名排序，时间戳统一成 1980-01-01
  * Chaquopy 的 assets/chaquopy/*.imy 内部同样归一：条目排序 + 固定时间戳
  * imy 内 timestamp-based .pyc 的 mtime 归零（hash-based 保留，改了会破坏校验）
  * imy 字节变了必须同步 assets/chaquopy/build.json 里的 sha1，否则运行期校验失败

不保证 4 字节对齐：对齐由 apk_sign.py --align（zipalign）负责，且必须在签名之前。
"""

import argparse
import hashlib
import io
import json
import struct
import sys
import zipfile
from pathlib import Path


FIXED_TIME = (1980, 1, 1, 0, 0, 0)
IMY_PREFIX = "assets/chaquopy/"
BUILD_JSON = "assets/chaquopy/build.json"
PYC_HEADER_SIZE = 16


def normalize_pyc(raw: bytes) -> bytes:
    """pyc 头归一：magic(4) + flags(4) + mtime(4) + source_size(4)。

    flags bit0=1 表示 hash-based pyc（尾部是源哈希），改写会破坏校验，保持原样；
    timestamp-based 只把 mtime 置 0，source_size 保留。
    """
    if len(raw) < PYC_HEADER_SIZE:
        return raw
    flags = struct.unpack("<I", raw[4:8])[0]
    if flags & 1:
        return raw
    return raw[:8] + b"\x00\x00\x00\x00" + raw[12:]


def repack_imy(raw: bytes) -> bytes:
    """imy 是标准 zip：条目排序 + 固定时间戳，内部 pyc 的 mtime 归零。"""
    with zipfile.ZipFile(io.BytesIO(raw)) as zin:
        members = sorted(zin.infolist(), key=lambda info: info.filename)
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zout:
            for info in members:
                data = zin.read(info.filename)
                if info.filename.endswith(".pyc"):
                    data = normalize_pyc(data)
                new_info = zipfile.ZipInfo(info.filename, FIXED_TIME)
                new_info.compress_type = info.compress_type
                new_info.create_system = 3
                new_info.external_attr = info.external_attr
                new_info.internal_attr = info.internal_attr
                new_info.extra = b""
                new_info.comment = b""
                zout.writestr(new_info, data)
        return buffer.getvalue()


def repack_apk(src: Path, dst: Path) -> None:
    with zipfile.ZipFile(src, "r") as zin:
        members = sorted(zin.infolist(), key=lambda info: info.filename)
        contents = {info.filename: zin.read(info.filename) for info in members}

    imy_names = [
        name for name in contents
        if name.startswith(IMY_PREFIX) and name.endswith(".imy")
    ]
    for name in imy_names:
        try:
            contents[name] = repack_imy(contents[name])
        except Exception as error:
            print(f"警告: 归一化 {name} 失败，保留原样: {error}", file=sys.stderr)

    if imy_names and BUILD_JSON in contents:
        try:
            metadata = json.loads(contents[BUILD_JSON].decode("utf-8"))
            assets_map = metadata.setdefault("assets", {})
            for name in imy_names:
                assets_map[Path(name).name] = hashlib.sha1(contents[name]).hexdigest()
            contents[BUILD_JSON] = json.dumps(metadata, indent=4).encode("utf-8")
        except Exception as error:
            print(f"警告: 同步 build.json 失败，保留原样: {error}", file=sys.stderr)

    with zipfile.ZipFile(
        dst, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zout:
        for info in members:
            new_info = zipfile.ZipInfo(info.filename)
            new_info.compress_type = info.compress_type
            new_info.date_time = FIXED_TIME
            new_info.extra = b""
            new_info.comment = b""
            new_info.create_system = 3
            new_info.external_attr = info.external_attr
            new_info.internal_attr = info.internal_attr
            zout.writestr(new_info, contents[info.filename])


def main() -> int:
    parser = argparse.ArgumentParser(description="归一化重打包 APK（可复现构建）")
    parser.add_argument("apk", type=Path, help="输入 APK")
    parser.add_argument("out", type=Path, help="输出 APK")
    args = parser.parse_args()
    if not args.apk.is_file():
        raise SystemExit(f"错误: 输入 APK 不存在: {args.apk}")
    repack_apk(args.apk, args.out)
    print(f"重打包完成: {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
