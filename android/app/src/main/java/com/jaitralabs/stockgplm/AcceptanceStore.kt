package com.jaitralabs.stockgplm

import android.content.Context
import java.time.Instant
import java.util.Base64

class AcceptanceStore(private val context: Context) {
    companion object {
        private const val FILE_NAME = "android-acceptance.tsv"
    }

    @Synchronized
    fun load(): List<AcceptanceResult> = try {
        context.openFileInput(FILE_NAME).bufferedReader(Charsets.UTF_8).useLines { lines ->
            lines.mapNotNull(::decode).toList()
        }
    } catch (_: Exception) {
        emptyList()
    }

    @Synchronized
    fun save(results: Collection<AcceptanceResult>) {
        context.openFileOutput(FILE_NAME, Context.MODE_PRIVATE).bufferedWriter(Charsets.UTF_8).use { output ->
            results.forEach { output.appendLine(encode(it)) }
        }
    }

    @Synchronized
    fun recordLatency(message: String, extras: Map<String, String>, arrival: Instant = Instant.now()) {
        val candleClose = CandleCloseTimestampParser.parse(message, extras) ?: return
        val model = AcceptanceChecklistModel(load())
        model.recordLatency(candleClose, arrival)
        save(model.allResults())
    }

    private fun encode(result: AcceptanceResult): String = listOf(
        result.checkId,
        result.status.name,
        result.recordedAt.toString(),
        result.latencyMillis?.toString().orEmpty(),
        Base64.getUrlEncoder().withoutPadding().encodeToString(result.note.toByteArray(Charsets.UTF_8)),
    ).joinToString("\t")

    private fun decode(line: String): AcceptanceResult? = runCatching {
        val fields = line.split('\t')
        AcceptanceResult(
            checkId = fields[0],
            status = AcceptanceStatus.valueOf(fields[1]),
            recordedAt = Instant.parse(fields[2]),
            latencyMillis = fields[3].takeIf(String::isNotBlank)?.toLong(),
            note = String(Base64.getUrlDecoder().decode(fields[4]), Charsets.UTF_8),
        )
    }.getOrNull()
}
