package com.argusromtoolkit.argus

import java.io.InputStream
import java.net.SocketTimeoutException
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.util.concurrent.CountDownLatch
import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

class ObserverV1ActiveReadTest {
    @Test
    fun matchingControlUsesTheOwningConnectionAndCancelsBeforeResponseCommit() {
        val input = TimedInput()
        val readers = Executors.newSingleThreadExecutor()
        val observed = CountDownLatch(1)
        var ownerToken = 0L
        var ownerRuntime = ""
        try {
            val activeRead = activeRead(input, readers, { token, runtime, _ ->
                ownerToken = token
                ownerRuntime = runtime
                observed.countDown()
                true
            })
            assertTrue(activeRead.start())
            input.write(frame(CONTROL))

            assertTrue(observed.await(1, TimeUnit.SECONDS))
            assertEquals(41L, ownerToken)
            assertEquals(RUNTIME, ownerRuntime)
            assertEquals(ObserverV1ActiveRead.RESULT_CANCELLED, activeRead.finishForResponse())
        } finally {
            readers.shutdownNow()
        }
    }

    @Test
    fun mismatchedControlCancelsOnlyItsOwnerAndCannotCommitAResponse() {
        val input = TimedInput()
        val readers = Executors.newSingleThreadExecutor()
        val ownedCancellation = CountDownLatch(1)
        try {
            val activeRead = activeRead(
                input,
                readers,
                cancelRequest = { token, runtime, body ->
                    assertEquals(41L, token)
                    assertEquals(RUNTIME, runtime)
                    assertArrayEquals(CONTROL, body)
                    false
                },
                cancelOwnedRequest = { token, runtime ->
                    assertEquals(41L, token)
                    assertEquals(RUNTIME, runtime)
                    ownedCancellation.countDown()
                },
            )
            assertTrue(activeRead.start())
            input.write(frame(CONTROL))

            assertTrue(ownedCancellation.await(1, TimeUnit.SECONDS))
            assertEquals(ObserverV1ActiveRead.RESULT_REJECTED, activeRead.finishForResponse())
        } finally {
            readers.shutdownNow()
        }
    }

    @Test
    fun malformedControlIsRejectedWithoutPublishingAResponse() {
        val input = TimedInput()
        val readers = Executors.newSingleThreadExecutor()
        val rejected = CountDownLatch(1)
        try {
            val activeRead = activeRead(
                input,
                readers,
                cancelRequest = { _, _, body ->
                    assertArrayEquals("{}".toByteArray(), body)
                    false
                },
                cancelOwnedRequest = { _, _ -> rejected.countDown() },
            )
            assertTrue(activeRead.start())
            input.write(frame("{}".toByteArray()))

            assertTrue(rejected.await(1, TimeUnit.SECONDS))
            assertEquals(ObserverV1ActiveRead.RESULT_REJECTED, activeRead.finishForResponse())
        } finally {
            readers.shutdownNow()
        }
    }

    @Test
    fun duplicateControlFramesRejectTheRequest() {
        val input = TimedInput()
        val readers = Executors.newSingleThreadExecutor()
        val accepted = CountDownLatch(1)
        val cancelledOwner = CountDownLatch(1)
        try {
            val activeRead = activeRead(
                input,
                readers,
                cancelRequest = { _, _, _ -> accepted.countDown(); true },
                cancelOwnedRequest = { _, _ -> cancelledOwner.countDown() },
            )
            assertTrue(activeRead.start())
            input.write(frame(CONTROL) + frame(CONTROL))

            assertTrue(accepted.await(1, TimeUnit.SECONDS))
            assertTrue(cancelledOwner.await(1, TimeUnit.SECONDS))
            assertEquals(ObserverV1ActiveRead.RESULT_REJECTED, activeRead.finishForResponse())
        } finally {
            readers.shutdownNow()
        }
    }

    @Test
    fun unexpectedTrailingByteRejectsTheRequest() {
        val input = TimedInput()
        val readers = Executors.newSingleThreadExecutor()
        val accepted = CountDownLatch(1)
        val cancelledOwner = CountDownLatch(1)
        try {
            val activeRead = activeRead(
                input,
                readers,
                cancelRequest = { _, _, _ -> accepted.countDown(); true },
                cancelOwnedRequest = { _, _ -> cancelledOwner.countDown() },
            )
            assertTrue(activeRead.start())
            input.write(frame(CONTROL) + byteArrayOf(0x7f))

            assertTrue(accepted.await(1, TimeUnit.SECONDS))
            assertTrue(cancelledOwner.await(1, TimeUnit.SECONDS))
            assertEquals(ObserverV1ActiveRead.RESULT_REJECTED, activeRead.finishForResponse())
        } finally {
            readers.shutdownNow()
        }
    }

    @Test
    fun disconnectDuringActiveReadCancelsTheOwnedRequest() {
        val input = TimedInput()
        val readers = Executors.newSingleThreadExecutor()
        val cancelledOwner = CountDownLatch(1)
        try {
            val activeRead = activeRead(
                input,
                readers,
                cancelRequest = { _, _, _ -> false },
                cancelOwnedRequest = { _, _ -> cancelledOwner.countDown() },
            )
            assertTrue(activeRead.start())
            input.disconnect()

            assertTrue(cancelledOwner.await(1, TimeUnit.SECONDS))
            assertEquals(ObserverV1ActiveRead.RESULT_DISCONNECTED, activeRead.finishForResponse())
        } finally {
            readers.shutdownNow()
        }
    }

    @Test
    fun responseCommitStopsTheReaderAndAllowsOnlyACompleteRequest() {
        val input = TimedInput()
        val readers = Executors.newSingleThreadExecutor()
        try {
            val activeRead = activeRead(input, readers, { _, _, _ -> false })
            assertTrue(activeRead.start())

            assertEquals(ObserverV1ActiveRead.RESULT_COMPLETE, activeRead.finishForResponse())
            assertFalse(activeRead.finishForResponse() == ObserverV1ActiveRead.RESULT_INCOMPLETE)
        } finally {
            readers.shutdownNow()
        }
    }

    @Test
    fun requestOwnerReleaseWaitsForTheControlReaderAfterEndpointRetirement() {
        val input = BlockingInput()
        val readers = Executors.newSingleThreadExecutor()
        val activeRead = ObserverV1ActiveRead(
            input = input,
            setTimeout = {},
            shutdownInput = {},
            remainingNanos = { TimeUnit.SECONDS.toNanos(5) },
            requestToken = 41L,
            runtimeInstanceId = RUNTIME,
            controlReaders = readers,
            cancelRequest = { _, _, _ -> false },
            cancelOwnedRequest = { _, _ -> },
            expireOwnedRequest = { _, _ -> },
        )
        val ownerReleaseCount = AtomicInteger()
        val ownerReleased = CountDownLatch(1)
        var endpointRetired = false

        try {
            assertTrue(activeRead.start())
            assertTrue(input.readStarted.await(1, TimeUnit.SECONDS))
            finishObserverRequestAfterReadCleanup(
                activeRead = activeRead,
                retireEndpoint = { endpointRetired = true },
                finishRequest = {
                    ownerReleaseCount.incrementAndGet()
                    ownerReleased.countDown()
                },
            )
            assertTrue(endpointRetired)
            assertEquals(0, ownerReleaseCount.get())

            input.release()
            assertTrue(ownerReleased.await(1, TimeUnit.SECONDS))
            assertEquals(1, ownerReleaseCount.get())
        } finally {
            input.release()
            readers.shutdownNow()
            assertTrue(readers.awaitTermination(1, TimeUnit.SECONDS))
        }
    }

    @Test
    fun readerStartupDoesNotOutliveTheRequestDeadline() {
        val input = TimedInput()
        val readers = Executors.newSingleThreadExecutor()
        val expiredOwner = CountDownLatch(1)
        try {
            val activeRead = activeRead(
                input,
                readers,
                cancelRequest = { _, _, _ -> false },
                expireOwnedRequest = { _, _ -> expiredOwner.countDown() },
                remainingNanos = { 0L },
            )

            assertFalse(activeRead.start())
            assertTrue(expiredOwner.await(1, TimeUnit.SECONDS))
            assertEquals(ObserverV1ActiveRead.RESULT_TIMED_OUT, activeRead.finishForResponse())
        } finally {
            readers.shutdownNow()
        }
    }

    @Test
    fun idleReaderExpiresTheOwnedRequestAtItsDeadline() {
        val input = TimedInput()
        val readers = Executors.newSingleThreadExecutor()
        val remaining = AtomicLong(TimeUnit.SECONDS.toNanos(5))
        val expiredOwner = CountDownLatch(1)
        try {
            val activeRead = activeRead(
                input,
                readers,
                cancelRequest = { _, _, _ -> false },
                remainingNanos = remaining::get,
                expireOwnedRequest = { token, runtime ->
                    assertEquals(41L, token)
                    assertEquals(RUNTIME, runtime)
                    expiredOwner.countDown()
                },
            )
            assertTrue(activeRead.start())
            remaining.set(0)

            assertTrue(expiredOwner.await(1, TimeUnit.SECONDS))
            assertEquals(ObserverV1ActiveRead.RESULT_TIMED_OUT, activeRead.finishForResponse())
        } finally {
            readers.shutdownNow()
        }
    }

    private fun activeRead(
        input: TimedInput,
        readers: java.util.concurrent.Executor,
        cancelRequest: (Long, String, ByteArray) -> Boolean,
        cancelOwnedRequest: (Long, String) -> Unit = { _, _ -> },
        expireOwnedRequest: (Long, String) -> Unit = { _, _ -> },
        remainingNanos: () -> Long = { TimeUnit.SECONDS.toNanos(5) },
    ) = ObserverV1ActiveRead(
        input = input,
        setTimeout = input::setTimeout,
        shutdownInput = input::disconnect,
        remainingNanos = remainingNanos,
        requestToken = 41L,
        runtimeInstanceId = RUNTIME,
        controlReaders = readers,
        cancelRequest = cancelRequest,
        cancelOwnedRequest = cancelOwnedRequest,
        expireOwnedRequest = expireOwnedRequest,
    )

    private fun frame(body: ByteArray): ByteArray =
        ByteBuffer.allocate(4 + body.size).order(ByteOrder.BIG_ENDIAN)
            .putInt(body.size)
            .put(body)
            .array()

    private class TimedInput : InputStream() {
        private val bytes = LinkedBlockingQueue<Int>()
        @Volatile
        private var timeoutMs = 10
        @Volatile
        private var eof = false

        fun setTimeout(timeoutMs: Int) {
            this.timeoutMs = timeoutMs
        }

        fun write(value: ByteArray) {
            value.forEach { bytes.offer(it.toInt() and 0xff) }
        }

        fun disconnect() {
            eof = true
            bytes.offer(EOF)
        }

        override fun read(): Int = next(timeoutMs)

        override fun read(target: ByteArray, offset: Int, length: Int): Int {
            if (length == 0) return 0
            val first = next(timeoutMs)
            if (first < 0) return -1
            target[offset] = first.toByte()
            var count = 1
            while (count < length) {
                val next = bytes.poll() ?: break
                if (next == EOF) {
                    eof = true
                    break
                }
                target[offset + count] = next.toByte()
                count++
            }
            return count
        }

        private fun next(waitMs: Int): Int {
            if (eof && bytes.isEmpty()) return -1
            val value = bytes.poll(waitMs.toLong(), TimeUnit.MILLISECONDS)
                ?: throw SocketTimeoutException("timed input")
            if (value == EOF) {
                eof = true
                return -1
            }
            return value
        }

        private companion object {
            const val EOF = -1
        }
    }

    private class BlockingInput : InputStream() {
        val readStarted = CountDownLatch(1)
        private val released = CountDownLatch(1)

        fun release() = released.countDown()

        override fun read(): Int {
            readStarted.countDown()
            try {
                released.await()
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            }
            return -1
        }
    }

    private companion object {
        const val RUNTIME = "00000000000000000000000000000001"
        val CONTROL = """{"protocol_id":"argus.product-observer","protocol_version":1,"request_id":"00000000000000000000000000000011","connection_id":"00000000000000000000000000000012","attempt_id":"00000000000000000000000000000013"}""".toByteArray()
    }
}
