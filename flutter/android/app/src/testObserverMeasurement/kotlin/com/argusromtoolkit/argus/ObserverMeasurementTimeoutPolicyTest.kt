package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class ObserverMeasurementTimeoutPolicyTest {
    @Test
    fun defaultsAllowExploratoryWorkAndKeepEveryWaitBounded() {
        val policy = ObserverMeasurementTimeoutPolicy.fromArguments { null }

        assertEquals(30 * 60 * 1_000L, policy.nativeRequestBudgetMs)
        assertEquals(3 * 60 * 60 * 1_000L, policy.fixturePreparationTimeoutMs)
        assertEquals(
            policy.nativeRequestBudgetMs + policy.cleanupGraceMs + policy.pssRecoveryMs
                + policy.terminalReportMarginMs,
            policy.terminalOutcomeTimeoutMs,
        )
    }

    @Test
    fun explicitShortRequestBudgetRemainsAvailableForCancellationTests() {
        val policy = ObserverMeasurementTimeoutPolicy.fromArguments { name ->
            if (name == ObserverMeasurementTimeoutPolicy.ARG_NATIVE_REQUEST_BUDGET_SECONDS) {
                "120"
            } else {
                null
            }
        }

        assertEquals(120_000L, policy.nativeRequestBudgetMs)
        assertEquals(120_000L + policy.cleanupGraceMs + policy.pssRecoveryMs
            + policy.terminalReportMarginMs, policy.terminalOutcomeTimeoutMs)
    }

    @Test
    fun malformedAndOutOfRangeTimeoutArgumentsAreRejected() {
        assertThrows(IllegalArgumentException::class.java) {
            ObserverMeasurementTimeoutPolicy.fromArguments { "many" }
        }
        assertThrows(IllegalArgumentException::class.java) {
            ObserverMeasurementTimeoutPolicy.fromArguments { name ->
                if (name == ObserverMeasurementTimeoutPolicy.ARG_NATIVE_REQUEST_BUDGET_SECONDS) {
                    "0"
                } else {
                    null
                }
            }
        }
    }
}
