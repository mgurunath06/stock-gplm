package com.jaitralabs.stockgplm

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.BroadcastReceiver
import android.graphics.Color
import android.net.Uri
import androidx.core.app.NotificationCompat
import java.time.Instant

class PhoneSnoozeStore(context: Context) {
    private val preferences = context.getSharedPreferences("notification_snoozes", Context.MODE_PRIVATE)

    fun snooze(symbol: String, strategyId: String, now: Instant = Instant.now()) {
        preferences.edit().putLong(key(symbol, strategyId), now.plusSeconds(30 * 60).toEpochMilli()).apply()
    }

    fun isSnoozed(symbol: String, strategyId: String, now: Instant = Instant.now()): Boolean {
        val key = key(symbol, strategyId)
        val until = preferences.getLong(key, 0L)
        if (until <= now.toEpochMilli()) {
            if (until != 0L) preferences.edit().remove(key).apply()
            return false
        }
        return true
    }

    private fun key(symbol: String, strategyId: String): String =
        "${symbol.trim().uppercase()}|${strategyId.trim()}"
}

class NotificationActionReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action != ACTION_SNOOZE) return
        PhoneSnoozeStore(context).snooze(
            intent.getStringExtra(EXTRA_SYMBOL).orEmpty(),
            intent.getStringExtra(EXTRA_STRATEGY).orEmpty(),
        )
        context.getSystemService(NotificationManager::class.java)
            .cancel(intent.getIntExtra(EXTRA_NOTIFICATION_ID, 0))
    }

    companion object {
        const val ACTION_SNOOZE = "com.jaitralabs.stockgplm.SNOOZE_SIGNAL"
        const val EXTRA_SYMBOL = "symbol"
        const val EXTRA_STRATEGY = "strategy"
        const val EXTRA_NOTIFICATION_ID = "notification_id"
    }
}

class NtfyDeliveryStore(context: Context) {
    private val preferences = context.getSharedPreferences("ntfy_delivery", Context.MODE_PRIVATE)

    fun tracker(): NtfyResumeTracker = NtfyResumeTracker(
        lastMessageId = preferences.getString("last_message_id", null),
        deliveredIds = preferences.getStringSet("delivered_ids", emptySet()).orEmpty(),
    )

    fun save(tracker: NtfyResumeTracker) {
        preferences.edit()
            .putString("last_message_id", tracker.lastId)
            .putStringSet("delivered_ids", tracker.recentIds())
            .commit()
    }
}

class NtfyNotificationDispatcher(private val context: Context) {
    companion object {
        const val CONNECTION_CHANNEL = "alert_connection"
        const val CONNECTION_NOTIFICATION_ID = 42

        fun createChannels(context: Context) {
            val manager = context.getSystemService(NotificationManager::class.java)
            val channels = listOf(
                NotificationChannel("signals", "Signals", NotificationManager.IMPORTANCE_HIGH),
                NotificationChannel("drift_decisions", "Drift decisions", NotificationManager.IMPORTANCE_HIGH),
                NotificationChannel("pc_system", "PC silent / system", NotificationManager.IMPORTANCE_HIGH),
                NotificationChannel("morning_ready", "Morning ready", NotificationManager.IMPORTANCE_DEFAULT),
                NotificationChannel(CONNECTION_CHANNEL, "Alert connection", NotificationManager.IMPORTANCE_LOW),
            )
            manager.createNotificationChannels(channels)
        }

        fun connectionNotification(context: Context): android.app.Notification {
            createChannels(context)
            return NotificationCompat.Builder(context, CONNECTION_CHANNEL)
                .setSmallIcon(android.R.drawable.stat_notify_sync)
                .setContentTitle("Connected to alerts")
                .setContentText("Stock GPLM is listening to the private ntfy server")
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .build()
        }
    }

    fun show(message: NtfyMessage) {
        AcceptanceStore(context.applicationContext).recordLatency(
            message = message.message,
            extras = message.extras,
            arrival = Instant.now(),
        )
        createChannels(context)
        val channel = NtfyChannelMapper.map(message)
        val signal = if (channel == GplmNotificationChannel.SIGNALS) {
            SignalNotificationParser.parse(message)
        } else {
            null
        }
        val symbol = message.extras["symbol"].orEmpty().ifBlank { signal?.symbol.orEmpty() }
        val strategyId = message.extras["strategy_id"].orEmpty()
        if (signal != null && PhoneSnoozeStore(context).isSnoozed(symbol, strategyId)) return
        val actions = NotificationActionMapper.actions(message)
        val destination = when {
            signal != null -> Uri.Builder().scheme("stockgplm").authority("alerts")
                .appendQueryParameter("symbol", symbol).build().toString()
            PhoneNotificationAction.OPEN_HEALTH in actions -> "stockgplm://health"
            else -> message.click
        }
        val builder = NotificationCompat.Builder(context, channel.id)
            .setSmallIcon(android.R.drawable.stat_notify_more)
            .setAutoCancel(true)
            .setOnlyAlertOnce(true)
            .setContentTitle(
                signal?.let { "${it.symbol} ${it.side} ${it.arrow} · ${it.timeframe}" }
                    ?: message.title.ifBlank { "Stock GPLM" },
            )
            .setContentText(signal?.levels ?: message.message)
            .setStyle(NotificationCompat.BigTextStyle().bigText(signal?.levels ?: message.message))

        if (signal != null) {
            builder.setColor(if (signal.side == "LONG") Color.rgb(43, 212, 164) else Color.rgb(255, 107, 107))
                .setGroup("stock-gplm-signal-${signal.symbol}")
        }
        // A setup's stable title updates in place; message-id de-duplication happens before this call.
        val notificationId = if (signal == null) message.id.hashCode() else {
            "setup:${signal.symbol}:${message.title}".hashCode()
        }
        destination?.let { builder.setContentIntent(viewIntent(it, "open:${message.id}")) }
        actions.forEach { action ->
            when (action) {
                PhoneNotificationAction.OPEN_CHART -> builder.addAction(
                    0, "Open chart", viewIntent(StockDeepLink.build(symbol), "chart:${message.id}"),
                )
                PhoneNotificationAction.SNOOZE -> builder.addAction(
                    0, "Snooze", snoozeIntent(message.id, symbol, strategyId, notificationId),
                )
                PhoneNotificationAction.TAKEN -> builder.addAction(
                    0, "Taken", viewIntent(actionUrl("taken", message), "taken:${message.id}"),
                )
                PhoneNotificationAction.KEEP_PAUSED -> builder.addAction(
                    0, "Keep paused", viewIntent(actionUrl("keep-paused", message), "paused:${message.id}"),
                )
                PhoneNotificationAction.RESUME -> builder.addAction(
                    0, "Resume", viewIntent(actionUrl("resume", message), "resume:${message.id}"),
                )
                PhoneNotificationAction.OPEN_HEALTH -> builder.addAction(
                    0, "Open Health", viewIntent("stockgplm://health", "health:${message.id}"),
                )
            }
        }
        context.getSystemService(NotificationManager::class.java).notify(notificationId, builder.build())
    }

    private fun actionUrl(action: String, message: NtfyMessage): String = Uri.Builder()
        .scheme("stockgplm")
        .authority("action")
        .appendPath(action)
        .appendQueryParameter("signal_id", message.extras["signal_id"].orEmpty())
        .appendQueryParameter("symbol", message.extras["symbol"].orEmpty())
        .appendQueryParameter("strategy_id", message.extras["strategy_id"].orEmpty())
        .appendQueryParameter("strategy_version", message.extras["strategy_version"].orEmpty())
        .appendQueryParameter("drift_decision_id", message.extras["drift_decision_id"].orEmpty())
        .build().toString()

    private fun snoozeIntent(
        identity: String,
        symbol: String,
        strategyId: String,
        notificationId: Int,
    ): PendingIntent {
        val intent = Intent(NotificationActionReceiver.ACTION_SNOOZE, null, context, NotificationActionReceiver::class.java)
            .putExtra(NotificationActionReceiver.EXTRA_SYMBOL, symbol)
            .putExtra(NotificationActionReceiver.EXTRA_STRATEGY, strategyId)
            .putExtra(NotificationActionReceiver.EXTRA_NOTIFICATION_ID, notificationId)
        return PendingIntent.getBroadcast(
            context, "snooze:$identity".hashCode(), intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }

    private fun viewIntent(url: String, identity: String): PendingIntent {
        val intent = Intent(Intent.ACTION_VIEW, Uri.parse(url), context, MainActivity::class.java)
        return PendingIntent.getActivity(
            context,
            identity.hashCode(),
            intent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
    }
}
