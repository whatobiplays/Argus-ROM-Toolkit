package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class ObserverMeasurementSampleCountTest {
    @Test
    fun absentValueUsesDefaultWithinBounds() {
        assertEquals(
            10,
            parseObserverMeasurementSampleCountArgument("freshSamples", null, 10, 1, 10),
        )
    }

    @Test
    fun explicitMalformedValueIsRejectedInsteadOfUsingDefault() {
        val error = assertThrows(IllegalArgumentException::class.java) {
            parseObserverMeasurementSampleCountArgument("freshSamples", "many", 10, 1, 10)
        }

        assertEquals("freshSamples must be an integer", error.message)
    }

    @Test
    fun explicitValueOutsideBoundsIsRejected() {
        assertThrows(IllegalArgumentException::class.java) {
            parseObserverMeasurementSampleCountArgument("freshSamples", "11", 10, 1, 10)
        }
    }
}
