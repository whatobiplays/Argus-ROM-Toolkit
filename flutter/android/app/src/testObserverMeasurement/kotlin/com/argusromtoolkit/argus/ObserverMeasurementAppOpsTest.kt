package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertSame
import org.junit.Assert.assertTrue
import org.junit.Assert.assertThrows
import org.junit.Test

class ObserverMeasurementAppOpsTest {
    @Test
    fun acceptsCapturedDevicePackageAllowOutputAfterScopedGrant() {
        val result = parseObserverMeasurementAppOps(
            "MANAGE_EXTERNAL_STORAGE: allow",
        )

        assertTrue(result.allowed)
        assertEquals("allow", result.packageMode)
    }

    @Test
    fun acceptsCapturedDeviceUidAllowOutput() {
        val result = parseObserverMeasurementAppOps(
            "Uid mode: MANAGE_EXTERNAL_STORAGE: allow",
        )

        assertTrue(result.allowed)
        assertEquals("allow", result.uidMode)
        assertNull(result.packageMode)
    }

    @Test
    fun acceptsAllowedModesWithAppOpsMetadata() {
        val result = parseObserverMeasurementAppOps(
            "Uid mode: MANAGE_EXTERNAL_STORAGE: allow; time=+17s0ms ago; duration=+2s0ms",
        )

        assertTrue(result.allowed)
        assertEquals("allow", result.uidMode)
    }

    @Test
    fun packageAllowWithMetadataAppliesWhenUidModeIsDefault() {
        val result = parseObserverMeasurementAppOps(
            """
            Uid mode: MANAGE_EXTERNAL_STORAGE: default
            MANAGE_EXTERNAL_STORAGE: allow; time=+17s0ms ago; duration=+2s0ms
            """.trimIndent(),
        )

        assertTrue(result.allowed)
        assertEquals("default", result.uidMode)
        assertEquals("allow", result.packageMode)
    }

    @Test
    fun uidDenyOverridesPackageAllow() {
        val result = parseObserverMeasurementAppOps(
            """
            Uid mode: MANAGE_EXTERNAL_STORAGE: ignore
            MANAGE_EXTERNAL_STORAGE: allow; time=+17s0ms ago
            """.trimIndent(),
        )

        assertFalse(result.allowed)
        assertEquals("ignore", result.uidMode)
        assertEquals("allow", result.packageMode)
    }

    @Test
    fun uidAllowOverridesPackageDeny() {
        val result = parseObserverMeasurementAppOps(
            """
            Uid mode: MANAGE_EXTERNAL_STORAGE: allow
            MANAGE_EXTERNAL_STORAGE: deny
            """.trimIndent(),
        )

        assertTrue(result.allowed)
    }

    @Test
    fun rejectsDeniedPackageMode() {
        val result = parseObserverMeasurementAppOps(
            "MANAGE_EXTERNAL_STORAGE: deny; time=+17s0ms ago",
        )

        assertFalse(result.allowed)
        assertEquals("deny", result.packageMode)
    }

    @Test
    fun rejectsCapturedDeviceMissingOperationOutput() {
        val result = parseObserverMeasurementAppOps(
            "No operations.\nDefault mode: default",
        )

        assertFalse(result.allowed)
        assertEquals("missing_operation", result.failureReason)
    }

    @Test
    fun rejectsContradictoryNoOperationsAndAllowedModeOutput() {
        val result = parseObserverMeasurementAppOps(
            "No operations.\nMANAGE_EXTERNAL_STORAGE: allow",
        )

        assertFalse(result.allowed)
        assertEquals("malformed_output", result.failureReason)
    }

    @Test
    fun rejectsMalformedAndAmbiguousResponses() {
        val malformed = parseObserverMeasurementAppOps(
            "Uid mode: MANAGE_EXTERNAL_STORAGE: allow without metadata separator",
        )
        val duplicate = parseObserverMeasurementAppOps(
            """
            Uid mode: MANAGE_EXTERNAL_STORAGE: allow
            Uid mode: MANAGE_EXTERNAL_STORAGE: ignore
            """.trimIndent(),
        )

        assertFalse(malformed.allowed)
        assertEquals("malformed_output", malformed.failureReason)
        assertFalse(duplicate.allowed)
        assertEquals("malformed_output", duplicate.failureReason)
    }

    @Test
    fun snapshotPreservesExplicitUidAndPackageModes() {
        val snapshot = parseObserverMeasurementAppOpsSnapshot(
            """
            Uid mode: MANAGE_EXTERNAL_STORAGE: ignore
            MANAGE_EXTERNAL_STORAGE: deny
            """.trimIndent(),
        )

        assertEquals("ignore", snapshot.uidMode)
        assertEquals("deny", snapshot.packageMode)
        assertEquals("deny", snapshot.packageModeForRestore())
    }

    @Test
    fun snapshotUsesDefaultPackageModeWhenNoOperationWasConfigured() {
        val snapshot = parseObserverMeasurementAppOpsSnapshot(
            "No operations.\nDefault mode: default",
        )

        assertNull(snapshot.uidMode)
        assertNull(snapshot.packageMode)
        assertEquals("default", snapshot.packageModeForRestore())
    }

    @Test
    fun snapshotRejectsMalformedAppOpsOutput() {
        assertThrows(IllegalArgumentException::class.java) {
            parseObserverMeasurementAppOpsSnapshot("not appops output")
        }
    }

    @Test
    fun appOpsSnapshotIsRestoredAfterSuccessfulMeasurement() {
        val snapshot = ObserverMeasurementAppOpsSnapshot(
            uidMode = "default",
            packageMode = "deny",
        )
        var restored: ObserverMeasurementAppOpsSnapshot? = null

        val result = withObserverMeasurementAppOpsRestored(
            snapshot = snapshot,
            restore = { restored = it },
        ) { 42 }

        assertEquals(42, result)
        assertEquals(snapshot, restored)
    }

    @Test
    fun appOpsSnapshotIsRestoredWhenMeasurementThrows() {
        val snapshot = ObserverMeasurementAppOpsSnapshot(
            uidMode = null,
            packageMode = "ignore",
        )
        val measurementFailure = IllegalStateException("measurement failed")
        var restored: ObserverMeasurementAppOpsSnapshot? = null

        val thrown = assertThrows(IllegalStateException::class.java) {
            withObserverMeasurementAppOpsRestored(
                snapshot = snapshot,
                restore = { restored = it },
            ) { throw measurementFailure }
        }

        assertSame(measurementFailure, thrown)
        assertEquals(snapshot, restored)
    }

    @Test
    fun postRunFixtureValidationCompletesBeforeAppOpsRestoration() {
        val events = mutableListOf<String>()

        withObserverMeasurementAppOpsVerifiedRun(
            snapshot = ObserverMeasurementAppOpsSnapshot(uidMode = null, packageMode = "default"),
            restore = { events += "restore" },
            runBenchmark = { events += "benchmark" },
            verifyCollectedSamples = { events += "samples" },
            verifyFixtureAfterRun = { events += "fixture" },
        )

        assertEquals(listOf("benchmark", "samples", "fixture", "restore"), events)
    }

    @Test
    fun appOpsRestorationRunsWhenBenchmarkThrows() {
        assertSequenceFailureRestores("benchmark")
    }

    @Test
    fun appOpsRestorationRunsWhenSampleValidationThrows() {
        assertSequenceFailureRestores("samples")
    }

    @Test
    fun appOpsRestorationRunsWhenPostRunFixtureValidationThrows() {
        assertSequenceFailureRestores("fixture")
    }

    private fun assertSequenceFailureRestores(failingStage: String) {
        val events = mutableListOf<String>()
        val failure = IllegalStateException("$failingStage failed")
        val thrown = assertThrows(IllegalStateException::class.java) {
            withObserverMeasurementAppOpsVerifiedRun(
                snapshot = ObserverMeasurementAppOpsSnapshot(uidMode = null, packageMode = "default"),
                restore = { events += "restore" },
                runBenchmark = {
                    events += "benchmark"
                    if (failingStage == "benchmark") throw failure
                },
                verifyCollectedSamples = {
                    events += "samples"
                    if (failingStage == "samples") throw failure
                },
                verifyFixtureAfterRun = {
                    events += "fixture"
                    if (failingStage == "fixture") throw failure
                },
            )
        }

        val expectedEvents = when (failingStage) {
            "benchmark" -> listOf("benchmark", "restore")
            "samples" -> listOf("benchmark", "samples", "restore")
            "fixture" -> listOf("benchmark", "samples", "fixture", "restore")
            else -> error("Unknown sequence stage: $failingStage")
        }
        assertSame(failure, thrown)
        assertEquals(expectedEvents, events)
    }
}
