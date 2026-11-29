package com.jaitralabs.stockgplm

class AuthStateMachine(initiallyPaired: Boolean) {
    var isPaired: Boolean = initiallyPaired
        private set

    fun paired() {
        isPaired = true
    }

    fun unpaired() {
        isPaired = false
    }

    fun onHttpStatus(status: Int): Boolean {
        if (status != 401) return false
        unpaired()
        return true
    }
}
