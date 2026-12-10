package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Test
import java.util.concurrent.Executors

class ObserverV1RequestTokenAllocatorTest {
    @Test
    fun requestTokensContinueAcrossEndpointGenerationReplacement() {
        val allocator = ObserverV1RequestTokenAllocator()

        val retiringGenerationToken = allocator.nextOrNull()
        val replacementGenerationToken = allocator.nextOrNull()

        assertEquals(1L, retiringGenerationToken)
        assertEquals(2L, replacementGenerationToken)
    }

    @Test
    fun concurrentRequestsReceiveDistinctTokens() {
        val allocator = ObserverV1RequestTokenAllocator()
        val executor = Executors.newFixedThreadPool(4)
        try {
            val values = (0 until 128).map {
                executor.submit<Long> { allocator.nextOrNull() ?: error("token sequence exhausted") }
            }.map { it.get() }.sorted()

            assertEquals((1L..128L).toList(), values)
        } finally {
            executor.shutdownNow()
        }
    }

    @Test
    fun exhaustedSequenceNeverWrapsOrReusesAnIdentity() {
        val allocator = ObserverV1RequestTokenAllocator(Long.MAX_VALUE - 1L)

        assertEquals(Long.MAX_VALUE, allocator.nextOrNull())
        assertNull(allocator.nextOrNull())
        assertNull(allocator.nextOrNull())
    }
}
