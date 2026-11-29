import java.util.Properties

plugins {
    alias(libs.plugins.android.application)
    alias(libs.plugins.kotlin.android)
    alias(libs.plugins.kotlin.compose)
    alias(libs.plugins.kotlin.serialization)
    alias(libs.plugins.ksp)
}

val localSigning = Properties().apply {
    val source = rootProject.file("keystore.properties")
    if (source.isFile) {
        source.inputStream().use(::load)
    }
}

fun signingValue(environmentName: String, propertyName: String): String? =
    System.getenv(environmentName)?.takeIf(String::isNotBlank)
        ?: localSigning.getProperty(propertyName)?.takeIf(String::isNotBlank)

val releaseStorePath = signingValue("GPLM_KEYSTORE", "storeFile")
val releaseStoreSecret = signingValue("GPLM_KEYSTORE_PASSWORD", "storePassword")
val releaseAlias = signingValue("GPLM_KEY_ALIAS", "keyAlias")
val releaseKeySecret = signingValue("GPLM_KEY_PASSWORD", "keyPassword")
val releaseSigningReady = listOf(
    releaseStorePath,
    releaseStoreSecret,
    releaseAlias,
    releaseKeySecret,
).all { it != null }

android {
    namespace = "com.jaitralabs.stockgplm"
    compileSdk = 36

    defaultConfig {
        applicationId = "com.jaitralabs.stockgplm"
        minSdk = 29
        targetSdk = 36
        versionCode = 1
        versionName = "0.1.0"
    }

    signingConfigs {
        if (releaseSigningReady) {
            create("release") {
                storeFile = rootProject.file(requireNotNull(releaseStorePath))
                storePassword = releaseStoreSecret
                keyAlias = releaseAlias
                keyPassword = releaseKeySecret
            }
        }
    }

    buildTypes {
        debug {
            // Android's standard debug signing configuration is used.
        }
        release {
            isMinifyEnabled = false
            if (releaseSigningReady) {
                signingConfig = signingConfigs.getByName("release")
            } else {
                logger.lifecycle("Release signing is not configured; assembling an unsigned release APK.")
            }
        }
    }

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_21
        targetCompatibility = JavaVersion.VERSION_21
    }

    kotlinOptions {
        jvmTarget = "21"
    }

    buildFeatures {
        compose = true
    }
}

dependencies {
    implementation(libs.androidx.core.ktx)
    implementation(libs.androidx.activity.compose)
    implementation(libs.androidx.fragment.ktx) // Activity Result API needs Fragment >= 1.3 (release lint)
    implementation(platform(libs.androidx.compose.bom))
    implementation(libs.androidx.compose.ui)
    implementation(libs.androidx.compose.ui.tooling.preview)
    implementation(libs.androidx.compose.material3)
    implementation(libs.androidx.room.runtime)
    implementation(libs.androidx.room.ktx)
    implementation(libs.androidx.work.runtime.ktx)
    implementation(libs.okhttp)
    implementation(libs.retrofit)
    implementation(libs.retrofit.kotlinx.serialization)
    implementation(libs.kotlinx.serialization.json)
    implementation(libs.google.code.scanner)
    ksp(libs.androidx.room.compiler)
    testImplementation(libs.junit4)
    testImplementation(libs.kotlinx.coroutines.test)
    debugImplementation(libs.androidx.compose.ui.tooling)
}

