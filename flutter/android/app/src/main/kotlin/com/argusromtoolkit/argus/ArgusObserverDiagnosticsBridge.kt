package com.argusromtoolkit.argus

import android.os.Handler
import android.os.Looper
import io.flutter.plugin.common.BinaryMessenger
import io.flutter.plugin.common.MethodCall
import io.flutter.plugin.common.MethodChannel
import java.io.Closeable

/** Exposes persisted diagnostics readiness to the app-owned endpoint controller. */
internal class ArgusObserverDiagnosticsBridge(
    messenger: BinaryMessenger,
    private val endpoint: ObserverV1EndpointController,
) : MethodChannel.MethodCallHandler, Closeable {
    private val channel = MethodChannel(messenger, CHANNEL_NAME)
    private val mainHandler = Handler(Looper.getMainLooper())

    init {
        channel.setMethodCallHandler(this)
    }

    override fun onMethodCall(call: MethodCall, result: MethodChannel.Result) {
        when (call.method) {
            "reconcile" -> reconcile(call, result)
            "status" -> endpoint.status().whenComplete { status, failure ->
                complete(result, status, failure)
            }
            else -> result.notImplemented()
        }
    }

    private fun reconcile(call: MethodCall, result: MethodChannel.Result) {
        val arguments = call.arguments as? Map<*, *>
        val revision = (arguments?.get("revision") as? Number)?.toLong()
        val ready = arguments?.get("runtimeReady") as? Boolean
        val runtimeValue = arguments?.get("runtimeInstanceId")
        val runtimeInstanceId = when (runtimeValue) {
            null -> null
            is String -> runtimeValue.takeIf(::isValidObserverRuntimeInstanceId)
            else -> null
        }
        val preferenceValue = arguments?.get("persistedPreference")
        val preference = when (preferenceValue) {
            null -> null
            is Boolean -> preferenceValue
            else -> {
                result.error("invalid_state", "Observer state is unavailable.", null)
                return
            }
        }
        if (revision == null || revision <= 0 || ready == null ||
            (runtimeValue != null && runtimeInstanceId == null) ||
            ready != (runtimeInstanceId != null)
        ) {
            result.error("invalid_state", "Observer state is unavailable.", null)
            return
        }
        endpoint.reconcile(revision, preference, ready, runtimeInstanceId)
            .whenComplete { status, failure ->
            complete(result, status, failure)
        }
    }

    private fun complete(
        result: MethodChannel.Result,
        status: Map<String, Any?>?,
        failure: Throwable?,
    ) {
        mainHandler.post {
            if (failure != null || status == null) {
                result.error("endpoint_unavailable", "Observer endpoint state is unavailable.", null)
            } else {
                result.success(status)
            }
        }
    }

    fun closeAndAwait(): Boolean {
        channel.setMethodCallHandler(null)
        return endpoint.closeAndAwait()
    }

    override fun close() {
        closeAndAwait()
    }

    private companion object {
        const val CHANNEL_NAME = "com.argusromtoolkit.argus/observer-v1"
    }
}
