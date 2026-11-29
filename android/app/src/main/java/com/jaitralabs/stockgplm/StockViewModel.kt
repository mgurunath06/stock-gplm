package com.jaitralabs.stockgplm

import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.booleanOrNull
import kotlinx.serialization.json.contentOrNull
import kotlinx.serialization.json.doubleOrNull
import java.time.DayOfWeek
import java.time.Instant
import java.time.LocalTime
import java.time.ZoneId

@Serializable
data class StockCandle(
    val time: String,
    val open: Double,
    val high: Double,
    val low: Double,
    val close: Double,
    val volume: Double = 0.0,
    val ema13: Double? = null,
    val ema20: Double? = null,
    val ema200: Double? = null,
)

@Serializable
data class StockFire(
    val seq: Long = 0,
    val key: String = "",
    val signal_id: String = "",
    val strategy: String = "",
    val strategy_version: JsonElement = JsonNull,
    val state: String = "Active",
    val side: String = "Long",
    val time: String = "",
    val bar_time: String = "",
    val timeframe: String = "",
    val entry: Double? = null,
    val entry_price: Double? = null,
    val outcome: String = "Open",
    val net_r: Double? = null,
) {
    val entryValue: Double? get() = entry ?: entry_price
    val markerTime: String get() = bar_time.ifBlank { time }
    val strategyVersion: String get() = strategy_version.displayText()
    val isShadow: Boolean get() = state.equals("Shadow", ignoreCase = true)
    val isShort: Boolean get() = side.equals("Short", ignoreCase = true)
}

@Serializable
data class TradePlan(
    val strategy: String = "",
    val state: String = "Active",
    val side: String = "Long",
    val entry: Double,
    val stop: Double,
    val target: Double,
    val r: Double? = null,
    val size_hint: String = "",
    val source: String = "",
)

@Serializable
private data class StockBarsPayload(
    val symbol: String = "",
    val timeframe: String = "15m",
    val candles: List<StockCandle> = emptyList(),
)

@Serializable
private data class StockFiresPayload(
    val symbol: String = "",
    val fires: List<StockFire> = emptyList(),
    val open_plan: TradePlan? = null,
)

@Serializable
private data class StockDetailPayload(
    val symbol: String = "",
)

@Serializable
private data class WhyPayload(
    val ok: Boolean = false,
    val trace: WhyTrace? = null,
)

@Serializable
data class WhyTrace(
    val bar: String = "",
    val conditions: List<WhyCondition> = emptyList(),
)

@Serializable
data class WhyCondition(
    val expression: String = "",
    val result: JsonElement = JsonNull,
    val value: JsonElement = JsonNull,
    val left: JsonElement = JsonNull,
    val right: JsonElement = JsonNull,
) {
    val passed: Boolean? get() = (result as? JsonPrimitive)?.booleanOrNull
    val displayValue: String get() = when {
        value !is JsonNull -> value.displayText()
        left !is JsonNull || right !is JsonNull -> "${left.displayText()} / ${right.displayText()}"
        else -> ""
    }
}

data class StockScreenState(
    val symbol: String = "",
    val timeframe: String = "15m",
    val candles: List<StockCandle> = emptyList(),
    val fires: List<StockFire> = emptyList(),
    val openPlan: TradePlan? = null,
    val why: WhyTrace? = null,
    val refreshing: Boolean = false,
    val offlineLabel: String? = null,
    val error: String? = null,
) {
    val lastPrice: Double? get() = candles.lastOrNull()?.close
    val percentChange: Double? get() {
        if (candles.size < 2) return null
        val previous = candles[candles.lastIndex - 1].close
        return if (previous == 0.0) null else (candles.last().close - previous) / previous * 100.0
    }
    val latestFire: StockFire? get() = fires.lastOrNull()
}

class StockViewModel(
    private val json: Json = Json { ignoreUnknownKeys = true },
) {
    fun stockSymbol(payload: String): String = json.decodeFromString<StockDetailPayload>(payload).symbol

    fun applyBars(previous: StockScreenState, payload: String): StockScreenState {
        val data = json.decodeFromString<StockBarsPayload>(payload)
        return previous.copy(
            symbol = data.symbol.ifBlank { previous.symbol },
            timeframe = data.timeframe,
            candles = data.candles,
            error = null,
        )
    }

    fun applyFires(previous: StockScreenState, payload: String): StockScreenState {
        val data = json.decodeFromString<StockFiresPayload>(payload)
        return previous.copy(
            symbol = data.symbol.ifBlank { previous.symbol },
            fires = data.fires.sortedWith(compareBy(StockFire::time, StockFire::seq)),
            openPlan = data.open_plan,
            why = null,
            error = null,
        )
    }

    fun applyWhy(previous: StockScreenState, payload: String): StockScreenState =
        previous.copy(why = json.decodeFromString<WhyPayload>(payload).trace, error = null)

    fun repositoryStatus(previous: StockScreenState, repository: RepositoryState): StockScreenState =
        previous.copy(
            refreshing = repository.refreshing,
            offlineLabel = repository.status.takeIf { repository.offline },
        )

    fun failed(previous: StockScreenState, message: String): StockScreenState =
        previous.copy(refreshing = false, error = message)
}

object StockRefreshPolicy {
    private val open = LocalTime.of(9, 15)
    private val close = LocalTime.of(15, 30)

    fun isMarketHours(
        instant: Instant,
        zoneId: ZoneId = ZoneId.of("Asia/Kolkata"),
    ): Boolean {
        val local = instant.atZone(zoneId)
        if (local.dayOfWeek in setOf(DayOfWeek.SATURDAY, DayOfWeek.SUNDAY)) return false
        return !local.toLocalTime().isBefore(open) && local.toLocalTime().isBefore(close)
    }
}

object OrderTicketBuilder {
    fun build(symbol: String, plan: TradePlan, quantity: String = "ENTER QUANTITY"): String = buildString {
        appendLine("Broker: Shoonya")
        appendLine("Exchange: NSE")
        appendLine("Symbol: ${symbol.uppercase().removeSuffix("-EQ")}")
        appendLine("Side: ${if (plan.side.equals("Short", true)) "SELL" else "BUY"}")
        appendLine("Quantity: $quantity")
        appendLine("Order type: LIMIT")
        appendLine("Limit price: ${plan.entry}")
        appendLine("Stop: ${plan.stop}")
        appendLine("Target: ${plan.target}")
        append("Review in Shoonya before placing. This app never places an order.")
    }
}

object StockUniverseParser {
    private val json = Json { ignoreUnknownKeys = true }

    fun symbols(signalsPayload: String): List<String> = runCatching {
        json.parseToJsonElement(signalsPayload).jsonObject["signals"]?.jsonArray.orEmpty()
            .mapNotNull { row ->
                row.jsonObject["symbol"]?.let { (it as? JsonPrimitive)?.contentOrNull }
            }
            .map { it.uppercase().removeSuffix("-EQ") }
            .filter(String::isNotBlank)
            .distinct()
            .sorted()
    }.getOrDefault(emptyList())
}

private fun JsonElement.displayText(): String = when (this) {
    JsonNull -> ""
    is JsonPrimitive -> contentOrNull ?: doubleOrNull?.toString().orEmpty()
    else -> toString()
}
