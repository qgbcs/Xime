package com.kingzcheung.xime.ui.feedback

import android.app.Activity
import android.app.ActivityManager
import android.content.Context
import android.content.Intent
import android.net.Uri
import android.os.Bundle
import android.view.View
import android.widget.TextView
import com.chaquo.python.Python
import com.kingzcheung.xime.util.UiOverrides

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

    /** 当前页面归属的 Python 模块名：优先 data，其次 extra，缺省为反馈页。 */
    private fun moduleName(): String =
        intent?.data?.lastPathSegment?.takeIf { it.isNotBlank() }
            ?: intent?.getStringExtra(EXTRA_MODULE)?.takeIf { it.isNotBlank() }
            ?: DEFAULT_MODULE

    /** 最近任务卡片标题取菜单项文案，多任务切换时能区分不同功能页。 */
    private fun applyTaskDescription() {
        val label = intent?.getStringExtra(EXTRA_LABEL)?.takeIf { it.isNotBlank() } ?: DEFAULT_LABEL
        setTaskDescription(ActivityManager.TaskDescription(label))
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        applyTaskDescription()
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
