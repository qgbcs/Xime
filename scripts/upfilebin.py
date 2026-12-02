#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 APK 匿名上传到 filebin.net，返回可直接下载的链接。

filebin 不允许 .apk 扩展名，脚本会自动以 "<原名>.zip" 上传（内容仍是 APK）。
用法:
    python3 scripts/upfilebin.py out/com.qgb.xime-*.apk
    python3 scripts/upfilebin.py out/xxx.apk --bin mybin --name xime.apk.zip
"""
import argparse
import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "https://filebin.net"
RETRIES = 3


def upload(url, data, timeout=600):
    last = None
    for i in range(RETRIES):
        req = urllib.request.Request(
            url,
            data=data,
            method="PUT",
            headers={
                "Content-Type": "application/octet-stream",
                "User-Agent": "upfilebin",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
                return resp.status, body
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            last = f"HTTP {e.code}: {body[:300]}"
            # 429/5xx 才重试，4xx 直接失败
            if e.code != 429 and e.code < 500:
                break
        except Exception as e:  # 网络抖动
            last = repr(e)
        if i + 1 < RETRIES:
            wait = 2 * (i + 1)
            print(f"[重试 {i + 1}/{RETRIES - 1}] {last}，{wait}s 后重试", flush=True)
            time.sleep(wait)
    raise SystemExit(f"上传失败: {last}")


def main():
    ap = argparse.ArgumentParser(description="匿名上传 APK 到 filebin.net")
    ap.add_argument("apk")
    ap.add_argument("--bin", default="ximeha" + time.strftime("%Y%m%d"),
                    help="filebin 仓库名，默认 ximehaYYYYMMDD")
    ap.add_argument("--name", default=None,
                    help="上传后的文件名；默认 <原文件名>.zip（filebin 拒绝 .apk）")
    args = ap.parse_args()

    apk = os.path.abspath(args.apk)
    if not os.path.isfile(apk):
        raise SystemExit(f"APK 不存在: {apk}")

    fname = args.name or os.path.basename(apk)
    if fname.lower().endswith(".apk"):
        fname += ".zip"

    with open(apk, "rb") as f:
        data = f.read()
    local_sha = hashlib.sha256(data).hexdigest()
    size = len(data)

    url = f"{BASE}/{args.bin}/{fname}"
    print(f"[1/2] 上传 {fname} ({size / 1048576:.2f} MB) 到 {args.bin} ...", flush=True)
    t0 = time.time()
    code, body = upload(url, data)
    dt = max(time.time() - t0, 1e-6)

    print(f"[2/2] 校验远端 sha256 ...", flush=True)
    try:
        info = json.loads(body)
        remote_sha = (info.get("file") or info).get("sha256")
    except Exception:
        remote_sha = None
    if remote_sha and remote_sha.lower() != local_sha:
        raise SystemExit(f"sha256 不一致: local={local_sha} remote={remote_sha}")

    print(f"HTTP={code}")
    print(f"SHA256={local_sha}")
    print(f"UPLOAD_SECONDS={dt:.1f}")
    print(f"UPLOAD_SPEED_MBPS={size / dt / 1048576:.2f}")
    print(f"URL={url}")
    print(f'下载: curl -L -o {os.path.basename(apk)} "{url}"')


if __name__ == "__main__":
    main()
