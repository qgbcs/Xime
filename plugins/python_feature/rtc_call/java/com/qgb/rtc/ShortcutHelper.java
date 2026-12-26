package com.qgb.rtc;

import android.content.Context;
import android.content.Intent;
import android.content.pm.ShortcutInfo;
import android.content.pm.ShortcutManager;
import android.graphics.Bitmap;
import android.graphics.Canvas;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RectF;
import android.graphics.Shader;
import android.graphics.drawable.Icon;
import android.os.Build;

import java.util.Collections;

/**
 * 桌面图标：固定一个“点一下直接进 RTC 页面”的快捷方式。
 *
 * 图标不依赖 apk 里的图片资源：直接用 Canvas 画一个蓝青渐变底 + 白色摄像机
 * + 音波弧，一眼能看出是“实时音视频”，也不用重编 apk。
 * 点击后的目标走 ShortcutActionActivity（exported），它读 python_module /
 * python_func 调 Python：feature_rtc.shortcut_open(context, args)。
 *
 * 边缘功能：全部异常只降级成 JSON 错误，不影响主流程。
 */
public final class ShortcutHelper {
    /**
     * 快捷方式 id。改成 v2：旧 id 指向的组件在部分 rom 上根本不存在，
     * 已 pin 的图标又不会被 updateShortcuts 改掉，只能换个 id 重新 pin。
     */
    private static final String ID = "xime_rtc_call_v2";
    /**
     * 可能承载 Python 模块页的 Activity，按优先级排。
     *
     * FeedbackActivity 是宿主真正用来渲染模块页的容器（传 python_module 就建
     * RTC 界面），但它没有 exported；桌面属于系统应用，一般持有 START_ANY_ACTIVITY，
     * 实测能被拉起，所以放第一位。类不存在时依次退，最后退到主界面。
     */
    private static final String[] HOSTS = {
            "com.kingzcheung.xime.ui.feedback.FeedbackActivity",
            "com.kingzcheung.xime.ui.shortcut.ShortcutActionActivity",
            "com.kingzcheung.xime.MainActivity",
    };
    private static final String DEFAULT_LABEL = "RTC 通话";

    private ShortcutHelper() {
    }

    /**
     * 挑一个这台设备真的存在的入口类：写死旧类名（有的机型根本没有
     * ShortcutActionActivity）点了毫无反应。
     * 返回 null 表示一个都不存在，退回“等同点主图标”的隐式 intent。
     */
    private static String pickHost(Context ctx) {
        ClassLoader loader = ctx.getClassLoader();
        for (String name : HOSTS) {
            try {
                Class.forName(name, false, loader);
                return name;
            } catch (Throwable ignore) {
            }
        }
        return null;
    }

    /** 实时音视频图标：渐变圆角底 + 白色摄像机 + 音波弧。 */
    private static Icon buildIcon(Context ctx) {
        int size = 192;
        Bitmap bmp = Bitmap.createBitmap(size, size, Bitmap.Config.ARGB_8888);
        Canvas cv = new Canvas(bmp);
        Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        paint.setShader(new LinearGradient(0, 0, size, size,
                0xFF0F7BFF, 0xFF22C8C8, Shader.TileMode.CLAMP));
        cv.drawRoundRect(new RectF(4, 4, size - 4, size - 4), 44, 44, paint);
        paint.setShader(null);
        paint.setColor(0xFFFFFFFF);
        cv.drawRoundRect(new RectF(44, 76, 124, 138), 16, 16, paint);
        Path lens = new Path();
        lens.moveTo(130, 100);
        lens.lineTo(158, 82);
        lens.lineTo(158, 132);
        lens.lineTo(130, 114);
        lens.close();
        cv.drawPath(lens, paint);
        Paint wave = new Paint(Paint.ANTI_ALIAS_FLAG);
        wave.setColor(0xE6FFFFFF);
        wave.setStyle(Paint.Style.STROKE);
        wave.setStrokeWidth(9f);
        wave.setStrokeCap(Paint.Cap.ROUND);
        cv.drawArc(new RectF(8, 20, 84, 96), -55, 110, false, wave);
        return Icon.createWithBitmap(bmp);
    }

    /** 固定图标；重复调用只刷新同一个 id（不会堆出一堆图标）。 */
    public static String pin(Context ctx, String label) {
        if (Build.VERSION.SDK_INT < 26) {
            return "{\"ok\":false,\"error\":\"shortcut_requires_android_8\"}";
        }
        if (ctx == null) {
            return "{\"ok\":false,\"error\":\"no_context\"}";
        }
        try {
            ShortcutManager manager =
                    (ShortcutManager) ctx.getSystemService(Context.SHORTCUT_SERVICE);
            if (manager == null) {
                return "{\"ok\":false,\"error\":\"shortcut_manager_unavailable\"}";
            }
            String name = (label == null || label.trim().isEmpty())
                    ? DEFAULT_LABEL : label.trim();
            String host = pickHost(ctx);
            Intent target;
            if (host == null) {
                // 没找到可用的转发页：用 LAUNCHER 隐式 intent，等价于点主图标，
                // 至少能弹出页面（用户反馈“点了完全没反应”就是组件不存在导致的）
                target = new Intent(Intent.ACTION_MAIN);
                target.addCategory(Intent.CATEGORY_LAUNCHER);
                target.setPackage(ctx.getPackageName());
            } else {
                target = new Intent(Intent.ACTION_VIEW);
                target.setClassName(ctx.getPackageName(), host);
                target.putExtra("python_module", "feature_rtc");
                target.putExtra("python_func", "shortcut_open");
                target.putExtra("python_args", "{}");
                target.putExtra("python_module_label", name);
            }
            target.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_CLEAR_TASK);
            ShortcutInfo.Builder builder = new ShortcutInfo.Builder(ctx, ID)
                    .setShortLabel(name)
                    .setLongLabel(name)
                    .setIntent(target);
            try {
                builder.setIcon(buildIcon(ctx));
            } catch (Throwable error) {
                int fallback = ctx.getApplicationInfo().icon;
                if (fallback != 0) {
                    builder.setIcon(Icon.createWithResource(ctx, fallback));
                }
            }
            ShortcutInfo info = builder.build();
            try {
                manager.updateShortcuts(Collections.singletonList(info));
            } catch (Throwable ignored) {
                // 已存在就更新，失败不影响下面 pin
            }
            // 动态快捷方式：不支持 pin 的桌面（如 EMUI）上，
            // 长按输入法图标会看到「RTC 通话」，可手动拖到桌面。
            try {
                manager.addDynamicShortcuts(Collections.singletonList(info));
            } catch (Throwable ignored) {
            }
            boolean pinned = manager.requestPinShortcut(info, null);
            String where = host == null ? "launcher" : host;
            return "{\"ok\":" + pinned + ",\"id\":\"" + ID + "\",\"host\":\"" + where + "\""
                    + (pinned ? "" : ",\"error\":\"pin_shortcut_not_supported\"") + "}";
        } catch (Throwable error) {
            String detail = error.getMessage() == null ? "" : error.getMessage();
            detail = detail.replace("\\", "\\\\").replace("\"", "'");
            return "{\"ok\":false,\"error\":\""
                    + error.getClass().getSimpleName() + ": " + detail + "\"}";
        }
    }
}
