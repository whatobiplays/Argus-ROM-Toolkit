package com.argusromtoolkit.argus

private val observerFailureCodes = setOf(
    "Busy",
    "Cancelled",
    "TimedOut",
    "StaleLibraryView",
    "InvalidLibraryViewToken",
    "UnauthorizedPeer",
    "UnsupportedVersion",
    "UnsupportedOperation",
    "MalformedRequest",
    "IncompleteEvidence",
    "IncompleteHistory",
    "IncompleteMembership",
    "IntegrityConflict",
    "ResourceLimitExceeded",
    "NotReady",
    "InternalError",
    "ApplicationFailure",
)

private val observerFailureStages = setOf(
    "Accept",
    "AuthenticatePeer",
    "Parse",
    "Validate",
    "Read",
    "Assemble",
    "Serialize",
    "Cancel",
    "Transport",
)

private val observerBridgeErrorCodes = setOf(
    "RunNotQueued",
    "InvalidRequest",
    "InvalidCancelPhase",
    "InvalidPriorGameIds",
    "UnsupportedOperation",
    "MalformedRequest",
    "ResourceLimitExceeded",
    "MeasurementWorkerUnavailable",
    "MeasurementWorkerPanicked",
    "ClockUnavailable",
    "ResponseFrameFailed",
    "InvalidUtf8",
    "RuntimeNotReady",
    "NativeCallException",
    "NativeLinkageError",
)

/** Assigns each typed failure to one measurement outcome class. */
internal fun observerMeasurementNativeOutcomeKind(code: String, stage: String): String = when {
    code == "TimedOut" -> "native_request_timeout"
    stage == "Serialize" -> "response_serialization_failure"
    code == "ResourceLimitExceeded" -> "resource_limit_rejection"
    else -> "typed_failure"
}

/** Keeps only known bridge categories from an error string. */
internal fun sanitizedObserverBridgeErrorCode(rawCode: String): String = rawCode
    .substringBefore(':')
    .substringBefore('(')
    .takeIf { it in observerBridgeErrorCodes }
    ?: "Other"

internal fun isKnownObserverFailureCode(code: String): Boolean = code in observerFailureCodes

internal fun isKnownObserverFailureStage(stage: String): Boolean = stage in observerFailureStages
