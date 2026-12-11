package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.util.regex.Pattern

class ObserverFixtureReadinessTest {
    @Test
    fun selectorAcceptsBothPublishedReadinessLabelsExactly() {
        val matcher = Pattern.compile(ObserverFixtureReadiness.uiAutomatorPattern)

        listOf(
            "Fixture ready",
            "Fixture ready after cancellation",
        ).forEach { label ->
            assertTrue(ObserverFixtureReadiness.matches(label))
            assertTrue(matcher.matcher(label).matches())
        }
    }

    @Test
    fun selectorRejectsUnrelatedAndIncompleteStates() {
        val matcher = Pattern.compile(ObserverFixtureReadiness.uiAutomatorPattern)
        listOf(
            null,
            "",
            "Fixture",
            "Fixture ready after",
            "Fixture ready cancellation",
            "Fixture ready ",
            "fixture ready",
            "Cancelled and executor reused",
            "Complete",
        ).forEach { label ->
            assertFalse(ObserverFixtureReadiness.matches(label))
            if (label != null) assertFalse(matcher.matcher(label).matches())
        }
    }

    @Test
    fun activityReadinessLabelReflectsCancellationRecoveryStatus() {
        assertEquals(
            "Fixture ready after cancellation",
            ObserverFixtureReadiness.labelFor(
                "Cancelled and executor reused",
            ),
        )
        assertEquals(
            "Fixture ready",
            ObserverFixtureReadiness.labelFor("Complete"),
        )
        assertEquals(
            "Fixture ready",
            ObserverFixtureReadiness.labelFor(null),
        )
    }
}
