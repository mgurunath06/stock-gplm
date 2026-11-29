package com.jaitralabs.stockgplm

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import java.time.Duration
import java.time.LocalDate
import java.time.OffsetDateTime

enum class AlertKind(val wireValue: String) { SIGNAL("signal"), DRIFT("drift"), SYSTEM("system") }

data class AlertFilters(
    val kind: AlertKind? = null,
    val strategy: String = "",
    val symbol: String = "",
    val from: String = "",
    val to: String = "",
) {
    fun cacheKey(): String = listOf(kind?.wireValue.orEmpty(), strategy, symbol, from, to).joinToString("|")
}

@Serializable
data class AlertHistoryRow(
    val seq: Long,
    val id: String,
    val kind: String,
    val time: String = "",
    val symbol: String = "",
    val side: String = "Long",
    val strategy: String = "",
    val timeframe: String = "",
    val entry: Double? = null,
    val stop: Double? = null,
    val target: Double? = null,
    val shadow: Boolean = false,
    val pushed: Boolean = false,
    val outcome: String? = null,
    @SerialName("net_r") val netR: Double? = null,
) {
    val sideArrow: String get() = if (side.equals("Short", true)) "SHORT ↓" else "LONG ↑"
    val marker: String? get() = if (shadow) "Shadow" else null
}

@Serializable
data class AlertsPage(
    val alerts: List<AlertHistoryRow> = emptyList(),
    @SerialName("next_cursor") val nextCursor: String? = null,
    @SerialName("has_more") val hasMore: Boolean = false,
)

@Serializable
data class JournalTrade(
    @SerialName("signal_id") val signalId: String,
    @SerialName("taken_at") val takenAt: String = "",
    val symbol: String = "",
    val side: String = "Long",
    val strategy: String = "",
    val timeframe: String = "",
    @SerialName("entry_time") val entryTime: String = "",
    val entry: Double? = null,
    @SerialName("exit_time") val exitTime: String? = null,
    val exit: Double? = null,
    @SerialName("exit_reason") val exitReason: String? = null,
    @SerialName("net_r") val netR: Double? = null,
    @SerialName("holding_seconds") val holdingSeconds: Long? = null,
    val note: String = "",
)

@Serializable
data class WeeklySummary(
    @SerialName("week_start") val weekStart: String = "",
    val trades: Int = 0,
    val wins: Int = 0,
    @SerialName("win_rate") val winRate: Double? = null,
    @SerialName("average_net_r") val averageNetR: Double? = null,
    @SerialName("best_net_r") val bestNetR: Double? = null,
    @SerialName("worst_net_r") val worstNetR: Double? = null,
)

@Serializable
data class JournalPayload(
    val journal: List<JournalTrade> = emptyList(),
    @SerialName("weekly_summary") val weeklySummary: WeeklySummary = WeeklySummary(),
)

object AlertPaging {
    fun merge(existing: List<AlertHistoryRow>, page: List<AlertHistoryRow>): List<AlertHistoryRow> =
        (existing + page).associateBy(AlertHistoryRow::id).values.sortedByDescending(AlertHistoryRow::seq)
}

object AlertFilterRules {
    fun apply(rows: List<AlertHistoryRow>, filters: AlertFilters): List<AlertHistoryRow> = rows.filter { row ->
        (filters.kind == null || row.kind == filters.kind.wireValue) &&
            (filters.strategy.isBlank() || row.strategy.equals(filters.strategy, true)) &&
            (filters.symbol.isBlank() || row.symbol.equals(filters.symbol, true)) &&
            (filters.from.isBlank() || row.time.take(10) >= filters.from) &&
            (filters.to.isBlank() || row.time.take(10) <= filters.to)
    }
}

object WeeklySummaryMath {
    fun calculate(rows: List<JournalTrade>, weekStart: LocalDate): WeeklySummary {
        val weekEnd = weekStart.plusDays(7)
        val values = rows.filter {
            it.exitTime?.take(10)?.let(LocalDate::parse)?.let { day -> day >= weekStart && day < weekEnd } == true
        }.mapNotNull(JournalTrade::netR)
        return WeeklySummary(
            weekStart = weekStart.toString(),
            trades = values.size,
            wins = values.count { it > 0.0 },
            winRate = if (values.isEmpty()) null else values.count { it > 0.0 }.toDouble() / values.size,
            averageNetR = if (values.isEmpty()) null else values.average(),
            bestNetR = values.maxOrNull(),
            worstNetR = values.minOrNull(),
        )
    }
}

class AlertJournalViewModel(private val json: Json = Json { ignoreUnknownKeys = true }) {
    fun alerts(payload: String): AlertsPage = json.decodeFromString(payload)
    fun journal(payload: String): JournalPayload = json.decodeFromString(payload)

    fun holdingLabel(seconds: Long?): String = when {
        seconds == null -> "Open"
        seconds < 3_600 -> "${seconds / 60}m"
        else -> "${seconds / 3_600}h ${(seconds % 3_600) / 60}m"
    }

    fun derivedHoldingSeconds(entry: String, exit: String?): Long? = try {
        if (exit == null) null else Duration.between(OffsetDateTime.parse(entry), OffsetDateTime.parse(exit)).seconds
    } catch (_: Exception) {
        null
    }
}

class JournalController(private val confirmations: ConfirmationHelper) {
    suspend fun requestNote(signalId: String, note: String, idempotencyKey: String): PendingConfirmation =
        confirmations.request(
            "api/v1/journal/$signalId/note",
            buildJsonObject { put("note", note) },
            idempotencyKey,
        )

    suspend fun confirm(pending: PendingConfirmation, idempotencyKey: String): JsonElement =
        confirmations.confirm(pending, idempotencyKey)

    fun countdown(pending: PendingConfirmation): ConfirmationCountdown = confirmations.countdown(pending)
}
