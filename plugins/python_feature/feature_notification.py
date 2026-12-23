"""RPC 自定义通知（支持自定义按钮），Python 热更新实现。

调用方式（RPC 的 code 里）：

    import feature_notification as fn
    print(fn.notify(
        "测试标题",
        "测试内容",
        id=10001,
        buttons=[
            {"label": "按钮A", "data": "A"},
            {"label": "按钮B", "toast": "B 被点了"},
            {"label": "运行动作", "module": "feature_shortcut", "func": "...", "args": {}},
        ],
    ))
    print(fn.status())
    print(fn.cancel(10001))

说明：
- 按钮通过现有的 ShortcutActionActivity 执行 Python 函数 func(applicationContext, argsJson)，
  默认模块/函数为 feature_notification.on_button，会弹 Toast、记录 last_action，并按 dismiss 取消通知。
- 按钮也支持传入 module/func/args，直接触发任意已部署的 Python 动作函数（与桌面动作图标一致）。
- 所有公开函数默认返回 JSON 字符串；传 return_json=False / json=False / j=False 返回 dict。
- 权限不足/通道异常等只返回错误 JSON，不抛异常影响主流程。
"""

import json
import time

_JCLASS_CACHE = {}
_LAST_ACTION = {}
_TOAST_DURATION_MS = None
_DEFAULT_CHANNEL_PREFIX = "xime_custom_"
_ACTION_MODULE = "feature_notification"
_ACTION_FUNC = "on_button"
_IMPORTANCE_FALLBACK = {"MIN": 1, "LOW": 2, "DEFAULT": 3, "HIGH": 4, "MAX": 5}
_PRIORITY_FALLBACK = {"MIN": -2, "LOW": -1, "DEFAULT": 0, "HIGH": 1, "MAX": 2}


def _jclass(name):
    cached = _JCLASS_CACHE.get(name)
    if cached is None:
        from java import jclass

        cached = jclass(name)
        _JCLASS_CACHE[name] = cached
    return cached


def _appctx():
    try:
        from com.chaquo.python import Python

        ctx = Python.getPlatform().getApplication()
        if ctx is not None:
            return ctx
    except Exception:
        pass
    return _jclass("android.app.ActivityThread").currentApplication()


def _log(where, error):
    detail = "%s failed: %s: %s" % (where, type(error).__name__, error)
    try:
        _jclass("android.util.Log").e("xime-notification", detail[:500])
    except Exception:
        print(detail[:500])


def _fmt(error):
    return "%s: %s" % (type(error).__name__, error)


def _resolve_return_json(return_json=True, kw=None):
    if kw:
        if "json" in kw:
            return_json = kw.pop("json")
        if "j" in kw:
            return_json = kw.pop("j")
        if kw:
            raise TypeError("unexpected keyword argument(s): " + ", ".join(sorted(kw)))
    return bool(return_json)


def _out(payload, return_json=True):
    return json.dumps(payload, ensure_ascii=False) if return_json else payload


def _manager(ctx):
    from android.content import Context

    return ctx.getSystemService(Context.NOTIFICATION_SERVICE)


def _sdk_int():
    try:
        return int(_jclass("android.os.Build$VERSION").SDK_INT)
    except Exception:
        return 0


def _importance_value(value):
    if isinstance(value, int):
        return int(value)
    key = str(value or "DEFAULT").strip().upper()
    mapping = {
        "MIN": "IMPORTANCE_MIN",
        "LOW": "IMPORTANCE_LOW",
        "DEFAULT": "IMPORTANCE_DEFAULT",
        "HIGH": "IMPORTANCE_HIGH",
        "MAX": "IMPORTANCE_MAX",
    }
    attr = mapping.get(key)
    if attr is None:
        raise ValueError("importance 只能是 min/low/default/high/max 或整数")
    try:
        return int(getattr(_jclass("android.app.NotificationManager"), attr))
    except Exception:
        return int(_IMPORTANCE_FALLBACK.get(key, 3))


def _priority_value(key):
    norm = str(key or "default").strip().upper()
    if norm not in _PRIORITY_FALLBACK:
        norm = "DEFAULT"
    try:
        return int(getattr(_jclass("androidx.core.app.NotificationCompat"), "PRIORITY_" + norm))
    except Exception:
        return int(_PRIORITY_FALLBACK[norm])


def _small_icon(ctx, name=None):
    wanted = str(name or "ic_launcher_foreground")
    try:
        rid = int(ctx.getResources().getIdentifier(wanted, "drawable", str(ctx.getPackageName())))
        if rid > 0:
            return rid
    except Exception:
        pass
    try:
        return int(getattr(_jclass("android.R$drawable"), "ic_dialog_info"))
    except Exception:
        return int(ctx.getApplicationInfo().icon)


def _pending_flags():
    try:
        pending = _jclass("android.app.PendingIntent")
        flags = int(pending.FLAG_UPDATE_CURRENT)
        if _sdk_int() >= 23:
            flags |= int(pending.FLAG_IMMUTABLE)
        return flags
    except Exception:
        return 134217728


def _request_code(notification_id, slot):
    return (abs(int(notification_id)) * 16 + int(slot)) & 0x7FFFFFFF


def _shortcut_pending(ctx, request_code, module, func, args_json):
    from android.app import PendingIntent
    from android.content import Intent

    intent = Intent()
    intent.setClassName(
        str(ctx.getPackageName()),
        "com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity",
    )
    intent.putExtra("python_module", str(module))
    intent.putExtra("python_func", str(func))
    intent.putExtra("python_args", str(args_json))
    try:
        intent.addFlags(int(Intent.FLAG_ACTIVITY_NEW_TASK))
    except Exception:
        pass
    return PendingIntent.getActivity(ctx, int(request_code), intent, _pending_flags())


def _buttons_from_spec(buttons, notification_id, persistent=False, toast_duration_ms=None):
    """把按钮描述转换为 (label, module, func, args_json) 列表，最多 3 个。

    persistent=True 时默认点击按钮不取消通知（dismiss=False），非驻留模式沿用
    点击后自动消失的默认行为；按钮可用 "dismiss": true/false 显式覆盖。
    toast_duration_ms 会注入默认按钮参数，按钮自身可用 toast_duration_ms 覆盖。
    """
    result = []
    dropped = 0
    items = list(buttons or [])
    for index, spec in enumerate(items):
        if len(result) >= 3:
            dropped = len(items) - len(result)
            break
        if isinstance(spec, str):
            spec = {"label": spec}
        if not isinstance(spec, dict):
            continue
        label = str(spec.get("label") or spec.get("title") or spec.get("text") or ("按钮%d" % (index + 1)))
        module = str(spec.get("module") or _ACTION_MODULE)
        func = str(spec.get("func") or _ACTION_FUNC)
        raw_args = spec.get("args")
        if raw_args is None:
            payload = {
                "id": int(notification_id),
                "index": index,
                "label": label,
                "dismiss": bool(spec.get("dismiss", not persistent)),
            }
            if "toast" in spec:
                payload["toast"] = spec.get("toast")
            if "data" in spec:
                payload["data"] = spec.get("data")
            duration = spec.get("toast_duration_ms", spec.get("toast_ms", toast_duration_ms))
            if duration is not None:
                payload["toast_duration_ms"] = duration
            args_json = json.dumps(payload, ensure_ascii=False)
        elif isinstance(raw_args, str):
            args_json = raw_args
        else:
            payload = dict(raw_args) if isinstance(raw_args, dict) else {"value": raw_args}
            if module == _ACTION_MODULE or "id" not in payload:
                payload.setdefault("id", int(notification_id))
            if module == _ACTION_MODULE and func == _ACTION_FUNC:
                payload.setdefault("label", label)
                payload.setdefault("index", index)
                payload.setdefault("dismiss", bool(spec.get("dismiss", not persistent)))
                duration = spec.get("toast_duration_ms", spec.get("toast_ms", toast_duration_ms))
                if duration is not None:
                    payload.setdefault("toast_duration_ms", duration)
            args_json = json.dumps(payload, ensure_ascii=False)
        result.append((label, module, func, args_json))
    return result, dropped


def notify(
    title="",
    text="",
    id=10001,
    buttons=None,
    channel_id=None,
    channel_name=None,
    importance="default",
    ongoing=False,
    auto_cancel=True,
    persistent=False,
    toast_duration_ms=None,
    silent=False,
    only_alert_once=False,
    big_text=False,
    sub_text=None,
    timeout_ms=0,
    tap=None,
    small_icon=None,
    color=None,
    return_json=True,
    **kw,
):
    """通过 RPC 发送一条自定义通知，可带 0~3 个自定义按钮。

    参数：
    - title/text：通知标题与正文；
    - id：通知 id（同 id 会覆盖旧通知，默认 10001）；
    - buttons：按钮列表，元素可为字符串或 dict：
      {"label": "按钮A", "data": "可选数据", "toast": "可选文案", "dismiss": true}
      或 {"label": "运行", "module": "模块名", "func": "函数名", "args": {...}}
      默认由 feature_notification.on_button 处理：弹 Toast、记录 last_action、取消通知；
    - channel_id/channel_name：通知通道；默认按 importance 自动建通道；
    - importance：min/low/default/high/max；
    - ongoing/auto_cancel/silent/only_alert_once/big_text/sub_text/tap/timeout_ms/color；
    - persistent：长期驻留（默认 false）。true 时强制 ongoing=True、auto_cancel=False，
      且按钮未显式指定 dismiss 时点击后不取消通知；按钮可用 "dismiss": true 单独让它消失；
    - toast_duration_ms：默认按钮/点击 Toast 显示时长（毫秒；也可传 "short"/"long"），
      按钮 dict 里可用同名参数覆盖；不传用全局默认（fn.set_toast_duration 设置）；
      注意 Android 文本 Toast 仅支持两档：<=2000 短(~2s)，>2000 长(~3.5s)；
    - tap：点击通知主体的动作，dict 同按钮的 module/func/args；省略则打开应用主界面。
    """
    rj = _resolve_return_json(return_json, kw)
    try:
        nid = int(id)
        persistent = bool(persistent)
        if persistent:
            ongoing = True
            auto_cancel = False
        ctx = _appctx()
        manager = _manager(ctx)
        enabled = bool(manager.areNotificationsEnabled())
        if not enabled:
            return _out(
                {
                    "ok": False,
                    "error": "notifications_disabled",
                    "hint": "请在系统设置中允许本应用发送通知（POST_NOTIFICATIONS）后重试",
                    "id": nid,
                },
                rj,
            )
        imp_key = str(importance if not isinstance(importance, int) else importance).strip().lower()
        imp_value = _importance_value(importance)
        if not channel_id:
            channel_id = _DEFAULT_CHANNEL_PREFIX + (imp_key if not isinstance(importance, int) else str(imp_value))
        channel_id = str(channel_id)
        if _sdk_int() >= 26:
            channel = _jclass("android.app.NotificationChannel")(
                channel_id,
                str(channel_name or "自定义通知"),
                int(imp_value),
            )
            channel.setDescription("RPC 自定义通知")
            manager.createNotificationChannel(channel)
        builder_cls = _jclass("androidx.core.app.NotificationCompat$Builder")
        if _sdk_int() >= 26:
            builder = builder_cls(ctx, channel_id)
        else:
            builder = builder_cls(ctx)
        icon_res = _small_icon(ctx, small_icon)
        builder.setSmallIcon(int(icon_res))
        builder.setContentTitle(str(title or "通知"))
        builder.setContentText(str(text or ""))
        if sub_text:
            builder.setSubText(str(sub_text))
        if big_text or len(str(text or "")) > 80:
            try:
                style = _jclass("androidx.core.app.NotificationCompat$BigTextStyle")()
                style.bigText(str(text or ""))
                builder.setStyle(style)
            except Exception:
                pass
        builder.setPriority(int(_priority_value(imp_key)))
        if auto_cancel:
            builder.setAutoCancel(True)
        if ongoing:
            builder.setOngoing(True)
        if only_alert_once:
            builder.setOnlyAlertOnce(True)
        if silent:
            try:
                builder.setSilent(True)
            except Exception:
                pass
        if color:
            try:
                raw = str(color).strip().lstrip("#")
                argb = (0xFF000000 | int(raw, 16)) if len(raw) <= 6 else int(raw, 16)
                builder.setColor(int(argb))
            except Exception:
                pass
        if int(timeout_ms or 0) > 0:
            try:
                builder.setTimeoutAfter(int(timeout_ms))
            except Exception as error:
                _log("setTimeoutAfter", error)
        # 内容点击：默认打开应用主界面，或自定义 Python 动作
        try:
            if isinstance(tap, dict):
                module = str(tap.get("module") or _ACTION_MODULE)
                func = str(tap.get("func") or "on_tap")
                raw_args = tap.get("args")
                if raw_args is None:
                    raw_args = {"id": nid}
                    if "toast" in tap:
                        raw_args["toast"] = tap.get("toast")
                    duration = tap.get("toast_duration_ms", tap.get("toast_ms", toast_duration_ms))
                    if duration is not None:
                        raw_args["toast_duration_ms"] = duration
                args_json = raw_args if isinstance(raw_args, str) else json.dumps(raw_args, ensure_ascii=False)
                content_intent = _shortcut_pending(ctx, _request_code(nid, 15), module, func, args_json)
            else:
                launch = ctx.getPackageManager().getLaunchIntentForPackage(str(ctx.getPackageName()))
                content_intent = None
                if launch is not None:
                    from android.app import PendingIntent

                    content_intent = PendingIntent.getActivity(
                        ctx, int(_request_code(nid, 15)), launch, _pending_flags()
                    )
            if content_intent is not None:
                builder.setContentIntent(content_intent)
        except Exception as error:
            _log("content_intent", error)
        button_specs, dropped = _buttons_from_spec(buttons, nid, persistent, toast_duration_ms)
        labels = []
        for index, (label, module, func, args_json) in enumerate(button_specs):
            pending = _shortcut_pending(ctx, _request_code(nid, index), module, func, args_json)
            builder.addAction(int(icon_res), label, pending)
            labels.append(label)
        manager.notify(nid, builder.build())
        payload = {
            "ok": True,
            "id": nid,
            "title": str(title or "通知"),
            "text": str(text or ""),
            "buttons": labels,
            "buttons_dropped": int(dropped),
            "channel_id": channel_id,
            "importance": imp_key,
            "notifications_enabled": enabled,
            "ongoing": bool(ongoing),
            "auto_cancel": bool(auto_cancel),
            "persistent": persistent,
            "toast_duration_ms": toast_duration_ms,
            "silent": bool(silent),
            "timeout_ms": int(timeout_ms or 0),
        }
        return _out(payload, rj)
    except Exception as error:
        _log("notify", error)
        return _out({"ok": False, "error": _fmt(error), "id": id if isinstance(id, int) else 10001}, rj)


def cancel(notification_id=None, return_json=True, **kw):
    """取消指定 id 通知；notification_id 省略/all 表示取消全部。"""
    rj = _resolve_return_json(return_json, kw)
    try:
        ctx = _appctx()
        manager = _manager(ctx)
        if notification_id in (None, "", "all", "*"):
            manager.cancelAll()
            return _out({"ok": True, "cancelled": "all"}, rj)
        nid = int(notification_id)
        manager.cancel(nid)
        return _out({"ok": True, "cancelled": nid}, rj)
    except Exception as error:
        return _out({"ok": False, "error": _fmt(error)}, rj)


def status(return_json=True, **kw):
    """返回通知权限状态、当前活动通知与最近一次按钮动作。"""
    rj = _resolve_return_json(return_json, kw)
    try:
        ctx = _appctx()
        manager = _manager(ctx)
        enabled = bool(manager.areNotificationsEnabled())
        active = []
        try:
            for item in manager.getActiveNotifications():
                tag = str(item.getTag() or "")
                if tag == "ranker_group":
                    continue
                entry = {"id": int(item.getId()), "tag": tag}
                try:
                    notification = item.getNotification()
                    if _sdk_int() >= 26:
                        entry["channel_id"] = str(notification.getChannelId())
                    action_count = 0
                    try:
                        platform_actions = notification.actions
                        if platform_actions is not None:
                            action_count = len(platform_actions)
                    except Exception:
                        pass
                    extras = notification.extras
                    if extras is not None:
                        title = extras.getCharSequence("android.title")
                        text = extras.getCharSequence("android.text")
                        entry["title"] = str(title) if title is not None else ""
                        entry["text"] = str(text) if text is not None else ""
                        if action_count == 0:
                            actions = extras.getParcelableArray("android.actions")
                            action_count = len(actions) if actions is not None else 0
                    entry["action_count"] = action_count
                except Exception as error:
                    entry["detail_error"] = _fmt(error)
                active.append(entry)
        except Exception as error:
            active_error = _fmt(error)
        else:
            active_error = None
        return _out(
            {
                "ok": True,
                "notifications_enabled": enabled,
                "active": active,
                "active_error": active_error,
                "last_action": dict(_LAST_ACTION),
                "toast_duration_ms": _TOAST_DURATION_MS,
            },
            rj,
        )
    except Exception as error:
        return _out({"ok": False, "error": _fmt(error)}, rj)


def _normalize_toast_duration(value):
    """把 Toast 时长统一为 int 毫秒；None/"short" 表示默认短 Toast，"long" 表示 3500ms。"""
    if value is None:
        return None
    if isinstance(value, str):
        key = value.strip().lower()
        if key in ("", "short", "default"):
            return None
        if key == "long":
            return 3500
        try:
            value = int(key)
        except Exception:
            return None
    try:
        number = int(value)
        return number if number > 0 else None
    except Exception:
        return None


def _toast(context, message, duration_ms=None):
    try:
        from android.os import Handler, Looper
        from android.widget import Toast
        from java import dynamic_proxy
        from java.lang import Runnable

        text = str(message)
        duration = _normalize_toast_duration(duration_ms)

        class _ToastRunnable(dynamic_proxy(Runnable)):
            def __init__(self, ctx, text, duration_ms):
                super().__init__()
                self.ctx = ctx
                self.text = text
                self.duration_ms = duration_ms

            def run(self):
                try:
                    # Android 文本 Toast 只有 LENGTH_SHORT(~2s) / LENGTH_LONG(~3.5s) 两档，
                    # setDuration 传任意毫秒值会被系统当短 Toast；这里按阈值映射到两档。
                    use_long = self.duration_ms is not None and self.duration_ms > 2000
                    Toast.makeText(
                        self.ctx,
                        self.text,
                        Toast.LENGTH_LONG if use_long else Toast.LENGTH_SHORT,
                    ).show()
                except Exception as error:
                    _log("_toast.show", error)
                    try:
                        Toast.makeText(self.ctx, self.text, Toast.LENGTH_SHORT).show()
                    except Exception:
                        pass

        Handler(Looper.getMainLooper()).post(_ToastRunnable(context, text, duration))
    except Exception as error:
        _log("_toast", error)


def set_toast_duration(duration_ms=None, return_json=True, **kw):
    """设置默认 Toast 时长（毫秒；None/short 恢复短 Toast，long=3500ms）。"""
    global _TOAST_DURATION_MS
    rj = _resolve_return_json(return_json, kw)
    try:
        value = None if duration_ms is None else str(duration_ms).strip().lower()
        if value in ("", "none", "short", "default"):
            _TOAST_DURATION_MS = None
        elif value == "long":
            _TOAST_DURATION_MS = 3500
        else:
            _TOAST_DURATION_MS = _normalize_toast_duration(duration_ms)
        return _out({"ok": True, "toast_duration_ms": _TOAST_DURATION_MS}, rj)
    except Exception as error:
        return _out({"ok": False, "error": _fmt(error)}, rj)


def get_toast_duration(return_json=True, **kw):
    rj = _resolve_return_json(return_json, kw)
    return _out({"ok": True, "toast_duration_ms": _TOAST_DURATION_MS}, rj)


def _record_action(action):
    global _LAST_ACTION
    _LAST_ACTION = dict(action)
    try:
        _jclass("com.kingzcheung.xime.util.RpcUiController").setState(
            "notification.last_action", json.dumps(action, ensure_ascii=False)
        )
    except Exception:
        pass


def on_button(application_context, args="{}"):
    """通知按钮默认处理器：弹 Toast、记录动作，并按需取消对应通知。"""
    try:
        data = json.loads(args) if isinstance(args, str) and args.strip() else (args if isinstance(args, dict) else {})
    except Exception:
        data = {"raw": str(args)}
    try:
        label = str(data.get("label") or "按钮")
        nid = data.get("id")
        dismiss = bool(data.get("dismiss", False))
        text = data.get("toast")
        if not text:
            text = "已点击：" + label
            if data.get("data") not in (None, ""):
                text += " " + str(data.get("data"))
        action = {
            "kind": "button",
            "id": int(nid) if isinstance(nid, (int, float)) or (isinstance(nid, str) and nid.isdigit()) else None,
            "label": label,
            "data": data.get("data"),
            "text": str(text),
            "ts": int(time.time()),
        }
        _record_action(action)
        if dismiss and action["id"] is not None:
            try:
                manager = _manager(application_context)
                manager.cancel(int(action["id"]))
            except Exception as error:
                _log("on_button.cancel", error)
        duration = data.get("toast_duration_ms", data.get("toast_ms"))
        if duration is None:
            duration = _TOAST_DURATION_MS
        _toast(application_context, str(text), duration)
        return "silent:ok"
    except Exception as error:
        _log("on_button", error)
        return "error: %s" % _fmt(error)


def on_tap(application_context, args="{}"):
    """通知本体自定义点击默认处理器：记录动作并弹 Toast。"""
    try:
        data = json.loads(args) if isinstance(args, str) and args.strip() else (args if isinstance(args, dict) else {})
    except Exception:
        data = {"raw": str(args)}
    nid = data.get("id")
    text = data.get("toast") or ("通知已点击：%s" % (nid if nid is not None else ""))
    _record_action({"kind": "tap", "id": nid, "text": str(text), "ts": int(time.time())})
    duration = data.get("toast_duration_ms", data.get("toast_ms"))
    if duration is None:
        duration = _TOAST_DURATION_MS
    _toast(application_context, str(text), duration)
    return "silent:ok"


# 常见别名
send = notify
clear = cancel
