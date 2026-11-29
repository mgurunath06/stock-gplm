package com.jaitralabs.stockgplm

import android.content.Context
import android.content.Intent
import android.widget.Toast
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.gestures.detectTransformGestures
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.ColumnScope
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.sizeIn
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material3.Button
import androidx.compose.material3.Card
import androidx.compose.material3.CardDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.nativeCanvas
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalClipboardManager
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.AnnotatedString
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.LifecycleOwner
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.collect
import kotlinx.coroutines.launch
import java.time.Instant
import java.util.Locale
import kotlin.math.abs
import kotlin.math.max

private val Timeframes = listOf("5m", "15m", "30m", "60m", "1d")

@Composable
fun StocksScreen(
    repository: StockRepository,
    onOpenStock: (String) -> Unit,
    modifier: Modifier = Modifier,
) {
    var query by remember { mutableStateOf("") }
    var symbols by remember { mutableStateOf(emptyList<String>()) }
    var offline by remember { mutableStateOf<String?>(null) }
    LaunchedEffect(repository) {
        repository.universe().collect { result ->
            result.payload?.let { symbols = StockUniverseParser.symbols(it) }
            offline = result.status.takeIf { result.offline }
        }
    }
    val visible = remember(query, symbols) {
        symbols.filter { query.isBlank() || it.contains(query.trim(), ignoreCase = true) }
    }
    Column(modifier.fillMaxSize().background(Background).padding(16.dp)) {
        Text("Stocks", style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
        Text("Search the configured live universe", color = TextMuted)
        offline?.let { Text(it, color = Amber, style = MaterialTheme.typography.bodySmall) }
        OutlinedTextField(
            value = query,
            onValueChange = { query = it.uppercase() },
            modifier = Modifier.fillMaxWidth().padding(vertical = 12.dp).sizeIn(minHeight = 44.dp),
            label = { Text("Symbol") },
            singleLine = true,
        )
        if (query.isNotBlank() && query.matches(Regex("[A-Z0-9&.-]+"))) {
            Button(
                onClick = { onOpenStock(query.trim()) },
                modifier = Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp),
            ) { Text("Open ${query.trim()}") }
            Spacer(Modifier.height(8.dp))
        }
        LazyColumn(verticalArrangement = Arrangement.spacedBy(8.dp)) {
            items(visible, key = { it }) { symbol ->
                Card(
                    modifier = Modifier.fillMaxWidth().clickable { onOpenStock(symbol) },
                    colors = CardDefaults.cardColors(containerColor = CardColor),
                ) {
                    Row(
                        Modifier.fillMaxWidth().sizeIn(minHeight = 52.dp).padding(horizontal = 16.dp),
                        verticalAlignment = Alignment.CenterVertically,
                    ) {
                        Text(symbol, fontWeight = FontWeight.Bold)
                        Spacer(Modifier.weight(1f))
                        Text("Open chart", color = Accent)
                    }
                }
            }
        }
    }
}

@Composable
fun StockScreen(
    symbol: String,
    repository: StockRepository,
    onBack: () -> Unit,
    onTaken: (NotificationActionRequest) -> Unit,
    modifier: Modifier = Modifier,
) {
    val context = LocalContext.current
    val clipboard = LocalClipboardManager.current
    val reducer = remember { StockViewModel() }
    var timeframe by remember { mutableStateOf("15m") }
    var state by remember(symbol) { mutableStateOf(StockScreenState(symbol = symbol.uppercase())) }
    var refreshTick by remember { mutableIntStateOf(0) }
    var visible by remember { mutableStateOf(true) }
    val lifecycleOwner = context as LifecycleOwner

    DisposableEffect(lifecycleOwner) {
        val observer = LifecycleEventObserver { _, event ->
            if (event == Lifecycle.Event.ON_START) visible = true
            if (event == Lifecycle.Event.ON_STOP) visible = false
        }
        lifecycleOwner.lifecycle.addObserver(observer)
        onDispose { lifecycleOwner.lifecycle.removeObserver(observer) }
    }
    LaunchedEffect(visible, symbol, timeframe) {
        while (visible && StockRefreshPolicy.isMarketHours(Instant.now())) {
            delay(60_000)
            refreshTick += 1
        }
    }
    LaunchedEffect(symbol, timeframe, refreshTick) {
        state = state.copy(timeframe = timeframe, refreshing = true, error = null, why = null)
        launch {
            repository.stock(symbol).collect { result ->
                state = reducer.repositoryStatus(state, result)
                result.payload?.let { payload ->
                    val normalized = reducer.stockSymbol(payload)
                    if (normalized.isNotBlank()) state = state.copy(symbol = normalized)
                }
            }
        }
        launch {
            repository.bars(symbol, timeframe).collect { result ->
                state = reducer.repositoryStatus(state, result)
                result.payload?.let { state = reducer.applyBars(state, it) }
            }
        }
        launch {
            repository.fires(symbol).collect { result ->
                state = reducer.repositoryStatus(state, result)
                result.payload?.let { payload ->
                    state = reducer.applyFires(state, payload)
                    val fire = state.latestFire ?: return@let
                    val fireTimeframe = fire.timeframe.ifBlank { timeframe }
                    repository.why(symbol, fireTimeframe, fire.strategy, fire.markerTime).collect { whyResult ->
                        state = reducer.repositoryStatus(state, whyResult)
                        whyResult.payload?.let { state = reducer.applyWhy(state, it) }
                    }
                }
            }
        }
    }

    val latestFire = state.latestFire
    val plan = state.openPlan
    Scaffold(
        modifier = modifier,
        containerColor = Background,
        bottomBar = {
            StockActionBar(
                enabled = plan != null && latestFire != null,
                onSnooze = {
                    val fire = latestFire ?: return@StockActionBar
                    PhoneSnoozeStore(context).snooze(state.symbol, fire.strategy)
                    Toast.makeText(context, "Snoozed for 30 minutes", Toast.LENGTH_SHORT).show()
                },
                onTaken = {
                    val fire = latestFire ?: return@StockActionBar
                    onTaken(
                        NotificationActionRequest(
                            action = "taken",
                            signalId = fire.signal_id.ifBlank { fire.key },
                            symbol = state.symbol,
                            strategyId = fire.strategy,
                            strategyVersion = fire.strategyVersion,
                        ),
                    )
                },
                onOpenOrder = {
                    val openPlan = plan ?: return@StockActionBar
                    clipboard.setText(AnnotatedString(OrderTicketBuilder.build(state.symbol, openPlan)))
                    openShoonyaIfInstalled(context)
                    Toast.makeText(context, "Shoonya order ticket copied", Toast.LENGTH_SHORT).show()
                },
            )
        },
    ) { contentPadding ->
        LazyColumn(
            modifier = Modifier.fillMaxSize().background(Background),
            contentPadding = PaddingValues(
                start = 16.dp,
                top = contentPadding.calculateTopPadding() + 12.dp,
                end = 16.dp,
                bottom = contentPadding.calculateBottomPadding() + 16.dp,
            ),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            item { StockHeader(state, timeframe, onBack) { timeframe = it } }
            item {
                StockChartCard(state)
            }
            item { TradePlanCard(state.openPlan, timeframe) }
            item { WhyCard(state.why, state.latestFire) }
            item { FiresCard(state.fires) }
            state.error?.let { message -> item { Text(message, color = ShortColor) } }
        }
    }
}

@Composable
private fun StockHeader(
    state: StockScreenState,
    timeframe: String,
    onBack: () -> Unit,
    onTimeframe: (String) -> Unit,
) {
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            OutlinedButton(onClick = onBack, modifier = Modifier.sizeIn(minHeight = 44.dp)) { Text("Back") }
            Spacer(Modifier.width(12.dp))
            Column {
                Text(state.symbol, style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.Bold)
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text(state.lastPrice?.money() ?: "--", fontWeight = FontWeight.Bold)
                    Spacer(Modifier.width(8.dp))
                    val change = state.percentChange
                    Text(
                        change?.let { "%+.2f%%".format(Locale.US, it) } ?: "--",
                        color = if ((change ?: 0.0) >= 0.0) LongColor else ShortColor,
                    )
                    if (state.refreshing) {
                        Spacer(Modifier.width(8.dp))
                        CircularProgressIndicator(Modifier.size(14.dp), strokeWidth = 2.dp)
                    }
                }
            }
            Spacer(Modifier.weight(1f))
            state.offlineLabel?.let { Text(it, color = Amber, style = MaterialTheme.typography.bodySmall) }
        }
        Row(Modifier.horizontalScroll(rememberScrollState()), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            Timeframes.forEach { item ->
                if (item == timeframe) {
                    Button(onClick = { onTimeframe(item) }, modifier = Modifier.sizeIn(minHeight = 44.dp)) { Text(item) }
                } else {
                    OutlinedButton(onClick = { onTimeframe(item) }, modifier = Modifier.sizeIn(minHeight = 44.dp)) { Text(item) }
                }
            }
        }
    }
}

@Composable
private fun StockChartCard(state: StockScreenState) {
    var zoom by remember(state.symbol, state.timeframe) { mutableFloatStateOf(1f) }
    var panBars by remember(state.symbol, state.timeframe) { mutableFloatStateOf(0f) }
    var selected by remember(state.symbol, state.timeframe) { mutableStateOf<StockCandle?>(null) }
    val window = StockChartGeometry.visibleWindow(state.candles.size, zoom, panBars)
    val visibleCandles = state.candles.subList(window.start, window.endExclusive)
    val scale = StockChartGeometry.priceScale(visibleCandles, state.openPlan)
    val markers = StockChartGeometry.fireMarkers(state.candles, state.fires)

    SectionCard("Live chart") {
        Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            Legend("EMA13", Accent)
            Legend("EMA20", Amber)
            Legend("EMA200", ShadowViolet)
        }
        Text("Pinch to zoom · drag to pan · tap a candle for OHLC", color = TextMuted, style = MaterialTheme.typography.bodySmall)
        Box(Modifier.fillMaxWidth().height(330.dp)) {
            if (visibleCandles.isEmpty()) {
                Text("No local candles for this timeframe.", color = TextMuted, modifier = Modifier.align(Alignment.Center))
            } else {
                Canvas(
                    Modifier.fillMaxSize()
                        .pointerInput(state.candles, window) {
                            detectTapGestures { offset ->
                                StockChartGeometry.candleIndexAt(offset.x, 48f, size.width - 12f, window)?.let {
                                    selected = state.candles.getOrNull(it)
                                }
                            }
                        }
                        .pointerInput(state.candles.size, zoom, panBars) {
                            detectTransformGestures { _, pan, gestureZoom, _ ->
                                zoom = (zoom * gestureZoom).coerceIn(1f, 10f)
                                panBars = (panBars + (-pan.x / size.width * max(1, window.size))).coerceAtLeast(0f)
                            }
                        },
                ) {
                    val left = 48f
                    val right = size.width - 12f
                    val top = 16f
                    val bottom = size.height - 22f
                    repeat(5) { line ->
                        val y = top + (bottom - top) * line / 4f
                        drawLine(Border, Offset(left, y), Offset(right, y), 1f)
                        val price = scale.maximum - scale.span * line / 4.0
                        drawContext.canvas.nativeCanvas.drawText(
                            "%.2f".format(Locale.US, price), 2f, y + 4f,
                            android.graphics.Paint().apply { color = android.graphics.Color.rgb(147, 160, 184); textSize = 10.dp.toPx() },
                        )
                    }
                    fun x(globalIndex: Int): Float = left + (globalIndex - window.start + .5f) * (right - left) / window.size
                    fun y(price: Double): Float = StockChartGeometry.priceToY(price, scale, top, bottom)
                    val candleWidth = max(2f, (right - left) / window.size * .55f)
                    visibleCandles.forEachIndexed { localIndex, candle ->
                        val index = window.start + localIndex
                        val center = x(index)
                        val up = candle.close >= candle.open
                        val color = if (up) LongColor else ShortColor
                        drawLine(color, Offset(center, y(candle.high)), Offset(center, y(candle.low)), 1.3f)
                        val bodyTop = y(maxOf(candle.open, candle.close))
                        val bodyHeight = max(1f, abs(y(candle.open) - y(candle.close)))
                        if (up) {
                            drawRect(color, Offset(center - candleWidth / 2, bodyTop), Size(candleWidth, bodyHeight), style = Stroke(1.4f))
                        } else {
                            drawRect(color, Offset(center - candleWidth / 2, bodyTop), Size(candleWidth, bodyHeight))
                        }
                    }
                    listOf(
                        Triple({ c: StockCandle -> c.ema13 }, Accent, "EMA13"),
                        Triple({ c: StockCandle -> c.ema20 }, Amber, "EMA20"),
                        Triple({ c: StockCandle -> c.ema200 }, ShadowViolet, "EMA200"),
                    ).forEach { (value, color, _) ->
                        val path = Path()
                        var started = false
                        visibleCandles.forEachIndexed { localIndex, candle ->
                            value(candle)?.let { price ->
                                val pointX = x(window.start + localIndex)
                                if (started) path.lineTo(pointX, y(price)) else {
                                    path.moveTo(pointX, y(price)); started = true
                                }
                            }
                        }
                        if (started) drawPath(path, color, style = Stroke(1.7f))
                    }
                    StockChartGeometry.planLines(state.openPlan).forEach { line ->
                        val color = if (line.label == "STOP") ShortColor else LongColor
                        val lineY = y(line.price)
                        drawLine(
                            color,
                            Offset(left, lineY),
                            Offset(right, lineY),
                            strokeWidth = 1.5f,
                            pathEffect = PathEffect.dashPathEffect(floatArrayOf(8f, 6f)),
                        )
                        drawContext.canvas.nativeCanvas.drawText(
                            line.label, left + 4f, lineY - 4f,
                            android.graphics.Paint().apply { this.color = color.toArgb(); textSize = 10.dp.toPx() },
                        )
                    }
                    markers.filter { it.candleIndex in window.start until window.endExclusive }.forEach { marker ->
                        val candle = state.candles[marker.candleIndex]
                        val markerY = if (marker.side == MarkerSide.BELOW_CANDLE) y(candle.low) + 16f else y(candle.high) - 16f
                        val markerX = x(marker.candleIndex)
                        val color = if (marker.side == MarkerSide.BELOW_CANDLE) LongColor else ShortColor
                        drawCircle(color, 10f, Offset(markerX, markerY))
                        val arrowEnd = if (marker.side == MarkerSide.BELOW_CANDLE) markerY - 18f else markerY + 18f
                        drawLine(color, Offset(markerX, markerY), Offset(markerX, arrowEnd), 2f)
                        val headDirection = if (marker.side == MarkerSide.BELOW_CANDLE) 5f else -5f
                        drawLine(color, Offset(markerX, arrowEnd), Offset(markerX - 4f, arrowEnd + headDirection), 2f)
                        drawLine(color, Offset(markerX, arrowEnd), Offset(markerX + 4f, arrowEnd + headDirection), 2f)
                        drawContext.canvas.nativeCanvas.drawText(
                            marker.number.toString(), markerX - 3f, markerY + 4f,
                            android.graphics.Paint().apply { this.color = android.graphics.Color.rgb(7, 11, 20); textSize = 11.dp.toPx(); isFakeBoldText = true },
                        )
                    }
                }
                selected?.let { candle ->
                    Card(
                        modifier = Modifier.align(Alignment.TopEnd).padding(8.dp),
                        colors = CardDefaults.cardColors(containerColor = Background),
                    ) {
                        Text(
                            "O ${candle.open.money()}  H ${candle.high.money()}\nL ${candle.low.money()}  C ${candle.close.money()}",
                            modifier = Modifier.padding(8.dp),
                            style = MaterialTheme.typography.bodySmall,
                        )
                    }
                }
            }
        }
    }
}

@Composable
private fun TradePlanCard(plan: TradePlan?, timeframe: String) {
    SectionCard("Trade plan") {
        if (plan == null) {
            Text("No open plan for this stock.", color = TextMuted)
        } else {
            Row(verticalAlignment = Alignment.CenterVertically) {
                SideLabel(plan.side)
                Spacer(Modifier.width(8.dp))
                StateTag(plan.state)
            }
            val metrics = listOf(
                "Entry" to plan.entry.money(), "Stop" to plan.stop.money(),
                "Target" to plan.target.money(), "R" to (plan.r?.let { "%.2f R".format(Locale.US, it) } ?: "--"),
                "Size hint" to plan.size_hint, "Strategy" to plan.strategy,
                "Timeframe" to timeframe, "State" to plan.state,
            )
            metrics.chunked(2).forEach { row ->
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    row.forEach { (label, value) -> Metric(label, value, Modifier.weight(1f)) }
                    if (row.size == 1) Spacer(Modifier.weight(1f))
                }
            }
        }
    }
}

@Composable
private fun WhyCard(trace: WhyTrace?, fire: StockFire?) {
    var expanded by remember(fire?.key) { mutableStateOf(true) }
    SectionCard("Why it fired") {
        Row(
            Modifier.fillMaxWidth().sizeIn(minHeight = 44.dp).clickable { expanded = !expanded },
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(fire?.strategy ?: "No fire selected", color = TextMuted)
            Spacer(Modifier.weight(1f))
            Text(if (expanded) "Hide" else "Show", color = Accent)
        }
        if (expanded) {
            if (trace == null) Text("No stored trace for the latest fire.", color = TextMuted)
            trace?.conditions?.filter { it.passed != null }?.forEach { condition ->
                Row(
                    Modifier.fillMaxWidth().border(1.dp, Border, RoundedCornerShape(8.dp)).padding(10.dp),
                    verticalAlignment = Alignment.CenterVertically,
                ) {
                    Text(if (condition.passed == true) "✓" else "×", color = if (condition.passed == true) LongColor else ShortColor)
                    Spacer(Modifier.width(8.dp))
                    Text(condition.expression, modifier = Modifier.weight(1f))
                    Text(condition.displayValue, color = TextMuted)
                }
            }
        }
    }
}

@Composable
private fun FiresCard(fires: List<StockFire>) {
    SectionCard("All fires on this stock") {
        Text("Every strategy · Active and Shadow", color = TextMuted, style = MaterialTheme.typography.bodySmall)
        if (fires.isEmpty()) Text("No Active or Shadow fires recorded.", color = TextMuted)
        fires.forEachIndexed { index, fire ->
            Column(Modifier.fillMaxWidth().border(1.dp, Border, RoundedCornerShape(8.dp)).padding(10.dp)) {
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Text("#${index + 1}  ${fire.strategy}", fontWeight = FontWeight.Bold, modifier = Modifier.weight(1f))
                    StateTag(fire.state)
                }
                Row(horizontalArrangement = Arrangement.spacedBy(10.dp), verticalAlignment = Alignment.CenterVertically) {
                    SideLabel(fire.side)
                    Text(fire.time.replace('T', ' ').take(16), color = TextMuted)
                }
                Text(
                    "Entry ${fire.entryValue?.money() ?: "--"} · ${fire.outcome} · ${fire.net_r?.let { "%.2f R".format(Locale.US, it) } ?: "--"}",
                    color = TextMuted,
                )
            }
        }
    }
}

@Composable
private fun StockActionBar(
    enabled: Boolean,
    onSnooze: () -> Unit,
    onTaken: () -> Unit,
    onOpenOrder: () -> Unit,
) {
    Row(
        Modifier.fillMaxWidth().background(CardColor).border(1.dp, Border).padding(8.dp),
        horizontalArrangement = Arrangement.spacedBy(8.dp),
    ) {
        OutlinedButton(enabled = enabled, onClick = onSnooze, modifier = Modifier.weight(1f).sizeIn(minHeight = 44.dp)) {
            Text("Snooze")
        }
        Button(enabled = enabled, onClick = onTaken, modifier = Modifier.weight(1f).sizeIn(minHeight = 44.dp)) {
            Text("Taken")
        }
        OutlinedButton(enabled = enabled, onClick = onOpenOrder, modifier = Modifier.weight(1f).sizeIn(minHeight = 44.dp)) {
            Text("Open order")
        }
    }
}

@Composable
private fun SectionCard(title: String, content: @Composable ColumnScope.() -> Unit) {
    Card(
        modifier = Modifier.fillMaxWidth().border(1.dp, Border, RoundedCornerShape(12.dp)),
        colors = CardDefaults.cardColors(containerColor = CardColor),
    ) {
        Column(Modifier.padding(14.dp), verticalArrangement = Arrangement.spacedBy(10.dp)) {
            Text(title, fontWeight = FontWeight.Bold)
            content()
        }
    }
}

@Composable
private fun Metric(label: String, value: String, modifier: Modifier = Modifier) {
    Column(modifier.background(Background, RoundedCornerShape(8.dp)).border(1.dp, Border, RoundedCornerShape(8.dp)).padding(10.dp)) {
        Text(label, color = TextMuted, style = MaterialTheme.typography.bodySmall)
        Text(value, fontWeight = FontWeight.Bold)
    }
}

@Composable
private fun SideLabel(side: String) {
    val short = side.equals("Short", true)
    Text(if (short) "↓ SHORT" else "↑ LONG", color = if (short) ShortColor else LongColor, fontWeight = FontWeight.Bold)
}

@Composable
private fun StateTag(state: String) {
    Text(
        state,
        color = if (state.equals("Shadow", true)) ShadowViolet else LongColor,
        modifier = Modifier.border(1.dp, if (state.equals("Shadow", true)) ShadowViolet else LongColor, RoundedCornerShape(6.dp)).padding(horizontal = 7.dp, vertical = 3.dp),
        style = MaterialTheme.typography.labelSmall,
    )
}

@Composable
private fun Legend(label: String, color: Color) {
    Row(verticalAlignment = Alignment.CenterVertically) {
        Box(Modifier.width(18.dp).height(3.dp).background(color))
        Spacer(Modifier.width(4.dp))
        Text(label, color = TextMuted, style = MaterialTheme.typography.bodySmall)
    }
}

private fun Double.money(): String = "₹%,.2f".format(Locale("en", "IN"), this)

private fun openShoonyaIfInstalled(context: Context) {
    val packageNames = listOf("com.finvasia.shoonya", "com.shoonya.app")
    val launch = packageNames.firstNotNullOfOrNull { context.packageManager.getLaunchIntentForPackage(it) }
    if (launch != null) context.startActivity(launch.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
}

private fun Color.toArgb(): Int = android.graphics.Color.argb(
    (alpha * 255).toInt(), (red * 255).toInt(), (green * 255).toInt(), (blue * 255).toInt(),
)
