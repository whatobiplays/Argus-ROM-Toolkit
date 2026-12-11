package com.argusromtoolkit.argus

import android.app.Application
import android.content.pm.ApplicationInfo
import android.util.Log
import java.io.File
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.embedding.engine.FlutterEngineCache
import io.flutter.embedding.engine.dart.DartExecutor
import io.flutter.plugins.GeneratedPluginRegistrant
import io.crates.keyring.Keyring

/**
 * Application-scoped owner of the single cached Flutter engine.
 *
 * The Activity attaches to this engine instead of creating its own, so
 * recreation, rotation, and backgrounding never destroy or replace the Dart
 * isolate or the Argus runtime it hosts. The platform bridge is registered
 * before the Dart entrypoint runs so the prewarmed isolate can query
 * readiness immediately.
 */
class ArgusApplication : Application() {
    lateinit var flutterEngine: FlutterEngine
        private set

    lateinit var platformBridge: ArgusPlatformBridge
        private set

    lateinit var localFilesystemBridge: ArgusLocalFilesystemBridge
        private set

    lateinit var foregroundExecutionHost: ArgusForegroundExecutionHost
        private set

    lateinit var foregroundExecutionBridge: ArgusForegroundExecutionBridge
        private set

    lateinit var diagnosticsShareBridge: ArgusDiagnosticsShareBridge
        private set

    lateinit var qualificationBridge: ArgusQualificationBridge
        private set

    internal lateinit var observerEndpointController: ObserverV1EndpointController
        private set

    internal lateinit var observerDiagnosticsBridge: ArgusObserverDiagnosticsBridge
        private set

    private var nativeKeyringInitialized = false

    /**
     * One app-private data root shared by the Android readiness bridge and the
     * backend standard-data bootstrap contract.
     */
    val standardApplicationDataDirectory: File
        get() = File(filesDir, "argus")

    override fun onCreate() {
        super.onCreate()
        observerEndpointController = ObserverV1EndpointController(this)
        flutterEngine = FlutterEngine(this)
        GeneratedPluginRegistrant.registerWith(flutterEngine)
        platformBridge = ArgusPlatformBridge(
            application = this,
            messenger = flutterEngine.dartExecutor.binaryMessenger,
        )
        localFilesystemBridge = ArgusLocalFilesystemBridge(
            application = this,
            messenger = flutterEngine.dartExecutor.binaryMessenger,
        )
        foregroundExecutionHost = ArgusForegroundExecutionHost(this)
        foregroundExecutionBridge = ArgusForegroundExecutionBridge(
            host = foregroundExecutionHost,
            messenger = flutterEngine.dartExecutor.binaryMessenger,
        )
        diagnosticsShareBridge = ArgusDiagnosticsShareBridge(
            application = this,
            messenger = flutterEngine.dartExecutor.binaryMessenger,
        )
        qualificationBridge = ArgusQualificationBridge(
            messenger = flutterEngine.dartExecutor.binaryMessenger,
            foregroundExecutionHost = foregroundExecutionHost,
            isDebugBuild = applicationInfo.flags and ApplicationInfo.FLAG_DEBUGGABLE != 0,
        )
        observerDiagnosticsBridge = ArgusObserverDiagnosticsBridge(
            messenger = flutterEngine.dartExecutor.binaryMessenger,
            endpoint = observerEndpointController,
        )
        flutterEngine.dartExecutor.executeDartEntrypoint(
            DartExecutor.DartEntrypoint.createDefault(),
        )
        FlutterEngineCache.getInstance().put(ENGINE_ID, flutterEngine)
    }

    /**
     * Supplies the Android application context required by the Rust-owned
     * Keystore-backed credential store before the Flutter engine can start
     * runtime initialization.
     */
    @Synchronized
    fun initializeNativeKeyring() {
        if (nativeKeyringInitialized) return
        System.loadLibrary("android_native_keyring_store")
        Keyring.initializeNdkContext(applicationContext)
        nativeKeyringInitialized = true
    }

    override fun onTerminate() {
        if (!observerDiagnosticsBridge.closeAndAwait()) {
            Log.w(TAG, "Observer endpoint retirement did not complete.")
        }
        super.onTerminate()
    }

    companion object {
        const val ENGINE_ID = "argus_primary_engine"
        private const val TAG = "ArgusApplication"
    }
}
