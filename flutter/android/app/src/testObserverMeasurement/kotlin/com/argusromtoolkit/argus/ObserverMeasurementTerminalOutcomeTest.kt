package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ObserverMeasurementTerminalOutcomeTest {
    @Test
    fun capturesReportPublishedAfterRequestTimeoutCleanupAndRecovery() {
        val requestBudgetMs = 120L
        val cleanupGraceMs = 5L
        val recoveryDelayMs = 1L
        val reportMarginMs = 4L
        val observationTimeoutMs = observerTerminalOutcomeTimeoutMs(
            requestBudgetMs,
            cleanupGraceMs,
            recoveryDelayMs,
            reportMarginMs,
        )
        var nowMs = 0L
        val reportAvailableAtMs = requestBudgetMs + cleanupGraceMs + recoveryDelayMs

        val report = awaitObserverTerminalReport(
            timeoutMs = observationTimeoutMs,
            pollIntervalMs = 1L,
            nowMillis = { nowMs },
            sleep = { nowMs += it },
            findReport = {
                if (nowMs >= reportAvailableAtMs) {
                    "terminalStatus=Measurement incomplete; native work remains quarantined"
                } else {
                    null
                }
            },
        )

        assertEquals(
            "terminalStatus=Measurement incomplete; native work remains quarantined",
            report,
        )
        assertTrue(nowMs > requestBudgetMs)
        assertTrue(nowMs <= observationTimeoutMs)
        assertFalse(observerTerminalStatusMatches("Complete", "Measurement incomplete"))
    }

    @Test
    fun returnsAfterTheBoundedObservationDeadlineWhenNoReportIsPublished() {
        var nowMs = 0L
        val report = awaitObserverTerminalReport(
            timeoutMs = 7L,
            pollIntervalMs = 2L,
            nowMillis = { nowMs },
            sleep = { nowMs += it },
            findReport = { null },
        )

        assertNull(report)
        assertTrue(nowMs >= 7L)
    }
}
