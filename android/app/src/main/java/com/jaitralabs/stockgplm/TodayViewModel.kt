package com.jaitralabs.stockgplm

import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json

enum class ReadinessTone { GREEN, AMBER, RED }

data class TodayFilters(
    val timeframes: Set<String> = DEFAULT_TIMEFRAMES,
    val showLong: Boolean = true,
    val showShort: Boolean = true,
    val watchlist: String = "nifty200",
) {
    companion object {
        val DEFAULT_TIMEFRAMES = linkedSetOf("5m", "15m", "30m", "60m", "1d", "1w")
    }
}

data class TodaySignal(
    val symbol: String,
    val side: String,
    val strategy: String,
    val timeframe: String,
    val time: String,
    val entry: Double?,
    val stop: Double?,
    val target: Double?,
    val riskReward: Double?,
    val shadow: Boolean,
    val earlierFiresLine: String,
    val outcome: String?,
    val netR: Double?,
) {
    val isClosed: Boolean get() = outcome != null
}

data class TodayState(
    val date: String = "",
    val readinessText: String = "Readiness unknown",
    val readinessTone: ReadinessTone = ReadinessTone.AMBER,
    val watchlists: List<WatchlistItem> = emptyList(),
    val indices: List<IndexItem> = emptyList(),
    val sectors: List<SectorItem> = emptyList(),
    val decisionsCount: Int = 0,
    val openSignals: List<TodaySignal> = emptyList(),
    val closedSignals: List<TodaySignal> = emptyList(),
    val filters: TodayFilters = TodayFilters(),
    val offlineLabel: String? = null,
    val refreshing: Boolean = false,
    val error: String? = null,
) {
    val isEmpty: Boolean get() = openSignals.isEmpty() && closedSignals.isEmpty()
}

data class WatchlistItem(val key: String, val label: String, val available: Boolean)
data class IndexItem(
    val name: String,
    val available: Boolean,
    val last: Double?,
    val changePct: Double?,
    val sparkline: List<Double>,
    val trendVsEma20: String?,
)
data class SectorItem(val name: String, val changePct: Double, val signalCount: Int)

/** Plain Kotlin reducer. Android and Compose types deliberately stay out of this class. */
class TodayViewModel(
    private val json: Json = Json { ignoreUnknownKeys = true },
) {
    fun reduce(
        payload: String,
        filters: TodayFilters = TodayFilters(),
        repositoryState: RepositoryState? = null,
    ): TodayState {
        val source = json.decodeFromString<TodayPayload>(payload)
        val symbols = source.watchlists[filters.watchlist]?.symbols
            ?.map(::normalSymbol)
            ?.toSet()
            .orEmpty()
        val constrainToWatchlist = source.watchlists[filters.watchlist]?.available == true
        val ordered = source.signals.sortedBy { it.signalTime() }
        val earlierBySignal = mutableMapOf<SignalWire, Int>()
        val seenBySymbol = mutableMapOf<String, Int>()
        ordered.forEach { row ->
            val symbol = normalSymbol(row.symbol)
            earlierBySignal[row] = seenBySymbol[symbol] ?: 0
            seenBySymbol[symbol] = (seenBySymbol[symbol] ?: 0) + 1
        }
        val visible = source.signals.asSequence()
            .filter { it.timeframeValue() in filters.timeframes }
            .filter { row ->
                when (row.sideValue()) {
                    "Short" -> filters.showShort
                    else -> filters.showLong
                }
            }
            .filter { !constrainToWatchlist || normalSymbol(it.symbol) in symbols }
            .map { it.toSignal(earlierBySignal[it] ?: 0) }
            .sortedByDescending { it.time }
            .toList()
        return TodayState(
            date = source.date,
            readinessText = source.readiness.message.ifBlank { source.readiness.state },
            readinessTone = readinessTone(source.readiness.status),
            watchlists = source.watchlists.map { (key, item) ->
                WatchlistItem(key, item.label, item.available || key == "my")
            },
            indices = source.indices.map {
                IndexItem(it.name, it.available, it.last, it.changePct, it.sparkline, it.trendVsEma20)
            },
            sectors = source.sectors.map { SectorItem(it.name, it.changePct ?: 0.0, it.signalCount) },
            decisionsCount = source.decisions.size,
            openSignals = visible.filterNot(TodaySignal::isClosed),
            closedSignals = visible.filter(TodaySignal::isClosed),
            filters = filters,
            offlineLabel = repositoryState?.status,
            refreshing = repositoryState?.refreshing == true,
        )
    }

    fun reset(payload: String, repositoryState: RepositoryState? = null): TodayState =
        reduce(payload, TodayFilters(), repositoryState)

    fun failed(previous: TodayState, repositoryState: RepositoryState, message: String): TodayState =
        previous.copy(
            offlineLabel = repositoryState.status,
            refreshing = repositoryState.refreshing,
            error = message,
        )

    companion object {
        fun readinessTone(value: String): ReadinessTone = when (value.lowercase()) {
            "green", "ready", "ok", "passed" -> ReadinessTone.GREEN
            "red", "failed", "error" -> ReadinessTone.RED
            else -> ReadinessTone.AMBER
        }
    }
}

@Serializable
private data class TodayPayload(
    val date: String = "",
    val readiness: ReadinessWire = ReadinessWire(),
    val watchlists: Map<String, WatchlistWire> = emptyMap(),
    val indices: List<IndexWire> = emptyList(),
    val sectors: List<SectorWire> = emptyList(),
    val signals: List<SignalWire> = emptyList(),
    val decisions: List<DecisionWire> = emptyList(),
)

@Serializable
private data class ReadinessWire(
    val status: String = "amber",
    val state: String = "unknown",
    val message: String = "Readiness unknown",
)

@Serializable
private data class WatchlistWire(
    val label: String = "",
    val available: Boolean = false,
    val symbols: List<String> = emptyList(),
)

@Serializable
private data class IndexWire(
    val name: String = "",
    val available: Boolean = false,
    val last: Double? = null,
    @kotlinx.serialization.SerialName("change_pct") val changePct: Double? = null,
    val sparkline: List<Double> = emptyList(),
    @kotlinx.serialization.SerialName("trend_vs_ema20") val trendVsEma20: String? = null,
)

@Serializable
private data class SectorWire(
    val name: String = "",
    @kotlinx.serialization.SerialName("change_pct") val changePct: Double? = null,
    @kotlinx.serialization.SerialName("signal_count") val signalCount: Int = 0,
)

@Serializable
private class DecisionWire

@Serializable
private data class SignalWire(
    val symbol: String = "",
    val side: String? = null,
    val direction: String? = null,
    val strategy: String? = null,
    @kotlinx.serialization.SerialName("strategy_id") val strategyId: String? = null,
    @kotlinx.serialization.SerialName("strategy_state") val strategyState: String? = null,
    val timeframe: String? = null,
    val tf: String? = null,
    @kotlinx.serialization.SerialName("bar_time") val barTime: String? = null,
    val time: String? = null,
    @kotlinx.serialization.SerialName("entry_time") val entryTime: String? = null,
    @kotlinx.serialization.SerialName("exit_time") val exitTime: String? = null,
    val entry: Double? = null,
    @kotlinx.serialization.SerialName("entry_price") val entryPrice: Double? = null,
    val stop: Double? = null,
    @kotlinx.serialization.SerialName("stop_price") val stopPrice: Double? = null,
    val target: Double? = null,
    @kotlinx.serialization.SerialName("target_price") val targetPrice: Double? = null,
    val r: Double? = null,
    @kotlinx.serialization.SerialName("risk_reward") val riskReward: Double? = null,
    val status: String? = null,
    val outcome: String? = null,
    @kotlinx.serialization.SerialName("exit_reason") val exitReason: String? = null,
    @kotlinx.serialization.SerialName("exit_type") val exitType: String? = null,
    @kotlinx.serialization.SerialName("net_r") val netR: Double? = null,
    @kotlinx.serialization.SerialName("r_multiple") val rMultiple: Double? = null,
) {
    fun timeframeValue(): String = timeframe ?: tf.orEmpty()
    fun signalTime(): String = barTime ?: time ?: entryTime ?: exitTime.orEmpty()
    fun sideValue(): String = if ((side ?: direction).orEmpty().lowercase() in setOf("short", "sell", "bearish", "down")) {
        "Short"
    } else {
        "Long"
    }

    fun toSignal(earlierCount: Int): TodaySignal {
        val rawOutcome = outcome ?: exitReason ?: exitType
        val isClosed = status.orEmpty().lowercase() in setOf("closed", "exited", "complete") ||
            exitTime != null || rawOutcome != null
        return TodaySignal(
            symbol = normalSymbol(symbol),
            side = sideValue(),
            strategy = strategy ?: strategyId ?: "Unknown strategy",
            timeframe = timeframeValue(),
            time = signalTime(),
            entry = entry ?: entryPrice,
            stop = stop ?: stopPrice,
            target = target ?: targetPrice,
            riskReward = r ?: riskReward,
            shadow = strategyState.equals("Shadow", ignoreCase = true) ||
                (strategy ?: strategyId).orEmpty().contains("shadow", ignoreCase = true),
            earlierFiresLine = if (earlierCount == 0) {
                "No earlier fires on ${normalSymbol(symbol)} today"
            } else {
                "$earlierCount earlier ${if (earlierCount == 1) "fire" else "fires"} on ${normalSymbol(symbol)} today"
            },
            outcome = if (isClosed) outcomeLabel(rawOutcome) else null,
            netR = netR ?: rMultiple,
        )
    }
}

private fun outcomeLabel(value: String?): String = when (value.orEmpty().lowercase().replace('_', ' ')) {
    "target", "target hit", "take profit" -> "Target"
    "stop", "stop hit", "stop loss" -> "Stop"
    "time", "time exit", "square off", "square-off" -> "Time exit"
    "" -> "Closed"
    else -> value.orEmpty().replaceFirstChar(Char::uppercase)
}

private fun normalSymbol(value: String): String = value.uppercase().removeSuffix("-EQ")
