package com.argusromtoolkit.argus

import java.util.regex.Pattern

/** Keeps the fixture readiness labels in sync between the app and its benchmark. */
object ObserverFixtureReadiness {
    const val FIXTURE_READY_LABEL = "Fixture ready"
    const val FIXTURE_READY_AFTER_CANCELLATION_LABEL = "Fixture ready after cancellation"
    const val CANCELLED_AND_REUSED_STATUS = "Cancelled and executor reused"

    private val labelPattern = Pattern.compile(
        listOf(FIXTURE_READY_LABEL, FIXTURE_READY_AFTER_CANCELLATION_LABEL)
            .joinToString(separator = "|", prefix = "^(?:", postfix = ")$") {
                Pattern.quote(it)
            },
    )

    /** Pattern used by UI Automator to match either complete readiness label. */
    val uiAutomatorPattern: String = labelPattern.pattern()

    /** Returns true only when the full text equals one of the published labels. */
    fun matches(label: String?): Boolean =
        label != null && labelPattern.matcher(label).matches()

    /** Selects the readiness label published after the last operation. */
    fun labelFor(lastOperationStatus: String?): String =
        if (lastOperationStatus == CANCELLED_AND_REUSED_STATUS) {
            FIXTURE_READY_AFTER_CANCELLATION_LABEL
        } else {
            FIXTURE_READY_LABEL
        }
}
