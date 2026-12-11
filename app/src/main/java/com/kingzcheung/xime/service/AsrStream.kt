package com.kingzcheung.xime.service

import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.content.ServiceConnection
import android.os.IBinder
import com.kingzcheung.xime.speech.AsrModelManager
import org.json.JSONObject
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

/**
 * 离线语音识别（:asr 进程）的同步门面，供 Python/RPC 直接调用。
 *
 * 只在 [start] 被调用时才 bindService、才加载模型；未调用时本类不持有 binder、
 * 不起线程、不占内存，对耗电与系统性能零影响。
 *
 * 一次一句话的典型调用：
 * ```
 * if (AsrStream.start(ctx, "", false)) {
 *     AsrStream.push(pcmBytes)          // 16k / mono / s16le
 *     val text = AsrStream.finish(8000) // 最终识别文本（失败返回空串）
 *     AsrStream.release()
 * }
 * ```
 * 所有入口都不向外抛异常：失败只记录 [lastError] 并返回 false/空串，
 * 避免把识别问题传导到 MQTT/RPC 主流程。
 */
class AsrStream {

    companion object {

        @Volatile
        private var ctx: Context? = null

        @Volatile
        private var service: IInferenceAsrService? = null

        @Volatile
        private var bound = false

        @Volatile
        private var partial = ""

        @Volatile
        private var finalText = ""

        @Volatile
        private var lastError = ""

        @Volatile
        private var pushFail = 0

        @Volatile
        private var modelDirUsed = ""

        private var bindLatch = CountDownLatch(1)
        private var finalLatch = CountDownLatch(1)

        private val callback = object : IInferenceAsrCallback.Stub() {
            override fun onPartialResult(text: String) {
                partial = text ?: ""
            }

            override fun onFinalResult(text: String) {
                finalText = text ?: ""
                finalLatch.countDown()
            }

            override fun onError(message: String) {
                lastError = message ?: ""
                finalLatch.countDown()
            }
        }

        private val connection = object : ServiceConnection {
            override fun onServiceConnected(name: ComponentName, binder: IBinder) {
                service = IInferenceAsrService.Stub.asInterface(binder)
                bound = true
                bindLatch.countDown()
            }

            override fun onServiceDisconnected(name: ComponentName) {
                service = null
                bound = false
            }

            override fun onBindingDied(name: ComponentName) {
                service = null
                bound = false
                bindLatch.countDown()
            }
        }

        private fun ensureBound(context: Context): Boolean {
            if (bound && service != null) return true
            try {
                ctx = context.applicationContext ?: context
                bindLatch = CountDownLatch(1)
                val ok = context.bindService(
                    Intent(context, AsrInferenceService::class.java),
                    connection,
                    Context.BIND_AUTO_CREATE
                )
                if (!ok) {
                    lastError = "bind_failed: bindService 返回 false"
                    return false
                }
                val connected = bindLatch.await(5, TimeUnit.SECONDS)
                if (!connected || service == null) {
                    lastError = "bind_timeout: :asr 服务 5s 内未连接"
                    return false
                }
                return true
            } catch (t: Throwable) {
                lastError = "bind: " + t.javaClass.simpleName + ": " + (t.message ?: "").take(120)
                return false
            }
        }

        /** 开始一次识别会话；modelDir 为空时用应用里已选择的模型目录。 */
        @JvmStatic
        fun start(context: Context, modelDir: String, keepAlive: Boolean): Boolean {
            lastError = ""
            partial = ""
            finalText = ""
            pushFail = 0
            finalLatch = CountDownLatch(1)
            try {
                if (!ensureBound(context)) return false
                val svc = service ?: return false
                var dir = modelDir
                if (dir.isBlank()) {
                    dir = try {
                        AsrModelManager(context).getSelectedModelDir()?.absolutePath ?: ""
                    } catch (_: Throwable) {
                        ""
                    }
                }
                if (dir.isBlank()) {
                    lastError = "no_model: 未找到可用的 ASR 模型目录"
                    return false
                }
                modelDirUsed = dir
                try {
                    svc.setKeepModelAlive(keepAlive)
                } catch (_: Throwable) {
                }
                val ok = svc.startAsr(dir, callback)
                if (!ok) lastError = "start_asr_failed: 模型加载失败 $dir"
                return ok
            } catch (t: Throwable) {
                lastError = "start: " + t.javaClass.simpleName + ": " + (t.message ?: "").take(120)
                return false
            }
        }

        /** 推一段 16k/mono/s16le PCM；失败只记错误，不抛。 */
        @JvmStatic
        fun push(pcm: ByteArray): Boolean {
            if (pcm.isEmpty()) return false
            return try {
                val svc = service ?: return false
                svc.pushAsrAudio(pcm)
                true
            } catch (t: Throwable) {
                if (pushFail < 3) {
                    pushFail++
                    lastError = "push: " + t.javaClass.simpleName + ": " + (t.message ?: "").take(120)
                }
                false
            }
        }

        /** 结束识别并返回最终文本；回调未到时退回 stopAsr() 的返回值。 */
        @JvmStatic
        fun finish(timeoutMs: Long): String {
            return try {
                val svc = service ?: return ""
                val ret = try {
                    svc.stopAsr() ?: ""
                } catch (_: Throwable) {
                    ""
                }
                // stopAsr() 同步返回最终文本（回调此时已被服务端置空），
                // 只有它为空时才短暂等回调，避免白等满超时。
                if (ret.isBlank() && finalText.isBlank()) {
                    finalLatch.await(minOf(timeoutMs.coerceIn(200L, 60_000L), 1200L), TimeUnit.MILLISECONDS)
                }
                val text = if (ret.isNotBlank()) ret else finalText
                finalText = ""
                partial = ""
                text
            } catch (t: Throwable) {
                lastError = "finish: " + t.javaClass.simpleName + ": " + (t.message ?: "").take(120)
                ""
            }
        }

        @JvmStatic
        fun cancel() {
            try {
                service?.cancelAsr()
            } catch (_: Throwable) {
            }
            finalLatch.countDown()
        }

        /** 释放模型并断开 :asr 服务（长时无语音时调用，省电）。 */
        @JvmStatic
        fun release() {
            try {
                service?.releaseAsr()
            } catch (_: Throwable) {
            }
            val c = ctx
            if (c != null && bound) {
                try {
                    c.unbindService(connection)
                } catch (_: Throwable) {
                }
            }
            bound = false
            service = null
            ctx = null
        }

        @JvmStatic
        fun status(): String = JSONObject()
            .put("ok", lastError.isEmpty())
            .put("bound", bound)
            .put("model_dir", modelDirUsed)
            .put("partial", partial)
            .put("final", finalText)
            .put("last_error", lastError)
            .toString()
    }
}
