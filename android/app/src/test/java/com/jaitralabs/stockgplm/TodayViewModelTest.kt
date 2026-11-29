package com.jaitralabs.stockgplm

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class TodayViewModelTest {
    private val fixture = requireNotNull(javaClass.getResource("/today.json")).readText()
    private val reducer = TodayViewModel()

    @Test
    fun groupsOpenBeforeClosedAndOrdersEachGroupNewestFirst() {
        val state = reducer.reduce(fixture)

        assertEquals(listOf("RELIANCE", "RELIANCE"), state.openSignals.map { it.symbol })
        assertEquals(listOf("TCS", "HDFCBANK"), state.closedSignals.map { it.symbol })
        assertTrue(state.openSignals.first().time > state.openSignals.last().time)
        assertTrue(state.closedSignals.first().time > state.closedSignals.last().time)
    }

    @Test
    fun timeframeMultiSelectAndSideFiltersAreCombined() {
        val filters = TodayFilters(
            timeframes = setOf("5m", "15m", "30m"),
            showLong = false,
            showShort = true,
        )

        val state = reducer.reduce(fixture, filters)

        assertEquals(emptyList<TodaySignal>(), state.openSignals)
        assertEquals(listOf("HDFCBANK"), state.closedSignals.map { it.symbol })
    }

    @Test
    fun bothSidesOffShowsEmptyStateAndResetRestoresDefaults() {
        val hidden = reducer.reduce(
            fixture,
            TodayFilters(showLong = false, showShort = false),
        )

        assertTrue(hidden.isEmpty)
        val reset = reducer.reset(fixture)
        assertFalse(reset.isEmpty)
        assertEquals(TodayFilters.DEFAULT_TIMEFRAMES, reset.filters.timeframes)
        assertTrue(reset.filters.showLong)
        assertTrue(reset.filters.showShort)
    }

    @Test
    fun shadowAndEarlierFireContextComeFromFixtureSignals() {
        val signal = reducer.reduce(fixture).openSignals.first()

        assertTrue(signal.shadow)
        assertEquals("1 earlier fire on RELIANCE today", signal.earlierFiresLine)
    }

    @Test
    fun readinessMappingCoversGreenAmberAndRed() {
        assertEquals(ReadinessTone.GREEN, TodayViewModel.readinessTone("ready"))
        assertEquals(ReadinessTone.AMBER, TodayViewModel.readinessTone("pending"))
        assertEquals(ReadinessTone.RED, TodayViewModel.readinessTone("failed"))
    }

    @Test
    fun repositoryOfflineLabelIsPreservedInTodayState() {
        val repositoryState = RepositoryState(
            payload = fixture,
            fetchedAt = 0L,
            etag = null,
            refreshing = false,
            offline = true,
            status = "offline - last updated 09:42",
        )

        assertEquals(
            "offline - last updated 09:42",
            reducer.reduce(fixture, repositoryState = repositoryState).offlineLabel,
        )
    }
}
