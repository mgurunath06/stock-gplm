package com.jaitralabs.stockgplm

import kotlin.math.ceil
import kotlin.math.floor
import kotlin.math.roundToInt

data class VisibleWindow(val start: Int, val endExclusive: Int) {
    val size: Int get() = endExclusive - start
}

data class PriceScale(val minimum: Double, val maximum: Double) {
    val span: Double get() = (maximum - minimum).takeIf { it > 0.0 } ?: 1.0
}

enum class MarkerSide { BELOW_CANDLE, ABOVE_CANDLE }

data class FireMarker(
    val number: Int,
    val candleIndex: Int,
    val side: MarkerSide,
)

data class PlanLine(val label: String, val price: Double)

object StockChartGeometry {
    fun visibleWindow(
        total: Int,
        zoom: Float,
        panBars: Float,
        baseVisible: Int = 120,
        minimumVisible: Int = 12,
    ): VisibleWindow {
        if (total <= 0) return VisibleWindow(0, 0)
        val safeZoom = zoom.coerceIn(1f, 10f)
        val visible = (baseVisible / safeZoom).roundToInt().coerceIn(minimumVisible.coerceAtMost(total), total)
        val latestStart = total - visible
        val start = (latestStart - panBars.roundToInt()).coerceIn(0, latestStart)
        return VisibleWindow(start, start + visible)
    }

    fun priceScale(candles: List<StockCandle>, plan: TradePlan?): PriceScale {
        val values = candles.flatMap { listOfNotNull(it.low, it.high, it.ema13, it.ema20, it.ema200) }.toMutableList()
        plan?.let { values += listOf(it.stop, it.target) }
        if (values.isEmpty()) return PriceScale(0.0, 1.0)
        val low = values.min()
        val high = values.max()
        val padding = ((high - low) * 0.08).takeIf { it > 0.0 } ?: 1.0
        return PriceScale(low - padding, high + padding)
    }

    fun priceToY(price: Double, scale: PriceScale, top: Float, bottom: Float): Float =
        (top + ((scale.maximum - price) / scale.span * (bottom - top))).toFloat()

    fun candleIndexAt(x: Float, left: Float, right: Float, window: VisibleWindow): Int? {
        if (window.size == 0 || x < left || x > right) return null
        val local = floor((x - left) / (right - left) * window.size).toInt().coerceIn(0, window.size - 1)
        return window.start + local
    }

    fun fireMarkers(candles: List<StockCandle>, fires: List<StockFire>): List<FireMarker> {
        val candleByTime = candles.mapIndexed { index, candle -> candle.time to index }.toMap()
        return fires.sortedWith(compareBy(StockFire::time, StockFire::seq)).mapIndexedNotNull { index, fire ->
            candleByTime[fire.markerTime]?.let { candleIndex ->
                FireMarker(
                    number = index + 1,
                    candleIndex = candleIndex,
                    side = if (fire.isShort) MarkerSide.ABOVE_CANDLE else MarkerSide.BELOW_CANDLE,
                )
            }
        }
    }

    fun planLines(openPlan: TradePlan?): List<PlanLine> = if (openPlan == null) {
        emptyList()
    } else {
        listOf(PlanLine("STOP", openPlan.stop), PlanLine("TARGET", openPlan.target))
    }

    fun gridStep(scale: PriceScale, lines: Int): Double = scale.span / ceil(lines.coerceAtLeast(1).toDouble())
}
