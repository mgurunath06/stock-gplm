package com.jaitralabs.stockgplm

import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.content.ContextCompat
import okhttp3.Call
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.Response
import okhttp3.HttpUrl.Companion.toHttpUrl
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

class NtfySubscriber : Service() {
    companion object {
        private const val ACTION_STOP = "com.jaitralabs.stockgplm.STOP_NTFY"

        fun start(context: Context) {
            if (!isConfiguredAndPaired(context)) return
            ContextCompat.startForegroundService(context, Intent(context, NtfySubscriber::class.java))
        }

        fun stop(context: Context) {
            context.startService(Intent(context, NtfySubscriber::class.java).setAction(ACTION_STOP))
        }

        fun isConfiguredAndPaired(context: Context): Boolean =
            !PairedPcStore(context).api().isNullOrBlank() &&
                !SecureTokenStore(context).load().isNullOrBlank() &&
                NtfySettingsStore(context).config() != null
    }

    private val stopped = AtomicBoolean(false)
    private var connection: Call? = null
    private var worker: Thread? = null
    private val client = OkHttpClient.Builder()
        .connectTimeout(10, TimeUnit.SECONDS)
        .readTimeout(0, TimeUnit.MILLISECONDS)
        .build()

    override fun onCreate() {
        super.onCreate()
        val notification = NtfyNotificationDispatcher.connectionNotification(this)
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(
                NtfyNotificationDispatcher.CONNECTION_NOTIFICATION_ID,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_REMOTE_MESSAGING,
            )
        } else {
            startForeground(NtfyNotificationDispatcher.CONNECTION_NOTIFICATION_ID, notification)
        }
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP || !isConfiguredAndPaired(this)) {
            stopCleanly()
            return START_NOT_STICKY
        }
        if (worker?.isAlive != true) {
            stopped.set(false)
            worker = Thread(::streamUntilStopped, "ntfy-subscriber").apply { start() }
        }
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        stopped.set(true)
        connection?.cancel()
        worker?.interrupt()
        super.onDestroy()
    }

    private fun stopCleanly() {
        stopped.set(true)
        connection?.cancel()
        stopForeground(STOP_FOREGROUND_REMOVE)
        stopSelf()
    }

    private fun streamUntilStopped() {
        var failure = 0
        while (!stopped.get() && isConfiguredAndPaired(this)) {
            val config = NtfySettingsStore(this).config() ?: break
            val delivery = NtfyDeliveryStore(this)
            val tracker = delivery.tracker()
            try {
                val request = request(config, tracker.sinceId(), poll = false)
                val call = client.newCall(request)
                connection = call
                call.execute().use { response -> consume(response, tracker, delivery) }
                failure = 0
            } catch (_: Exception) {
                if (stopped.get()) break
                val delay = NtfyBackoff.delayMillis(failure++)
                try {
                    Thread.sleep(delay)
                } catch (_: InterruptedException) {
                    break
                }
            } finally {
                connection = null
            }
        }
        if (!stopped.get()) stopSelf()
    }

    private fun consume(response: Response, tracker: NtfyResumeTracker, delivery: NtfyDeliveryStore) {
        check(response.isSuccessful) { "ntfy HTTP ${response.code}" }
        val source = requireNotNull(response.body).source()
        val dispatcher = NtfyNotificationDispatcher(this)
        while (!stopped.get()) {
            val line = source.readUtf8Line() ?: return
            val event = try {
                NtfyJsonLineParser.parse(line)
            } catch (_: Exception) {
                continue
            }
            val message = (event as? NtfyStreamEvent.Message)?.value ?: continue
            if (!tracker.accept(message.id)) continue
            dispatcher.show(message)
            delivery.save(tracker)
        }
    }

    private fun request(config: NtfyConfig, sinceId: String?, poll: Boolean): Request {
        val url = "${config.serverUrl}/gplm-alerts,gplm-system/json".toHttpUrl().newBuilder()
            .addQueryParameter("since", sinceId ?: "all")
            .apply { if (poll) addQueryParameter("poll", "1") }
            .build()
        return Request.Builder()
            .url(url)
            .header("Authorization", "Bearer ${config.readerToken}")
            .get()
            .build()
    }
}

class NtfyBootReceiver : android.content.BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action == Intent.ACTION_BOOT_COMPLETED) {
            NtfySubscriber.start(context)
            NtfyPollScheduler.schedule(context)
        }
    }
}
