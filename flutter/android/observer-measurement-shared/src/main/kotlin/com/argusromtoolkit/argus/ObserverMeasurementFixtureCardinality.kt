package com.argusromtoolkit.argus

/** Multiplies non-negative fixture counts and rejects overflow. */
internal fun checkedObserverFixtureProduct(
    name: String,
    left: Long,
    right: Long,
): Long {
    require(left >= 0 && right >= 0) { "$name cannot contain negative counts" }
    return try {
        Math.multiplyExact(left, right)
    } catch (error: ArithmeticException) {
        throw IllegalArgumentException("$name overflows", error)
    }
}

/** Adds non-negative fixture counts and rejects overflow. */
internal fun checkedObserverFixtureSum(
    name: String,
    left: Long,
    right: Long,
): Long {
    require(left >= 0 && right >= 0) { "$name cannot contain negative counts" }
    return try {
        Math.addExact(left, right)
    } catch (error: ArithmeticException) {
        throw IllegalArgumentException("$name overflows", error)
    }
}
