package com.jaitralabs.stockgplm

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

class StockChartGeometryTest {
    private val candles = (0 until 20).map { index ->
        StockCandle(
            time = "2026-11-30T10:%02d:00+05:30".format(index),
            open = 100.0 + index,
            high = 102.0 + index,
            low = 99.0 + index,
            close = 101.0 + index,
            ema13 = 90.0 + index,
            ema20 = 89.0 + index,
            ema200 = 80.0 + index,
        )
    }

    @Test
    fun priceScaleAndPixelMappingIncludeOpenPlan() {
        val plan = TradePlan(entry = 105.0, stop = 70.0, target = 130.0)
        val scale = StockChartGeometry.priceScale(candles, plan)

        assertTrue(scale.minimum < 70.0)
        assertTrue(scale.maximum > 130.0)
        assertTrue(
            StockChartGeometry.priceToY(130.0, scale, 10f, 210f) <
                StockChartGeometry.priceToY(70.0, scale, 10f, 210f),
        )
    }

    @Test
    fun zoomAndPanWindowAlwaysClampsToAvailableCandles() {
        assertEquals(VisibleWindow(80, 200), StockChartGeometry.visibleWindow(200, 1f, 0f))
        assertEquals(VisibleWindow(140, 200), StockChartGeometry.visibleWindow(200, 2f, -500f))
        assertEquals(VisibleWindow(0, 60), StockChartGeometry.visibleWindow(200, 2f, 500f))
        assertEquals(VisibleWindow(0, 8), StockChartGeometry.visibleWindow(8, 10f, 999f))
    }

    @Test
    fun fireNumbersFollowTimeAndLongIsBelowWhileShortIsAbove() {
        val fires = listOf(
            StockFire(seq = 2, time = candles[7].time, side = "Short"),
            StockFire(seq = 1, time = candles[2].time, side = "Long"),
        )

        val markers = StockChartGeometry.fireMarkers(candles, fires)

        assertEquals(FireMarker(1, 2, MarkerSide.BELOW_CANDLE), markers[0])
        assertEquals(FireMarker(2, 7, MarkerSide.ABOVE_CANDLE), markers[1])
    }

    @Test
    fun stopAndTargetLinesExistOnlyForOpenPlan() {
        assertTrue(StockChartGeometry.planLines(null).isEmpty())
        val lines = StockChartGeometry.planLines(TradePlan(entry = 100.0, stop = 95.0, target = 110.0))
        assertEquals(listOf("STOP", "TARGET"), lines.map(PlanLine::label))
    }
}
