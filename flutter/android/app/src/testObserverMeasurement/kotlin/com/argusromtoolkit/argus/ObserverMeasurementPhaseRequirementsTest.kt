package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class ObserverMeasurementPhaseRequirementsTest {
    @Test
    fun lifecycleCancellationPublishesTheReadyStatusUsedByTheHarness() {
        assertEquals(
            ObserverMeasurementActivity.STATUS_FIXTURE_READY_AFTER_CANCELLATION,
            ObserverMeasurementActivity.fixtureReadyStatus(
                ObserverMeasurementActivity.STATUS_CANCELLED_REUSED,
            ),
        )
    }

    @Test
    fun controlAndTeardownTraceNamesMatchMacrobenchmarkMetrics() {
        assertEquals(
            "ObserverV1.InstrumentationControl",
            ObserverMeasurementActivity.observerTraceSectionName("InstrumentationControl"),
        )
        assertEquals(
            "ObserverV1.RuntimeTeardown",
            ObserverMeasurementActivity.observerTraceSectionName("RuntimeTeardown"),
        )
    }

    @Test
    fun readinessRequiresOnlySerialization() {
        assertEquals(
            setOf("serialization"),
            ObserverMeasurementActivity.requiredObserverMeasurementPhases("Readiness", null),
        )
    }

    @Test
    fun jobLookupRequiresSqlAndSerializationWithoutAssembly() {
        assertEquals(
            setOf("sql", "serialization"),
            ObserverMeasurementActivity.requiredObserverMeasurementPhases("GetJob", null),
        )
    }

    @Test
    fun missingJobFailureRequiresOnlySqlCheckpoint() {
        assertEquals(
            setOf("sql"),
            ObserverMeasurementActivity.requiredObserverMeasurementPhases("GetJobMissing", null),
        )
    }

    @Test
    fun membershipAndContentionRequireAllObserverPhases() {
        val complete = setOf("sql", "assembly", "serialization")
        assertEquals(
            complete,
            ObserverMeasurementActivity.requiredObserverMeasurementPhases(
                "AllActiveLibraryMembership",
                null,
            ),
        )
        assertEquals(
            complete,
            ObserverMeasurementActivity.requiredObserverMeasurementPhases("ExecutorContention", null),
        )
    }

    @Test
    fun retainedHistoryIsAdmittedForACompleteMeasurement() {
        assertEquals(
            true,
            ObserverMeasurementActivity.isMeasurableOperation("RetainedLibraryRefreshHistory"),
        )
        assertEquals(
            setOf("sql", "assembly", "serialization"),
            ObserverMeasurementActivity.requiredObserverMeasurementPhases(
                "RetainedLibraryRefreshHistory",
                null,
            ),
        )
    }

    @Test
    fun retainedHistoryDeadlineRequiresOnlyTheSqlPhaseBeforeItsTypedTimeout() {
        assertEquals(
            setOf("sql"),
            ObserverMeasurementActivity.requiredObserverMeasurementPhases(
                "RetainedHistoryDeadlineProbe",
                null,
            ),
        )
    }

    @Test
    fun cancellationSamplesRequirePhasesThroughTheSelectedGate() {
        assertEquals(
            setOf("sql"),
            ObserverMeasurementActivity.requiredObserverMeasurementPhases(
                "AllActiveLibraryMembership",
                ObserverMeasurementActivity.PHASE_SQL,
            ),
        )
        assertEquals(
            setOf("sql", "assembly"),
            ObserverMeasurementActivity.requiredObserverMeasurementPhases(
                "AllActiveLibraryMembership",
                ObserverMeasurementActivity.PHASE_ASSEMBLY,
            ),
        )
        assertEquals(
            setOf("sql", "assembly", "serialization"),
            ObserverMeasurementActivity.requiredObserverMeasurementPhases(
                "AllActiveLibraryMembership",
                ObserverMeasurementActivity.PHASE_SERIALIZATION,
            ),
        )
    }

    @Test
    fun warmedProcessIsPreparedOnceForRecordedWarmedIterations() {
        val warmupSession = ObserverMeasurementWarmupSession()
        var compilationPrepared = false
        val warmedOperations = mutableListOf<String>()
        val operations = listOf(
            "InstrumentationControl",
            "RetainedLibraryRefreshHistory",
            "AllActiveLibraryMembership",
            "RetainedLibraryRefreshHistory",
        )
        fun setupBlock(): String = warmupSession.prepareOnce(operations) { operation ->
            assertEquals(true, compilationPrepared)
            warmedOperations += operation
            "target-process-1"
        }

        compilationPrepared = true
        assertEquals("target-process-1", setupBlock())
        repeat(30) { assertEquals("target-process-1", setupBlock()) }
        assertEquals(operations.distinct(), warmedOperations)
    }

    @Test(expected = IllegalArgumentException::class)
    fun warmupSequenceRejectsAnOperationThatRestartsTheTargetProcess() {
        ObserverMeasurementWarmupSession().prepareOnce(
            listOf("RetainedLibraryRefreshHistory", "AllActiveLibraryMembership"),
        ) { operation ->
            if (operation == "RetainedLibraryRefreshHistory") "target-process-1" else "target-process-2"
        }
    }

    @Test
    fun warmedSamplesRequireTheVerifiedWarmupProcessIdentity() {
        assertTrue(isObserverMeasurementWarmProcess("process-1", "process-1"))
        assertFalse(isObserverMeasurementWarmProcess(null, "process-1"))
        assertFalse(isObserverMeasurementWarmProcess("", "process-1"))
        assertFalse(isObserverMeasurementWarmProcess("process-1", "process-2"))
    }

    @Test
    fun fixturePhaseDeadlineInterruptsAndReportsTheStalledAction() {
        val executor = Executors.newSingleThreadExecutor()
        val actionStarted = CountDownLatch(1)
        val actionInterrupted = CountDownLatch(1)
        try {
            val failure = try {
                BoundedFixturePhaseRunner(executor).run("fixture_preparation", 100) {
                    actionStarted.countDown()
                    try {
                        CountDownLatch(1).await()
                    } catch (error: InterruptedException) {
                        actionInterrupted.countDown()
                        throw error
                    }
                }
                null
            } catch (error: FixturePhaseTimeoutException) {
                error
            }

            assertTrue(actionStarted.await(1, TimeUnit.SECONDS))
            assertEquals("fixture_preparation", failure?.phase)
            assertEquals(100L, failure?.timeoutMs)
            assertTrue(actionInterrupted.await(1, TimeUnit.SECONDS))
        } finally {
            executor.shutdownNow()
        }
    }

    @Test
    fun missingAsynchronousPhasePssDoesNotInvalidateTiming() {
        val assessment = assessObserverMeasurementPssCheckpoints(
            requiredPhases = setOf("sql", "assembly"),
            observedCheckpointNames = setOf(
                "baseline",
                "terminal",
                "recovery",
                "phase:assembly",
            ),
        )

        assertEquals(emptyList<String>(), assessment.missingMandatoryCheckpoints)
        assertEquals(
            "not_observed_by_async_pss_sampler",
            assessment.phaseObservations.single { it.phase == "sql" }.unavailableReason,
        )
        assertEquals(false, assessment.phaseObservations.single { it.phase == "sql" }.available)
        assertEquals(true, assessment.phaseObservations.single { it.phase == "assembly" }.available)
    }

    @Test
    fun missingBaselineTerminalOrRecoveryPssStillInvalidatesSample() {
        val assessment = assessObserverMeasurementPssCheckpoints(
            requiredPhases = setOf("sql"),
            observedCheckpointNames = setOf("phase:sql"),
        )

        assertEquals(
            setOf("baseline", "terminal", "recovery"),
            assessment.missingMandatoryCheckpoints.toSet(),
        )
    }
}
