package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ObserverMeasurementSampleHandoffTest {
    @Test
    fun newIntentWaitsUntilTheOriginalSampleReportIsPublished() {
        val handoff = ObserverMeasurementSampleHandoff<String>()
        val sample = ObserverMeasurementSampleContext(
            runId = "run-1",
            profileId = "correctness-anchor",
            operation = "AllActiveLibraryMembership",
            sampleMode = "fresh",
            sampleIndex = 2,
            fixtureVerified = true,
        )

        handoff.begin(sample)

        assertTrue(handoff.defer("readiness"))
        assertEquals(sample, handoff.activeContext())

        val completed = handoff.complete(sample, "report-1")

        assertEquals(sample, completed.context)
        assertEquals("readiness", completed.deferredUpdate)
        assertEquals("report-1", completed.terminalReport)
        assertFalse(handoff.defer("next-sample"))
    }

    @Test
    fun completionMustMatchTheActiveSample() {
        val handoff = ObserverMeasurementSampleHandoff<String>()
        val active = sampleContext("run-1", 1)

        handoff.begin(active)

        try {
            handoff.complete(sampleContext("run-1", 2), "report-2")
            throw AssertionError("a different sample must not complete the active handoff")
        } catch (_: IllegalStateException) {
            assertEquals(active, handoff.activeContext())
        }
    }

    @Test
    fun terminalReportSurvivesActivityRecreationUntilNextSampleBegins() {
        val handoff = ObserverMeasurementSampleHandoff<String>()
        val first = sampleContext("run-1", 1)
        val terminalReport = "{\"sampleIndex\":1}"

        handoff.begin(first)
        val completion = handoff.complete(first, terminalReport)

        assertEquals(terminalReport, completion.terminalReport)
        assertEquals(terminalReport, handoff.lastCompletedReport())

        handoff.begin(sampleContext("run-1", 2))

        assertNull(handoff.lastCompletedReport())
    }

    private fun sampleContext(runId: String, sampleIndex: Int) =
        ObserverMeasurementSampleContext(
            runId = runId,
            profileId = "correctness-anchor",
            operation = "AllActiveLibraryMembership",
            sampleMode = "fresh",
            sampleIndex = sampleIndex,
            fixtureVerified = true,
        )
}
