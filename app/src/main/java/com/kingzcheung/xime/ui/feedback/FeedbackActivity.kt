package com.kingzcheung.xime.ui.feedback

import android.app.Activity
import android.content.Context
import android.content.Intent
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
        private const val DEFAULT_MODULE = "feature_feedback"

        fun start(context: Context, module: String? = null) {
            val intent = Intent(context, FeedbackActivity::class.java)
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK)
            if (!module.isNullOrBlank()) intent.putExtra(EXTRA_MODULE, module)
            context.startActivity(intent)
        }
    }

    /** 当前页面归属的 Python 模块名，缺省为反馈页。 */
    private fun moduleName(): String =
        intent?.getStringExtra(EXTRA_MODULE)?.takeIf { it.isNotBlank() } ?: DEFAULT_MODULE

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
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
