package com.kingzcheung.xime.ui.keyboard

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Backspace
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateListOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.IntSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import com.kingzcheung.xime.handwriting.HandwritingCandidate
import com.kingzcheung.xime.handwriting.HandwritingEngine
import com.kingzcheung.xime.handwriting.StrokePoint
import com.kingzcheung.xime.handwriting.renderStrokes
import com.kingzcheung.xime.task.ImeEventBridge
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.withContext

@Composable
fun HandwritingKeyboardLayout(
    onKeyPress: (String) -> Unit = {},
    onCandidates: ((List<HandwritingCandidate>) -> Unit)? = null,
    onButtonFeedback: ((String) -> Unit)? = null,
    /** 开始一笔新笔画：用于让服务层把上一个等待态字定稿。 */
    onStrokeStart: (() -> Unit)? = null,
    /** 笔画等待时间：停笔超过该时长视为当前字写完并触发识别。 */
    strokeWaitMs: Long = 500L,
    keyTextColor: Color = Color(0xFF333333),
    keyBackgroundColor: Color = Color(0xFFE0E0E0),
    specialKeyBackgroundColor: Color = Color(0xFFD0D0D0),
    bottomPaddingDp: Int = 18,
    modifier: Modifier = Modifier,
    clearSignal: Int = 0,
    specialKeyTextColor: Color = Color.White,
) {
    val strokes = remember { mutableStateListOf<List<StrokePoint>>() }
    var currentStrokePoints by remember { mutableStateOf<List<StrokePoint>>(emptyList()) }
    var dragVersion by remember { mutableIntStateOf(0) }
    var lastStrokeEndMs by remember { mutableLongStateOf(0L) }
    var pressedButton by remember { mutableIntStateOf(-1) }
    var canvasSize by remember { mutableStateOf(IntSize.Zero) }
    // 识别代际号：清空笔迹/退格取消时自增，丢弃在途识别结果，避免退格后候选又冒出来
    var predictEpoch by remember { mutableIntStateOf(0) }
    val context = LocalContext.current
    val density = androidx.compose.ui.platform.LocalDensity.current
    val barHPx = with(density) { 48.dp.toPx() }

    LaunchedEffect(Unit) {
        withContext(Dispatchers.IO) {
            HandwritingEngine.initialize(context)
        }
    }

    suspend fun runPrediction() {
        if (!HandwritingEngine.isInitialized()) return
        val snapshot = strokes.toList()
        if (snapshot.isEmpty()) return
        val epoch = predictEpoch
        val pairs = snapshot.map { stroke -> stroke.map { Pair(it.x, it.y) } }
        val result = withContext(Dispatchers.Default) {
            HandwritingEngine.predict(pairs, 20)
        }
        if (epoch != predictEpoch) return
        ImeEventBridge.handwritingStrokes(
            snapshot,
            canvasSize.width.toFloat(),
            canvasSize.height.toFloat(),
        )
        onCandidates?.invoke(result)
    }

    fun onStrokeEnd() {
        lastStrokeEndMs = System.currentTimeMillis()
    }

    LaunchedEffect(lastStrokeEndMs, strokeWaitMs) {
        if (lastStrokeEndMs > 0L) {
            // 停笔达到“笔画等待时间”才认为这个字写完：识别并回调，随后清空笔迹。
            delay(strokeWaitMs)
            if (strokes.isNotEmpty()) {
                runPrediction()
            }
            strokes.clear()
            dragVersion++
        }
    }
    LaunchedEffect(clearSignal) { predictEpoch++; strokes.clear(); dragVersion++ }

    Box(
        modifier = modifier
            .fillMaxSize()
            .padding(bottom = bottomPaddingDp.dp)
            .onSizeChanged { canvasSize = it }
    ) {
        // 左上角提示
        Text(
            text = "手写",
            modifier = Modifier.align(Alignment.TopStart).padding(start = 16.dp, top = 12.dp),
            color = keyTextColor.copy(alpha = 0.35f),
            fontSize = 12.sp
        )

        // 右侧标点列：单张浅色圆角卡片，4 个等分格
        Box(
            modifier = Modifier
                .align(Alignment.TopEnd)
                .fillMaxHeight()
                .padding(top = 62.dp, end = 4.dp, bottom = 60.dp)
                .width(56.dp)
                .clip(RoundedCornerShape(12.dp))
                .background(Color(0x12000000))
        ) {
            Column(modifier = Modifier.fillMaxSize()) {
                listOf("，", "。", "？", "！").forEachIndexed { i, text ->
                    if (i > 0) {
                        Box(
                            modifier = Modifier
                                .fillMaxWidth()
                                .height(0.5.dp)
                                .background(Color(0x1A000000))
                        )
                    }
                    Box(
                        modifier = Modifier
                            .weight(1f)
                            .fillMaxWidth()
                            .background(if (pressedButton == i) Color(0x80000000) else Color.Transparent),
                        contentAlignment = Alignment.Center
                    ) {
                        Text(
                            text = text,
                            color = keyTextColor,
                            fontSize = 18.sp,
                            textAlign = TextAlign.Center
                        )
                    }
                }
            }
        }

        // 删除键：书写区右上角
        Box(
            modifier = Modifier
                .align(Alignment.TopEnd)
                .padding(end = 4.dp, top = 14.dp)
                .width(56.dp)
                .height(40.dp)
                .clip(RoundedCornerShape(12.dp))
                .background(if (pressedButton == 4) Color(0x80000000) else Color(0x12000000)),
            contentAlignment = Alignment.Center
        ) {
            Icon(
                imageVector = Icons.Filled.Backspace,
                contentDescription = "删除",
                tint = keyTextColor,
                modifier = Modifier.size(20.dp)
            )
        }

        Row(
            modifier = Modifier
                .align(Alignment.BottomCenter)
                .fillMaxWidth()
                .height(48.dp)
                .padding(start = 4.dp, end = 4.dp, bottom = 4.dp),
            horizontalArrangement = Arrangement.spacedBy(4.dp)
        ) {
            listOf("符号" to "symbol", "123" to "number", "空格" to "space",
                  "ABC" to "ime_switch", "换行" to "enter"
            ).forEachIndexed { i, (text, action) ->
                val idx = i + 5
                val bg = if (text == "符号" || text == "换行") specialKeyBackgroundColor else keyBackgroundColor
                val txtColor = if (text == "符号" || text == "换行") specialKeyTextColor else keyTextColor
                val w = when (text) {
                    "空格" -> 1.8f
                    "123", "ABC" -> 0.7f
                    else -> 1f
                }
                Box(
                    modifier = Modifier.weight(w).fillMaxSize().padding(1.dp)
                        .clip(RoundedCornerShape(6.dp))
                        .background(if (pressedButton == idx) Color(0x40000000) else bg),
                    contentAlignment = Alignment.Center
                ) {
                    Text(text, color = txtColor, fontSize = 16.sp,
                        fontWeight = if (text.length <= 1) FontWeight.Normal else FontWeight.Medium,
                        textAlign = TextAlign.Center)
                }
            }
        }

        key(dragVersion) {
            Canvas(Modifier.fillMaxSize()) {
                renderStrokes(strokes, currentStrokePoints, keyTextColor)
            }
        }

        Box(
            modifier = Modifier
                .fillMaxSize()
                .pointerInput(Unit) {
                    awaitEachGesture {
                        val down = awaitFirstDown()
                        val sx = down.position.x
                        val sy = down.position.y
                        var dragged = false

                        val w = size.width.toFloat()
                        val h = size.height.toFloat()

                        val padInsetPx = 4.dp.toPx()
                        val colWidthPx = 56.dp.toPx()
                        val delTopPx = 14.dp.toPx()
                        val delBottomPx = delTopPx + 40.dp.toPx()
                        val punctTopPx = delBottomPx + 8.dp.toPx()
                        val punctBottomPx = h - barHPx - padInsetPx - 8.dp.toPx()
                        val colLeftPx = w - padInsetPx - colWidthPx

                        fun columnIndex(y: Float): Int {
                            if (y < delBottomPx) return 4
                            val cellH = (punctBottomPx - punctTopPx) / 4f
                            return ((y - punctTopPx) / cellH).toInt().coerceIn(0, 3)
                        }

                        pressedButton = when {
                            sx >= colLeftPx && sy <= punctBottomPx -> columnIndex(sy)
                            sy >= h - barHPx -> {
                                val seg = w / 5.2f
                                val btnIdx = when {
                                    sx < seg -> 0; sx < seg * 1.7f -> 1
                                    sx < seg * 3.5f -> 2; sx < seg * 4.2f -> 3
                                    else -> 4
                                }
                                btnIdx + 5
                            }
                            else -> -1
                        }

                        do {
                            val event = awaitPointerEvent()
                            val ch = event.changes.firstOrNull() ?: break

                            if (ch.pressed) {
                                ch.consume()
                                if (!dragged) {
                                    val dist = (ch.position - down.position).getDistance()
                                    if (dist > 12f) {
                                        lastStrokeEndMs = 0L
                                        dragged = true
                                        pressedButton = -1
                                        onStrokeStart?.invoke()
                                        currentStrokePoints = listOf(StrokePoint(sx, sy))
                                        dragVersion++
                                    }
                                } else {
                                    currentStrokePoints = currentStrokePoints + StrokePoint(ch.position.x, ch.position.y)
                                    dragVersion++
                                }
                            } else {
                                if (dragged) {
                                    val finalStroke = currentStrokePoints
                                    if (finalStroke.size >= 2) {
                                        strokes.add(finalStroke)
                                        currentStrokePoints = emptyList()
                                    }
                                    currentStrokePoints = emptyList()
                                    onStrokeEnd()
                                } else {
                                    if (sx >= colLeftPx && sy <= punctBottomPx) {
                                        val idx = columnIndex(sy)
                                        if (idx == 4) {
                                            onButtonFeedback?.invoke("delete")
                                            if (strokes.isNotEmpty() || currentStrokePoints.isNotEmpty()) {
                                                // 尚未识别完的笔迹：退格只取消本次书写，
                                                // 并让在途识别结果失效，避免退格后候选才冒出来
                                                predictEpoch++
                                                lastStrokeEndMs = 0L
                                                strokes.clear()
                                                currentStrokePoints = emptyList()
                                                dragVersion++
                                            } else {
                                                onKeyPress("delete")
                                            }
                                        } else {
                                            val action = listOf("，", "。", "？", "！")[idx]
                                            onButtonFeedback?.invoke(action)
                                            onKeyPress(action)
                                        }
                                    } else if (sy >= h - barHPx) {
                                        val seg = w / 5.2f
                                        val idx = when {
                                            sx < seg -> 0; sx < seg * 1.7f -> 1
                                            sx < seg * 3.5f -> 2; sx < seg * 4.2f -> 3
                                            else -> 4
                                        }
                                        onButtonFeedback?.invoke(listOf("symbol", "number", "space", "ime_switch", "enter")[idx])
                                        onKeyPress(listOf("symbol", "number", "space", "ime_switch", "enter")[idx])
                                    }
                                }
                                pressedButton = -1
                                break
                            }
                        } while (true)
                    }
                }
        )
    }
}
