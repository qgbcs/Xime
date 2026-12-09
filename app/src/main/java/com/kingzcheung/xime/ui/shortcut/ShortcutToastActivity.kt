package com.kingzcheung.xime.ui.shortcut

import android.app.Activity
import android.os.Bundle
import android.widget.Toast
import com.kingzcheung.xime.util.RpcUiController
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * 桌面快捷方式点击宿主：只弹一条当前时间 Toast，无界面、不驻留。
 * 同时记录最近一次启动时间到 RpcUiController，便于 RPC 验证点击链路。
 */
class ShortcutToastActivity : Activity() {

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val now = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.getDefault())
            .format(Date())
        Toast.makeText(this, "当前时间：$now", Toast.LENGTH_SHORT).show()
        RpcUiController.setState("shortcut.last_toast", now)
        finish()
    }
}
