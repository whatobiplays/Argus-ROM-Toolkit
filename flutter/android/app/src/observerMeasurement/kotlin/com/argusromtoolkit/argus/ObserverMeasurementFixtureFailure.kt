package com.argusromtoolkit.argus

/** Identifies a fixture failure without retaining native payload text. */
internal data class ObserverMeasurementFixtureFailure(
    val stage: String,
    val category: String,
)

private val fixtureFailureCategories = setOf(
    "InvalidFixtureProfile",
    "FixtureProfileConflict",
    "FixtureManifestMismatch",
    "ResourceLimitExceeded",
    "ApplicationQueryFailure",
    "ExecutorFailure",
    "SerializationFailure",
    "ExecutorBusy",
    "InvalidMembershipResult",
    "FixtureOperationCancelled",
    "NativeFixtureError",
    "RuntimeNotReady",
)

/** Reduces a native fixture error to a stable stage and a closed error category. */
internal fun classifyFixtureNativeFailure(
    response: String,
    phase: String,
): ObserverMeasurementFixtureFailure? {
    if (!response.startsWith("ERROR:")) return null

    val nativeCategory = response
        .removePrefix("ERROR:")
        .substringBefore(':')
        .substringBefore('(')
        .takeIf { it in fixtureFailureCategories }
        ?: "NativeFixtureError"
    val stage = when {
        nativeCategory == "RuntimeNotReady" -> "runtime_availability"
        phase == "preparation" -> "fixture_preparation"
        phase == "validation" -> "retained_fixture_validation"
        else -> "fixture_native_operation"
    }
    return ObserverMeasurementFixtureFailure(stage, nativeCategory)
}
