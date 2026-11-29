package com.jaitralabs.stockgplm

import android.content.Context
import java.time.Duration
import java.time.Instant
import java.util.UUID

object StockGplmRuntime {
    private fun service(context: Context): StockApi? {
        val pcStore = PairedPcStore(context)
        if (pcStore.api().isNullOrBlank()) return null
        val tokenStore = SecureTokenStore(context)
        if (tokenStore.load().isNullOrBlank()) return null
        return StockApiFactory.create(pcStore, tokenStore, AuthStateMachine(initiallyPaired = true)) {
            pcStore.clear()
        }
    }

    fun repository(context: Context): StockRepository? {
        val service = service(context) ?: return null
        val cache = RoomCacheStore(StockGplmDatabase.get(context).cacheDao())
        return StockRepository(RetrofitReadApi(service), cache)
    }

    fun confirmationHelper(context: Context): ConfirmationHelper? =
        service(context)?.let { ConfirmationHelper(RetrofitWriteApi(it)) }

    fun strategyController(context: Context): StrategyController? = service(context)?.let {
        StrategyController(it, ConfirmationHelper(RetrofitWriteApi(it)))
    }

    fun journalController(context: Context): JournalController? = service(context)?.let {
        JournalController(ConfirmationHelper(RetrofitWriteApi(it)))
    }
}

enum class PhoneNotificationAction {
    OPEN_CHART,
    SNOOZE,
    TAKEN,
    KEEP_PAUSED,
    RESUME,
    OPEN_HEALTH,
}

object NotificationActionMapper {
    fun actions(message: NtfyMessage): List<PhoneNotificationAction> = when {
        message.extras["kind"].orEmpty().lowercase() in setOf("setup", "signal") ||
            NtfyChannelMapper.map(message) == GplmNotificationChannel.SIGNALS -> listOf(
            PhoneNotificationAction.OPEN_CHART,
            PhoneNotificationAction.SNOOZE,
            PhoneNotificationAction.TAKEN,
        )
        message.extras["kind"].orEmpty().lowercase().startsWith("drift") ||
            NtfyChannelMapper.map(message) == GplmNotificationChannel.DRIFT -> listOf(
            PhoneNotificationAction.KEEP_PAUSED,
            PhoneNotificationAction.RESUME,
        )
        else -> listOf(PhoneNotificationAction.OPEN_HEALTH)
    }
}

class SnoozeWindow(private val duration: Duration = Duration.ofMinutes(30)) {
    private val untilBySignal = mutableMapOf<String, Instant>()

    fun snooze(symbol: String, strategyId: String, now: Instant) {
        untilBySignal[key(symbol, strategyId)] = now.plus(duration)
    }

    fun isSnoozed(symbol: String, strategyId: String, now: Instant): Boolean {
        val key = key(symbol, strategyId)
        val until = untilBySignal[key] ?: return false
        if (!now.isBefore(until)) {
            untilBySignal.remove(key)
            return false
        }
        return true
    }

    private fun key(symbol: String, strategyId: String): String =
        "${symbol.trim().uppercase()}|${strategyId.trim()}"
}

data class ConfirmationCountdown(
    val created: Instant,
    val serverExpires: Instant,
) {
    val deadline: Instant = minOf(serverExpires, created.plus(Duration.ofMinutes(2)))

    fun remainingSeconds(now: Instant): Long =
        Duration.between(now, deadline).seconds.coerceAtLeast(0)

    fun isExpired(now: Instant): Boolean = !now.isBefore(deadline)
}

class ConfirmationTapSession(
    idempotencyKeyFactory: () -> String = { UUID.randomUUID().toString() },
) {
    private val key = idempotencyKeyFactory()
    fun idempotencyKey(): String = key
}

data class NotificationActionRequest(
    val action: String,
    val signalId: String = "",
    val symbol: String = "",
    val strategyId: String = "",
    val strategyVersion: String = "",
    val driftDecisionId: String = "",
) {
    fun description(): String = when (action) {
        "taken" -> "Record that you took $symbol with strategy $strategyId."
        "keep-paused" -> "Keep $strategyId paused for drift decision $driftDecisionId."
        "resume" -> "Resume $strategyId after drift decision $driftDecisionId."
        else -> "Apply $action."
    }
}
