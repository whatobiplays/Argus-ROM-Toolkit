package com.argusromtoolkit.argus

import org.junit.Assert.assertEquals
import org.junit.Assert.assertThrows
import org.junit.Test

class ObserverMeasurementFixtureCardinalityTest {
    @Test
    fun multiplicationAcceptsLargestNonOverflowingFixtureCount() {
        val left = Long.MAX_VALUE / 3

        assertEquals(
            left * 3,
            checkedObserverFixtureProduct("membership cardinality", left, 3),
        )
    }

    @Test
    fun multiplicationRejectsFixtureCountOverflow() {
        val left = Long.MAX_VALUE / 3 + 1

        assertThrows(IllegalArgumentException::class.java) {
            checkedObserverFixtureProduct("membership cardinality", left, 3)
        }
    }

    @Test
    fun additionAcceptsLongMaximum() {
        assertEquals(
            Long.MAX_VALUE,
            checkedObserverFixtureSum("target cardinality", Long.MAX_VALUE, 0),
        )
    }

    @Test
    fun additionRejectsFixtureCountOverflow() {
        assertThrows(IllegalArgumentException::class.java) {
            checkedObserverFixtureSum("target cardinality", Long.MAX_VALUE, 1)
        }
    }

    @Test
    fun cardinalityRejectsNegativeCounts() {
        assertThrows(IllegalArgumentException::class.java) {
            checkedObserverFixtureProduct("membership cardinality", -1, 1)
        }
    }
}
