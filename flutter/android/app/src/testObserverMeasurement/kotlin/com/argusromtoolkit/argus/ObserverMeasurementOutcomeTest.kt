package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Test

class ObserverMeasurementOutcomeTest {
    @Test
    fun nativeFailureClassificationKeepsTimeoutResourceAndSerializationOutcomesDistinct() {
        assertEquals("native_request_timeout", observerMeasurementNativeOutcomeKind("TimedOut", "Read"))
        assertEquals(
            "resource_limit_rejection",
            observerMeasurementNativeOutcomeKind("ResourceLimitExceeded", "Assemble"),
        )
        assertEquals(
            "response_serialization_failure",
            observerMeasurementNativeOutcomeKind("InternalError", "Serialize"),
        )
        assertEquals("typed_failure", observerMeasurementNativeOutcomeKind("Busy", "Accept"))
    }

    @Test
    fun bridgeErrorClassificationDropsUnrecognizedPayloadText() {
        assertEquals("RuntimeNotReady", sanitizedObserverBridgeErrorCode("RuntimeNotReady"))
        assertEquals("Other", sanitizedObserverBridgeErrorCode("Unexpected:/private/path"))
    }
}
