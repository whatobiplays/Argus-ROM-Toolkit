package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertSame
import org.junit.Test
import java.io.File

class ObserverLifecycleCancellationRecoveryTest {
    @Test
    fun terminalOutcomeIsCollectedBeforeFixtureRecoveryChecks() {
        val calls = mutableListOf<String>()
        val reports = mutableListOf<String>()
        val reportOutput = newReportFile()

        val result = observeLifecycleCancellationRecovery(
            reportOutput = reportOutput,
            awaitFixtureReady = { output ->
                assertSame(reportOutput, output)
                calls += "fixture-ready"
            },
            collectTerminalOutcome = {
                calls += "terminal-outcome"
                reports += "cancelled-and-reused"
                reports.single()
            },
            validateTerminalOutcome = { calls += "terminal-record-validation" },
            verifyFixture = { calls += "fixture-manifest" },
        )

        assertEquals("cancelled-and-reused", result)
        assertEquals(
            listOf(
                "terminal-outcome",
                "terminal-record-validation",
                "fixture-ready",
                "fixture-manifest",
            ),
            calls,
        )
        assertEquals(listOf("cancelled-and-reused"), reports)
    }

    @Test
    fun terminalRecordRemainsWhenFixtureReadinessFails() {
        val calls = mutableListOf<String>()
        val reports = mutableListOf<String>()
        val reportOutput = newReportFile()
        val fixtureFailure = IllegalStateException("fixture readiness unavailable")
        val terminalReport = "{\"terminalStatus\":\"CancelledAndReused\"}"

        val thrown = try {
            observeLifecycleCancellationRecovery(
                reportOutput = reportOutput,
                awaitFixtureReady = { output ->
                    assertSame(reportOutput, output)
                    calls += "fixture-ready"
                    if (!observerReportIsAlreadyPersisted(output, reports.single())) {
                        output.appendText(reports.single() + "\n")
                    }
                    throw fixtureFailure
                },
                collectTerminalOutcome = {
                    calls += "terminal-outcome"
                    reports += terminalReport
                    reportOutput.writeText(terminalReport + "\n")
                    reports.single()
                },
                validateTerminalOutcome = { calls += "terminal-record-validation" },
                verifyFixture = { calls += "fixture-manifest" },
            )
            null
        } catch (error: IllegalStateException) {
            error
        }

        assertSame(fixtureFailure, thrown)
        assertEquals(listOf(terminalReport), reports)
        assertEquals(listOf(terminalReport), reportOutput.readLines())
        assertEquals(true, observerReportIsAlreadyPersisted(reportOutput, terminalReport))
        assertEquals(false, observerReportIsAlreadyPersisted(reportOutput, "{\"another\":true}"))
        assertEquals(
            listOf("terminal-outcome", "terminal-record-validation", "fixture-ready"),
            calls,
        )
    }

    @Test
    fun invalidTerminalRecordFailsBeforeFixtureRecoveryChecks() {
        val calls = mutableListOf<String>()
        val terminalFailure = IllegalStateException("invalid cancellation record")

        val thrown = try {
            observeLifecycleCancellationRecovery(
                reportOutput = newReportFile(),
                awaitFixtureReady = { _ -> calls += "fixture-ready" },
                collectTerminalOutcome = {
                    calls += "terminal-outcome"
                    "cancelled-but-invalid"
                },
                validateTerminalOutcome = {
                    calls += "terminal-record-validation"
                    throw terminalFailure
                },
                verifyFixture = { calls += "fixture-manifest" },
            )
            null
        } catch (error: IllegalStateException) {
            error
        }

        assertSame(terminalFailure, thrown)
        assertEquals(listOf("terminal-outcome", "terminal-record-validation"), calls)
    }

    @Test
    fun unexpectedTerminalOutcomeFailsBeforeFixtureReadinessCanMaskIt() {
        val calls = mutableListOf<String>()
        val terminalFailure = IllegalStateException("unexpected cancellation outcome")

        val thrown = try {
            observeLifecycleCancellationRecovery(
                reportOutput = newReportFile(),
                awaitFixtureReady = { _ -> calls += "fixture-ready" },
                collectTerminalOutcome = {
                    calls += "terminal-outcome"
                    throw terminalFailure
                },
                validateTerminalOutcome = { calls += "terminal-record-validation" },
                verifyFixture = { calls += "fixture-manifest" },
            )
            null
        } catch (error: IllegalStateException) {
            error
        }

        assertSame(terminalFailure, thrown)
        assertEquals(listOf("terminal-outcome"), calls)
    }

    private fun newReportFile(): File =
        File.createTempFile("observer-lifecycle-cancellation-", ".jsonl").apply {
            deleteOnExit()
        }
}
