package com.jaitralabs.stockgplm

import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.background
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.sizeIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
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
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.last
import kotlinx.coroutines.launch
import java.time.Instant

@Composable
fun HealthScreen(
    repository: StockRepository,
    confirmationHelper: ConfirmationHelper,
    pairedPc: String,
    onSelfRevoked: () -> Unit,
    modifier: Modifier = Modifier,
) {
    val viewModel = remember { HealthViewModel() }
    val scope = rememberCoroutineScope()
    var state by remember { mutableStateOf(HealthState(refreshing = true)) }
    var actionSession by remember { mutableStateOf<ConfirmedHealthAction?>(null) }
    var pending by remember { mutableStateOf<PendingConfirmation?>(null) }
    var actionMessage by remember { mutableStateOf<String?>(null) }
    var reconnecting by remember { mutableStateOf(false) }
    var showAcceptance by remember { mutableStateOf(false) }
    val context = LocalContext.current
    val versionName = remember(context) {
        context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: "unknown"
    }

    suspend fun refresh() {
        repository.health().collect { result ->
            result.payload?.let { payload ->
                state = try {
                    viewModel.reduce(payload, result).copy(apiRestarting = reconnecting)
                } catch (error: Exception) {
                    viewModel.failed(state, result, error.message ?: "Invalid health response")
                }
            } ?: run {
                if (!result.refreshing) state = viewModel.failed(state, result, "System health is unavailable")
            }
        }
    }

    LaunchedEffect(repository) { refresh() }

    if (showAcceptance) {
        AcceptanceScreen(onBack = { showAcceptance = false }, modifier = modifier)
        return
    }

    fun request(action: HealthAction) {
        val session = ConfirmedHealthAction(action, confirmationHelper)
        actionSession = session
        actionMessage = "Creating confirmation..."
        scope.launch {
            try {
                pending = session.prepare()
                actionMessage = null
            } catch (_: Exception) {
                actionSession = null
                actionMessage = "PC is offline or unreachable."
            }
        }
    }

    Column(
        modifier = modifier.fillMaxSize().background(Background)
            .verticalScroll(rememberScrollState()).padding(16.dp),
        verticalArrangement = Arrangement.spacedBy(14.dp),
    ) {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Column {
                Text("System health", style = MaterialTheme.typography.headlineSmall)
                Text(pairedPc.ifBlank { "Stock GPLM PC" }, color = TextMuted)
            }
            if (state.refreshing) Text("Refreshing", color = TextMuted)
        }
        state.offlineLabel?.let { Text(it, color = Amber) }
        if (reconnecting) Text("API restarting - reconnecting", color = Amber, fontWeight = FontWeight.Bold)
        actionMessage?.let { Text(it, color = if (it.startsWith("PC")) ShortColor else TextMuted) }

        HealthSection("Today's readiness") {
            state.todaySteps.forEach { step -> ReadinessStepRow(step) }
        }
        HealthSection("Last 10 trading days") {
            Row(
                modifier = Modifier.fillMaxWidth().horizontalScroll(rememberScrollState()),
                horizontalArrangement = Arrangement.spacedBy(8.dp),
            ) {
                state.readinessDays.forEach { day ->
                    Column(horizontalAlignment = Alignment.CenterHorizontally) {
                        Box(
                            Modifier.size(width = 28.dp, height = 64.dp)
                                .background(toneColor(day.tone), RoundedCornerShape(6.dp)),
                        )
                        Text(day.date.takeLast(5), color = TextMuted, style = MaterialTheme.typography.labelSmall)
                        if (day.missing) Text("missing", color = Amber, style = MaterialTheme.typography.labelSmall)
                    }
                }
            }
        }
        HealthSection("PC processes") {
            state.processes.forEach { process ->
                ProcessCard(process, onAction = { command ->
                    request(
                        HealthAction(
                            kind = HealthActionKind.PROCESS,
                            target = process.name,
                            command = command,
                            displayName = process.displayName,
                        ),
                    )
                })
            }
        }
        HealthSection("Oracle collector") {
            MetricRow("State", state.collector.state, if (state.collector.authError) ShortColor else TextPrimary)
            MetricRow("Heartbeat", state.collector.heartbeatAge)
            MetricRow("Last bar", state.collector.lastBarTime ?: "Unavailable")
            state.collector.message?.let {
                Text(it, color = if (state.collector.authError) ShortColor else Amber)
            }
        }
        HealthSection("Storage and backup") {
            MetricRow("PC disk", state.storage.pcDisk)
            MetricRow("Oracle disk", state.storage.oracleDisk)
            MetricRow("Minute files", state.storage.minuteFiles)
            MetricRow("Last backup", state.storage.lastBackup)
            state.storage.warnings.forEach { warning ->
                Text(warning.message, color = toneColor(warning.level))
            }
        }
        HealthSection("Paired devices") {
            if (state.devices.isEmpty()) Text("No paired devices", color = TextMuted)
            state.devices.forEach { device ->
                DeviceRow(device) {
                    request(
                        HealthAction(
                            kind = HealthActionKind.REVOKE_DEVICE,
                            target = device.id,
                            displayName = device.name,
                            isThisPhone = device.isThisPhone,
                        ),
                    )
                }
            }
        }
        HealthSection("About") {
            Text(
                "Version $versionName",
                modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp)
                    .pointerInput(Unit) {
                        detectTapGestures(onLongPress = { showAcceptance = true })
                    },
                color = TextMuted,
            )
            Text("Long-press the version to open real-device acceptance.", color = TextMuted)
        }
        state.error?.let { Text(it, color = ShortColor) }
        Spacer(Modifier.height(8.dp))
    }

    val visiblePending = pending
    val visibleSession = actionSession
    if (visiblePending != null && visibleSession != null) {
        HealthConfirmDialog(
            session = visibleSession,
            pending = visiblePending,
            onDismiss = {
                pending = null
                actionSession = null
            },
            onConfirmed = { outcome ->
                pending = null
                actionSession = null
                if (outcome.revokedThisPhone) {
                    onSelfRevoked()
                } else if (outcome.apiRestarting) {
                    reconnecting = true
                    state = state.copy(apiRestarting = true)
                    scope.launch {
                        delay(1_500)
                        repeat(8) {
                            val result = repository.health().last()
                            if (!result.offline && result.payload != null) {
                                reconnecting = false
                                state = viewModel.reduce(result.payload, result).copy(apiRestarting = false)
                                return@launch
                            }
                            delay(2_000)
                        }
                    }
                } else {
                    scope.launch { refresh() }
                }
            },
        )
    }
}

@Composable
private fun HealthSection(title: String, content: @Composable () -> Unit) {
    Card(
        modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(containerColor = CardColor),
        border = BorderStroke(1.dp, Border),
    ) {
        Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(title, fontWeight = FontWeight.Bold)
            content()
        }
    }
}

@Composable
private fun ReadinessStepRow(step: ReadinessStep) {
    Row(
        modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
        horizontalArrangement = Arrangement.spacedBy(10.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Box(Modifier.size(10.dp).background(toneColor(step.tone), RoundedCornerShape(50)))
        Column(Modifier.weight(1f)) {
            Text(step.label, color = toneColor(step.tone), fontWeight = FontWeight.Bold)
            Text(step.reason, color = if (step.tone == HealthTone.RED) ShortColor else TextMuted)
        }
        Text(step.time ?: step.status, color = TextMuted)
    }
}

@Composable
private fun ProcessCard(process: HealthProcess, onAction: (String) -> Unit) {
    Card(
        modifier = Modifier.fillMaxWidth(),
        colors = CardDefaults.cardColors(containerColor = Background),
        border = BorderStroke(1.dp, Border),
    ) {
        Column(Modifier.padding(12.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text(process.displayName, fontWeight = FontWeight.Bold)
                Text(process.state, color = if (process.state == "running") LongColor else Amber)
            }
            Text("Uptime ${process.uptime} · heartbeat ${process.heartbeatAge} ago", color = TextMuted)
            Row(horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                listOf("start", "stop", "restart").forEach { command ->
                    OutlinedButton(
                        modifier = Modifier.weight(1f).sizeIn(minHeight = 44.dp),
                        onClick = { onAction(command) },
                    ) { Text(command.replaceFirstChar(Char::uppercase)) }
                }
            }
        }
    }
}

@Composable
private fun DeviceRow(device: PairedDevice, onRevoke: () -> Unit) {
    Row(
        modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 56.dp),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column(Modifier.weight(1f)) {
            Text(device.name + if (device.isThisPhone) " · this phone" else "")
            Text("Last seen ${device.lastSeen ?: "never"}", color = TextMuted)
        }
        if (device.revoked) {
            Text("Revoked", color = TextMuted)
        } else {
            TextButton(modifier = Modifier.sizeIn(minHeight = 44.dp), onClick = onRevoke) {
                Text("Revoke", color = ShortColor)
            }
        }
    }
}

@Composable
private fun MetricRow(label: String, value: String, valueColor: Color = TextPrimary) {
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
        Text(label, color = TextMuted)
        Text(value, color = valueColor)
    }
}

@Composable
private fun HealthConfirmDialog(
    session: ConfirmedHealthAction,
    pending: PendingConfirmation,
    onDismiss: () -> Unit,
    onConfirmed: (HealthActionOutcome) -> Unit,
) {
    val scope = rememberCoroutineScope()
    var remaining by remember(pending) { mutableLongStateOf(120) }
    var busy by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    LaunchedEffect(pending) {
        val countdown = ConfirmationCountdown(Instant.parse(pending.created), Instant.parse(pending.expires))
        while (!countdown.isExpired(Instant.now())) {
            remaining = countdown.remainingSeconds(Instant.now())
            delay(1_000)
        }
        remaining = 0
    }
    AlertDialog(
        onDismissRequest = onDismiss,
        containerColor = CardColor,
        title = { Text("Confirm action") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                Text(session.action.warning)
                Text(
                    if (remaining > 0) "%d:%02d remaining".format(remaining / 60, remaining % 60)
                    else "expired - try again",
                    color = if (remaining > 0) Amber else ShortColor,
                )
                error?.let { Text(it, color = ShortColor) }
            }
        },
        confirmButton = {
            Button(
                enabled = !busy && remaining > 0,
                modifier = Modifier.sizeIn(minHeight = 44.dp),
                onClick = {
                    busy = true
                    scope.launch {
                        try {
                            onConfirmed(session.confirm())
                        } catch (_: ConfirmationExpiredException) {
                            remaining = 0
                            error = "expired - try again"
                        } catch (_: Exception) {
                            error = "PC is offline or unreachable. Try Confirm again."
                        } finally {
                            busy = false
                        }
                    }
                },
            ) { Text("Confirm") }
        },
        dismissButton = {
            OutlinedButton(modifier = Modifier.sizeIn(minHeight = 44.dp), onClick = onDismiss) {
                Text("Cancel")
            }
        },
    )
}

private fun toneColor(tone: HealthTone): Color = when (tone) {
    HealthTone.GREEN -> LongColor
    HealthTone.RED -> ShortColor
    HealthTone.AMBER, HealthTone.MISSING -> Amber
}
