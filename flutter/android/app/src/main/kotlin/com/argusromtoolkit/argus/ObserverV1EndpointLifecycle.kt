package com.argusromtoolkit.argus

internal interface ObserverV1ManagedEndpoint {
    val generation: Long
    val runtimeInstanceId: String

    fun start()

    fun retire(): Boolean
}

internal fun interface ObserverV1EndpointFactory {
    fun create(
        generation: Long,
        runtimeInstanceId: String,
        peerUid: Int,
        onFailure: (Long) -> Unit,
    ): ObserverV1ManagedEndpoint
}

/** Keeps listener ownership tied to one ready runtime generation. */
internal class ObserverV1EndpointLifecycle(
    private val policyAvailable: Boolean,
    private val policySha256: String?,
    private val policyReasonCode: String?,
    private val peerUid: Int?,
    private val factory: ObserverV1EndpointFactory,
    private val onFailure: (Long) -> Unit,
) {
    @Volatile
    private var desiredRuntimeInstanceId: String? = null
    @Volatile
    private var activeEndpoint: ObserverV1ManagedEndpoint? = null
    private var latestRevision = 0L
    private var failedRuntimeInstanceId: String? = null
    private var persistedPreference: Boolean? = null
    private var runtimeReady = false
    private var runtimeInstanceId: String? = null
    @Volatile
    private var listenerState = "stopped"

    fun reconcile(
        revision: Long,
        preference: Boolean?,
        isRuntimeReady: Boolean,
        requestedRuntimeInstanceId: String?,
    ): Map<String, Any?> {
        if (revision <= latestRevision) return snapshot()
        latestRevision = revision
        persistedPreference = preference

        if (isRuntimeReady != (requestedRuntimeInstanceId != null) ||
            requestedRuntimeInstanceId?.let(::isValidObserverRuntimeInstanceId) == false
        ) {
            desiredRuntimeInstanceId = null
            runtimeReady = false
            runtimeInstanceId = null
            listenerState = if (retireActiveEndpoint()) {
                "runtime_not_ready"
            } else {
                "retirement_failed"
            }
            return snapshot()
        }

        runtimeReady = isRuntimeReady
        runtimeInstanceId = requestedRuntimeInstanceId
        desiredRuntimeInstanceId = requestedRuntimeInstanceId
        if (failedRuntimeInstanceId != requestedRuntimeInstanceId) {
            failedRuntimeInstanceId = null
        }

        val shouldListen = preference == true && runtimeReady && policyAvailable && peerUid != null
        if (!shouldListen) {
            listenerState = if (retireActiveEndpoint()) {
                when {
                    !policyAvailable || peerUid == null -> "unavailable"
                    preference == null -> "preference_unavailable"
                    !runtimeReady -> "runtime_not_ready"
                    else -> "stopped"
                }
            } else {
                "retirement_failed"
            }
            if (preference != true) failedRuntimeInstanceId = null
            return snapshot()
        }

        val current = activeEndpoint
        if (current != null &&
            (current.runtimeInstanceId != requestedRuntimeInstanceId ||
                listenerState == "retirement_failed")
        ) {
            if (!retireActiveEndpoint()) {
                listenerState = "retirement_failed"
                return snapshot()
            }
        } else if (current != null) {
            return snapshot()
        }

        if (failedRuntimeInstanceId == requestedRuntimeInstanceId) {
            listenerState = "failed"
            return snapshot()
        }

        val endpoint = factory.create(
            latestRevision,
            checkNotNull(requestedRuntimeInstanceId),
            checkNotNull(peerUid),
            onFailure,
        )
        activeEndpoint = endpoint
        listenerState = "starting"
        return try {
            endpoint.start()
            listenerState = "listening"
            snapshot()
        } catch (_: Exception) {
            if (endpoint.retire()) {
                activeEndpoint = null
                listenerState = "unavailable"
            } else {
                listenerState = "retirement_failed"
            }
            snapshot()
        }
    }

    fun onEndpointFailure(generation: Long) {
        if (activeEndpoint?.generation != generation) return
        failedRuntimeInstanceId = runtimeInstanceId
        listenerState = if (retireActiveEndpoint()) "failed" else "retirement_failed"
    }

    fun accepts(runtimeId: String): Boolean =
        runtimeId == desiredRuntimeInstanceId &&
            activeEndpoint?.runtimeInstanceId == runtimeId &&
            (listenerState == "starting" || listenerState == "listening")

    fun close(): Boolean {
        desiredRuntimeInstanceId = null
        val retired = retireActiveEndpoint()
        listenerState = if (retired) "stopped" else "retirement_failed"
        return retired
    }

    fun snapshot(): Map<String, Any?> = mapOf(
        "persistedPreference" to persistedPreference,
        "runtimeReady" to runtimeReady,
        "runtimeInstanceId" to runtimeInstanceId,
        "listenerState" to listenerState,
        "policyAvailable" to policyAvailable,
        "policySha256" to policySha256,
        "policyReasonCode" to policyReasonCode,
    )

    private fun retireActiveEndpoint(): Boolean {
        val previous = activeEndpoint ?: return true
        val retired = try {
            previous.retire()
        } catch (_: Exception) {
            false
        }
        if (retired) activeEndpoint = null
        return retired
    }
}

internal fun isValidObserverRuntimeInstanceId(value: String): Boolean =
    value.length == 32 &&
        value.all { it in '0'..'9' || it in 'a'..'f' } &&
        value.any { it != '0' }
