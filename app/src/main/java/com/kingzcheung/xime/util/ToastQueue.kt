package com.kingzcheung.xime.util

import android.content.Context
import android.os.Handler
import android.os.Looper
import android.widget.Toast

/**
 * 统一 Toast 队列。
 *
 * 系统对单应用 Toast 有频率限制（1 秒内超过 5 条直接丢弃，点得快时后面的提示就“消失”了），
 * 而正常放行的多条 Toast 也会被 SystemUI 串行排队，一条 2 秒，越排越晚，看起来就像没反应。
 * 这里全进程只维护一个 Toast 实例 + 主线程 FIFO：逐条 setText/show，一条显示完再放下一条，
 * 既不触发限流，也不会积压出“几秒后才冒出来”的错觉。
 *
 * 边缘功能：任何异常都只吞掉，绝不影响调用方主流程。
 */
object ToastQueue {

    /** LENGTH_SHORT 的实际展示时长，用它决定下一条什么时候开始。 */
    private const val SHORT_MS = 2000L

    /** 两条之间的间隔，避免 SystemUI 认为还在同一条里。 */
    private const val GAP_MS = 120L

    /** 同一文案在这个窗口内只显示一次，防止卡顿/连点刷屏。 */
    private const val DEDUP_MS = 3000L

    /** 排队上限：超了丢最老的，宁可少弹也不要把提示拖到十秒后。 */
    private const val MAX_PENDING = 4

    private class Item(val text: String)

    private val handler = Handler(Looper.getMainLooper())
    private val pending = ArrayDeque<Item>()
    private var toast: Toast? = null
    private var showing = false
    private var lastText = ""
    private var lastShowAt = 0L

    /**
     * 最近一次“有人要弹 Toast”的时间戳（入队瞬间就更新，不等主线程真正显示）。
     *
     * 桌面快捷方式靠它判断“目标动作在点击后 300ms 内有没有给过反馈”：
     * 在动作线程里同步可见，所以不会和 Kotlin 侧的收尾判断抢跑。
     */
    @Volatile
    private var lastRequestAt = 0L

    @JvmStatic
    @JvmOverloads
    fun show(context: Context?, text: CharSequence?, isLong: Boolean = false) {
        val body = text?.toString()?.trim().orEmpty()
        if (body.isEmpty()) return
        val app = try {
            context?.applicationContext ?: context
        } catch (_: Throwable) {
            null
        } ?: return
        lastRequestAt = System.currentTimeMillis()
        if (Looper.myLooper() == Looper.getMainLooper()) {
            enqueue(app, body)
        } else {
            handler.post { enqueue(app, body) }
        }
    }

    /** 自 [sinceMillis] 起有没有人请求过 Toast；没有就说明目标动作一直没给反馈。 */
    @JvmStatic
    fun requestedSince(sinceMillis: Long): Boolean = lastRequestAt >= sinceMillis

    private fun enqueue(app: Context, body: String) {
        try {
            val now = System.currentTimeMillis()
            if (body == lastText && now - lastShowAt < DEDUP_MS) return
            for (item in pending) {
                if (item.text == body) return
            }
            while (pending.size >= MAX_PENDING) {
                pending.removeFirst()
            }
            pending.addLast(Item(body))
            if (!showing) {
                next(app)
            }
        } catch (_: Throwable) {
        }
    }

    private fun next(app: Context) {
        val item = try {
            pending.removeFirstOrNull()
        } catch (_: Throwable) {
            null
        }
        if (item == null) {
            showing = false
            return
        }
        showing = true
        try {
            val instance = toast ?: Toast.makeText(app, item.text, Toast.LENGTH_SHORT).also {
                toast = it
            }
            instance.setText(item.text)
            instance.show()
            android.util.Log.d("ToastQueue", "show: " + item.text)
            lastText = item.text
            lastShowAt = System.currentTimeMillis()
        } catch (_: Throwable) {
            // Toast 被系统禁掉时只丢这一条，队列继续往下走
        }
        handler.postDelayed({ next(app) }, SHORT_MS + GAP_MS)
    }
}
