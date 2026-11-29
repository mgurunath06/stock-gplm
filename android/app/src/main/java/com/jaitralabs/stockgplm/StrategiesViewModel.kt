package com.jaitralabs.stockgplm

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonElement
import kotlinx.serialization.json.JsonNull
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put

val StrategyStates = listOf("Draft", "Backtested", "Shadow", "Active", "Paused", "Retired")
val StrategyTimeframes = listOf("All", "1m", "5m", "15m", "30m", "60m", "1d", "1w", "1mo")

@Serializable
data class StrategyEvidence(
    val trades: Int? = null,
    @SerialName("average_net_r") val averageNetR: Double? = null,
    @SerialName("profit_factor") val profitFactor: Double? = null,
    @SerialName("null_test_result") val nullTestResult: Boolean? = null,
    @SerialName("source_stage") val sourceStage: String = "",
)

@Serializable
data class StrategyRecommendation(
    @SerialName("strategy_id") val strategyId: String = "",
    val badge: String = "Keep",
    @SerialName("target_state") val targetState: String? = null,
    @SerialName("source_stage") val sourceStage: String = "",
    val reasons: List<String> = emptyList(),
    val evidence: StrategyEvidence = StrategyEvidence(),
) {
    val changesState: Boolean get() = !targetState.isNullOrBlank()
}

@Serializable
data class StrategyPaper(
    val closed: Int = 0,
    @SerialName("average_net_return_pct") val averageNetReturnPct: Double? = null,
    @SerialName("average_r_multiple") val averageRMultiple: Double? = null,
)

@Serializable
data class StrategySummary(
    val id: String,
    val name: String,
    val side: String = "Long",
    val timeframes: List<String> = emptyList(),
    val state: String = "Draft",
    val version: Int = 1,
    @SerialName("alert_push_enabled") val alertPushEnabled: Boolean = false,
    val recommendation: StrategyRecommendation? = null,
    val paper: StrategyPaper = StrategyPaper(),
)

@Serializable
private data class StrategiesPayload(val strategies: List<StrategySummary> = emptyList())

@Serializable
data class DefinitionWords(val entry: String = "", val exit: String = "")

@Serializable
data class StrategyVersion(
    val version: Int,
    val state: String,
    @SerialName("definition_sha256") val definitionSha256: String = "",
)

@Serializable
data class GateMetrics(
    @SerialName("trade_count") val tradeCount: Int? = null,
    @SerialName("average_net_r") val averageNetR: Double? = null,
    @SerialName("profit_factor") val profitFactor: Double? = null,
)

@Serializable
data class StrategyGateRow(
    val scope: JsonElement = JsonNull,
    val timeframe: String = "",
    val metrics: GateMetrics = GateMetrics(),
)

@Serializable
data class StrategyDetail(
    val id: String,
    val name: String,
    val side: String = "Long",
    val timeframes: List<String> = emptyList(),
    val state: String = "Draft",
    @SerialName("alert_push_enabled") val alertPushEnabled: Boolean = false,
    @SerialName("definition_words") val definitionWords: DefinitionWords = DefinitionWords(),
    val versions: List<StrategyVersion> = emptyList(),
    @SerialName("gate_rows") val gateRows: List<StrategyGateRow> = emptyList(),
    val paper: StrategyPaper = StrategyPaper(),
    val recommendation: StrategyRecommendation? = null,
)

enum class StrategyWriteKind { RECOMMENDATION, STATE, ALERTS }

data class StrategyWriteAction(
    val kind: StrategyWriteKind,
    val strategyId: String,
    val description: String,
    val targetState: String? = null,
    val enabled: Boolean? = null,
) {
    fun path(): String = when (kind) {
        StrategyWriteKind.RECOMMENDATION -> "api/v1/recommendations/$strategyId/apply"
        StrategyWriteKind.STATE -> "api/v1/strategies/$strategyId/state"
        StrategyWriteKind.ALERTS -> "api/v1/strategies/$strategyId/alerts"
    }

    fun body(reason: String): JsonObject = buildJsonObject {
        put("reason", StrategyRules.validatedReason(reason))
        targetState?.let { put("to_state", it) }
        enabled?.let { put("enabled", it) }
    }
}

object StrategyRules {
    fun counts(rows: List<StrategySummary>): Map<String, Int> =
        StrategyStates.associateWith { state -> rows.count { it.state == state } }

    fun filter(rows: List<StrategySummary>, state: String, timeframe: String): List<StrategySummary> =
        rows.filter { it.state == state && (timeframe == "All" || timeframe in it.timeframes) }

    fun waitingRecommendation(rows: List<StrategySummary>): StrategySummary? =
        rows.firstOrNull { it.recommendation?.changesState == true }

    fun isReasonValid(reason: String): Boolean = reason.trim().length >= 3

    fun validatedReason(reason: String): String = reason.trim().also {
        require(it.length >= 3) { "Reason must be at least 3 characters" }
    }

    fun canToggleAlerts(state: String): Boolean = state == "Active"
}

class StrategiesViewModel(
    private val json: Json = Json { ignoreUnknownKeys = true },
) {
    fun parseList(payload: String): List<StrategySummary> =
        json.decodeFromString<StrategiesPayload>(payload).strategies

    fun parseDetail(payload: String): StrategyDetail = json.decodeFromString(payload)
}

class StrategyController(
    private val service: StockApi,
    private val confirmations: ConfirmationHelper,
    private val viewModel: StrategiesViewModel = StrategiesViewModel(),
) {
    suspend fun detail(strategyId: String): StrategyDetail {
        val response = service.strategy(strategyId)
        if (!response.isSuccessful) error("Strategy detail failed (HTTP ${response.code()})")
        return viewModel.parseDetail(response.body()?.toString() ?: error("Empty strategy detail"))
    }

    suspend fun request(
        action: StrategyWriteAction,
        reason: String,
        idempotencyKey: String,
    ): PendingConfirmation = confirmations.request(action.path(), action.body(reason), idempotencyKey)

    suspend fun confirm(
        pending: PendingConfirmation,
        idempotencyKey: String,
    ): JsonElement = confirmations.confirm(pending, idempotencyKey)

    fun countdown(pending: PendingConfirmation): ConfirmationCountdown = confirmations.countdown(pending)
}
