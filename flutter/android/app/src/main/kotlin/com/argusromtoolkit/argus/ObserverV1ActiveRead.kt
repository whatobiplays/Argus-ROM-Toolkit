package com.argusromtoolkit.argus

import java.io.EOFException
import java.io.InputStream
import java.net.SocketTimeoutException
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executor
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean

/** Reads same-connection controls until Rust commits the response. */
internal class ObserverV1ActiveRead(
    private val input: InputStream,
    private val setTimeout: (Int) -> Unit,
    private val shutdownInput: () -> Unit,
    private val remainingNanos: () -> Long,
    private val requestToken: Long,
    private val runtimeInstanceId: String,
    private val controlReaders: Executor,
    private val cancelRequest: (Long, String, ByteArray) -> Boolean,
    private val cancelOwnedRequest: (Long, String) -> Unit,
    private val expireOwnedRequest: (Long, String) -> Unit,
) {
    private enum class Outcome(val code: Int) {
        Complete(RESULT_COMPLETE),
        Cancelled(RESULT_CANCELLED),
        Rejected(RESULT_REJECTED),
        Disconnected(RESULT_DISCONNECTED),
        TimedOut(RESULT_TIMED_OUT),
        Incomplete(RESULT_INCOMPLETE),
    }

    private val lock = Any()
    private val started = AtomicBoolean(false)
    private val finishing = AtomicBoolean(false)
    private val responseCommitRequested = AtomicBoolean(false)
    private val terminalized = AtomicBoolean(false)
    private val readerReady = CountDownLatch(1)
    private val readerFinished = CountDownLatch(1)
    private val readerTerminationLock = Any()
    private var readerTerminated = false
    private var readerTerminationAction: (() -> Unit)? = null
    @Volatile
    private var outcome: Outcome? = null

    fun start(): Boolean {
        if (!started.compareAndSet(false, true)) return false
        try {
            controlReaders.execute(::readControls)
        } catch (_: RejectedExecutionException) {
            outcome = Outcome.Incomplete
            markReaderTerminated()
            cancelOwnedRequest(requestToken, runtimeInstanceId)
            return false
        }
        val startupWaitNanos = minOf(START_TIMEOUT_NANOS, remainingNanos().coerceAtLeast(0))
        if (startupWaitNanos <= 0) {
            rejectRequest(Outcome.TimedOut)
            return false
        }
        if (!readerReady.await(startupWaitNanos, TimeUnit.NANOSECONDS)) {
            rejectRequest(if (remainingNanos() <= 0) Outcome.TimedOut else Outcome.Incomplete)
            return false
        }
        return outcome == null
    }

    fun finishForResponse(): Int {
        if (!started.get()) return outcome?.code ?: RESULT_COMPLETE
        finishing.set(true)
        responseCommitRequested.set(true)
        if (!terminalized.compareAndSet(false, true)) return outcome?.code ?: RESULT_INCOMPLETE
        var shutdownFailed = false
        try {
            shutdownInput()
        } catch (_: Exception) {
            shutdownFailed = true
        }
        synchronized(lock) {
            if (outcome == null) {
                outcome = if (remainingNanos() > 0) Outcome.Complete else Outcome.TimedOut
            }
            if (shutdownFailed && outcome == Outcome.Complete) outcome = Outcome.Incomplete
            outcome ?: Outcome.Incomplete
        }
        if (!readerFinished.await(READER_JOIN_TIMEOUT_MS, TimeUnit.MILLISECONDS)) {
            outcome = Outcome.Incomplete
        }
        return outcome?.code ?: RESULT_INCOMPLETE
    }

    fun abort(): Boolean {
        finishing.set(true)
        if (!terminalized.compareAndSet(false, true)) return readerFinished.count == 0L
        if (outcome == null) outcome = Outcome.Rejected
        var shutdownFailed = false
        try {
            shutdownInput()
        } catch (_: Exception) {
            shutdownFailed = true
        }
        val readerStopped = !started.get() ||
            readerFinished.await(READER_JOIN_TIMEOUT_MS, TimeUnit.MILLISECONDS)
        if (!readerStopped || shutdownFailed) {
            outcome = Outcome.Incomplete
        }
        return readerStopped
    }

    /** Runs the request-owner release only after the control reader has exited. */
    fun whenReaderTerminated(action: () -> Unit) {
        val runNow = synchronized(readerTerminationLock) {
            if (readerTerminated || !started.get()) {
                true
            } else {
                check(readerTerminationAction == null) {
                    "Only one request-owner release may wait for this reader."
                }
                readerTerminationAction = action
                false
            }
        }
        if (runNow) action()
    }

    private fun readControls() {
        readerReady.countDown()
        try {
            while (!finishing.get() && outcome == null) {
                synchronized(lock) {
                    if (finishing.get() || outcome != null) return@synchronized
                    val first = try {
                        readByte(IDLE_POLL_MS)
                    } catch (_: SocketTimeoutException) {
                        if (remainingNanos() <= 0) rejectRequest(Outcome.TimedOut)
                        return@synchronized
                    } catch (_: Exception) {
                        if (outcome == null) {
                            outcome = if (responseCommitRequested.get()) {
                                Outcome.Complete
                            } else {
                                Outcome.Disconnected
                            }
                        }
                        if (outcome == Outcome.Disconnected) {
                            cancelOwnedRequest(requestToken, runtimeInstanceId)
                        }
                        finishing.set(true)
                        return@synchronized
                    }
                    if (first < 0) {
                        if (outcome == null) {
                            outcome = if (responseCommitRequested.get()) {
                                Outcome.Complete
                            } else {
                                Outcome.Disconnected
                            }
                        }
                        if (outcome == Outcome.Disconnected) {
                            cancelOwnedRequest(requestToken, runtimeInstanceId)
                        }
                        finishing.set(true)
                        return@synchronized
                    }
                    readOneControl(first)
                }
            }
        } finally {
            markReaderTerminated()
        }
    }

    private fun markReaderTerminated() {
        readerFinished.countDown()
        val action = synchronized(readerTerminationLock) {
            readerTerminated = true
            readerTerminationAction.also { readerTerminationAction = null }
        }
        action?.invoke()
    }

    private fun readOneControl(firstHeaderByte: Int) {
        val controlDeadline = System.nanoTime() + minOf(
            CONTROL_FRAME_TIMEOUT_NANOS,
            remainingNanos().coerceAtLeast(0),
        )
        try {
            val header = ByteArray(FRAME_HEADER_BYTES)
            header[0] = firstHeaderByte.toByte()
            readFully(header, 1, FRAME_HEADER_BYTES - 1, controlDeadline)
            val bodyLength = ByteBuffer.wrap(header).order(ByteOrder.BIG_ENDIAN).int
            if (bodyLength <= 0 || bodyLength > MAX_CONTROL_BODY_BYTES) {
                rejectRequest(Outcome.Rejected)
                return
            }
            val body = ByteArray(bodyLength)
            readFully(body, 0, bodyLength, controlDeadline)
            if (!cancelRequest(requestToken, runtimeInstanceId, body)) {
                rejectRequest(Outcome.Rejected)
                return
            }
            outcome = Outcome.Cancelled
            val trailing = try {
                readByte(TRAILING_INPUT_WINDOW_MS)
            } catch (_: SocketTimeoutException) {
                TRAILING_TIMEOUT
            }
            if (trailing >= 0 && trailing != TRAILING_TIMEOUT) {
                rejectRequest(Outcome.Rejected)
            } else {
                finishing.set(true)
            }
        } catch (_: EOFException) {
            rejectRequest(Outcome.Rejected)
        } catch (_: SocketTimeoutException) {
            rejectRequest(if (remainingNanos() <= 0) Outcome.TimedOut else Outcome.Rejected)
        } catch (_: Exception) {
            rejectRequest(Outcome.Rejected)
        }
    }

    private fun readFully(bytes: ByteArray, offset: Int, length: Int, deadlineNanos: Long) {
        var position = offset
        val end = offset + length
        while (position < end) {
            setReadTimeout(deadlineNanos)
            val read = input.read(bytes, position, end - position)
            if (read < 0) throw EOFException()
            position += read
        }
    }

    private fun readByte(maxWaitMs: Int): Int {
        val waitNanos = minOf(
            TimeUnit.MILLISECONDS.toNanos(maxWaitMs.toLong()),
            remainingNanos().coerceAtLeast(0),
        )
        if (waitNanos <= 0) throw SocketTimeoutException()
        setTimeout(ceilMillis(waitNanos))
        return input.read()
    }

    private fun setReadTimeout(deadlineNanos: Long) {
        val frameRemaining = deadlineNanos - System.nanoTime()
        val remaining = minOf(frameRemaining, remainingNanos())
        if (remaining <= 0) throw SocketTimeoutException()
        setTimeout(ceilMillis(remaining))
    }

    private fun ceilMillis(nanos: Long): Int =
        ((nanos + NANOS_PER_MILLI - 1) / NANOS_PER_MILLI)
            .coerceIn(1, Int.MAX_VALUE.toLong())
            .toInt()

    private fun rejectRequest(reason: Outcome) {
        outcome = reason
        finishing.set(true)
        if (reason == Outcome.TimedOut) {
            expireOwnedRequest(requestToken, runtimeInstanceId)
        } else {
            cancelOwnedRequest(requestToken, runtimeInstanceId)
        }
    }

    companion object {
        const val RESULT_COMPLETE = 0
        const val RESULT_CANCELLED = 1
        const val RESULT_REJECTED = 2
        const val RESULT_DISCONNECTED = 3
        const val RESULT_TIMED_OUT = 4
        const val RESULT_INCOMPLETE = 5

        private const val FRAME_HEADER_BYTES = 4
        private const val MAX_CONTROL_BODY_BYTES = 16 * 1024
        private const val IDLE_POLL_MS = 10
        private const val TRAILING_INPUT_WINDOW_MS = 10
        private const val START_TIMEOUT_NANOS = 1_000_000_000L
        private const val READER_JOIN_TIMEOUT_MS = 250L
        private const val CONTROL_FRAME_TIMEOUT_NANOS = 1_000_000_000L
        private const val NANOS_PER_MILLI = 1_000_000L
        private const val TRAILING_TIMEOUT = -2
    }
}
