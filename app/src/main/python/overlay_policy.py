# -*- coding: utf-8 -*-
"""site-packages 热更新覆盖的自动让位机制（默认生效，无需调用任何接口）。

判定规则：APK 每次安装/覆盖安装后，site-packages 顶层条目同时满足以下两点，
就视为上一个安装周期遗留的旧覆盖：
  1) 与 APK 内置 Python 模块同名（app.imy / requirements-*.imy 的顶层名）；
  2) 文件/目录 mtime 早于本次 APK 安装时间（PackageInfo.lastUpdateTime）。

处理方式：改名移到 site-packages/.overlay_old/ 保留备查，不再参与导入。

不会动的内容：
  - 不在 APK 内置清单里的第三方模块（如 pyDes.py），无论多旧都保留；
  - 安装后新写入的覆盖（mtime >= 安装时间），继续用于热更新；
  - 显式 keep() 保护的名字。

判定完全不看 versionCode：同一天多次改包安装也能正确区分。
所有异常只降级（不删任何东西），绝不阻塞应用启动。
"""
import io
import json
import os
import shutil
import tempfile
import time
import zipfile

POLICY_NAME = ".overlay_policy.json"
OLD_NAME = ".overlay_old"
OLD_KEEP = 20  # .overlay_old 里最多保留多少份历史覆盖
_CLOCK_SLACK_MS = 1000  # 允许 mtime 与安装时间有 1 秒内的误差


def _files_dir():
    """Android filesDir；非 Android 环境返回 None。"""
    try:
        from java import jclass
        app = jclass("com.chaquo.python.Python").getPlatform().getApplication()
        return str(app.getFilesDir().toString())
    except Exception:
        return None


def _site_packages(files_dir=None):
    base = files_dir
    if not base:
        try:
            import runtime_pip
            base = runtime_pip.FILES_DIR
        except Exception:
            base = None
    if not base:
        base = _files_dir()
    if not base:
        return None
    base = os.path.abspath(str(base))
    if os.path.basename(base) == "site-packages":
        return base
    return os.path.join(base, "site-packages")


def _app_context():
    from java import jclass
    return jclass("com.chaquo.python.Python").getPlatform().getApplication()


def current_identity():
    """当前 APK 身份。install_id=最新安装时间(ms)，每次重装都会变化。"""
    ident = {"available": False}
    try:
        ctx = _app_context()
        info = ctx.getPackageManager().getPackageInfo(ctx.getPackageName(), 0)
        try:
            version_code = int(info.getLongVersionCode())
        except Exception:
            version_code = int(info.versionCode)
        ident.update({
            "available": True,
            "package": str(ctx.getPackageName()),
            "version_code": version_code,  # 仅展示，不参与判定
            "install_id": int(info.lastUpdateTime),
        })
    except Exception as exc:
        ident["error"] = "%s: %s" % (type(exc).__name__, exc)
    return ident


def _apk_path():
    ctx = _app_context()
    try:
        return str(ctx.getPackageCodePath())
    except Exception:
        return str(ctx.getApplicationInfo().sourceDir)


def _top_level(name):
    head = name.split("/", 1)[0]
    if not head or head.startswith("."):
        return None
    if head.endswith(".py") or head.endswith(".pyc"):
        head = head.rsplit(".", 1)[0]
    return head


def _module_name(name):
    """site-packages 顶层条目名 -> 模块名（去掉 .py / .pyc）。"""
    for suffix in (".pyc", ".py"):
        if name.endswith(suffix):
            return name[:-len(suffix)]
    return name


def apk_builtin_names():
    """APK 内置 Python 顶层模块名集合（扫描 app.imy 与 requirements-*.imy）。"""
    names = set()
    apk = _apk_path()
    with zipfile.ZipFile(apk) as outer:
        for entry in outer.namelist():
            if not entry.startswith("assets/chaquopy/"):
                continue
            if not entry.endswith(".imy"):
                continue
            if "stdlib" in entry or "bootstrap" in entry:
                continue
            with zipfile.ZipFile(io.BytesIO(outer.read(entry))) as inner:
                for member in inner.namelist():
                    top = _top_level(member)
                    if top:
                        names.add(top.lower())
    return names


def _policy_path(sp):
    return os.path.join(sp, POLICY_NAME)


def _load_keep(sp):
    """读取显式保护名单；文件缺失/损坏时返回空集合（不影响自动规则）。"""
    try:
        with open(_policy_path(sp), "r", encoding="utf-8") as f:
            doc = json.load(f)
        keep = doc.get("keep") if isinstance(doc, dict) else None
        if isinstance(keep, list):
            return {str(x) for x in keep}
    except Exception:
        pass
    return set()


def _save_keep(sp, keep):
    fd, tmp = tempfile.mkstemp(
        prefix=".overlay_policy.", suffix=".tmp", dir=sp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"version": 2, "keep": sorted(keep)}, f,
                      ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, _policy_path(sp))
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def keep(names, files_dir=None):
    """显式保护：这些覆盖永不自动移走（names 可传字符串/列表）。"""
    try:
        sp = _site_packages(files_dir)
        if not sp or not os.path.isdir(sp):
            return {"ok": False, "error": "site-packages 不存在: %r" % (sp,)}
        if isinstance(names, str):
            names = [n for n in names.replace(",", " ").split() if n]
        if not names:
            return {"ok": False, "error": "names 不能为空"}
        keep_set = _load_keep(sp)
        for name in names:
            keep_set.add(str(name).strip().strip("/\\"))
        _save_keep(sp, keep_set)
        return {"ok": True, "keep": sorted(keep_set), "policy": _policy_path(sp)}
    except Exception as exc:
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def unkeep(names=None, files_dir=None):
    """取消保护；names 为空时清空整份保护名单。"""
    try:
        sp = _site_packages(files_dir)
        if not sp or not os.path.isdir(sp):
            return {"ok": False, "error": "site-packages 不存在: %r" % (sp,)}
        keep_set = _load_keep(sp)
        if isinstance(names, str):
            names = [n for n in names.replace(",", " ").split() if n]
        if not names:
            removed, keep_set = sorted(keep_set), set()
        else:
            removed = [str(n).strip().strip("/\\") for n in names]
            keep_set -= set(removed)
        _save_keep(sp, keep_set)
        return {"ok": True, "removed": removed, "keep": sorted(keep_set)}
    except Exception as exc:
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def _trim_old(old_dir):
    """.overlay_old 只保留最近 OLD_KEEP 份，避免长期累积。"""
    try:
        items = []
        for name in os.listdir(old_dir):
            path = os.path.join(old_dir, name)
            try:
                items.append((os.path.getmtime(path), path))
            except OSError:
                pass
        items.sort()
        for _mtime, path in items[:-OLD_KEEP]:
            if os.path.isdir(path) and not os.path.islink(path):
                shutil.rmtree(path, ignore_errors=True)
            else:
                try:
                    os.remove(path)
                except OSError:
                    pass
    except Exception:
        pass


def _move_to_old(sp, name):
    """改名移入 .overlay_old/，返回目标路径；失败返回 None。"""
    src = os.path.join(sp, name)
    if not os.path.lexists(src):
        return None
    old_dir = os.path.join(sp, OLD_NAME)
    os.makedirs(old_dir, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    dst = os.path.join(old_dir, "%s.%s" % (name, stamp))
    seq = 1
    while os.path.lexists(dst):
        seq += 1
        dst = os.path.join(old_dir, "%s.%s.%d" % (name, stamp, seq))
    os.replace(src, dst)
    _trim_old(old_dir)
    return dst


def prune(files_dir=None, identity=None, builtin=None):
    """启动时自动让位。返回 {ok, moved, kept, failed, identity, builtin_count}。"""
    result = {"ok": False, "moved": [], "kept": [], "failed": []}
    try:
        sp = _site_packages(files_dir)
        if not sp or not os.path.isdir(sp):
            result.update({"ok": True, "skipped": "site-packages 不存在"})
            return result
        ident = identity if isinstance(identity, dict) else current_identity()
        result["identity"] = ident
        if not ident.get("available"):
            result.update({"ok": True, "skipped": "APK 身份不可用"})
            return result
        if builtin is None:
            try:
                builtin = apk_builtin_names()
            except Exception as exc:
                result.update({"ok": True,
                               "skipped": "APK 内置清单不可读: %s" % exc})
                return result
        builtin = {str(x).lower() for x in builtin}
        result["builtin_count"] = len(builtin)
        keep_set = _load_keep(sp)
        install_ms = int(ident.get("install_id") or 0)
        for name in sorted(os.listdir(sp)):
            if name.startswith(".") or name == "__pycache__":
                continue
            module = _module_name(name)
            if module.lower() not in builtin:
                result["kept"].append(name)  # 第三方独有模块，永不自动移走
                continue
            if name in keep_set or module in keep_set:
                result["kept"].append(name)
                continue
            path = os.path.join(sp, name)
            try:
                mtime_ms = int(os.path.getmtime(path) * 1000)
            except OSError:
                continue
            if mtime_ms >= install_ms - _CLOCK_SLACK_MS:
                result["kept"].append(name)  # 安装后新写入的覆盖，保留
                continue
            try:
                dst = _move_to_old(sp, name)
            except Exception as exc:
                result["failed"].append({"name": name, "error": str(exc)})
                continue
            if dst:
                result["moved"].append({"name": name, "to": dst})
            else:
                result["failed"].append({"name": name, "error": "rename failed"})
        result["ok"] = not result["failed"]
    except Exception as exc:
        result.update({"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)})
    return result


def status(files_dir=None):
    """查看当前 APK 身份、自动判定所需信息与现存覆盖。"""
    try:
        sp = _site_packages(files_dir)
        out = {"ok": True, "site_packages": sp,
               "exists": bool(sp and os.path.isdir(sp)),
               "identity": current_identity()}
        if not out["exists"]:
            return out
        out["policy"] = _policy_path(sp)
        out["keep"] = sorted(_load_keep(sp))
        try:
            out["builtin_count"] = len(apk_builtin_names())
        except Exception as exc:
            out["builtin_error"] = "%s: %s" % (type(exc).__name__, exc)
        out["present"] = sorted(
            n for n in os.listdir(sp)
            if not n.startswith(".") and n != "__pycache__")
        old_dir = os.path.join(sp, OLD_NAME)
        out["old"] = sorted(os.listdir(old_dir)) if os.path.isdir(old_dir) else []
        return out
    except Exception as exc:
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}
