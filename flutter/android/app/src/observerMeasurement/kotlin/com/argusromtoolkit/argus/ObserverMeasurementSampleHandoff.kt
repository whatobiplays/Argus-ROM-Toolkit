package com.argusromtoolkit.argus

/** Identifies a sample independently of later Activity intents. */
internal data class ObserverMeasurementSampleContext(
    val runId: String,
    val profileId: String,
    val operation: String,
    val sampleMode: String,
    val sampleIndex: Int,
    val fixtureVerified: Boolean,
)

internal data class ObserverMeasurementSampleCompletion<T>(
    val context: ObserverMeasurementSampleContext,
    val deferredUpdate: T?,
    val terminalReport: String,
)

/** Holds one Activity update until its active sample has published a terminal record. */
internal class ObserverMeasurementSampleHandoff<T> {
    private var active: ObserverMeasurementSampleContext? = null
    private var deferredUpdate: T? = null
    private var hasDeferredUpdate = false
    private var lastCompletedReport: String? = null

    @Synchronized
    fun begin(context: ObserverMeasurementSampleContext) {
        check(active == null) { "A measurement sample is already active" }
        active = context
        deferredUpdate = null
        hasDeferredUpdate = false
        lastCompletedReport = null
    }

    @Synchronized
    fun defer(update: T): Boolean {
        if (active == null) return false
        deferredUpdate = update
        hasDeferredUpdate = true
        return true
    }

    @Synchronized
    fun complete(
        context: ObserverMeasurementSampleContext,
        terminalReport: String,
    ): ObserverMeasurementSampleCompletion<T> {
        check(active == context) { "Only the active sample can complete the handoff" }
        lastCompletedReport = terminalReport
        val completion = ObserverMeasurementSampleCompletion(
            context = context,
            deferredUpdate = if (hasDeferredUpdate) deferredUpdate else null,
            terminalReport = terminalReport,
        )
        active = null
        deferredUpdate = null
        hasDeferredUpdate = false
        return completion
    }

    @Synchronized
    fun activeContext(): ObserverMeasurementSampleContext? = active

    @Synchronized
    fun lastCompletedReport(): String? = lastCompletedReport
}
