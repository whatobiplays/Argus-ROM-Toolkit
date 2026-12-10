package com.argusromtoolkit.argus

import java.io.File

/**
 * Checks whether a captured terminal report is already present in the JSONL evidence file.
 * A recovery wait can encounter the same report after it has been collected, so it mustn't
 * append a duplicate sample.
 */
internal fun observerReportIsAlreadyPersisted(output: File, report: String): Boolean =
    output.isFile && output.bufferedReader().useLines { lines -> lines.any { it == report } }

/**
 * Validates the terminal cancellation record before checking fixture recovery.
 * The report destination is passed to the readiness check so a failed UI wait
 * can preserve a terminal record that was already collected.
 */
internal fun <T> observeLifecycleCancellationRecovery(
    reportOutput: File,
    awaitFixtureReady: (File) -> Unit,
    collectTerminalOutcome: () -> T,
    validateTerminalOutcome: (T) -> Unit,
    verifyFixture: () -> Unit,
): T {
    val terminalOutcome = collectTerminalOutcome()
    validateTerminalOutcome(terminalOutcome)
    awaitFixtureReady(reportOutput)
    verifyFixture()
    return terminalOutcome
}
