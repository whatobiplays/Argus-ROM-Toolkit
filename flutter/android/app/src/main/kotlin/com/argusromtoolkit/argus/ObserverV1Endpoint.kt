package com.argusromtoolkit.argus

import android.content.Context
import android.net.LocalServerSocket
import android.net.LocalSocket
import android.system.Os
import android.system.OsConstants
import android.system.ErrnoException
import org.json.JSONObject
import java.io.Closeable
import java.io.ByteArrayOutputStream
import java.io.EOFException
import java.io.FileDescriptor
import java.io.IOException
import java.net.SocketTimeoutException
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.charset.CodingErrorAction
import java.security.MessageDigest
import java.util.Collections
import java.util.concurrent.CompletableFuture
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutionException
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.ScheduledThreadPoolExecutor
import java.util.concurrent.Semaphore
import java.util.concurrent.SynchronousQueue
import java.util.concurrent.ThreadFactory
import java.util.concurrent.ThreadPoolExecutor
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException
import java.util.concurrent.atomic.AtomicBoolean

internal object ObserverV1Native {
    @JvmStatic external fun nativeEffectiveRequestBudgetMs(body: ByteArray): Long
    @JvmStatic external fun nativeHandleRequest(
        token: Long,
        runtimeInstanceId: String,
        body: ByteArray,
        frameAcquisitionElapsedNanos: Long,
        socket: LocalSocket,
        activeRead: ObserverV1ActiveRead,
    ): Boolean
    @JvmStatic external fun nativeCancelRequest(
        token: Long,
        runtimeInstanceId: String,
        body: ByteArray,
    ): Boolean
    @JvmStatic external fun nativeCancelConnection(token: Long, runtimeInstanceId: String)
    @JvmStatic external fun nativeExpireRequest(token: Long, runtimeInstanceId: String)
    @JvmStatic external fun nativeCancelActive(runtimeInstanceId: String)
    @JvmStatic external fun nativeFinishRequest(token: Long, runtimeInstanceId: String)
}

internal data class ObserverPeerPolicy(
    val available: Boolean,
    val peerUid: Int?,
    val policySha256: String?,
    val reasonCode: String?,
) {
    companion object {
        private const val ASSET_NAME = "observer-peer-policy.json"
        private const val MAX_POLICY_ASSET_BYTES = 8 * 1024
        private val policyDigestField = Regex(",\"policySha256\":\"([0-9a-f]{64})\"")
        private val digestPattern = Regex("[0-9a-f]{64}")
        private val recordNames = setOf("formal", "owner_pin", "review", "target_binding")

        fun load(context: Context): ObserverPeerPolicy {
            val rawBytes = try {
                context.assets.open(ASSET_NAME).use { input ->
                    val output = ByteArrayOutputStream()
                    val buffer = ByteArray(1024)
                    var total = 0
                    while (true) {
                        val read = input.read(buffer)
                        if (read < 0) break
                        total += read
                        if (total > MAX_POLICY_ASSET_BYTES) {
                            return unavailable("policy_asset_too_large")
                        }
                        output.write(buffer, 0, read)
                    }
                    output.toByteArray()
                }
            } catch (_: IOException) {
                return unavailable("policy_asset_unavailable")
            }
            val raw = try {
                Charsets.UTF_8.newDecoder()
                    .onMalformedInput(CodingErrorAction.REPORT)
                    .onUnmappableCharacter(CodingErrorAction.REPORT)
                    .decode(ByteBuffer.wrap(rawBytes))
                    .toString()
            } catch (_: Exception) {
                return unavailable("policy_asset_malformed")
            }
            return parse(raw)
        }

        internal fun parse(raw: String): ObserverPeerPolicy {
            if (!raw.endsWith('\n') || raw.endsWith("\n\n") || raw.contains('\r')) {
                return unavailable("policy_asset_malformed")
            }
            val canonical = raw.dropLast(1)
            val matches = policyDigestField.findAll(canonical).toList()
            if (matches.size != 1) return unavailable("policy_asset_malformed")

            val digest = matches.single().groupValues[1]
            val unsigned = canonical.removeRange(matches.single().range)
            if (!digest.equals(sha256(unsigned.toByteArray(Charsets.UTF_8)), ignoreCase = false)) {
                return unavailable("policy_digest_mismatch")
            }

            val document = try {
                JSONObject(canonical)
            } catch (_: Exception) {
                return unavailable("policy_asset_malformed")
            }
            val schemaVersion = document.opt("schemaVersion")
            if (schemaVersion !is Number || schemaVersion.toInt() != 1 ||
                schemaVersion.toDouble() != 1.0 || document.optString("policySha256") != digest
            ) {
                return unavailable("policy_asset_malformed")
            }

            val isAvailable = document.opt("available")
            if (isAvailable == false) {
                val allowedKeys = setOf(
                    "available", "peerUid", "policySha256", "reasonCode", "schemaVersion",
                    "sourceRecordSha256", "targetBindingSha256",
                )
                if (keys(document) != allowedKeys ||
                    document.opt("peerUid") != JSONObject.NULL ||
                    document.opt("sourceRecordSha256") != JSONObject.NULL ||
                    document.opt("targetBindingSha256") != JSONObject.NULL
                ) {
                    return unavailable("policy_asset_malformed")
                }
                val reason = document.optString("reasonCode")
                if (reason !in setOf(
                        "private_policy_unavailable",
                        "private_record_integrity_failed",
                        "private_policy_binding_failed",
                    )
                ) {
                    return unavailable("policy_asset_malformed")
                }
                return ObserverPeerPolicy(false, null, digest, reason)
            }
            if (isAvailable != true) return unavailable("policy_asset_malformed")

            val allowedKeys = setOf(
                "available", "peerUid", "policySha256", "schemaVersion",
                "sourceRecordSha256", "targetBindingSha256",
            )
            if (keys(document) != allowedKeys) return unavailable("policy_asset_malformed")
            val uidValue = document.opt("peerUid")
            if (uidValue !is Number) return unavailable("policy_asset_malformed")
            val uidLong = uidValue.toLong()
            if (uidLong <= 0 || uidLong > Int.MAX_VALUE || uidValue.toDouble() != uidLong.toDouble()) {
                return unavailable("policy_asset_malformed")
            }
            if (!digestPattern.matches(document.optString("targetBindingSha256"))) {
                return unavailable("policy_asset_malformed")
            }
            val sources = document.optJSONObject("sourceRecordSha256")
                ?: return unavailable("policy_asset_malformed")
            if (keys(sources) != recordNames || recordNames.any { !digestPattern.matches(sources.optString(it)) }) {
                return unavailable("policy_asset_malformed")
            }
            return ObserverPeerPolicy(true, uidLong.toInt(), digest, null)
        }

        private fun keys(value: JSONObject): Set<String> =
            value.keys().asSequence().toSet()

        private fun unavailable(reason: String) = ObserverPeerPolicy(false, null, null, reason)

        private fun sha256(bytes: ByteArray): String = MessageDigest.getInstance("SHA-256")
            .digest(bytes)
            .joinToString("") { byte -> "%02x".format(byte) }
    }
}

/** Owns the app-scoped ObserverV1 endpoint and serializes its lifecycle. */
internal class ObserverV1EndpointController(context: Context) : Closeable {
    private val applicationContext = context.applicationContext
    private val policy = ObserverPeerPolicy.load(applicationContext)
    private val lifecycle = Executors.newSingleThreadExecutor(namedThread("observer-v1-lifecycle"))
    @Volatile
    private var closeResult: Boolean? = null
    private val requestTokens = ObserverV1RequestTokenAllocator()
    private val endpointLifecycle: ObserverV1EndpointLifecycle by lazy {
        ObserverV1EndpointLifecycle(
            policyAvailable = policy.available,
            policySha256 = policy.policySha256,
            policyReasonCode = policy.reasonCode,
            peerUid = policy.peerUid,
            factory = ObserverV1EndpointFactory { generation, runtimeId, peerUid, onFailure ->
                EndpointGeneration(
                    generation = generation,
                    runtimeInstanceId = runtimeId,
                    peerUid = peerUid,
                    onFailure = onFailure,
                    isRuntimeCurrent = { endpointLifecycle.accepts(it) },
                )
            },
            onFailure = ::onEndpointFailure,
        )
    }

    fun reconcile(
        revision: Long,
        preference: Boolean?,
        isRuntimeReady: Boolean,
        runtimeInstanceId: String?,
    ): CompletableFuture<Map<String, Any?>> {
        val completion = CompletableFuture<Map<String, Any?>>()
        lifecycle.execute {
            completion.complete(
                endpointLifecycle.reconcile(
                    revision,
                    preference,
                    isRuntimeReady,
                    runtimeInstanceId,
                ),
            )
        }
        return completion
    }

    fun status(): CompletableFuture<Map<String, Any?>> {
        val completion = CompletableFuture<Map<String, Any?>>()
        lifecycle.execute { completion.complete(endpointLifecycle.snapshot()) }
        return completion
    }

    private fun onEndpointFailure(generation: Long) {
        try {
            lifecycle.execute { endpointLifecycle.onEndpointFailure(generation) }
        } catch (_: java.util.concurrent.RejectedExecutionException) {
            // Controller shutdown already owns endpoint retirement.
        }
    }

    @Synchronized
    fun closeAndAwait(): Boolean {
        closeResult?.let { return it }
        return awaitObserverEndpointRetirement(
            lifecycle,
            ENDPOINT_CLOSE_WAIT_MS,
            endpointLifecycle::close,
        ).also { closeResult = it }
    }

    override fun close() {
        closeAndAwait()
    }

    private inner class EndpointGeneration(
        override val generation: Long,
        override val runtimeInstanceId: String,
        private val peerUid: Int,
        private val onFailure: (Long) -> Unit,
        private val isRuntimeCurrent: (String) -> Boolean,
    ) : ObserverV1ManagedEndpoint {
        private val retired = AtomicBoolean(false)
        private val admittedConnections = Semaphore(MAX_CONNECTIONS)
        private val clients = Collections.newSetFromMap(
            ConcurrentHashMap<LocalSocket, Boolean>(),
        )
        private val workers = ThreadPoolExecutor(
            MAX_WORKERS,
            MAX_WORKERS,
            0L,
            TimeUnit.MILLISECONDS,
            SynchronousQueue(),
            namedThread("observer-v1-worker"),
            ThreadPoolExecutor.AbortPolicy(),
        )
        private val controlReaders = ThreadPoolExecutor(
            MAX_CONNECTIONS,
            MAX_CONNECTIONS,
            0L,
            TimeUnit.MILLISECONDS,
            SynchronousQueue(),
            namedThread("observer-v1-control"),
            ThreadPoolExecutor.AbortPolicy(),
        )
        private val deadlines = ScheduledThreadPoolExecutor(1, namedThread("observer-v1-deadline"))
            .apply { removeOnCancelPolicy = true }
        private lateinit var server: LocalServerSocket
        private lateinit var acceptThread: Thread
        private val retirement = createObserverV1EndpointRetirement(
            runtimeInstanceId = runtimeInstanceId,
            cancelActive = ObserverV1Native::nativeCancelActive,
            shutdownListener = {
                if (::server.isInitialized) shutdownDescriptor(server.fileDescriptor)
            },
            closeListener = {
                if (::server.isInitialized && server.fileDescriptor.valid()) {
                    server.close()
                    if (server.fileDescriptor.valid()) {
                        throw IOException("Observer listener remained open after close")
                    }
                }
            },
            shutdownClients = {
                clients.forEach { shutdownDescriptor(it.fileDescriptor) }
            },
            closeClients = {
                var allClosed = true
                clients.toList().forEach { socket ->
                    try {
                        socket.close()
                    } catch (_: Exception) {
                        allClosed = false
                    }
                    try {
                        if (!socket.isClosed) allClosed = false
                    } catch (_: Exception) {
                        allClosed = false
                    }
                }
                if (!allClosed) throw IOException("An observer client remained open after close")
            },
            executors = listOf(workers, controlReaders, deadlines),
            acceptThread = { if (::acceptThread.isInitialized) acceptThread else null },
            clientsEmpty = { clients.isEmpty() },
            cleanupThreadFactory = namedThread("observer-v1-retirement-$generation"),
        )

        override fun start() {
            server = LocalServerSocket(SOCKET_NAME)
            acceptThread = namedThread("observer-v1-accept").newThread(::acceptLoop)
            acceptThread.start()
        }

        private fun acceptLoop() {
            try {
                while (!retired.get()) {
                    val socket = server.accept()
                    val acceptedAt = System.nanoTime()
                    if (retired.get() || !admittedConnections.tryAcquire()) {
                        closeQuietly(socket)
                        continue
                    }
                    clients.add(socket)
                    try {
                        workers.execute {
                            try {
                                serve(socket, acceptedAt)
                            } finally {
                                clients.remove(socket)
                                admittedConnections.release()
                                closeQuietly(socket)
                            }
                        }
                    } catch (_: java.util.concurrent.RejectedExecutionException) {
                        clients.remove(socket)
                        admittedConnections.release()
                        closeQuietly(socket)
                    }
                }
            } catch (_: IOException) {
                if (!retired.get()) {
                    onFailure(generation)
                    closeQuietly(server)
                }
            }
        }

        private fun serve(socket: LocalSocket, acceptedAt: Long) {
            val token = requestTokens.nextOrNull() ?: return
            try {
                if (socket.peerCredentials.uid != peerUid) return
                if (!isDispatchable()) return
                val hostDeadline = acceptedAt + HOST_REQUEST_BUDGET_NANOS
                val header = readExactly(socket, FRAME_HEADER_BYTES, hostDeadline)
                val bodyLength = ByteBuffer.wrap(header).order(ByteOrder.BIG_ENDIAN).int
                if (bodyLength <= 0 || bodyLength > MAX_REQUEST_BODY_BYTES) return
                val body = readExactly(socket, bodyLength, hostDeadline)
                if (!isDispatchable()) return

                val nativeBudgetMs = ObserverV1Native.nativeEffectiveRequestBudgetMs(body)
                val budgetMs = if (nativeBudgetMs in 1..MAX_HOST_REQUEST_BUDGET_MS) {
                    nativeBudgetMs
                } else {
                    INVALID_REQUEST_BUDGET_MS
                }
                val deadlineAt = acceptedAt + TimeUnit.MILLISECONDS.toNanos(budgetMs)
                val remainingNanos = deadlineAt - System.nanoTime()
                if (remainingNanos <= 0) {
                    ObserverV1Native.nativeExpireRequest(token, runtimeInstanceId)
                    return
                }
                val activeRead = ObserverV1ActiveRead(
                    input = socket.inputStream,
                    setTimeout = { timeoutMs -> socket.soTimeout = timeoutMs },
                    shutdownInput = { socket.shutdownInput() },
                    remainingNanos = { deadlineAt - System.nanoTime() },
                    requestToken = token,
                    runtimeInstanceId = runtimeInstanceId,
                    controlReaders = controlReaders,
                    cancelRequest = ObserverV1Native::nativeCancelRequest,
                    cancelOwnedRequest = ObserverV1Native::nativeCancelConnection,
                    expireOwnedRequest = ObserverV1Native::nativeExpireRequest,
                )
                val timeout: ScheduledFuture<*> = deadlines.schedule(
                    {
                        ObserverV1Native.nativeExpireRequest(token, runtimeInstanceId)
                        closeQuietly(socket)
                    },
                    remainingNanos,
                    TimeUnit.NANOSECONDS,
                )
                try {
                    if (!isDispatchable()) return
                    val frameElapsedNanos = System.nanoTime() - acceptedAt
                    ObserverV1Native.nativeHandleRequest(
                        token,
                        runtimeInstanceId,
                        body,
                        frameElapsedNanos,
                        socket,
                        activeRead,
                    )
                } finally {
                    finishObserverRequestAfterReadCleanup(
                        activeRead = activeRead,
                        retireEndpoint = {
                            retired.set(true)
                            onFailure(generation)
                        },
                        finishRequest = {
                            ObserverV1Native.nativeFinishRequest(token, runtimeInstanceId)
                        },
                    )
                    timeout.cancel(false)
                }
            } catch (_: IOException) {
                // The peer may close at any point; an incomplete response is discarded.
            } catch (_: SecurityException) {
                // A missing or unreadable peer identity is an authorization failure.
            } catch (_: LinkageError) {
                // An unavailable native bridge keeps the endpoint closed.
            }
        }

        private fun isDispatchable(): Boolean =
            !retired.get() && isRuntimeCurrent(runtimeInstanceId)

        private fun readExactly(socket: LocalSocket, length: Int, deadlineAt: Long): ByteArray {
            val bytes = ByteArray(length)
            val input = socket.inputStream
            var offset = 0
            while (offset < bytes.size) {
                val remaining = deadlineAt - System.nanoTime()
                if (remaining <= 0) throw SocketTimeoutException()
                val timeoutMs = ((remaining + NANOS_PER_MILLI - 1) / NANOS_PER_MILLI)
                    .coerceIn(1, Int.MAX_VALUE.toLong())
                    .toInt()
                socket.soTimeout = timeoutMs
                val read = input.read(bytes, offset, bytes.size - offset)
                if (read < 0) throw EOFException()
                offset += read
            }
            return bytes
        }

        override fun retire(): Boolean {
            return retirement.retire { retired.set(true) }
        }
    }

    companion object {
        private const val SOCKET_NAME = "argus_observer_v1"
        private const val FRAME_HEADER_BYTES = 4
        private const val MAX_REQUEST_BODY_BYTES = 16 * 1024
        private const val MAX_CONNECTIONS = 2
        private const val MAX_WORKERS = 2
        private const val MAX_HOST_REQUEST_BUDGET_MS = 90_000L
        private const val INVALID_REQUEST_BUDGET_MS = 5_000L
        private const val NANOS_PER_MILLI = 1_000_000L
        private const val ENDPOINT_CLOSE_WAIT_MS = 500L
        private const val HOST_REQUEST_BUDGET_NANOS =
            MAX_HOST_REQUEST_BUDGET_MS * NANOS_PER_MILLI
    }
}

/** Retires the endpoint when its reader misses cleanup, then releases the request after exit. */
internal fun finishObserverRequestAfterReadCleanup(
    activeRead: ObserverV1ActiveRead,
    retireEndpoint: () -> Unit,
    finishRequest: () -> Unit,
) {
    if (activeRead.abort()) {
        finishRequest()
    } else {
        retireEndpoint()
        activeRead.whenReaderTerminated(finishRequest)
    }
}

/** Runs endpoint retirement on its owner thread and reports bounded completion. */
internal fun awaitObserverEndpointRetirement(
    lifecycle: ExecutorService,
    timeoutMillis: Long,
    retire: () -> Boolean,
): Boolean {
    val completion = CompletableFuture<Boolean>()
    try {
        lifecycle.execute {
            val retired = try {
                retire()
            } catch (_: Exception) {
                false
            }
            completion.complete(retired)
        }
    } catch (_: RejectedExecutionException) {
        return false
    }
    lifecycle.shutdown()
    return try {
        completion.get(timeoutMillis, TimeUnit.MILLISECONDS)
    } catch (_: InterruptedException) {
        Thread.currentThread().interrupt()
        false
    } catch (_: ExecutionException) {
        false
    } catch (_: TimeoutException) {
        false
    }
}

private fun shutdownDescriptor(descriptor: FileDescriptor?) {
    if (descriptor == null || !descriptor.valid()) return
    try {
        Os.shutdown(descriptor, OsConstants.SHUT_RDWR)
    } catch (_: ErrnoException) {
        // The descriptor may already have been closed by a concurrent owner.
    }
}

private fun namedThread(name: String): ThreadFactory = ThreadFactory { task ->
    Thread(task, name).apply { isDaemon = true }
}

private fun closeQuietly(closeable: Closeable?) {
    try {
        closeable?.close()
    } catch (_: IOException) {
        // Endpoint cleanup is best-effort after cancellation has been requested.
    }
}
