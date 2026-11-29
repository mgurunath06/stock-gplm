package com.jaitralabs.stockgplm

import android.net.Uri
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.sizeIn
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableLongStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.serialization.json.buildJsonObject
import kotlinx.serialization.json.put
import java.time.Instant
import java.util.UUID

@Composable
fun ConfirmationScreen(request: NotificationActionRequest, onClose: () -> Unit) {
    val context = LocalContext.current
    val helper = remember(context) { StockGplmRuntime.confirmationHelper(context) }
    val requestKey = remember(request) { UUID.randomUUID().toString() }
    val tapSession = remember(request) { ConfirmationTapSession() }
    val scope = rememberCoroutineScope()
    var pending by remember(request) { mutableStateOf<PendingConfirmation?>(null) }
    var remaining by remember(request) { mutableLongStateOf(120) }
    var message by remember(request) { mutableStateOf("Creating confirmation…") }
    var confirming by remember(request) { mutableStateOf(false) }
    var completed by remember(request) { mutableStateOf(false) }

    LaunchedEffect(request) {
        if (helper == null) {
            message = "Phone is not paired. Pair it from Health, then try again."
            return@LaunchedEffect
        }
        try {
            pending = helper.request(request.path(), request.body(), requestKey)
            message = "Review this action, then confirm."
        } catch (_: Exception) {
            message = "PC is offline or unreachable. Try again when connected."
        }
    }
    LaunchedEffect(pending) {
        val value = pending ?: return@LaunchedEffect
        val countdown = requireNotNull(helper).countdown(value)
        while (!countdown.isExpired(Instant.now())) {
            remaining = countdown.remainingSeconds(Instant.now())
            delay(1_000)
        }
        remaining = 0
        if (!completed) message = "expired - try again"
    }

    Box(
        modifier = Modifier.fillMaxSize().background(Background).padding(24.dp),
        contentAlignment = Alignment.Center,
    ) {
        Card(
            modifier = Modifier.fillMaxWidth().sizeIn(maxWidth = 520.dp),
            colors = CardDefaults.cardColors(containerColor = CardColor),
        ) {
            Column(modifier = Modifier.padding(20.dp), verticalArrangement = Arrangement.spacedBy(14.dp)) {
                Text("Confirm action", style = MaterialTheme.typography.headlineSmall)
                Text(request.description(), color = TextPrimary)
                pending?.let {
                    Text(
                        if (remaining > 0) "%d:%02d remaining".format(remaining / 60, remaining % 60)
                        else "expired - try again",
                        color = if (remaining > 0) Amber else ShortColor,
                    )
                }
                Text(message, color = if (completed) LongColor else TextMuted)
                Button(
                    enabled = pending != null && remaining > 0 && !confirming && !completed,
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = {
                        val value = pending ?: return@Button
                        confirming = true
                        scope.launch {
                            try {
                                requireNotNull(helper).confirm(value, tapSession.idempotencyKey())
                                completed = true
                                message = "Confirmed. The PC recorded this action once."
                            } catch (_: ConfirmationExpiredException) {
                                remaining = 0
                                message = "expired - try again"
                            } catch (_: Exception) {
                                message = "PC is offline or unreachable. Try Confirm again."
                            } finally {
                                confirming = false
                            }
                        }
                    },
                ) { Text("Confirm") }
                OutlinedButton(
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = onClose,
                ) { Text(if (completed) "Done" else "Cancel") }
            }
        }
    }
}

private fun NotificationActionRequest.path(): String = when (action) {
    "taken" -> "api/v1/signals/${Uri.encode(signalId)}/taken"
    "keep-paused" -> "api/v1/drift/${Uri.encode(driftDecisionId)}/keep-paused"
    "resume" -> "api/v1/drift/${Uri.encode(driftDecisionId)}/resume"
    else -> error("Unsupported notification action")
}

private fun NotificationActionRequest.body() = buildJsonObject {
    put("symbol", symbol)
    put("strategy_id", strategyId)
    put("version", strategyVersion)
    put("reason", "Android notification action")
}
