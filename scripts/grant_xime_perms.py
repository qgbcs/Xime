#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通过 adb 给 com.qgb.xime 补齐全部可授予的权限（免 root）。

覆盖内容：
1) 运行时权限：解析 dumpsys 里 granted=false 的条目，逐条 pm grant；
2) appops：使用情况访问、全文件访问、悬浮窗、安装未知应用、后台运行、唤醒锁；
3) 无障碍服务：合并写入 enabled_accessibility_services 并打开 accessibility_enabled；
4) Doze 电池优化白名单：dumpsys deviceidle whitelist +包名；
5) 复查：逐项打印 OK/FAIL，任一失败退出码为 1。

用法：
    python grant_xime_perms.py
    python grant_xime_perms.py --adb D:/test/platform-tools/adb.exe --serial SWTSAMZDZTLVFE4P
"""
import argparse
import os
import re
import shutil
import subprocess
import sys

PKG = "com.qgb.xime"
A11Y_COMPONENT = "com.qgb.xime/com.kingzcheung.xime.service.XimeAccessibilityService"

APP_OPS = (
    "GET_USAGE_STATS",            # 使用情况访问
    "MANAGE_EXTERNAL_STORAGE",    # 所有文件访问
    "SYSTEM_ALERT_WINDOW",        # 悬浮窗
    "REQUEST_INSTALL_PACKAGES",   # 安装未知来源应用
    "RUN_ANY_IN_BACKGROUND",      # 后台运行
    "RUN_IN_BACKGROUND",
    "WAKE_LOCK",
    "START_FOREGROUND",
)


def find_adb(explicit):
    if explicit:
        return explicit
    found = shutil.which("adb")
    if found:
        return found
    for guess in (r"D:/test/platform-tools/adb.exe", "/usr/bin/adb"):
        if os.path.isfile(guess):
            return guess
    raise SystemExit("未找到 adb，请用 --adb 指定路径")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--adb", default="")
    parser.add_argument("--serial", default="")
    parser.add_argument("--package", default=PKG)
    args = parser.parse_args()

    adb = find_adb(args.adb)
    base = [adb]
    if args.serial:
        base += ["-s", args.serial]
    pkg = args.package

    def run(*cmd):
        proc = subprocess.run(base + list(cmd), capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        return proc.returncode, (proc.stdout or "").strip(), (proc.stderr or "").strip()

    rc, out, err = run("devices")
    print("[*] adb devices:\n" + out)
    print("[*] adb =", adb)

    report = []

    # ---------- 1. 运行时权限 ----------
    rc, dump, err = run("shell", "dumpsys package " + pkg)
    if rc != 0:
        raise SystemExit("dumpsys package 失败: " + err)
    section = ""
    match = re.search(r"runtime permissions:(.*?)\n\s*User \d+:", dump, re.S)
    if match:
        section = match.group(1)
    denied = re.findall(r"(android\.permission\.[A-Z0-9_]+): granted=false", section)
    granted_count = section.count("granted=true")
    print("[*] 运行时权限：已授予 %d，未授予 %d" % (granted_count, len(denied)))
    for perm in denied:
        code, out, err = run("shell", "pm grant %s %s" % (pkg, perm))
        ok = code == 0 and not err
        print("    pm grant %-52s %s" % (perm, "OK" if ok else "SKIP " + err[:60]))
    report.append(("runtime_denied_zero_after_grant", None))  # 占位，稍后复查

    # ---------- 2. appops ----------
    for op in APP_OPS:
        run("shell", "appops set %s %s allow" % (pkg, op))

    # ---------- 3. 无障碍服务 ----------
    rc, current, err = run("shell", "settings get secure enabled_accessibility_services")
    current = "" if current in ("null", "") else current
    items = [item for item in current.split(":") if item]
    if A11Y_COMPONENT not in items:
        items.append(A11Y_COMPONENT)
    run("shell", "settings put secure enabled_accessibility_services '%s'" % ":".join(items))
    run("shell", "settings put secure accessibility_enabled 1")

    # ---------- 4. Doze 白名单 ----------
    run("shell", "dumpsys deviceidle whitelist +" + pkg)

    # ---------- 5. 复查 ----------
    print("\n===== 复查 =====")
    rc, dump, err = run("shell", "dumpsys package " + pkg)
    match = re.search(r"runtime permissions:(.*?)\n\s*User \d+:", dump, re.S)
    section = match.group(1) if match else ""
    denied_left = re.findall(r"(android\.permission\.[A-Z0-9_]+): granted=false", section)
    report[0] = ("runtime_denied_zero_after_grant", len(denied_left) == 0)

    for op in APP_OPS:
        rc, out, err = run("shell", "appops get %s %s" % (pkg, op))
        ok = "allow" in out and "default" not in out.split("allow")[0]
        report.append(("appops:" + op, ok))

    rc, a11y, err = run("shell", "settings get secure enabled_accessibility_services")
    rc2, a11y_on, _ = run("shell", "settings get secure accessibility_enabled")
    report.append(("accessibility_service_enabled", A11Y_COMPONENT in a11y))
    report.append(("accessibility_switch_on", a11y_on.strip() == "1"))

    rc, doze, err = run("shell", "dumpsys deviceidle whitelist")
    report.append(("doze_whitelist", ("system-excidle," + pkg) in doze or ("," + pkg) in doze))

    rc, owners, _ = run("shell", "dpm list-owners")
    report.append(("device_owner", "DeviceOwner" in owners))

    rc, ime, _ = run("shell", "settings get secure default_input_method")
    report.append(("default_ime", ime.strip().startswith(pkg)))

    failed = 0
    for name, ok in report:
        if ok is None:
            continue
        if not ok:
            failed += 1
        print("  [%s] %s" % ("OK  " if ok else "FAIL", name))

    print("\n结果：%d 项通过，%d 项失败" % (len(report) - failed, failed))
    if denied_left:
        print("  仍有未授予运行时权限：", ", ".join(denied_left))
    print("  提示：MIUI 自启动/后台弹出为 MIUIOP 私有开关，adb 无法写入，需在系统权限管理里手动放行。")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
