package com.jaitralabs.stockgplm

import java.time.Duration
import java.time.Instant

data class AcceptanceCheck(
    val id: String,
    val title: String,
    val expected: String,
)

object AcceptanceChecklist {
    val checks = listOf(
        AcceptanceCheck("install", "Install the app", "The release APK installs and opens; use debug only until a release key exists."),
        AcceptanceCheck("pair", "Pair over Tailscale", "Scanning the PC QR opens Today and stores the private pairing."),
        AcceptanceCheck("ntfy-test", "Connect ntfy and receive a test alert", "The private server accepts the phone reader token and the PC test alert appears."),
        AcceptanceCheck("today-mobile", "Today on office mobile data", "Today loads with Wi-Fi off."),
        AcceptanceCheck("stocks-mobile", "Stocks on office mobile data", "The full live universe loads with Wi-Fi off."),
        AcceptanceCheck("stock-mobile", "Stock on office mobile data", "A stock detail and chart load with Wi-Fi off."),
        AcceptanceCheck("strategies-mobile", "Strategies on office mobile data", "Strategy rows and details load with Wi-Fi off."),
        AcceptanceCheck("health-mobile", "Health on office mobile data", "Readiness, processes, storage, and devices load with Wi-Fi off."),
        AcceptanceCheck("alerts-mobile", "Alerts on office mobile data", "Pushed and Shadow alert history loads with Wi-Fi off."),
        AcceptanceCheck("journal-mobile", "Journal on office mobile data", "Taken-trade journal history loads with Wi-Fi off."),
        AcceptanceCheck("alert-latency", "G4 alert latency", "Candle close to phone arrival is no more than 60 seconds."),
        AcceptanceCheck("action-open-chart", "Notification action: Open chart", "The notification opens the matching stock chart."),
        AcceptanceCheck("action-snooze", "Notification action: Snooze", "The notification clears and matching alerts stay snoozed for 30 minutes."),
        AcceptanceCheck("action-taken", "Notification action: Taken and confirm", "The confirmation completes once and the trade appears in Journal."),
        AcceptanceCheck("action-keep-paused", "Notification action: Keep paused", "The confirmation keeps the drift decision paused."),
        AcceptanceCheck("action-resume", "Notification action: Resume and confirm", "The confirmation resumes the eligible drift decision."),
        AcceptanceCheck("battery-saver", "Battery saver", "A test alert still arrives while Android battery saver is on."),
        AcceptanceCheck("phone-restart", "Phone restart", "The subscriber returns and receives an alert without opening the app."),
        AcceptanceCheck("killed-app", "Force-stopped or swiped-away app", "WorkManager delivers within 15 minutes; opening the app resumes the service."),
        AcceptanceCheck("offline-cache", "Offline open", "Airplane mode shows cached data with an offline label."),
        AcceptanceCheck("revoke-pc", "Revoke from the PC", "The phone returns to Pair and its old token no longer works."),
        AcceptanceCheck("revoke-phone", "Revoke this phone on the phone", "Confirmation returns the app to Pair and clears local pairing."),
        AcceptanceCheck("pc-silent", "PC silent alert", "Stopping the PC during market hours produces one PC silent alert."),
        AcceptanceCheck("two-trading-days", "Repeat for two trading days", "Every check passes on two separate trading days before gate-4 is tagged."),
    )
}

enum class AcceptanceStatus { PASS, FAIL }

data class AcceptanceResult(
    val checkId: String,
    val status: AcceptanceStatus,
    val note: String,
    val recordedAt: Instant,
    val latencyMillis: Long? = null,
)

object AcceptanceLatency {
    const val THRESHOLD_MILLIS = 60_000L

    fun calculateMillis(candleClose: Instant, arrival: Instant): Long =
        Duration.between(candleClose, arrival).toMillis()

    fun passes(latencyMillis: Long): Boolean = latencyMillis in 0..THRESHOLD_MILLIS
}

object CandleCloseTimestampParser {
    private val timestamp = Regex(
        "(?i)candle[ _-]?close(?:[ _-]?time)?\\s*[:=]\\s*" +
            "(\\d{4}-\\d{2}-\\d{2}T\\d{2}:\\d{2}:\\d{2}(?:\\.\\d+)?(?:Z|[+-]\\d{2}:\\d{2}))",
    )

    fun parse(message: String, extras: Map<String, String> = emptyMap()): Instant? {
        val fromExtras = listOf("candle_close", "candle_close_time", "bar_close")
            .firstNotNullOfOrNull { key -> extras[key]?.let(::parseInstant) }
        return fromExtras ?: timestamp.find(message)?.groupValues?.get(1)?.let(::parseInstant)
    }

    private fun parseInstant(value: String): Instant? = runCatching { Instant.parse(value) }.getOrNull()
}

class AcceptanceChecklistModel(initial: Collection<AcceptanceResult> = emptyList()) {
    private val results = initial.associateByTo(linkedMapOf(), AcceptanceResult::checkId)

    fun result(checkId: String): AcceptanceResult? = results[checkId]

    fun allResults(): List<AcceptanceResult> = AcceptanceChecklist.checks.mapNotNull { results[it.id] }

    fun record(
        checkId: String,
        status: AcceptanceStatus,
        note: String,
        recordedAt: Instant,
        latencyMillis: Long? = results[checkId]?.latencyMillis,
    ): AcceptanceResult {
        require(AcceptanceChecklist.checks.any { it.id == checkId }) { "Unknown acceptance check: $checkId" }
        return AcceptanceResult(checkId, status, note.trim(), recordedAt, latencyMillis).also {
            results[checkId] = it
        }
    }

    fun recordLatency(candleClose: Instant, arrival: Instant): AcceptanceResult {
        val latency = AcceptanceLatency.calculateMillis(candleClose, arrival)
        val status = if (AcceptanceLatency.passes(latency)) AcceptanceStatus.PASS else AcceptanceStatus.FAIL
        return record(
            checkId = "alert-latency",
            status = status,
            note = "Candle close $candleClose; phone arrival $arrival; latency ${latency} ms.",
            recordedAt = arrival,
            latencyMillis = latency,
        )
    }

    fun gate4Passed(): Boolean = AcceptanceChecklist.checks.all { results[it.id]?.status == AcceptanceStatus.PASS }

    fun report(generatedAt: Instant): String = buildString {
        appendLine("Stock GPLM Android acceptance")
        appendLine("Generated: $generatedAt")
        appendLine("Gate 4: ${if (gate4Passed()) "PASS" else "PENDING"}")
        appendLine("Latency threshold: 60 seconds")
        appendLine()
        AcceptanceChecklist.checks.forEachIndexed { index, check ->
            val result = results[check.id]
            append("${index + 1}. [${result?.status ?: "UNTESTED"}] ${check.title}")
            result?.latencyMillis?.let { append(" - ${it} ms") }
            appendLine()
            appendLine("   Expected: ${check.expected}")
            appendLine("   Recorded: ${result?.recordedAt ?: "not recorded"}")
            appendLine("   Note: ${result?.note?.ifBlank { "-" } ?: "-"}")
        }
    }
}
