"""设备管理员 / 设备所有者 RPC 封装（可热更新）。

前置条件：
    adb shell dpm set-device-owner <包名>/.admin.XimeAdminReceiver

未执行上面这条命令时，本模块的所有写操作都只返回
``{"ok": false, "authorized": false}``，不触碰系统状态，也不改变 APK
安装/升级/卸载行为。

调用方式（RPC 的 code 里）：

    import feature_admin
    print(feature_admin.status())
    print(feature_admin.disable("com.example.app"))
    print(feature_admin.enable("com.example.app"))
    print(feature_admin.grant("com.example.app", "android.permission.CAMERA"))
    print(feature_admin.call("setStatusBarDisabled", True, types=["bool"]))

所有公开函数默认返回 JSON 字符串，传 ``return_json=False``（或 ``j=False``）
返回 Python dict。
"""

import json

BRIDGE_CLASS = "com.kingzcheung.xime.util.AdminBridge"

# setPermissionGrantState 的取值
PERMISSION_DEFAULT = 0
PERMISSION_GRANTED = 1
PERMISSION_DENIED = 2

# setPermissionPolicy 的取值
POLICY_PROMPT = 0
POLICY_AUTO_GRANT = 1
POLICY_AUTO_DENY = 2

_RETURN_KEYS = ("return_json", "json", "j")

_NOT_AUTH_OWNER = "未获得设备所有者授权（需 adb 执行 dpm set-device-owner <包名>/.admin.XimeAdminReceiver）"
_NOT_AUTH_ADMIN = "未激活设备管理员（需 adb 执行 dpm set-device-owner 或 dpm set-active-admin）"

_bridge_class = None


def _bridge():
    global _bridge_class
    if _bridge_class is None:
        from java import jclass

        _bridge_class = jclass(BRIDGE_CLASS)
    return _bridge_class


def _dpm():
    return _bridge().dpm()


def _admin():
    return _bridge().admin()


def _pkg():
    return str(_bridge().packageName())


def _out(payload, return_json=True):
    return json.dumps(payload, ensure_ascii=False) if return_json else payload


def _rj(return_json, kw):
    value = return_json
    if kw:
        for key in _RETURN_KEYS[1:]:
            if key in kw:
                value = kw.pop(key)
                break
        if kw:
            raise TypeError("unexpected keyword argument(s): " + ", ".join(sorted(kw)))
    return bool(value)


def _fmt(exc):
    return "%s: %s" % (type(exc).__name__, exc)


def _is_owner(dpm):
    return bool(dpm.isDeviceOwnerApp(_pkg()))


def _is_admin(dpm):
    return bool(dpm.isAdminActive(_admin()))


def _run(op, need, fn, return_json, **extra):
    """统一入口：need = "owner" / "admin" / None；未授权时零副作用。"""
    try:
        dpm = _dpm()
        if need == "owner" and not _is_owner(dpm):
            return _out({"ok": False, "op": op, "authorized": False, "error": _NOT_AUTH_OWNER}, return_json)
        if need == "admin" and not (_is_admin(dpm) or _is_owner(dpm)):
            return _out({"ok": False, "op": op, "authorized": False, "error": _NOT_AUTH_ADMIN}, return_json)
        payload = {"ok": True, "op": op, "authorized": need is not None}
        payload.update(fn(dpm) or {})
        payload.update(extra)
        return _out(payload, return_json)
    except Exception as exc:
        return _out({"ok": False, "op": op, "error": _fmt(exc)}, return_json)


# ---------------------------------------------------------------- 状态

def status(return_json=True, **kw):
    """当前管理员/所有者状态；未授权也可调用，不会激活任何东西。"""
    rj = _rj(return_json, kw)
    try:
        return _out(json.loads(_bridge().status()), rj)
    except Exception as exc:
        return _out({"ok": False, "op": "status", "error": _fmt(exc)}, rj)


def is_authorized(return_json=True, **kw):
    rj = _rj(return_json, kw)
    try:
        dpm = _dpm()
        return _out({"ok": True, "op": "is_authorized",
                     "owner": _is_owner(dpm), "admin": _is_admin(dpm)}, rj)
    except Exception as exc:
        return _out({"ok": False, "op": "is_authorized", "error": _fmt(exc)}, rj)


def clear_owner(return_json=True, **kw):
    """退出设备所有者（逃生口）：必须先于卸载/换签名执行。"""
    rj = _rj(return_json, kw)

    def fn(dpm):
        dpm.clearDeviceOwnerApp(_pkg())
        return {"cleared": True}

    return _run("clear_owner", "owner", fn, rj)


# ---------------------------------------------------------------- 应用冻结/禁用

def _set_hidden(package, hidden, op, return_json):
    def fn(dpm):
        return {"package": package, "hidden": bool(dpm.setApplicationHidden(_admin(), package, hidden))}

    return _run(op, "owner", fn, return_json)


def hide(package, return_json=True, **kw):
    """隐藏应用（冰箱同款能力）：从桌面/设置应用列表/最近任务消失，apk 与数据保留。"""
    return _set_hidden(package, True, "hide", _rj(return_json, kw))


def unhide(package, return_json=True, **kw):
    return _set_hidden(package, False, "unhide", _rj(return_json, kw))


def disable(package, return_json=True, **kw):
    """disable = hide 的别名（RPC 习惯叫法）。"""
    return _set_hidden(package, True, "disable", _rj(return_json, kw))


def enable(package, return_json=True, **kw):
    """enable = unhide 的别名。"""
    return _set_hidden(package, False, "enable", _rj(return_json, kw))


def is_hidden(package, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("is_hidden", "owner",
                lambda d: {"package": package, "hidden": bool(d.isApplicationHidden(_admin(), package))}, rj)


def suspend(package, return_json=True, **kw):
    """挂起应用：仍可见，但启动时会显示系统暂停提示（比 hide 温和）。"""
    rj = _rj(return_json, kw)

    def fn(dpm):
        failed = dpm.setPackagesSuspended(_admin(), [package], None)
        return {"package": package, "failed": list(failed or [])}

    return _run("suspend", "owner", fn, rj)


def unsuspend(package, return_json=True, **kw):
    rj = _rj(return_json, kw)

    def fn(dpm):
        failed = dpm.setPackagesSuspended(_admin(), [package], False)
        return {"package": package, "failed": list(failed or [])}

    return _run("unsuspend", "owner", fn, rj)


def is_suspended(package, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("is_suspended", "owner",
                lambda d: {"package": package, "suspended": bool(d.isPackageSuspended(_admin(), package))}, rj)


# ---------------------------------------------------------------- 运行时权限

def set_permission_state(package, permission, state, return_json=True, **kw):
    rj = _rj(return_json, kw)

    def fn(dpm):
        ok = dpm.setPermissionGrantState(_admin(), package, permission, int(state))
        return {"package": package, "permission": permission, "state": int(state), "applied": bool(ok)}

    return _run("set_permission_state", "owner", fn, rj)


def grant(package, permission, return_json=True, **kw):
    return set_permission_state(package, permission, PERMISSION_GRANTED, return_json, **kw)


def deny(package, permission, return_json=True, **kw):
    return set_permission_state(package, permission, PERMISSION_DENIED, return_json, **kw)


def reset_permission(package, permission, return_json=True, **kw):
    return set_permission_state(package, permission, PERMISSION_DEFAULT, return_json, **kw)


def permission_state(package, permission, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("permission_state", "owner", lambda d: {
        "package": package, "permission": permission,
        "state": int(d.getPermissionGrantState(_admin(), package, permission)),
    }, rj)


def set_permission_policy(policy, return_json=True, **kw):
    """0=PROMPT, 1=AUTO_GRANT, 2=AUTO_DENY（对本设备所有应用的运行时权限）。"""
    rj = _rj(return_json, kw)

    def fn(dpm):
        dpm.setPermissionPolicy(_admin(), int(policy))
        return {"policy": int(dpm.getPermissionPolicy(_admin()))}

    return _run("set_permission_policy", "owner", fn, rj)


# ---------------------------------------------------------------- 安装/卸载控制

def block_uninstall(package, blocked=True, return_json=True, **kw):
    """禁止卸载指定包。注意：不要对本应用自身调用，否则 adb uninstall 会失败。"""
    rj = _rj(return_json, kw)

    def fn(dpm):
        dpm.setUninstallBlocked(_admin(), package, bool(blocked))
        return {"package": package, "blocked": bool(dpm.isUninstallBlocked(_admin(), package))}

    return _run("block_uninstall", "owner", fn, rj)


def is_uninstall_blocked(package, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("is_uninstall_blocked", "owner",
                lambda d: {"package": package, "blocked": bool(d.isUninstallBlocked(_admin(), package))}, rj)


def install(path, timeout_ms=120000, return_json=True, **kw):
    """静默安装本地 APK（仅设备所有者）。"""
    rj = _rj(return_json, kw)
    try:
        return _out(json.loads(str(_bridge().installApk(path, int(timeout_ms)))), rj)
    except Exception as exc:
        return _out({"ok": False, "op": "install", "error": _fmt(exc)}, rj)


def uninstall(package, timeout_ms=120000, return_json=True, **kw):
    """静默卸载（仅设备所有者）。"""
    rj = _rj(return_json, kw)
    try:
        return _out(json.loads(str(_bridge().uninstallPackage(package, int(timeout_ms)))), rj)
    except Exception as exc:
        return _out({"ok": False, "op": "uninstall", "error": _fmt(exc)}, rj)


# ---------------------------------------------------------------- 设备控制

def lock(return_json=True, **kw):
    rj = _rj(return_json, kw)

    def fn(dpm):
        dpm.lockNow()
        return {"locked": True}

    return _run("lock", "admin", fn, rj)


def wipe(confirm="", return_json=True, **kw):
    """恢复出厂。必须传 confirm="WIPE"，否则只返回提示不执行。"""
    rj = _rj(return_json, kw)
    if confirm != "WIPE":
        return _out({"ok": False, "op": "wipe", "error": "危险操作：需 confirm=\"WIPE\""}, rj)

    def fn(dpm):
        dpm.wipeData(0)
        return {"wipe_requested": True}

    return _run("wipe", "admin", fn, rj)


def reboot(return_json=True, **kw):
    rj = _rj(return_json, kw)

    def fn(dpm):
        dpm.reboot(_admin())
        return {"reboot_requested": True}

    return _run("reboot", "owner", fn, rj)


def set_status_bar_disabled(disabled=True, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_status_bar_disabled", "owner",
                lambda d: {"disabled": bool(disabled), "result": d.setStatusBarDisabled(_admin(), bool(disabled)) or True}, rj)


def set_keyguard_disabled(disabled=True, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_keyguard_disabled", "owner",
                lambda d: {"disabled": bool(disabled), "result": d.setKeyguardDisabled(_admin(), bool(disabled)) or True}, rj)


def set_camera_disabled(disabled=True, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_camera_disabled", "admin",
                lambda d: {"disabled": bool(disabled), "result": d.setCameraDisabled(_admin(), bool(disabled)) or True}, rj)


def set_screen_capture_disabled(disabled=True, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_screen_capture_disabled", "admin",
                lambda d: {"disabled": bool(disabled), "result": d.setScreenCaptureDisabled(_admin(), bool(disabled)) or True}, rj)


def set_lock_task_packages(packages, return_json=True, **kw):
    """锁定任务模式白名单；真正进入 lockTask 仍需在前台 Activity 调用 startLockTask。"""
    rj = _rj(return_json, kw)
    return _run("set_lock_task_packages", "owner",
                lambda d: {"packages": list(packages), "result": d.setLockTaskPackages(_admin(), list(packages)) or True}, rj)


def clear_lock_task_packages(return_json=True, **kw):
    return set_lock_task_packages([], return_json, **kw)


def set_lock_task_features(features, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_lock_task_features", "owner",
                lambda d: {"features": int(features), "result": d.setLockTaskFeatures(_admin(), int(features)) or True}, rj)


def is_lock_task_permitted(package, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("is_lock_task_permitted", "owner",
                lambda d: {"package": package, "permitted": bool(d.isLockTaskPermitted(package))}, rj)


def set_user_restriction(key, disabled=True, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_user_restriction", "owner",
                lambda d: {"key": key, "disabled": bool(disabled),
                           "result": d.setUserRestriction(_admin(), key, bool(disabled)) or True}, rj)


def clear_user_restriction(key, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("clear_user_restriction", "owner",
                lambda d: {"key": key, "result": d.clearUserRestriction(_admin(), key) or True}, rj)


def user_restrictions(return_json=True, **kw):
    rj = _rj(return_json, kw)

    def fn(dpm):
        bundle = dpm.getUserRestrictions(_admin())
        return {"restrictions": str(bundle)}

    return _run("user_restrictions", "owner", fn, rj)


def set_global(key, value, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_global", "owner",
                lambda d: {"key": key, "value": value, "result": d.setGlobalSetting(_admin(), key, value) or True}, rj)


def set_secure(key, value, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_secure", "owner",
                lambda d: {"key": key, "value": value, "result": d.setSecureSetting(_admin(), key, value) or True}, rj)


# ---------------------------------------------------------------- 密码/锁屏策略

def set_password_quality(quality, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_password_quality", "admin",
                lambda d: {"quality": int(quality), "result": d.setPasswordQuality(_admin(), int(quality)) or True}, rj)


def set_password_min_length(length, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_password_min_length", "admin",
                lambda d: {"length": int(length), "result": d.setPasswordMinimumLength(_admin(), int(length)) or True}, rj)


def set_password_expiration_timeout(timeout_ms, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_password_expiration_timeout", "admin",
                lambda d: {"timeout_ms": int(timeout_ms),
                           "result": d.setPasswordExpirationTimeout(_admin(), int(timeout_ms)) or True}, rj)


def set_max_time_to_lock(timeout_ms, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_max_time_to_lock", "admin",
                lambda d: {"timeout_ms": int(timeout_ms),
                           "result": d.setMaximumTimeToLock(_admin(), int(timeout_ms)) or True}, rj)


def set_max_failed_passwords_for_wipe(count, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_max_failed_passwords_for_wipe", "admin",
                lambda d: {"count": int(count),
                           "result": d.setMaximumFailedPasswordsForWipe(_admin(), int(count)) or True}, rj)


def set_keyguard_disabled_features(features, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_keyguard_disabled_features", "admin",
                lambda d: {"features": int(features),
                           "result": d.setKeyguardDisabledFeatures(_admin(), int(features)) or True}, rj)


def set_lock_screen_info(text, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_lock_screen_info", "owner",
                lambda d: {"text": text, "result": d.setDeviceOwnerLockScreenInfo(_admin(), text) or True}, rj)


# ---------------------------------------------------------------- 网络/备份/杂项

def set_always_on_vpn(package, lockdown=False, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_always_on_vpn", "owner",
                lambda d: {"package": package, "lockdown": bool(lockdown),
                           "result": d.setAlwaysOnVpnPackage(_admin(), package, bool(lockdown)) or True}, rj)


def clear_always_on_vpn(return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("clear_always_on_vpn", "owner",
                lambda d: {"result": d.setAlwaysOnVpnPackage(_admin(), None, False) or True}, rj)


def set_metered_data_disabled(packages, disabled=True, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_metered_data_disabled", "owner",
                lambda d: {"packages": list(packages), "disabled": bool(disabled),
                           "result": d.setMeteredDataDisabledPackages(_admin(), list(packages)) or True}, rj)


def set_backup_service_enabled(enabled=True, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_backup_service_enabled", "owner",
                lambda d: {"enabled": bool(enabled),
                           "result": d.setBackupServiceEnabled(_admin(), bool(enabled)) or True}, rj)


def set_location_enabled(enabled=True, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_location_enabled", "owner",
                lambda d: {"enabled": bool(enabled),
                           "result": d.setLocationEnabled(_admin(), bool(enabled)) or True}, rj)


def set_common_criteria_mode(enabled=True, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_common_criteria_mode", "owner",
                lambda d: {"enabled": bool(enabled),
                           "result": d.setCommonCriteriaModeEnabled(_admin(), bool(enabled)) or True}, rj)


def set_content_protection_policy(policy, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_content_protection_policy", "owner",
                lambda d: {"policy": int(policy),
                           "result": d.setContentProtectionPolicy(_admin(), int(policy)) or True}, rj)


def set_required_password_complexity(complexity, return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("set_required_password_complexity", "owner",
                lambda d: {"complexity": int(complexity),
                           "result": d.setRequiredPasswordComplexity(int(complexity)) or True}, rj)


def request_bug_report(return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("request_bug_report", "owner",
                lambda d: {"result": d.requestBugreport(_admin())}, rj)


def wifi_mac(return_json=True, **kw):
    rj = _rj(return_json, kw)
    return _run("wifi_mac", "owner", lambda d: {"mac": d.getWifiMacAddress(_admin())}, rj)


# ---------------------------------------------------------------- 通用反射

def call(method, *args, **kw):
    """调用 DevicePolicyManager 的任意公开方法。

    call("setStatusBarDisabled", True, types=["bool"])
    call("setPackagesSuspended", "com.a", types=["strs"])   # strs=逗号分隔字符串
    第一个参数固定为 ComponentName 的方法，会先自动传 admin()。
    ComponentName 参数用 types=["component"] 显式声明。
    """
    types = kw.pop("types", None)
    return_json = kw.pop("return_json", True)
    for key in _RETURN_KEYS[1:]:
        if key in kw:
            return_json = kw.pop(key)
            break
    if kw:
        raise TypeError("unexpected keyword argument(s): " + ", ".join(sorted(kw)))
    if types is None:
        types = [_guess_type(a) for a in args]
    values = []
    for value in args:
        if value is None:
            values.append("")
        elif isinstance(value, bool):
            values.append("true" if value else "false")
        else:
            values.append(str(value))
    try:
        return _out(json.loads(str(_bridge().call(method, list(types), values))), return_json)
    except Exception as exc:
        return _out({"ok": False, "op": "call", "method": method, "error": _fmt(exc)}, return_json)


def _guess_type(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "int"
    if isinstance(value, (list, tuple)):
        return "strs"
    return "str"


# ---------------------------------------------------------------- 组织名（通知栏“此设备归 XXX 所有”）

_org_setters = {}


def _org_setters_map():
    """setOrganizationName / setDeviceOwnerOrganizationName 都是 @hide，只能反射拿。

    设备固件通常只保留前者（后者在部分版本被裁掉），两个都找，谁存在用谁。
    """
    global _org_setters
    if not _org_setters:
        from java import jclass

        cls = jclass("java.lang.Class").forName("android.app.admin.DevicePolicyManager")
        for method in cls.getDeclaredMethods():
            name = str(method.getName())
            if name in ("setDeviceOwnerOrganizationName", "setOrganizationName"):
                method.setAccessible(True)
                _org_setters[name] = method
    return _org_setters


def organization_name(return_json=True, **kw):
    """当前组织名；None 表示系统默认（通知栏显示“此设备归贵单位所有”）。"""
    rj = _rj(return_json, kw)
    try:
        return _out({"ok": True, "op": "organization_name",
                     "name": _dpm().getDeviceOwnerOrganizationName() or None}, rj)
    except Exception as exc:
        return _out({"ok": False, "op": "organization_name", "error": _fmt(exc)}, rj)


def set_organization_name(name=None, return_json=True, **kw):
    """改通知栏“此设备归 <name> 所有”；name 传 None/空串恢复系统默认“贵单位”。"""
    rj = _rj(return_json, kw)

    def fn(dpm):
        text = None if name is None or str(name).strip() == "" else str(name)
        previous = dpm.getDeviceOwnerOrganizationName() or None
        setters = _org_setters_map()
        if "setDeviceOwnerOrganizationName" in setters:
            setters["setDeviceOwnerOrganizationName"].invoke(dpm, text)
        elif "setOrganizationName" in setters:
            setters["setOrganizationName"].invoke(dpm, _admin(), text)
        else:
            raise RuntimeError("DevicePolicyManager 没有可用的组织名 setter")
        return {"name": dpm.getDeviceOwnerOrganizationName() or None, "previous": previous}

    return _run("set_organization_name", "owner", fn, rj)


# ---------------------------------------------------------------- 能力清单

def capabilities(return_json=True, **kw):
    rj = _rj(return_json, kw)
    data = {
        "ok": True,
        "op": "capabilities",
        "需要设备所有者": [
            "hide/unhide/disable/enable/is_hidden（setApplicationHidden 冻结）",
            "suspend/unsuspend/is_suspended（setPackagesSuspended）",
            "grant/deny/reset_permission/permission_state（静默授权运行时权限）",
            "set_permission_policy（全设备权限自动授予/拒绝）",
            "block_uninstall/is_uninstall_blocked",
            "install/uninstall（PackageInstaller 静默装卸）",
            "set_status_bar_disabled / set_keyguard_disabled",
            "set_lock_task_packages / set_lock_task_features / is_lock_task_permitted",
            "set_user_restriction / clear_user_restriction / user_restrictions",
            "set_global / set_secure（白名单键）",
            "set_always_on_vpn / clear_always_on_vpn",
            "set_metered_data_disabled",
            "set_backup_service_enabled / set_location_enabled",
            "set_common_criteria_mode / set_content_protection_policy",
            "set_required_password_complexity",
            "set_lock_screen_info / request_bug_report / wifi_mac / reboot",
            "clear_owner（退出设备所有者）",
        ],
        "只需设备管理员": [
            "lock（lockNow）",
            "wipe（wipeData，需 confirm=WIPE）",
            "set_camera_disabled / set_screen_capture_disabled",
            "set_password_quality / set_password_min_length",
            "set_password_expiration_timeout / set_max_time_to_lock",
            "set_max_failed_passwords_for_wipe / set_keyguard_disabled_features",
        ],
        "通用": "call(method, *args, types=[...]) 反射调用任意 DevicePolicyManager 公开方法",
        "未授权": "全部写操作返回 authorized=false，不改变系统状态，也不影响 APK 安装/升级/卸载",
    }
    return _out(data, rj)
