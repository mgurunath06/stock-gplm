package com.jaitralabs.stockgplm

import android.Manifest
import android.content.Intent
import android.content.pm.PackageManager
import android.os.Build
import android.os.Bundle
import androidx.activity.result.contract.ActivityResultContracts
import androidx.activity.ComponentActivity
import androidx.activity.compose.setContent
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.sizeIn
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.NavigationBarItemDefaults
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.darkColorScheme
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import com.google.mlkit.vision.barcode.common.Barcode
import com.google.mlkit.vision.codescanner.GmsBarcodeScannerOptions
import com.google.mlkit.vision.codescanner.GmsBarcodeScanning

val Background = Color(0xFF070B14)
val CardColor = Color(0xFF0E1424)
val Border = Color(0xFF1C2640)
val TextPrimary = Color(0xFFE6EBF5)
val TextMuted = Color(0xFF93A0B8)
val Accent = Color(0xFF4C8DFF)
val LongColor = Color(0xFF2BD4A4)
val ShortColor = Color(0xFFFF6B6B)
val ShadowViolet = Color(0xFFB9A6FF)
val Amber = Color(0xFFFFC46B)

private val StockColors = darkColorScheme(
    primary = Accent,
    secondary = LongColor,
    tertiary = ShadowViolet,
    background = Background,
    surface = CardColor,
    surfaceVariant = Border,
    onPrimary = TextPrimary,
    onSecondary = Background,
    onTertiary = Background,
    onBackground = TextPrimary,
    onSurface = TextPrimary,
    onSurfaceVariant = TextMuted,
    error = ShortColor,
    onError = Background,
)

private enum class AppTab(val label: String) {
    Today("Today"), Stocks("Stocks"), Strategies("Strategies"), Health("Health"),
}

class MainActivity : ComponentActivity() {
    private lateinit var tokenStore: SecureTokenStore
    private lateinit var pcStore: PairedPcStore
    private val pairingApi = PairingApi()
    private var deepLinkSymbol by mutableStateOf<String?>(null)
    private var notificationAction by mutableStateOf<NotificationActionRequest?>(null)
    private var openHealth by mutableStateOf(false)
    private var openHistory by mutableStateOf<HistoryTab?>(null)
    private val notificationPermission = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        tokenStore = SecureTokenStore(this)
        pcStore = PairedPcStore(this)
        deepLinkSymbol = intent.stockSymbol()
        notificationAction = intent.notificationAction()
        openHealth = intent?.data?.let { it.scheme == "stockgplm" && it.host == "health" } == true
        openHistory = intent.historyTab()
        if (Build.VERSION.SDK_INT >= 33 &&
            ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED
        ) {
            notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
        if (tokenStore.load() != null && pcStore.api() != null) {
            BackgroundRefreshScheduler.schedule(this)
            NtfySubscriber.start(this)
            NtfyPollScheduler.schedule(this)
        }
        setContent {
            StockGplmTheme {
                var paired by remember { mutableStateOf(tokenStore.load() != null) }
                if (paired) {
                    val requestedAction = notificationAction
                    if (requestedAction != null) {
                        ConfirmationScreen(requestedAction) { notificationAction = null }
                    } else AppShell(
                        pairedPc = pcStore.api().orEmpty(),
                        initialStockSymbol = deepLinkSymbol,
                        initiallyOpenHealth = openHealth,
                        initiallyOpenHistory = openHistory,
                        onRequestConfirmation = { notificationAction = it },
                    ) {
                        NtfySubscriber.stop(this)
                        NtfyPollScheduler.cancel(this)
                        tokenStore.clear()
                        pcStore.clear()
                        paired = false
                    }
                } else {
                    PairScreen { payload, deviceName, report ->
                        pairingApi.pair(payload, deviceName) { result ->
                            runOnUiThread {
                                result.fold(
                                    onSuccess = { token ->
                                        tokenStore.save(token)
                                        pcStore.saveApi(payload.api)
                                        BackgroundRefreshScheduler.schedule(this@MainActivity)
                                        NtfySubscriber.start(this@MainActivity)
                                        NtfyPollScheduler.schedule(this@MainActivity)
                                        paired = true
                                    },
                                    onFailure = { report(it.message ?: "Pairing failed") },
                                )
                            }
                        }
                    }
                }
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        deepLinkSymbol = intent.stockSymbol()
        notificationAction = intent.notificationAction()
        openHealth = intent.data?.let { it.scheme == "stockgplm" && it.host == "health" } == true
        openHistory = intent.historyTab()
    }

    private fun Intent?.stockSymbol(): String? = this?.data
        ?.takeIf { it.scheme == "stockgplm" && it.host == "stock" }
        ?.lastPathSegment
        ?.takeIf(String::isNotBlank)
        ?.uppercase()

    private fun Intent?.historyTab(): HistoryTab? = this?.data
        ?.takeIf { it.scheme == "stockgplm" && it.host == "alerts" }
        ?.let { if (it.getQueryParameter("tab") == "journal") HistoryTab.JOURNAL else HistoryTab.ALERTS }

    private fun Intent?.notificationAction(): NotificationActionRequest? {
        val uri = this?.data?.takeIf { it.scheme == "stockgplm" && it.host == "action" } ?: return null
        val action = uri.pathSegments.firstOrNull()?.takeIf {
            it in setOf("taken", "keep-paused", "resume")
        } ?: return null
        return NotificationActionRequest(
            action = action,
            signalId = uri.getQueryParameter("signal_id").orEmpty(),
            symbol = uri.getQueryParameter("symbol").orEmpty(),
            strategyId = uri.getQueryParameter("strategy_id").orEmpty(),
            strategyVersion = uri.getQueryParameter("strategy_version").orEmpty(),
            driftDecisionId = uri.getQueryParameter("drift_decision_id").orEmpty(),
        )
    }
}

@Composable
private fun StockGplmTheme(content: @Composable () -> Unit) {
    MaterialTheme(colorScheme = StockColors, content = content)
}

@Composable
private fun PairScreen(onPair: (PairingPayload, String, (String) -> Unit) -> Unit) {
    val context = LocalContext.current
    val scanner = remember(context) {
        val options = GmsBarcodeScannerOptions.Builder()
            .setBarcodeFormats(Barcode.FORMAT_QR_CODE)
            .build()
        GmsBarcodeScanning.getClient(context, options)
    }
    var pasted by remember { mutableStateOf("") }
    var pcUrl by remember { mutableStateOf("") }
    var message by remember { mutableStateOf("") }
    var pairing by remember { mutableStateOf(false) }
    Box(
        modifier = Modifier.fillMaxSize().background(Background).padding(24.dp),
        contentAlignment = Alignment.Center,
    ) {
        Card(
            modifier = Modifier.fillMaxWidth().sizeIn(maxWidth = 560.dp),
            colors = CardDefaults.cardColors(containerColor = CardColor),
        ) {
            Column(modifier = Modifier.padding(20.dp), verticalArrangement = Arrangement.spacedBy(14.dp)) {
                Text("Pair Stock GPLM", style = MaterialTheme.typography.headlineSmall)
                Text("On the PC, open Health → Pair a phone, then scan its QR code.", color = TextMuted)
                Button(
                    enabled = !pairing,
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = {
                        scanner.startScan()
                            .addOnSuccessListener { barcode ->
                                val scanned = barcode.rawValue.orEmpty()
                                try {
                                    PairingPayloadParser.parse(scanned, pcUrl)
                                    pasted = scanned
                                    message = "QR code ready"
                                } catch (error: IllegalArgumentException) {
                                    message = error.message ?: "Invalid pairing QR code"
                                } catch (error: IllegalStateException) {
                                    message = error.message ?: "Invalid pairing QR code"
                                }
                            }
                            .addOnFailureListener { error ->
                                message = error.message ?: "Could not scan QR code"
                            }
                    },
                ) { Text("Scan QR code") }
                Text("Or paste the pairing JSON or code:", color = TextMuted)
                OutlinedTextField(
                    value = pasted,
                    onValueChange = { pasted = it },
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 88.dp),
                    label = { Text("Pairing JSON or code") },
                    minLines = 3,
                )
                OutlinedTextField(
                    value = pcUrl,
                    onValueChange = { pcUrl = it },
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    label = { Text("PC URL (only when pasting a code)") },
                    singleLine = true,
                )
                Text(
                    "Google code scanner does not require camera permission.",
                    color = TextMuted,
                    style = MaterialTheme.typography.bodySmall,
                )
                if (message.isNotBlank()) Text(message, color = ShortColor)
                Button(
                    enabled = !pairing && pasted.isNotBlank(),
                    modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
                    onClick = {
                        try {
                            val payload = PairingPayloadParser.parse(pasted, pcUrl)
                            pairing = true
                            message = "Pairing…"
                            onPair(payload, "${Build.MANUFACTURER} ${Build.MODEL}".trim()) { error ->
                                pairing = false
                                message = error
                            }
                        } catch (error: IllegalArgumentException) {
                            message = error.message ?: "Invalid pairing details"
                        } catch (error: IllegalStateException) {
                            message = error.message ?: "Invalid pairing details"
                        }
                    },
                ) { Text("Pair") }
            }
        }
    }
}

@Composable
private fun AppShell(
    pairedPc: String,
    initialStockSymbol: String?,
    initiallyOpenHealth: Boolean,
    initiallyOpenHistory: HistoryTab?,
    onRequestConfirmation: (NotificationActionRequest) -> Unit,
    onUnpair: () -> Unit,
) {
    val context = LocalContext.current
    val repository = remember(context) { StockGplmRuntime.repository(context) }
    val strategyController = remember(context) { StockGplmRuntime.strategyController(context) }
    val journalController = remember(context) { StockGplmRuntime.journalController(context) }
    var selectedIndex by remember {
        mutableIntStateOf(
            when {
                initiallyOpenHealth -> AppTab.Health.ordinal
                initialStockSymbol != null -> AppTab.Stocks.ordinal
                else -> AppTab.Today.ordinal
            },
        )
    }
    var stockRoute by remember { mutableStateOf(initialStockSymbol?.let { "stock/$it" }) }
    var historyRoute by remember { mutableStateOf(initiallyOpenHistory) }
    val tabs = AppTab.entries
    LaunchedEffect(initialStockSymbol) {
        if (initialStockSymbol != null) {
            stockRoute = "stock/$initialStockSymbol"
            selectedIndex = AppTab.Stocks.ordinal
        }
    }
    LaunchedEffect(initiallyOpenHistory) {
        if (initiallyOpenHistory != null) {
            historyRoute = initiallyOpenHistory
            selectedIndex = AppTab.Today.ordinal
        }
    }
    Scaffold(
        containerColor = Background,
        bottomBar = {
            NavigationBar(containerColor = CardColor) {
                tabs.forEachIndexed { index, tab ->
                    NavigationBarItem(
                        modifier = Modifier.sizeIn(minWidth = 44.dp, minHeight = 44.dp),
                        selected = selectedIndex == index,
                        onClick = {
                            selectedIndex = index
                            if (tab != AppTab.Stocks) stockRoute = null
                            historyRoute = null
                        },
                        icon = { Text(tab.label.take(1)) },
                        label = { Text(tab.label) },
                        colors = NavigationBarItemDefaults.colors(
                            selectedIconColor = Accent,
                            selectedTextColor = TextPrimary,
                            indicatorColor = Border,
                            unselectedIconColor = TextMuted,
                            unselectedTextColor = TextMuted,
                        ),
                    )
                }
            }
        },
    ) { padding ->
        when (tabs[selectedIndex]) {
            AppTab.Today -> if (repository == null) {
                PlaceholderScreen("Today data unavailable", Modifier.padding(padding))
            } else if (historyRoute != null && journalController != null) {
                AlertsJournalScreen(
                    repository = repository,
                    controller = journalController,
                    initialTab = requireNotNull(historyRoute),
                    onBack = { historyRoute = null },
                    onOpenStock = { symbol ->
                        historyRoute = null
                        stockRoute = "stock/$symbol"
                        selectedIndex = AppTab.Stocks.ordinal
                    },
                    modifier = Modifier.padding(padding),
                )
            } else {
                TodayScreen(
                    repository = repository,
                    onOpenHealth = { selectedIndex = AppTab.Health.ordinal },
                    onOpenStock = { symbol ->
                        stockRoute = "stock/$symbol"
                        selectedIndex = AppTab.Stocks.ordinal
                    },
                    onOpenAlerts = { historyRoute = HistoryTab.ALERTS },
                    onOpenJournal = { historyRoute = HistoryTab.JOURNAL },
                    modifier = Modifier.padding(padding),
                )
            }
            AppTab.Stocks -> if (repository == null) {
                PlaceholderScreen("Stocks data unavailable", Modifier.padding(padding))
            } else {
                val route = stockRoute
                if (route == null) {
                    StocksScreen(
                        repository = repository,
                        onOpenStock = { stockRoute = "stock/${it.uppercase()}" },
                        modifier = Modifier.padding(padding),
                    )
                } else {
                    StockScreen(
                        symbol = route.removePrefix("stock/"),
                        repository = repository,
                        onBack = { stockRoute = null },
                        onTaken = onRequestConfirmation,
                        modifier = Modifier.padding(padding),
                    )
                }
            }
            AppTab.Strategies -> if (repository == null || strategyController == null) {
                PlaceholderScreen("Strategies data unavailable", Modifier.padding(padding))
            } else {
                StrategiesScreen(repository, strategyController, Modifier.padding(padding))
            }
            AppTab.Health -> SettingsScreen(pairedPc, onUnpair, Modifier.padding(padding))
        }
    }
}

@Composable
private fun SettingsScreen(pairedPc: String, onUnpair: () -> Unit, modifier: Modifier = Modifier) {
    Column(
        modifier = modifier.fillMaxSize().background(Background)
            .verticalScroll(rememberScrollState()).padding(20.dp),
    ) {
        Text("Health & settings", style = MaterialTheme.typography.headlineSmall)
        Spacer(Modifier.height(16.dp))
        Card(colors = CardDefaults.cardColors(containerColor = CardColor), modifier = Modifier.fillMaxWidth()) {
            Column(modifier = Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text("Paired PC", color = TextMuted)
                Text(pairedPc.ifBlank { "Stock GPLM PC" })
                Text("The device token is encrypted by a non-exportable Android Keystore key.", color = TextMuted)
                Button(modifier = Modifier.sizeIn(minHeight = 44.dp), onClick = onUnpair) { Text("Unpair") }
                NtfySettingsCard(LocalContext.current)
            }
        }
    }
}

@Composable
private fun PlaceholderScreen(title: String, modifier: Modifier = Modifier) {
    Box(
        modifier = modifier.fillMaxSize().background(Background),
        contentAlignment = Alignment.Center,
    ) {
        Text(text = title, color = TextPrimary, style = MaterialTheme.typography.headlineMedium)
    }
}
