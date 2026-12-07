package com.kingzcheung.xime.task

import com.kingzcheung.xime.handwriting.HandwritingCandidate
import com.kingzcheung.xime.handwriting.StrokePoint
import com.kingzcheung.xime.handwriting.capture.HandwritingSample
import com.kingzcheung.xime.handwriting.capture.HandwritingSampleCodec
import com.kingzcheung.xime.handwriting.capture.StrokePointMs
import com.kingzcheung.xime.util.FileLogger
import org.json.JSONArray
import org.json.JSONObject

/**
 * 手写单字会话追踪：一笔写完 → 识别出候选 → 用户最终采纳/替换/删除，闭合成一条终态样本。
 *
 * 铁律：边缘功能绝不阻塞主流程。
 *  - 未订阅 [EVENT_OUTCOME] 时，所有入口只做一次 volatile Set 查询即返回；
 *  - 全部方法 O(1)，不碰文件 I/O、不调用 Python（投递交给 ImeEventBridge 线程）；
 *  - 任何异常只丢样本，绝不向输入法调用方抛出。
 *
 * outcome 语义：
 *  - accept：采纳首选（空格、继续写下一字、收起键盘、点首选都算），target = 首选；
 *  - replace：点选了非首选候选，target = 用户最终选择的字；
 *  - delete：等待态被退格删除，target 为 null（用户真实目标不可知）。
 *
 * 会话只在“识别完成”后存在；下一次识别会先把旧会话按 accept 隐式收尾，
 * 保证每个被识别出的字最终都有一条终态样本（或明确 delete）。
 */
object HandwritingSessionTracker {

    const val EVENT_OUTCOME = "handwriting_outcome"

    private const val TAG = "HwSessionTracker"
    private const val EXPIRE_MS = 120_000L

    private const val OUTCOME_ACCEPT = "accept"
    private const val OUTCOME_REPLACE = "replace"
    private const val OUTCOME_DELETE = "delete"

    private class Session(
        val recId: Long,
        val mode: String,
        val raw: List<HandwritingCandidate>,
        val chars: List<String>,
        val strokes: List<List<StrokePoint>>,
        val canvasW: Float,
        val canvasH: Float,
        val at: Long,
    ) {
        val uiTop: String get() = chars.first()
    }

    @Volatile private var strokes: List<List<StrokePoint>> = emptyList()
    @Volatile private var canvasW = 0f
    @Volatile private var canvasH = 0f
    @Volatile private var session: Session? = null

    /** 识别前保留本轮原始笔迹；只在 outcome 有订阅时缓存，避免无谓内存。 */
    fun recordStrokes(input: List<List<StrokePoint>>, w: Float, h: Float) {
        if (!SystemEventMonitor.hasSubscriber(EVENT_OUTCOME)) return
        strokes = input
        canvasW = w
        canvasH = h
    }

    /** 识别完成：旧会话按“采纳首选”收尾，再开启新会话。 */
    fun onRecognized(
        recId: Long,
        mode: String,
        raw: List<HandwritingCandidate>,
        chars: List<String>,
    ) {
        if (chars.isEmpty()) return
        if (!SystemEventMonitor.hasSubscriber(EVENT_OUTCOME)) return
        emit(session, OUTCOME_ACCEPT, 0, session?.uiTop)
        session = Session(recId, mode, raw, chars, strokes, canvasW, canvasH, recId)
    }

    /** 候选点选：0 = 采纳首选；>0 = 用户替换成其它候选。 */
    fun onPicked(index: Int) {
        val s = session ?: return
        if (index <= 0) {
            emit(s, OUTCOME_ACCEPT, 0, s.uiTop)
        } else {
            val picked = s.chars.getOrNull(index) ?: return
            emit(s, OUTCOME_REPLACE, index, picked)
        }
    }

    /** 等待态定稿（空格/下一笔/收起键盘）：与首选等值即采纳。 */
    fun onAccepted(text: String) {
        val s = session ?: return
        if (s.uiTop != text) return
        emit(s, OUTCOME_ACCEPT, 0, s.uiTop)
    }

    /** 等待态被退格删除：target 置空（用户真实意图不可知）。 */
    fun onDeleted(text: String) {
        val s = session ?: return
        if (s.uiTop != text) return
        emit(s, OUTCOME_DELETE, -1, null)
    }

    private fun emit(s: Session?, outcome: String, pickedIndex: Int, picked: String?) {
        if (s == null) return
        if (session === s) session = null
        if (!SystemEventMonitor.hasSubscriber(EVENT_OUTCOME)) return
        try {
            val now = System.currentTimeMillis()
            if (now - s.at > EXPIRE_MS) return
            val base = s.strokes.firstOrNull()?.firstOrNull()?.timeMs ?: 0L
            val relStrokes = s.strokes.map { stroke ->
                stroke.map { StrokePointMs(it.x, it.y, it.timeMs - base) }
            }
            val modelTop = s.raw.firstOrNull()
            val sample = HandwritingSample(
                target = picked ?: "",
                canvasWidthPx = s.canvasW,
                canvasHeightPx = s.canvasH,
                strokes = relStrokes,
                modelTop = modelTop?.char,
                modelTopScore = modelTop?.score,
            )
            val obj = HandwritingSampleCodec.sampleToJson(sample)
            if (picked == null) obj.put("target", JSONObject.NULL)
            obj.put("rec_id", s.recId)
                .put("ts", now)
                .put("recognized_ts", s.at)
                .put("latency_ms", now - s.at)
                .put("mode", s.mode)
                .put("outcome", outcome)
                .put("picked_index", pickedIndex)
                .put("picked", picked ?: JSONObject.NULL)
                .put("raw_rank", if (picked == null) -1 else s.raw.indexOfFirst { it.char == picked })
                .put("ui_top", s.uiTop)
                .put("same_as_top", picked != null && picked == s.uiTop)
                .put("stroke_count", s.strokes.size)
                .put("point_count", s.strokes.sumOf { it.size })
                .put("candidates", JSONArray().also { arr ->
                    for (c in s.raw) {
                        arr.put(JSONObject().put("c", c.char).put("s", c.score.toDouble()))
                    }
                })
            // 终态样本量大，不进 Python 侧 recent_events 环形缓冲。
            ImeEventBridge.enqueueEvent(EVENT_OUTCOME, obj.toString(), record = false)
        } catch (t: Throwable) {
            FileLogger.w(TAG, "outcome 生成失败: ${t.javaClass.simpleName}")
        }
    }
}
