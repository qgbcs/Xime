package com.kingzcheung.xime.settings

import android.content.Context
import java.io.File

/**
 * qgb 分支独有：自动学习词的持久化（app 私有目录，rime 不加载，仅供候选栏内存注入）。
 * 从 PersonalDictManager 抽取，减少与上游 main 的代码纠缠。
 */
object AutoPhraseStore {
    private const val AUTO_PHRASE_DIR = "auto_phrase"

    private fun file(context: Context, schemaId: String): File {
        val safe = schemaId.replace(Regex("[^A-Za-z0-9_.-]"), "_")
        return File(File(context.filesDir, AUTO_PHRASE_DIR), "$safe.txt")
    }

    /**
     * 读取当前方案的自动学习词原始行（空行忽略）。
     * 新格式为 `input_code<TAB>word<TAB>score`，兼容旧格式 `word<TAB>score` 与裸词行。
     */
    fun load(context: Context, schemaId: String): List<String> {
        if (schemaId.isBlank()) return emptyList()
        val f = file(context.applicationContext, schemaId)
        if (!f.exists()) return emptyList()
        return try {
            f.readText(Charsets.UTF_8).lineSequence()
                .map { it.trimEnd('\r') }
                .filter { it.isNotEmpty() }
                .toList()
        } catch (_: Exception) {
            emptyList()
        }
    }

    /** 覆盖保存自动学习词（每行一条已格式化的记录，保持传入顺序）。 */
    fun save(context: Context, schemaId: String, phrases: List<String>) {
        val f = file(context.applicationContext, schemaId)
        f.parentFile?.mkdirs()
        val body = if (phrases.isEmpty()) "" else phrases.joinToString("\n") + "\n"
        f.writeText(body, Charsets.UTF_8)
    }
}
