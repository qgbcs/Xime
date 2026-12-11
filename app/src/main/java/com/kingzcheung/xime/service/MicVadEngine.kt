package com.kingzcheung.xime.service

import android.media.AudioFormat
import android.media.AudioRecord
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.media.MediaMuxer
import android.media.MediaRecorder
import org.json.JSONObject
import java.io.File
import java.io.FileOutputStream
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.log10
import kotlin.math.sqrt

/**
 * 环境声阈值采集（VAD 门控，仅有声段写盘）。
 *
 * AudioRecord(16k/单声道/16bit) 单流采集 → 每帧 RMS(dBFS) → 双阈值 + 迟滞
 * + hangover + pre-roll 判活 → 仅活跃段用 MediaCodec(AAC-LC) + MediaMuxer 写 .m4a。
 *
 * 只在 start() 之后才会创建线程与 AudioRecord；stop() 立即回收。未启动时
 * 本类不注册任何监听器、不持有唤醒锁、不产生任何后台任务，对耗电与性能零影响。
 */
internal class MicVadEngine(private val onStats: ((JSONObject) -> Unit)? = null) {

    // ---------- 可配置参数（RPC 传 JSON 覆盖，其余用默认值）----------
    private var dir = "/sdcard/msc"
    private var rate = 16000
    private var frameMs = 40
    private var startDb = -45.0
    private var stopDb = -50.0
    private var hangoverMs = 2000L
    private var prerollMs = 2000L
    private var minLenMs = 300L
    private var maxLenMs = 300_000L
    private var bitrate = 32000
    private var prefix = "msc"
    private var raw = false

    private val lock = Any()
    private val stopFlag = AtomicBoolean(false)
    private var initLatch = CountDownLatch(1)
    private var thread: Thread? = null

    @Volatile
    private var record: AudioRecord? = null

    @Volatile
    private var running = false

    @Volatile
    private var active = false

    @Volatile
    private var file = ""

    @Volatile
    private var lastFile = ""

    @Volatile
    private var files = 0

    @Volatile
    private var dropped = 0

    @Volatile
    private var bytes = 0L

    @Volatile
    private var lastDb = -120.0

    @Volatile
    private var peakDb = -120.0

    @Volatile
    private var micSilentMs = 0L

    @Volatile
    private var lastError = ""

    @Volatile
    private var startedAtMs = 0L

    @Volatile
    private var segStartMs = 0L

    @Volatile
    private var lastLoudMs = 0L

    @Volatile
    private var segFrames = 0

    private var notifyAtMs = 0L
    private var stateAtMs = 0L

    private var writer: SegmentWriter? = null

    // pre-roll 环形缓冲：预分配，稳态零分配，避免长时监听时的 GC 抖动
    private var ring = ByteArray(0)
    private var ringSlots = 0
    private var ringW = 0
    private var ringCount = 0

    private var frameSamples = 640
    private var frameBytes = 1280
    private var scratch = ByteArray(0)

    // ---------- 对外控制 ----------

    /** 启动采集；已运行时直接返回当前状态。 */
    fun start(paramsJson: String): JSONObject {
        synchronized(lock) {
            if (running) return snapshot()
            lastError = ""
            applyParams(paramsJson)
            frameSamples = maxOf(1, rate * frameMs / 1000)
            frameBytes = frameSamples * 2
            scratch = ByteArray(frameBytes)
            ringSlots = maxOf(1, (prerollMs / frameMs).toInt())
            ring = ByteArray(ringSlots * frameBytes)
            ringW = 0
            ringCount = 0
            files = 0
            dropped = 0
            bytes = 0L
            lastDb = -120.0
            peakDb = -120.0
            micSilentMs = 0L
            segFrames = 0
            active = false
            file = ""
            notifyAtMs = 0L
            stateAtMs = 0L
            startedAtMs = System.currentTimeMillis()
            initLatch = CountDownLatch(1)
            stopFlag.set(false)
            running = true
            val t = Thread({ runLoop() }, "mic-vad")
            t.isDaemon = true
            thread = t
            t.start()
        }
        // 等 AudioRecord 初始化结果，尽早把失败原因回给 RPC
        initLatch.await(2000, TimeUnit.MILLISECONDS)
        return snapshot()
    }

    /** 停止采集并关闭当前文件。 */
    fun stop(): JSONObject {
        stopFlag.set(true)
        try {
            record?.stop() // 解除 read() 阻塞
        } catch (_: Throwable) {
        }
        val t = thread
        if (t != null && t !== Thread.currentThread()) {
            try {
                t.join(4000)
            } catch (_: InterruptedException) {
            }
        }
        synchronized(lock) {
            endSegment()
            active = false
            file = ""
            running = false
            thread = null
        }
        return snapshot()
    }

    fun isRunning(): Boolean = running

    fun snapshot(): JSONObject {
        val now = System.currentTimeMillis()
        return JSONObject()
            .put("ok", lastError.isEmpty())
            .put("running", running)
            .put("active", active)
            .put("file", file)
            .put("last_file", lastFile)
            .put("files", files)
            .put("dropped_short", dropped)
            .put("bytes", bytes)
            .put("last_db", round1(lastDb))
            .put("peak_db", round1(peakDb))
            .put("mic_silent_s", round1(micSilentMs / 1000.0))
            .put("uptime_s", if (running) round1((now - startedAtMs) / 1000.0) else 0.0)
            .put("last_error", lastError)
            .put("dir", dir)
            .put(
                "params", JSONObject()
                    .put("dir", dir)
                    .put("rate", rate)
                    .put("frame_ms", frameMs)
                    .put("start_db", startDb)
                    .put("stop_db", stopDb)
                    .put("hangover_s", hangoverMs / 1000.0)
                    .put("preroll_s", prerollMs / 1000.0)
                    .put("min_len_s", minLenMs / 1000.0)
                    .put("max_len_s", maxLenMs / 1000.0)
                    .put("bitrate", bitrate)
                    .put("prefix", prefix)
                    .put("raw", raw)
            )
    }

    // ---------- 内部实现 ----------

    private fun applyParams(paramsJson: String) {
        val o = try {
            JSONObject(paramsJson.ifBlank { "{}" })
        } catch (_: Throwable) {
            JSONObject()
        }
        dir = o.optString("dir", dir).ifBlank { dir }
        rate = o.optInt("rate", rate).coerceIn(8000, 48000)
        frameMs = o.optInt("frame_ms", frameMs).coerceIn(10, 200)
        startDb = o.optDouble("start_db", startDb)
        stopDb = o.optDouble("stop_db", stopDb)
        if (stopDb > startDb) stopDb = startDb - 5.0
        hangoverMs = (o.optDouble("hangover_s", hangoverMs / 1000.0) * 1000).toLong().coerceAtLeast(0L)
        prerollMs = (o.optDouble("preroll_s", prerollMs / 1000.0) * 1000).toLong().coerceIn(0L, 10_000L)
        minLenMs = (o.optDouble("min_len_s", minLenMs / 1000.0) * 1000).toLong().coerceAtLeast(0L)
        maxLenMs = (o.optDouble("max_len_s", maxLenMs / 1000.0) * 1000).toLong().coerceAtLeast(5_000L)
        bitrate = o.optInt("bitrate", bitrate).coerceIn(8000, 192_000)
        prefix = o.optString("prefix", prefix).ifBlank { "msc" }
        raw = o.optBoolean("raw", raw)
    }

    private fun runLoop() {
        var ar: AudioRecord? = null
        try {
            val minBuf = AudioRecord.getMinBufferSize(
                rate, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT
            )
            val bufSize = maxOf(minBuf, frameBytes * 4)
            ar = AudioRecord(
                MediaRecorder.AudioSource.MIC, rate, AudioFormat.CHANNEL_IN_MONO,
                AudioFormat.ENCODING_PCM_16BIT, bufSize
            )
            if (ar.state != AudioRecord.STATE_INITIALIZED) {
                throw IllegalStateException("AudioRecord 初始化失败 state=${ar.state}")
            }
            record = ar
            ar.startRecording()
            initLatch.countDown()
            val buf = ShortArray(frameSamples)
            while (!stopFlag.get()) {
                val n = ar.read(buf, 0, frameSamples)
                if (n <= 0) {
                    if (n < 0) break else continue
                }
                handleFrame(buf, n, System.currentTimeMillis())
            }
        } catch (t: Throwable) {
            lastError = t.javaClass.simpleName + ": " + (t.message ?: "").take(160)
        } finally {
            try {
                endSegment()
            } catch (_: Throwable) {
            }
            active = false
            file = ""
            try {
                ar?.stop()
            } catch (_: Throwable) {
            }
            try {
                ar?.release()
            } catch (_: Throwable) {
            }
            record = null
            running = false
            initLatch.countDown()
            tick(System.currentTimeMillis(), force = true)
        }
    }

    private fun handleFrame(buf: ShortArray, n: Int, now: Long) {
        var sum = 0.0
        for (i in 0 until n) {
            val v = buf[i].toDouble()
            sum += v * v
        }
        val rms = sqrt(sum / n.coerceAtLeast(1))
        val db = if (rms <= 1.0) -120.0 else 20.0 * log10(rms / 32768.0)
        lastDb = db
        if (db > peakDb) peakDb = db
        if (db <= -100.0) micSilentMs += frameMs
        if (!active) {
            ringStore(buf, n)
            if (db >= startDb) beginSegment(now)
        } else {
            writeActive(buf, n)
            segFrames++
            if (db >= stopDb) {
                lastLoudMs = now
            } else if (now - lastLoudMs >= hangoverMs) {
                endSegment()
                tick(now)
                return
            }
            if (now - segStartMs >= maxLenMs) {
                endSegment()
                beginSegment(now)
            }
        }
        tick(now)
    }

    /** 静音期把整帧 PCM 写进预分配的环形缓冲（固定槽位，无声段不建文件不编码）。 */
    private fun ringStore(buf: ShortArray, n: Int) {
        if (n < frameSamples) scratch.fill(0)
        for (i in 0 until n) {
            val v = buf[i].toInt()
            scratch[i * 2] = (v and 0xFF).toByte()
            scratch[i * 2 + 1] = ((v shr 8) and 0xFF).toByte()
        }
        System.arraycopy(scratch, 0, ring, ringW * frameBytes, frameBytes)
        ringW = (ringW + 1) % ringSlots
        if (ringCount < ringSlots) ringCount++
    }

    private fun writeActive(buf: ShortArray, n: Int) {
        val w = writer ?: return
        if (n < frameSamples) scratch.fill(0)
        for (i in 0 until n) {
            val v = buf[i].toInt()
            scratch[i * 2] = (v and 0xFF).toByte()
            scratch[i * 2 + 1] = ((v shr 8) and 0xFF).toByte()
        }
        try {
            w.write(scratch, 0, n * 2)
        } catch (t: Throwable) {
            lastError = "write: " + t.javaClass.simpleName + ": " + (t.message ?: "").take(120)
            endSegment()
        }
    }

    private fun beginSegment(now: Long) {
        val outDir = File(dir)
        if (!outDir.isDirectory) outDir.mkdirs()
        // 毫秒级时间戳：同一秒内多段时不会互相覆盖（VAD 段长可短至 0.5s）
        val stamp = SimpleDateFormat("yyyyMMdd_HHmmss_SSS", Locale.US).format(Date(now))
        val path = File(outDir, prefix + "_" + stamp + if (raw) ".pcm" else ".m4a").absolutePath
        try {
            val w: SegmentWriter = if (raw) RawPcmWriter(path) else AacM4aWriter(path, rate, bitrate)
            // 先把 pre-roll（含触发帧）按时间顺序补进去
            val total = ringCount
            val start = if (ringCount < ringSlots) 0 else ringW
            for (k in 0 until total) {
                val off = ((start + k) % ringSlots) * frameBytes
                w.write(ring, off, frameBytes)
            }
            writer = w
            file = path
            active = true
            segStartMs = now
            lastLoudMs = now
            segFrames = total
            files += 1
        } catch (t: Throwable) {
            lastError = "writer: " + t.javaClass.simpleName + ": " + (t.message ?: "").take(120)
            writer = null
            active = false
            file = ""
        }
        ringW = 0
        ringCount = 0
    }

    private fun endSegment() {
        val w = writer ?: return
        writer = null
        val tooShort = segFrames * frameMs < minLenMs
        try {
            if (tooShort) {
                w.abort()
                dropped += 1
            } else {
                bytes += w.close()
                if (file.isNotEmpty()) lastFile = file
            }
        } catch (_: Throwable) {
            dropped += 1
        }
        active = false
        file = ""
        segFrames = 0
    }

    private fun tick(now: Long, force: Boolean = false) {
        if (force || now - notifyAtMs >= 2000) {
            notifyAtMs = now
            try {
                onStats?.invoke(snapshot())
            } catch (_: Throwable) {
            }
        }
        if (force || now - stateAtMs >= 5000) {
            stateAtMs = now
            try {
                File(dir, "rec_state.json").writeText(snapshot().toString())
            } catch (_: Throwable) {
            }
        }
    }

    private fun round1(v: Double): Double = Math.round(v * 10.0) / 10.0
}

/** 段落写盘抽象：AAC(.m4a) 与裸 PCM(.pcm) 共用同一套 VAD 门控逻辑。 */
private interface SegmentWriter {
    fun write(pcm: ByteArray, offset: Int, size: Int): Boolean
    fun close(): Long
    fun abort()
}

/**
 * raw=true 时使用：16k/mono/s16le 裸 PCM 直写盘，供 ASR 直接喂数据。
 * 无编码器、无 muxer，CPU 占用比 AAC 更低（每帧一次 write 系统调用）。
 */
private class RawPcmWriter(path: String) : SegmentWriter {

    private val file = File(path)
    private val out = FileOutputStream(file)
    private var bytes = 0L

    override fun write(pcm: ByteArray, offset: Int, size: Int): Boolean {
        if (size <= 0) return false
        return try {
            out.write(pcm, offset, size)
            bytes += size
            true
        } catch (_: Throwable) {
            false
        }
    }

    override fun close(): Long {
        try {
            out.flush()
            out.close()
        } catch (_: Throwable) {
        }
        return bytes
    }

    override fun abort() {
        try {
            out.close()
        } catch (_: Throwable) {
        }
        try {
            file.delete()
        } catch (_: Throwable) {
        }
    }
}

/** 把 16bit PCM 增量编码成 AAC-LC 的 .m4a。 */
private class AacM4aWriter(path: String, private val rate: Int, bitrate: Int) : SegmentWriter {

    private val info = MediaCodec.BufferInfo()
    private val codec: MediaCodec
    private val muxer: MediaMuxer
    private val file = File(path)
    private var track = -1
    private var muxerStarted = false
    private var closed = false
    private var ptsUs = 0L

    var bytes = 0L
        private set

    init {
        val fmt = MediaFormat.createAudioFormat(MediaFormat.MIMETYPE_AUDIO_AAC, rate, 1).apply {
            setInteger(MediaFormat.KEY_AAC_PROFILE, MediaCodecInfo.CodecProfileLevel.AACObjectLC)
            setInteger(MediaFormat.KEY_BIT_RATE, bitrate)
            setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, 16384)
        }
        muxer = MediaMuxer(path, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4)
        codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_AUDIO_AAC)
        codec.configure(fmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
        codec.start()
    }

    override fun write(pcm: ByteArray, offset: Int, size: Int): Boolean {
        if (closed || size <= 0) return false
        val idx = codec.dequeueInputBuffer(10_000)
        if (idx < 0) return false
        val ib = codec.getInputBuffer(idx) ?: return false
        ib.clear()
        ib.put(pcm, offset, size)
        codec.queueInputBuffer(idx, 0, size, ptsUs, 0)
        ptsUs += size / 2 * 1_000_000L / rate
        drain(false)
        return true
    }

    private fun drain(eos: Boolean) {
        val limit = if (eos) 2000 else 8
        for (i in 0 until limit) {
            val oi = codec.dequeueOutputBuffer(info, if (eos) 20_000L else 0L)
            if (oi == MediaCodec.INFO_TRY_AGAIN_LATER) {
                if (eos) continue else return
            }
            if (oi == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                if (!muxerStarted) {
                    track = muxer.addTrack(codec.outputFormat)
                    muxer.start()
                    muxerStarted = true
                }
                continue
            }
            if (oi < 0) continue
            val ob = codec.getOutputBuffer(oi)
            if (muxerStarted && info.size > 0 && ob != null) {
                ob.position(info.offset)
                ob.limit(info.offset + info.size)
                muxer.writeSampleData(track, ob, info)
                bytes += info.size
            }
            codec.releaseOutputBuffer(oi, false)
            if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) return
        }
    }

    override fun close(): Long {
        if (closed) return bytes
        closed = true
        try {
            val idx = codec.dequeueInputBuffer(30_000)
            if (idx >= 0) {
                codec.queueInputBuffer(idx, 0, 0, ptsUs, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
            }
            drain(true)
        } catch (_: Throwable) {
        } finally {
            try {
                codec.stop()
            } catch (_: Throwable) {
            }
            try {
                codec.release()
            } catch (_: Throwable) {
            }
            if (muxerStarted) {
                try {
                    muxer.stop()
                    muxer.release()
                } catch (_: Throwable) {
                }
            }
        }
        return bytes
    }

    override fun abort() {
        if (closed) return
        closed = true
        try {
            codec.stop()
            codec.release()
        } catch (_: Throwable) {
        }
        if (muxerStarted) {
            try {
                muxer.stop()
                muxer.release()
            } catch (_: Throwable) {
            }
        }
        try {
            file.delete()
        } catch (_: Throwable) {
        }
    }
}
