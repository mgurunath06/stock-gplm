package com.jaitralabs.stockgplm

import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.graphics.Color
import android.net.Uri
import androidx.core.app.NotificationCompat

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
        createChannels(context)
        val channel = NtfyChannelMapper.map(message)
        val signal = if (channel == GplmNotificationChannel.SIGNALS) {
            SignalNotificationParser.parse(message)
        } else {
            null
        }
        val destination = signal?.let { StockDeepLink.build(it.symbol) } ?: message.click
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
        destination?.let { builder.setContentIntent(viewIntent(it, "open:${message.id}")) }
        message.actions.firstOrNull { it.action == "view" && it.url != null }?.let { action ->
            builder.addAction(0, action.label.ifBlank { "Open" }, viewIntent(requireNotNull(action.url), "action:${message.id}"))
        }

        // A setup's stable title updates in place; message-id de-duplication happens before this call.
        val notificationId = if (signal == null) message.id.hashCode() else {
            "setup:${signal.symbol}:${message.title}".hashCode()
        }
        context.getSystemService(NotificationManager::class.java).notify(notificationId, builder.build())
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
