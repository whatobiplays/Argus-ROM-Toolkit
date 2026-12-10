allprojects {
    repositories {
        google()
        mavenCentral()
    }
}

val newBuildDir: Directory =
    rootProject.layout.buildDirectory
        .dir("../../build")
        .get()
rootProject.layout.buildDirectory.value(newBuildDir)

subprojects {
    val newSubprojectBuildDir: Directory = newBuildDir.dir(project.name)
    project.layout.buildDirectory.value(newSubprojectBuildDir)
}
subprojects {
    project.evaluationDependsOn(":app")
}

// Flutter plugin entry points are registered by the app and must survive until
// the app's release-mode shrinker can resolve them. Keep library shrinking off
// for both release-like variants, while retaining the app's own R8 pass.
subprojects {
    if (name != "app") {
        afterEvaluate {
            val androidExtension = extensions.findByName("android")
            if (androidExtension is com.android.build.gradle.BaseExtension) {
                androidExtension.buildTypes
                    .matching { it.name in setOf("qualification", "observerMeasurement") }
                    .all {
                        isMinifyEnabled = false
                        isShrinkResources = false
                    }
            }
        }
    }
}

tasks.register<Delete>("clean") {
    delete(rootProject.layout.buildDirectory)
}
