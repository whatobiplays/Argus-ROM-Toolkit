package com.argusromtoolkit.argus

/** Computes and enforces the bounded wait for a measurement's terminal report. */
internal fun observerTerminalOutcomeTimeoutMs(
    requestBudgetMs: Long,
    cleanupGraceMs: Long,
    recoveryDelayMs: Long,
    reportMarginMs: Long,
): Long {
    require(requestBudgetMs > 0L)
    require(cleanupGraceMs >= 0L)
    require(recoveryDelayMs >= 0L)
    require(reportMarginMs >= 0L)
    return Math.addExact(
        Math.addExact(
            Math.addExact(requestBudgetMs, cleanupGraceMs),
            recoveryDelayMs,
        ),
        reportMarginMs,
    )
}

/** Waits for a published report until a monotonic, bounded deadline. */
internal fun <T : Any> awaitObserverTerminalReport(
    timeoutMs: Long,
    pollIntervalMs: Long,
    nowMillis: () -> Long,
    sleep: (Long) -> Unit,
    findReport: () -> T?,
): T? {
    require(timeoutMs > 0L)
    require(pollIntervalMs > 0L)
    val deadline = Math.addExact(nowMillis(), timeoutMs)
    while (true) {
        val now = nowMillis()
        if (now > deadline) return null
        findReport()?.let { return it }
        val remaining = deadline - now
        if (remaining <= 0L) return null
        sleep(minOf(pollIntervalMs, remaining))
    }
}

/** Keeps typed failures and incomplete work out of successful-operation results. */
internal fun observerTerminalStatusMatches(expected: String, actual: String): Boolean =
    expected == actual
