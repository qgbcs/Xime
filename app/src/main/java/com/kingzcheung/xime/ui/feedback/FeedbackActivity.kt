package com.kingzcheung.xime.ui.feedback

import android.app.Activity
import android.app.ActivityManager
import android.content.Context
import android.content.Intent
import android.content.pm.ShortcutManager
import android.net.Uri
import android.os.Bundle
import android.view.View
import android.widget.TextView
import com.chaquo.python.Python
import com.kingzcheung.xime.util.UiOverrides
import java.lang.ref.WeakReference

/**
 * 独立页面宿主：界面全部由 Python 模块用原生 View 搭建。
 * 默认加载 feature_feedback；菜单动态项可通过 EXTRA_MODULE 指定任意 Python 模块
 * （如 feature_filebrowser），实现 RPC 下发的新入口。
 * windowSoftInputMode=adjustResize 保证键盘弹出时聊天区收缩、输入栏不被遮挡。
 */
class FeedbackActivity : Activity() {
    companion object {
        const val REQUEST_PICK_IMAGE = 1001
        const val EXTRA_MODULE = "python_module"
        const val EXTRA_LABEL = "python_module_label"
        private const val DEFAULT_MODULE = "feature_feedback"
        private const val DEFAULT_LABEL = "问题反馈"

        /** 同一模块当前存活的页面（弱引用）：桌面图标被重复点击时只保留一个。 */
        private val live = HashMap<String, WeakReference<FeedbackActivity>>()

        /**
         * 打开 Python 功能页。module 同时写进 data 作为任务标识：
         * 已有同模块任务直接前置复用，没有才按 documentLaunchMode=always 新建一张任务卡。
         */
        fun start(context: Context, module: String? = null, label: String? = null) {
            val name = module?.takeIf { it.isNotBlank() } ?: DEFAULT_MODULE
            val uri = Uri.parse("xime://feature/$name")
            if (bringExistingTaskToFront(context, uri)) return
            val intent = Intent(context, FeedbackActivity::class.java)
                .setData(uri)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_MULTIPLE_TASK)
                .putExtra(EXTRA_MODULE, name)
            if (!label.isNullOrBlank()) intent.putExtra(EXTRA_LABEL, label)
            context.startActivity(intent)
        }

        /** 已有同模块任务时直接前置，避免每次点菜单都多一张最近任务卡。 */
        private fun bringExistingTaskToFront(context: Context, uri: Uri): Boolean {
            val manager = context.getSystemService(Context.ACTIVITY_SERVICE) as? ActivityManager ?: return false
            val task = manager.appTasks.firstOrNull { it.taskInfo?.baseIntent?.data == uri } ?: return false
            return runCatching { task.moveToFront() }.isSuccess
        }
    }

    /** 抽屉 activity-alias 不能携带 extra：按别名组件名映射到目标 Python 模块。 */
    private fun aliasModule(): String? = when (intent?.component?.className?.substringAfterLast('.') ?: "") {
        "MideaAlias" -> "feature_midea"
        else -> null
    }

    /** 当前页面归属的 Python 模块名：别名映射优先，其次 data，其次 extra，缺省为反馈页。 */
    private fun moduleName(): String =
        aliasModule()
            ?: intent?.data?.lastPathSegment?.takeIf { it.isNotBlank() }
            ?: intent?.getStringExtra(EXTRA_MODULE)?.takeIf { it.isNotBlank() }
            ?: DEFAULT_MODULE

    /** 最近任务卡片标题优先取显式 label，其次桌面图标名，最后按模块兜底。 */
    private fun applyTaskDescription() {
        val module = moduleName()
        val label = intent?.getStringExtra(EXTRA_LABEL)?.takeIf { it.isNotBlank() }
            ?: shortcutLabel(module)
            ?: fallbackLabel(module)
        setTaskDescription(ActivityManager.TaskDescription(label))
    }

    /** 从已固定的桌面图标反查该模块的短标签（如 a空调），失败只返回 null。 */
    private fun shortcutLabel(module: String): String? = runCatching {
        getSystemService(ShortcutManager::class.java)
            ?.getShortcuts(ShortcutManager.FLAG_MATCH_PINNED)
            ?.firstOrNull { info ->
                val target = info.intent ?: return@firstOrNull false
                // 只认“打开页面”的图标；动作图标（ShortcutActionActivity）不参与标题匹配
                val pageTarget = target.component?.className == FeedbackActivity::class.java.name
                pageTarget && target.getStringExtra(EXTRA_MODULE) == module
            }
            ?.shortLabel?.toString()?.takeIf { it.isNotBlank() }
    }.getOrNull()

    /** 没有任何标签信息时的模块默认标题。 */
    private fun fallbackLabel(module: String): String = when (module) {
        "feature_midea" -> "空调"
        "feature_filebrowser" -> "文件"
        "feature_ble" -> "蓝牙收发"
        "feature_feedback" -> "问题反馈"
        "feature_task_ui" -> "任务"
        "feature_dpm" -> "DPM"
        "shortcut_ui" -> "图标管理"
        "ui_6pw_HONOR_137" -> "安全键盘"
        else -> DEFAULT_LABEL
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        applyTaskDescription()
        // 同一模块只保留一个页面：桌面图标被重复点击时前置旧任务并退出，
        // 避免 documentLaunchMode=always 每次都开一张新的“问题反馈”任务卡。
        val module = moduleName()
        val previous = live[module]?.get()
        if (savedInstanceState == null && previous != null && previous !== this) {
            val manager = getSystemService(ActivityManager::class.java)
            val moved: Boolean = runCatching {
                manager?.moveTaskToFront(previous.taskId, 0)
                true
            }.getOrDefault(false)
            if (!moved) {
                runCatching {
                    manager?.appTasks
                        ?.firstOrNull { it.taskInfo?.taskId == previous.taskId }
                        ?.moveToFront()
                }
            }
            finish()
            return
        }
        live[module] = WeakReference(this)
        // 打开页面即视为已读：清掉候选栏与菜单项共享的红点
        UiOverrides.clearBadgeChain()
        val content = try {
            Python.getInstance()
                .getModule(moduleName())
                .callAttr("build_view", this)
                .toJava(View::class.java)
        } catch (error: Throwable) {
            TextView(this).apply {
                text = "页面加载失败：${error.message ?: error.javaClass.simpleName}"
                textSize = 16f
                setPadding(64, 120, 64, 64)
            }
        }
        setContentView(content)
    }

    /** 兜底：同一任务重复投递时刷新任务卡片标题。 */
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        applyTaskDescription()
    }

    override fun onDestroy() {
        try {
            Python.getInstance()
                .getModule(moduleName())
                .callAttr("release_page", this)
        } catch (error: Throwable) {
            // Python 侧页面已随 Activity 销毁，解绑失败不影响退出
        }
        if (live[moduleName()]?.get() === this) live.remove(moduleName())
        super.onDestroy()
    }

    override fun onActivityResult(requestCode: Int, resultCode: Int, data: Intent?) {
        if (requestCode == REQUEST_PICK_IMAGE) {
            try {
                Python.getInstance()
                    .getModule(moduleName())
                    .callAttr("on_activity_result", this, requestCode, resultCode, data)
            } catch (error: Throwable) {
                // Python 侧已记录日志，这里不再二次崩溃
            }
        }
        super.onActivityResult(requestCode, resultCode, data)
    }
}
