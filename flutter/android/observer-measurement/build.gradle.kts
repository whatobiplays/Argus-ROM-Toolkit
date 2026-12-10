plugins {
    id("com.android.test")
    id("org.jetbrains.kotlin.android")
}

val observerMeasurementNativeRecord = rootProject.layout.buildDirectory.file(
    "native-jni/observer-measurement/native-build.json",
)
val observerMeasurementRecordAssets = layout.buildDirectory.dir(
    "generated/observerMeasurementAssets",
)
val stageObserverMeasurementRecord by tasks.registering(Copy::class) {
    dependsOn(":app:stageObserverMeasurementBuildRecord")
    from(observerMeasurementNativeRecord) {
        rename { "observer-measurement-native-build.json" }
    }
    into(observerMeasurementRecordAssets)
    outputs.dir(observerMeasurementRecordAssets)
    outputs.upToDateWhen { false }
}

android {
    namespace = "com.argusromtoolkit.observermeasurement"
    compileSdk = 36
    targetProjectPath = ":app"
    experimentalProperties["android.experimental.self-instrumenting"] = true

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    buildTypes {
        // AGP 9 matches the tested app build type to this module's build type.
        create("observerMeasurement") {
            initWith(getByName("debug"))
        }
    }

    defaultConfig {
        minSdk = 23
        testInstrumentationRunner = "androidx.test.runner.AndroidJUnitRunner"
    }
}

android.sourceSets.getByName("main").assets.srcDir(observerMeasurementRecordAssets.get().asFile)
android.sourceSets.getByName("main").java.srcDir(
    rootProject.file("observer-measurement-shared/src/main/kotlin"),
)
tasks.named("preBuild").configure {
    dependsOn(stageObserverMeasurementRecord)
}

kotlin {
    compilerOptions {
        jvmTarget = org.jetbrains.kotlin.gradle.dsl.JvmTarget.JVM_17
    }
}

dependencies {
    implementation("androidx.benchmark:benchmark-macro-junit4:1.5.0")
    implementation("androidx.test.ext:junit:1.2.1")
    implementation("androidx.test:runner:1.6.2")
    implementation("androidx.test.uiautomator:uiautomator:2.3.0")
}
