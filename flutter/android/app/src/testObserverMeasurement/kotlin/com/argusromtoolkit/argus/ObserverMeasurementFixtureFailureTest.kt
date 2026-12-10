package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Test

class ObserverMeasurementFixtureFailureTest {
    @Test
    fun retainedValidationFailureKeepsItsStageAndStableCategory() {
        val failure = classifyFixtureNativeFailure(
            response = "ERROR:FixtureManifestMismatch:private database detail",
            phase = "validation",
        )

        assertEquals(
            ObserverMeasurementFixtureFailure("retained_fixture_validation", "FixtureManifestMismatch"),
            failure,
        )
        assertFalse(failure.toString().contains("private database detail"))
    }

    @Test
    fun runtimeAvailabilityFailureIsNotReportedAsManifestFailure() {
        val failure = classifyFixtureNativeFailure(
            response = "ERROR:RuntimeNotReady",
            phase = "validation",
        )

        assertEquals(
            ObserverMeasurementFixtureFailure("runtime_availability", "RuntimeNotReady"),
            failure,
        )
    }

    @Test
    fun unknownNativeDetailsAreReducedToOneSafeCategory() {
        val failure = classifyFixtureNativeFailure(
            response = "ERROR:UnexpectedFailure:/data/user/0/private.db",
            phase = "preparation",
        )

        assertEquals(
            ObserverMeasurementFixtureFailure("fixture_preparation", "NativeFixtureError"),
            failure,
        )
        assertFalse(failure.toString().contains("/data/user/0"))
    }
}
