package com.kingzcheung.xime.ui.shortcut

import android.app.Activity
import android.content.Intent
import android.os.Bundle
import com.chaquo.python.Python

/** 桌面“关屏”图标点击入口：Python 后台发 HTTP，立即退出。 */
class ScreenOffActivity : Activity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val result = try {
            Python.getInstance().getModule("feature_shortcut")
                .callAttr("run_screen_off", applicationContext).toString()
        } catch (error: Throwable) {
            android.util.Log.e("xime-screen-off", "run_screen_off failed", error)
            "error"
        }
        if (result == "no_ip") {
            startActivity(Intent(this, ScreenOffConfigActivity::class.java)
                .setAction(ScreenOffConfigActivity.ACTION_MANUAL_IP))
        }
        finish()
    }
}
