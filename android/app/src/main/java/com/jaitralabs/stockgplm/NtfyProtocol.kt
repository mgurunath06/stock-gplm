package com.jaitralabs.stockgplm

import kotlinx.serialization.json.Json
import kotlinx.serialization.json.JsonArray
import kotlinx.serialization.json.JsonObject
import kotlinx.serialization.json.jsonArray
import kotlinx.serialization.json.jsonObject
import kotlinx.serialization.json.jsonPrimitive

data class NtfyAction(
    val action: String,
    val label: String,
    val url: String?,
)

data class NtfyMessage(
    val id: String,
    val topic: String,
    val title: String,
    val message: String,
    val tags: Set<String>,
    val click: String?,
    val actions: List<NtfyAction>,
    val extras: Map<String, String> = emptyMap(),
)

sealed interface NtfyStreamEvent {
    data class Message(val value: NtfyMessage) : NtfyStreamEvent
    data object Open : NtfyStreamEvent
    data object Keepalive : NtfyStreamEvent
    data class Unknown(val name: String) : NtfyStreamEvent
}

object NtfyJsonLineParser {
    private val json = Json { ignoreUnknownKeys = true }

    fun parse(line: String): NtfyStreamEvent {
        val value = json.parseToJsonElement(line).jsonObject
        return when (val event = value.text("event") ?: "message") {
            "open" -> NtfyStreamEvent.Open
            "keepalive" -> NtfyStreamEvent.Keepalive
            "message" -> NtfyStreamEvent.Message(
                NtfyMessage(
                    id = requireNotNull(value.text("id")) { "ntfy message id is missing" },
                    topic = requireNotNull(value.text("topic")) { "ntfy topic is missing" },
                    title = value.text("title").orEmpty(),
                    message = value.text("message").orEmpty(),
                    tags = (value["tags"] as? JsonArray).orEmpty()
                        .map { it.jsonPrimitive.content }.toSet(),
                    click = value.text("click"),
                    actions = (value["actions"] as? JsonArray).orEmpty().mapNotNull(::action),
                    extras = (value["extras"] as? JsonObject).orEmpty()
                        .mapValues { (_, item) -> item.jsonPrimitive.content },
                ),
            )
            else -> NtfyStreamEvent.Unknown(event)
        }
    }

    private fun action(element: kotlinx.serialization.json.JsonElement): NtfyAction? {
        val value = element as? JsonObject ?: return null
        return NtfyAction(
            action = value.text("action").orEmpty(),
            label = value.text("label").orEmpty(),
            url = value.text("url"),
        )
    }

    private fun JsonObject.text(name: String): String? =
        this[name]?.jsonPrimitive?.content?.takeIf(String::isNotBlank)
}

class NtfyResumeTracker(
    lastMessageId: String? = null,
    deliveredIds: Collection<String> = emptyList(),
    private val capacity: Int = 100,
) {
    private val delivered = LinkedHashSet(deliveredIds)
    var lastId: String? = lastMessageId
        private set

    fun sinceId(): String? = lastId

    fun accept(messageId: String): Boolean {
        if (messageId in delivered) return false
        delivered += messageId
        while (delivered.size > capacity) delivered.remove(delivered.first())
        lastId = messageId
        return true
    }

    fun recentIds(): Set<String> = delivered.toSet()
}

object NtfyBackoff {
    fun delayMillis(failure: Int): Long {
        val exponent = failure.coerceIn(0, 6)
        return (1_000L shl exponent).coerceAtMost(60_000L)
    }
}

enum class GplmNotificationChannel(val id: String) {
    SIGNALS("signals"),
    DRIFT("drift_decisions"),
    PC_SYSTEM("pc_system"),
    MORNING_READY("morning_ready"),
}

object NtfyChannelMapper {
    fun map(message: NtfyMessage): GplmNotificationChannel {
        val tags = message.tags.map { it.lowercase().replace('_', '-') }.toSet()
        return when {
            tags.any { it == "drift" || it.startsWith("drift-") } -> GplmNotificationChannel.DRIFT
            tags.any { it in setOf("readiness", "morning", "morning-ready") } ->
                GplmNotificationChannel.MORNING_READY
            tags.any { it in setOf("watchdog", "pc-silent", "system") } ->
                GplmNotificationChannel.PC_SYSTEM
            message.topic == "gplm-alerts" || "signal" in tags -> GplmNotificationChannel.SIGNALS
            else -> GplmNotificationChannel.PC_SYSTEM
        }
    }
}

data class SignalNotification(
    val symbol: String,
    val side: String,
    val arrow: String,
    val timeframe: String,
    val levels: String,
)

object SignalNotificationParser {
    private val titlePattern = Regex("^([A-Z0-9&._-]+)\\s+(BUY|SELL|LONG|SHORT)\\s+(\\S+)", RegexOption.IGNORE_CASE)

    fun parse(message: NtfyMessage): SignalNotification? {
        val match = titlePattern.find(message.title) ?: return null
        val rawSide = match.groupValues[2].uppercase()
        val long = rawSide == "BUY" || rawSide == "LONG"
        return SignalNotification(
            symbol = match.groupValues[1].uppercase(),
            side = if (long) "LONG" else "SHORT",
            arrow = if (long) "↑" else "↓",
            timeframe = match.groupValues[3],
            levels = message.message,
        )
    }
}

object StockDeepLink {
    fun build(symbol: String): String = "stockgplm://stock/${symbol.trim().uppercase()}"
}
