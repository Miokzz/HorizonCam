package com.miokzz.horizoncam

import android.annotation.SuppressLint
import android.content.Intent
import android.content.IntentFilter
import android.graphics.ImageFormat
import android.hardware.HardwareBuffer
import android.hardware.camera2.CameraCaptureSession
import android.hardware.camera2.CameraCharacteristics
import android.hardware.camera2.CameraDevice
import android.hardware.camera2.CameraManager
import android.hardware.camera2.CaptureFailure
import android.hardware.camera2.CaptureRequest
import android.hardware.camera2.CaptureResult
import android.hardware.camera2.DngCreator
import android.hardware.camera2.TotalCaptureResult
import android.hardware.camera2.params.ColorSpaceTransform
import android.hardware.camera2.params.OutputConfiguration
import android.hardware.camera2.params.RggbChannelVector
import android.hardware.camera2.params.SessionConfiguration
import android.media.ExifInterface
import android.media.Image
import android.media.ImageReader
import android.os.BatteryManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.HandlerThread
import android.os.PowerManager
import android.os.SystemClock
import android.util.Size
import android.view.Surface
import androidx.annotation.RequiresApi
import androidx.test.platform.app.InstrumentationRegistry
import java.io.File
import java.io.OutputStream
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.CompletableFuture
import java.util.concurrent.TimeUnit
import java.util.concurrent.TimeoutException
import kotlin.math.abs
import kotlin.math.ceil
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertTrue
import org.junit.Assume.assumeTrue
import org.junit.Test

/** Tests paired tele RAW and JPEG. Optional calibration pairs remain in the field app's private cache. */
class TeleRawPairFieldTest {
    @Test fun capturePairedTeleOutputs() {
        val args = InstrumentationRegistry.getArguments()
        assumeTrue(args.getString("rawPair") == "yes")
        assumeTrue(Build.MODEL == "SM-S9210")
        if (Build.VERSION.SDK_INT < 33) {
            assumeTrue("O ensaio precisa de timestamps de sensor por saída.", false)
            return
        }
        val runner = InstrumentationRegistry.getInstrumentation()
        val manager = runner.targetContext.getSystemService(CameraManager::class.java)
        fun report(line: String) = runner.sendStatus(0, Bundle().apply {
            putString("stream", "\nHC_RAW_PAIR $line\n")
        })
        val cache = runner.targetContext.cacheDir.takeIf { args.getString("retainPair") == "yes" }
        assertTrue("Nenhuma sessão entregou um par RAW/JPEG confirmado da teleobjetiva.",
            attempt(manager, true, cache, ::report) || attempt(manager, false, cache, ::report))
    }

    @Test fun capturePairedTeleBurst() {
        val args = InstrumentationRegistry.getArguments()
        assumeTrue(args.getString("rawBurst") == "yes")
        assumeTrue(Build.MODEL == "SM-S9210" && Build.VERSION.SDK_INT >= 33)
        val count = checkNotNull(args.getString("rawBurstCount")?.toIntOrNull()) { "Missing rawBurstCount." }
        require(count in 3..5) { "Use 3 to 5 paired frames for the prefix and held-out comparison." }
        val runner = InstrumentationRegistry.getInstrumentation()
        val context = runner.targetContext
        val manager = context.getSystemService(CameraManager::class.java)
        fun report(line: String) = runner.sendStatus(0, Bundle().apply {
            putString("stream", "\nHC_RAW_BURST $line\n")
        })
        assertTrue("Nenhuma configuração entregou a sequência de teleobjetiva 0/6.",
            attempt(manager, true, context.cacheDir, ::report, burstCount = count) ||
                attempt(manager, false, context.cacheDir, ::report, burstCount = count))
    }

    @Test fun measureTeleRawCadence() {
        val args = InstrumentationRegistry.getArguments()
        assumeTrue(args.getString("rawCadence") == "yes")
        assumeTrue(Build.MODEL == "SM-S9210" && Build.VERSION.SDK_INT >= 33)
        val runner = InstrumentationRegistry.getInstrumentation()
        val context = runner.targetContext
        val mode = args.getString("rawCadenceMode") ?: "raw"
        val windowMs = (args.getString("rawCadenceWindowMs") ?: "5000").toLong()
        val consumption = args.getString("rawCadenceConsume") ?: "inspect"
        require(mode in setOf("raw", "paired") && consumption in setOf("inspect", "copy"))
        require(windowMs in 1_000L..20_000L)
        val power = context.getSystemService(PowerManager::class.java)
        val options = CadenceOptions(mode, windowMs, consumption == "copy") {
            val battery = context.registerReceiver(null, IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            JSONObject()
                .put("thermalStatus", power.currentThermalStatus)
                .put("interactive", power.isInteractive)
                .put("batteryTempDeciC", battery?.getIntExtra(BatteryManager.EXTRA_TEMPERATURE, Int.MIN_VALUE)
                    ?.takeUnless { it == Int.MIN_VALUE } ?: JSONObject.NULL)
        }
        fun report(line: String) = runner.sendStatus(0, Bundle().apply {
            putString("stream", "\nHC_RAW_CADENCE $line\n")
        })
        val manager = context.getSystemService(CameraManager::class.java)
        val forceWithoutPreview = args.getString("rawCadencePreview") == "no"
        assertTrue("A teleobjetiva não entregou uma sequência verificável no modo $mode.",
            (!forceWithoutPreview && attempt(manager, true, null, ::report, options)) ||
                attempt(manager, false, null, ::report, options))
    }

    @SuppressLint("MissingPermission")
    @RequiresApi(33)
    private fun attempt(
        manager: CameraManager, withPreview: Boolean, cache: File?, report: (String) -> Unit,
        cadence: CadenceOptions? = null, burstCount: Int? = null
    ): Boolean {
        val thread = HandlerThread("hc-paired-tele").apply { start() }
        val handler = Handler(thread.looper)
        val opened = CompletableFuture<CameraDevice>()
        val closed = CompletableFuture<Unit>()
        val raw = CompletableFuture<Image>()
        val jpeg = CompletableFuture<Jpeg>()
        val readers = mutableListOf<ImageReader>()
        var submitted = false
        var configuredForBurst = false
        try {
            val openAt = SystemClock.elapsedRealtimeNanos()
            manager.openCamera("0", object : CameraDevice.StateCallback() {
                override fun onOpened(camera: CameraDevice) { if (!opened.complete(camera)) camera.close() }
                override fun onClosed(camera: CameraDevice) { closed.complete(Unit) }
                override fun onDisconnected(camera: CameraDevice) = onError(camera, ERROR_CAMERA_DEVICE)
                override fun onError(camera: CameraDevice, error: Int) {
                    val failure = IllegalStateException("device_error_$error")
                    opened.completeExceptionally(failure)
                    raw.completeExceptionally(failure)
                    jpeg.completeExceptionally(failure)
                    camera.close()
                }
            }, handler)
            submitted = true
            val camera = opened.get(4, TimeUnit.SECONDS)
            val openedAt = SystemClock.elapsedRealtimeNanos()
            val maxImages = burstCount?.plus(1) ?: 2
            val rawReader = ImageReader.newInstance(3648, 2736, ImageFormat.RAW_SENSOR, maxImages).also(readers::add)
            val jpegReader = if (cadence?.mode != "raw")
                ImageReader.newInstance(3648, 2736, ImageFormat.JPEG, maxImages).also(readers::add) else null
            val preview = if (withPreview) ImageReader.newInstance(1440, 1080, ImageFormat.PRIVATE, 4,
                HardwareBuffer.USAGE_GPU_SAMPLED_IMAGE).also(readers::add) else null
            val previewReady = CompletableFuture<Unit>()
            var frames = 0
            preview?.setOnImageAvailableListener({ reader -> reader.acquireNextImage()?.use {
                if (++frames >= 6) previewReady.complete(Unit)
            } }, handler)
            if (cadence == null && burstCount == null) {
                rawReader.setOnImageAvailableListener({ reader -> reader.acquireNextImage()?.let { image ->
                    if (!raw.complete(image)) image.close()
                } }, handler)
                checkNotNull(jpegReader).setOnImageAvailableListener({ reader -> reader.acquireNextImage()?.use { image ->
                    runCatching {
                        parseJpeg(image, cache != null)
                    }.fold(jpeg::complete, jpeg::completeExceptionally)
                } }, handler)
            }

            val configured = CompletableFuture<CameraCaptureSession>()
            val config = SessionConfiguration(SessionConfiguration.SESSION_REGULAR, readers.map { reader ->
                OutputConfiguration(reader.surface).apply {
                    setPhysicalCameraId("6")
                    timestampBase = OutputConfiguration.TIMESTAMP_BASE_SENSOR
                }
            }, { handler.post(it) }, object : CameraCaptureSession.StateCallback() {
                override fun onConfigured(session: CameraCaptureSession) { configured.complete(session) }
                override fun onConfigureFailed(session: CameraCaptureSession) {
                    configured.completeExceptionally(IllegalStateException("configuration_failed"))
                }
            })
            val support = runCatching { camera.isSessionConfigurationSupported(config) }.getOrNull()
            report("preview=$withPreview query=$support")
            if (support == false) return false
            val configureAt = SystemClock.elapsedRealtimeNanos()
            camera.createCaptureSession(config)
            val session = configured.get(4, TimeUnit.SECONDS)
            val configuredAt = SystemClock.elapsedRealtimeNanos()
            if (burstCount != null) {
                configuredForBurst = true
                captureBurst(manager, camera, session, rawReader, checkNotNull(jpegReader), preview, handler,
                    checkNotNull(cache), burstCount, report)
                return true
            }
            if (preview != null) {
                val previewRequest = camera.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW)
                    .apply { addTarget(preview.surface) }.build()
                session.setRepeatingRequest(previewRequest, null, handler)
                previewReady.get(3, TimeUnit.SECONDS)
            }
            val request = camera.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE).apply {
                addTarget(rawReader.surface)
                jpegReader?.let { addTarget(it.surface) }
                preview?.let { addTarget(it.surface) }
                set(CaptureRequest.JPEG_QUALITY, 95.toByte())
            }.build()
            if (cadence != null) {
                return measureCadence(
                    session, request, manager.getCameraCharacteristics("6"), rawReader, jpegReader, handler,
                    cadence, withPreview, openedAt - openAt, configuredAt - configureAt,
                    SystemClock.elapsedRealtimeNanos() - configuredAt, report
                )
            }
            val meta = CompletableFuture<CaptureMetadata>()
            val started = SystemClock.elapsedRealtime()
            session.capture(request, object : CameraCaptureSession.CaptureCallback() {
                override fun onCaptureCompleted(session: CameraCaptureSession, request: CaptureRequest, result: TotalCaptureResult) {
                    result.physicalCameraTotalResults["6"]?.let {
                        meta.complete(CaptureMetadata(result, it))
                    }
                    if (!meta.isDone) meta.completeExceptionally(IllegalStateException("missing_tele_result"))
                }
                override fun onCaptureFailed(session: CameraCaptureSession, request: CaptureRequest, failure: CaptureFailure) {
                    meta.completeExceptionally(IllegalStateException("capture_failed_${failure.reason}"))
                }
            }, handler)
            val metadata = meta.get(3, TimeUnit.SECONDS)
            val physical = metadata.physical
            val still = jpeg.get(4, TimeUnit.SECONDS)
            val image = raw.get(3, TimeUnit.SECONDS)
            val acquisitionMs = SystemClock.elapsedRealtime() - started
            val exposureStart = physical[CaptureResult.SENSOR_TIMESTAMP]
            val focal = physical[CaptureResult.LENS_FOCAL_LENGTH]
            val iso = physical[CaptureResult.SENSOR_SENSITIVITY]
            val exposure = physical[CaptureResult.SENSOR_EXPOSURE_TIME]
            val verified = exposureStart != null && exposureStart > 0L &&
                exposureStart == image.timestamp && exposureStart == still.timestamp &&
                focal != null && abs(focal - 7f) <= 0.05f && abs(still.focalMm - 7.0) <= 0.05 &&
                iso != null && iso > 0 && exposure != null && exposure > 0L &&
                image.width == still.width && image.height == still.height && image.format == ImageFormat.RAW_SENSOR
            if (!verified) {
                report("preview=$withPreview status=unverified rawTimestamp=${image.timestamp} " +
                    "jpegTimestamp=${still.timestamp} resultTimestamp=$exposureStart focalRaw=$focal focalJpeg=${still.focalMm}")
                return false
            }
            val info = manager.getCameraCharacteristics("6")
            val bundle = if (cache == null) null else retain(cache, info, metadata, request,
                image, still, checkNotNull(focal), checkNotNull(iso), checkNotNull(exposure), withPreview, acquisitionMs)
            val dngBytes = bundle?.dngBytes ?: ByteCount().also { output ->
                DngCreator(info, physical).use { it.setOrientation(still.orientation).writeImage(output, image) }
            }.bytes
            val dngVerified = dngBytes >= 2L * image.width * image.height
            if (bundle != null && dngVerified) {
                report("privateCalibration=${bundle.id}")
            }
            report("preview=$withPreview status=${if (dngVerified) "verified" else "unverified"} " +
                "raw=${image.width}x${image.height} jpeg=${still.width}x${still.height} focalRaw=$focal " +
                "focalJpeg=${still.focalMm} equalTimestamps=true timestampNs=$exposureStart " +
                "exposureNs=$exposure iso=$iso rawAndJpegMs=$acquisitionMs dngBytes=$dngBytes")
            return dngVerified
        } catch (error: Exception) {
            report("preview=$withPreview status=failed reason=${error.cause?.message ?: error.javaClass.simpleName}")
            if (configuredForBurst) throw error
            return false
        } finally {
            raw.thenAccept { it.close() }
            raw.cancel(false)
            opened.thenAccept { it.close() }
            opened.cancel(false)
            if (!submitted) closed.complete(Unit)
            closed.thenRun { readers.forEach { it.close() }; thread.quitSafely() }.get(5, TimeUnit.SECONDS)
        }
    }

    @RequiresApi(33)
    private fun captureBurst(
        manager: CameraManager, camera: CameraDevice, session: CameraCaptureSession,
        rawReader: ImageReader, jpegReader: ImageReader, preview: ImageReader?, handler: Handler,
        cache: File, count: Int, report: (String) -> Unit
    ) {
        val settings = convergeForBurst(camera, session, preview, jpegReader, handler)
        val physicalKeys = manager.getCameraCharacteristics("0").availablePhysicalCameraRequestKeys.orEmpty()
        val request = camera.createCaptureRequest(CameraDevice.TEMPLATE_STILL_CAPTURE, setOf("6")).apply {
            // Use identical explicit settings on the logical request and the pinned physical stream
            // wherever the HAL exposes a separate physical request control.
            fun <T> fixed(key: CaptureRequest.Key<T>, value: T) {
                set(key, value)
                if (key in physicalKeys) setPhysicalCameraKey(key, value, "6")
            }
            addTarget(rawReader.surface)
            addTarget(jpegReader.surface)
            preview?.let { addTarget(it.surface) }
            fixed(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_OFF)
            fixed(CaptureRequest.SENSOR_EXPOSURE_TIME, settings.exposure)
            fixed(CaptureRequest.SENSOR_SENSITIVITY, settings.iso)
            fixed(CaptureRequest.CONTROL_AWB_MODE, CaptureRequest.CONTROL_AWB_MODE_OFF)
            fixed(CaptureRequest.COLOR_CORRECTION_MODE, CaptureRequest.COLOR_CORRECTION_MODE_TRANSFORM_MATRIX)
            fixed(CaptureRequest.COLOR_CORRECTION_GAINS, settings.gains)
            fixed(CaptureRequest.COLOR_CORRECTION_TRANSFORM, settings.transform)
            set(CaptureRequest.JPEG_QUALITY, 95.toByte())
        }.build()

        val sessionId = UUID.randomUUID().toString()
        val collector = BurstCollector(rawReader, jpegReader, handler, count)
        val submittedAt = SystemClock.elapsedRealtimeNanos()
        report("submit captureSessionId=$sessionId count=$count preview=${preview != null} iso=${settings.iso} exposureNs=${settings.exposure}")
        val sequenceId = session.captureBurst(List(count) { request }, collector, handler)
        val captured = collector.ready.get(10, TimeUnit.SECONDS)
        check(captured.end.id == sequenceId && captured.end.lastFrame == captured.frames.last().logical.frameNumber)
        val reference = captured.frames.first().physical
        val appliedIso = checkNotNull(reference[CaptureResult.SENSOR_SENSITIVITY])
        val appliedExposure = checkNotNull(reference[CaptureResult.SENSOR_EXPOSURE_TIME])
        val appliedGains = checkNotNull(reference[CaptureResult.COLOR_CORRECTION_GAINS]).channels()
        val appliedTransform = checkNotNull(reference[CaptureResult.COLOR_CORRECTION_TRANSFORM])
        // The sensor can quantize an auto-derived ISO when the same value is written manually.
        // Require exact equality of the applied parameters across the actual burst below.
        check(abs(appliedIso - settings.iso) <= 1 && appliedExposure == settings.exposure) {
            "Manual exposure differs from convergence: requested=${settings.exposure}/${settings.iso} applied=$appliedExposure/$appliedIso"
        }
        check(appliedGains.zip(settings.gains.channels()).all { (actual, expected) -> abs(actual - expected) <= .001f } &&
            (0..2).all { row -> (0..2).all { column ->
                abs(appliedTransform.getElement(column, row).toDouble() -
                    settings.transform.getElement(column, row).toDouble()) <= .001
            } }) {
            "Manual white balance differs from convergence: requested=${settings.gains}/${settings.transform} applied=$appliedGains/$appliedTransform"
        }
        val physicalInfo = manager.getCameraCharacteristics("6")
        val directory = File(cache, "quality-burst-$sessionId")
        check(directory.mkdir())
        try {
            val entries = JSONArray()
            for ((index, metadata) in captured.frames.withIndex()) {
                val physical = metadata.physical
                val resultTimestamp = checkNotNull(physical[CaptureResult.SENSOR_TIMESTAMP])
                val raw = captured.raw.getValue(resultTimestamp)
                val jpeg = captured.jpeg.getValue(resultTimestamp).use { parseJpeg(it, true) }
                val focal = checkNotNull(physical[CaptureResult.LENS_FOCAL_LENGTH])
                val iso = checkNotNull(physical[CaptureResult.SENSOR_SENSITIVITY])
                val exposure = checkNotNull(physical[CaptureResult.SENSOR_EXPOSURE_TIME])
                check(iso == appliedIso && exposure == appliedExposure) {
                    "Frame $index changed applied exposure from $appliedExposure/$appliedIso to $exposure/$iso"
                }
                val actualGains = physical[CaptureResult.COLOR_CORRECTION_GAINS]?.channels()
                check(actualGains == appliedGains && physical[CaptureResult.COLOR_CORRECTION_TRANSFORM] == appliedTransform) {
                    "Frame $index changed applied white balance"
                }
                check(abs(focal - 7f) <= 0.05f && abs(jpeg.focalMm - 7.0) <= .05 &&
                    raw.width == jpeg.width && raw.height == jpeg.height && raw.format == ImageFormat.RAW_SENSOR &&
                    physical[CaptureResult.SCALER_CROP_REGION] != null) { "Frame $index failed tele geometry validation" }
                check(jpeg.iso?.let { abs(it - iso) <= 1 } == true &&
                    jpeg.exposureSeconds?.let { abs(it - exposure / 1e9) <= .0001 } == true) {
                    "Frame $index JPEG EXIF differs from physical exposure"
                }
                val evidence = BurstEvidence(sessionId, sequenceId, index, resultTimestamp,
                    captured.started.getValue(metadata.logical.frameNumber), appliedGains, appliedTransform)
                val retained = raw.use {
                    retain(directory, physicalInfo, metadata, request, it, jpeg, focal, iso, exposure, preview != null,
                        TimeUnit.NANOSECONDS.toMillis(captured.readyAt - submittedAt), evidence)
                }
                entries.put(JSONObject().put("source", retained.directory.name)
                    .put("pairId", retained.id).put("sensorTimestampNs", resultTimestamp)
                    .put("frameNumber", metadata.logical.frameNumber))
            }
            val manifest = JSONObject().put("schemaVersion", 1).put("kind", "capture").put("cfa", "GBRG")
                .put("reference", 0).put("frames", entries)
                .put("provenance", JSONObject().put("captureSessionId", sessionId)
                    .put("captureSequenceId", sequenceId).put("convergenceFrameNumber", settings.frameNumber)
                    .put("convergenceSensorTimestampNs", settings.timestamp)
                    .put("requestedIso", settings.iso).put("requestedExposureNs", settings.exposure)
                    .put("requestedAwbGainsRggb", JSONArray(settings.gains.channels()))
                    .put("requestedAwbTransform", settings.transform.asJson())
                    .put("iso", appliedIso).put("exposureNs", appliedExposure)
                    .put("awbGainsRggb", JSONArray(appliedGains)).put("awbTransform", appliedTransform.asJson()))
            writeManifest(directory, manifest)
        } catch (error: Exception) {
            directory.deleteRecursively()
            throw error
        }
        report("privateBurst=$sessionId count=$count sequenceId=$sequenceId equalTimestamps=true")
    }

    private fun convergeForBurst(
        camera: CameraDevice, session: CameraCaptureSession, preview: ImageReader?, jpeg: ImageReader, handler: Handler
    ): BurstSettings {
        val converged = CompletableFuture<BurstSettings>()
        val drained = CompletableFuture<Unit>()
        var lastJpeg = 0L
        var lastResult = 0L
        var sequenceDone = false
        var lastStates = ""
        fun maybeDrained() {
            if (sequenceDone && (preview != null || lastJpeg >= lastResult)) drained.complete(Unit)
        }
        if (preview == null) jpeg.setOnImageAvailableListener({ reader ->
            while (true) {
                val image = reader.acquireNextImage() ?: break
                image.use { lastJpeg = maxOf(lastJpeg, it.timestamp) }
            }
            maybeDrained()
        }, handler)
        val request = camera.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW).apply {
            addTarget((preview ?: jpeg).surface)
            set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_ON)
            set(CaptureRequest.CONTROL_AWB_MODE, CaptureRequest.CONTROL_AWB_MODE_AUTO)
        }.build()
        session.setRepeatingRequest(request, object : CameraCaptureSession.CaptureCallback() {
            override fun onCaptureCompleted(
                session: CameraCaptureSession, request: CaptureRequest, result: TotalCaptureResult
            ) {
                val physical = result.physicalCameraTotalResults["6"] ?: return
                val timestamp = physical[CaptureResult.SENSOR_TIMESTAMP] ?: return
                lastResult = maxOf(lastResult, timestamp)
                val ae = physical[CaptureResult.CONTROL_AE_STATE] ?: result[CaptureResult.CONTROL_AE_STATE]
                val awb = physical[CaptureResult.CONTROL_AWB_STATE] ?: result[CaptureResult.CONTROL_AWB_STATE]
                val exposure = physical[CaptureResult.SENSOR_EXPOSURE_TIME]
                val iso = physical[CaptureResult.SENSOR_SENSITIVITY]
                val gains = physical[CaptureResult.COLOR_CORRECTION_GAINS]
                val transform = physical[CaptureResult.COLOR_CORRECTION_TRANSFORM]
                lastStates = "ae=$ae awb=$awb exposure=$exposure iso=$iso gains=$gains transform=$transform"
                if (ae == CaptureResult.CONTROL_AE_STATE_CONVERGED &&
                    awb == CaptureResult.CONTROL_AWB_STATE_CONVERGED &&
                    exposure != null && exposure > 0 && iso != null && iso > 0 && gains != null && transform != null
                ) {
                    converged.complete(BurstSettings(iso, exposure, gains, transform, result.frameNumber, timestamp))
                }
            }

            override fun onCaptureSequenceCompleted(session: CameraCaptureSession, sequenceId: Int, frameNumber: Long) {
                sequenceDone = true
                maybeDrained()
            }

            override fun onCaptureSequenceAborted(session: CameraCaptureSession, sequenceId: Int) {
                drained.completeExceptionally(IllegalStateException("convergence_sequence_aborted"))
            }
        }, handler)
        val settings = try {
            converged.get(8, TimeUnit.SECONDS)
        } catch (_: TimeoutException) {
            val diagnostic = CompletableFuture<String>()
            handler.post { diagnostic.complete(lastStates) }
            error("Tele AE/AWB did not converge: ${diagnostic.get(1, TimeUnit.SECONDS)}")
        } finally {
            session.stopRepeating()
        }
        drained.get(4, TimeUnit.SECONDS)
        return settings
    }

    private class BurstCollector(
        rawReader: ImageReader, jpegReader: ImageReader, handler: Handler, private val count: Int
    ) : CameraCaptureSession.CaptureCallback() {
        private val frames = sortedMapOf<Long, CaptureMetadata>()
        private val started = mutableMapOf<Long, Long>()
        private val raw = mutableMapOf<Long, Image>()
        private val jpeg = mutableMapOf<Long, Image>()
        private var end: SequenceEnd? = null
        val ready = CompletableFuture<CapturedBurst>()

        init {
            listen(rawReader, handler, raw)
            listen(jpegReader, handler, jpeg)
        }

        private fun listen(reader: ImageReader, handler: Handler, into: MutableMap<Long, Image>) {
            reader.setOnImageAvailableListener({ active ->
                try {
                    while (true) {
                        val image = active.acquireNextImage() ?: break
                        if (ready.isCompletedExceptionally || image.timestamp <= 0L || into.size >= count ||
                            into.putIfAbsent(image.timestamp, image) != null) {
                            image.close()
                            fail("unexpected_${reader.imageFormat}_buffer")
                        }
                    }
                    checkComplete()
                } catch (error: RuntimeException) {
                    ready.completeExceptionally(error)
                }
            }, handler)
        }

        override fun onCaptureStarted(
            session: CameraCaptureSession, request: CaptureRequest, timestamp: Long, frameNumber: Long
        ) {
            if (started.putIfAbsent(frameNumber, timestamp) != null || started.size > count) fail("unexpected_start")
        }

        override fun onCaptureCompleted(
            session: CameraCaptureSession, request: CaptureRequest, result: TotalCaptureResult
        ) {
            val physical = result.physicalCameraTotalResults["6"]
            if (physical == null || physical[CaptureResult.SENSOR_TIMESTAMP] == null) {
                fail("missing_tele_result")
                return
            }
            if (frames.putIfAbsent(result.frameNumber, CaptureMetadata(result, physical)) != null || frames.size > count)
                fail("unexpected_result")
            checkComplete()
        }

        override fun onCaptureFailed(session: CameraCaptureSession, request: CaptureRequest, failure: CaptureFailure) =
            fail("capture_failed_${failure.frameNumber}_${failure.reason}")

        override fun onCaptureBufferLost(
            session: CameraCaptureSession, request: CaptureRequest, target: Surface, frameNumber: Long
        ) = fail("buffer_lost_$frameNumber")

        override fun onCaptureSequenceCompleted(session: CameraCaptureSession, sequenceId: Int, frameNumber: Long) {
            end = SequenceEnd(sequenceId, frameNumber, SystemClock.elapsedRealtimeNanos())
            checkComplete()
        }

        override fun onCaptureSequenceAborted(session: CameraCaptureSession, sequenceId: Int) =
            fail("burst_sequence_aborted_$sequenceId")

        private fun fail(reason: String) {
            ready.completeExceptionally(IllegalStateException(reason))
        }

        private fun checkComplete() {
            val sequence = end ?: return
            if (ready.isDone || frames.size != count || raw.size != count || jpeg.size != count) return
            val timestamps = frames.values.map { checkNotNull(it.physical[CaptureResult.SENSOR_TIMESTAMP]) }
            if (timestamps.zipWithNext().any { (a, b) -> b <= a } ||
                timestamps.last() - timestamps.first() > 2_000_000_000L ||
                frames.keys.zipWithNext().any { (a, b) -> b != a + 1L } ||
                raw.keys != timestamps.toSet() || jpeg.keys != raw.keys || started.keys != frames.keys) {
                fail("burst_timestamp_or_frame_mismatch raw=${raw.keys} jpeg=${jpeg.keys} result=$timestamps")
                return
            }
            // The ImageReaders own acquired buffers until the instrumented test releases them.
            // Closing either reader on camera teardown also closes unfinished burst images.
            ready.complete(CapturedBurst(frames.values.toList(), started.toMap(), raw.toMap(), jpeg.toMap(),
                sequence, SystemClock.elapsedRealtimeNanos()))
        }
    }

    private data class BurstSettings(val iso: Int, val exposure: Long, val gains: RggbChannelVector,
                                     val transform: ColorSpaceTransform, val frameNumber: Long, val timestamp: Long)
    private data class CapturedBurst(
        val frames: List<CaptureMetadata>, val started: Map<Long, Long>, val raw: Map<Long, Image>,
        val jpeg: Map<Long, Image>, val end: SequenceEnd, val readyAt: Long
    )
    private data class BurstEvidence(
        val sessionId: String, val sequenceId: Int, val index: Int, val physicalTimestamp: Long,
        val captureStartedTimestamp: Long, val awbGains: List<Float>, val awbTransform: ColorSpaceTransform
    )

    private fun RggbChannelVector.channels() = listOf(red, greenEven, greenOdd, blue)

    private fun ColorSpaceTransform.asJson() = JSONArray((0..2).map { row ->
        JSONArray((0..2).map { column ->
            getElement(column, row).let { JSONArray(listOf(it.numerator, it.denominator)) }
        })
    })

    private fun measureCadence(

        session: CameraCaptureSession, request: CaptureRequest, info: CameraCharacteristics,
        rawReader: ImageReader, jpegReader: ImageReader?, handler: Handler, options: CadenceOptions,
        preview: Boolean, openNs: Long, configureNs: Long, previewWarmNs: Long, report: (String) -> Unit
    ): Boolean {
        // Both readers and capture callbacks use this handler. No logging, JPEG
        // parsing, or file I/O is in the observation window.
        val raw = CadenceReader(rawReader, handler, options.copyRaw)
        val jpeg = jpegReader?.let { CadenceReader(it, handler, false) }
        val frames = sortedMapOf<Long, CadenceFrame>()
        val firstStart = CompletableFuture<Long>()
        val sequenceEnd = CompletableFuture<SequenceEnd>()
        val callback = object : CameraCaptureSession.CaptureCallback() {
            override fun onCaptureStarted(session: CameraCaptureSession, request: CaptureRequest,
                                          timestamp: Long, frameNumber: Long) {
                val now = SystemClock.elapsedRealtimeNanos()
                frames.getOrPut(frameNumber, ::CadenceFrame).apply {
                    startedAt = now
                    exposureStart = timestamp
                }
                firstStart.complete(now)
            }

            override fun onReadoutStarted(session: CameraCaptureSession, request: CaptureRequest,
                                         timestamp: Long, frameNumber: Long) {
                frames.getOrPut(frameNumber, ::CadenceFrame).readoutStart = timestamp
            }

            override fun onCaptureCompleted(session: CameraCaptureSession, request: CaptureRequest,
                                            result: TotalCaptureResult) {
                frames.getOrPut(result.frameNumber, ::CadenceFrame).apply {
                    resultAt = SystemClock.elapsedRealtimeNanos()
                    val physical = result.physicalCameraTotalResults["6"]
                    physicalTimestamp = physical?.get(CaptureResult.SENSOR_TIMESTAMP)
                    focalMm = physical?.get(CaptureResult.LENS_FOCAL_LENGTH)
                    exposureNs = physical?.get(CaptureResult.SENSOR_EXPOSURE_TIME)
                    frameDurationNs = physical?.get(CaptureResult.SENSOR_FRAME_DURATION)
                    iso = physical?.get(CaptureResult.SENSOR_SENSITIVITY)
                    awbState = physical?.get(CaptureResult.CONTROL_AWB_STATE)
                    awbGains = physical?.get(CaptureResult.COLOR_CORRECTION_GAINS)?.let {
                        listOf(it.red, it.greenEven, it.greenOdd, it.blue)
                    }
                    pipelineDepth = result[CaptureResult.REQUEST_PIPELINE_DEPTH]?.toInt()?.and(0xff)
                }
            }

            override fun onCaptureBufferLost(session: CameraCaptureSession, request: CaptureRequest,
                                             target: Surface, frameNumber: Long) {
                val frame = frames.getOrPut(frameNumber, ::CadenceFrame)
                when (target) {
                    rawReader.surface -> frame.rawLost = true
                    jpegReader?.surface -> frame.jpegLost = true
                    else -> frame.previewLost = true
                }
            }

            override fun onCaptureFailed(session: CameraCaptureSession, request: CaptureRequest,
                                         failure: CaptureFailure) {
                frames.getOrPut(failure.frameNumber, ::CadenceFrame).apply {
                    resultAt = SystemClock.elapsedRealtimeNanos()
                    failureReason = failure.reason
                    buffersMayArrive = failure.wasImageCaptured()
                }
            }

            override fun onCaptureSequenceCompleted(session: CameraCaptureSession, sequenceId: Int,
                                                    frameNumber: Long) {
                sequenceEnd.complete(SequenceEnd(sequenceId, frameNumber, SystemClock.elapsedRealtimeNanos()))
            }

            override fun onCaptureSequenceAborted(session: CameraCaptureSession, sequenceId: Int) {
                sequenceEnd.complete(SequenceEnd(sequenceId, null, SystemClock.elapsedRealtimeNanos()))
            }
        }

        val streamMap = info[CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP]
        val size = Size(rawReader.width, rawReader.height)
        fun limits(format: Int) = JSONObject()
            .put("minFrameNs", runCatching { streamMap?.getOutputMinFrameDuration(format, size) }.getOrNull().json())
            .put("stallNs", runCatching { streamMap?.getOutputStallDuration(format, size) }.getOrNull().json())
        val timestampSource = info[CameraCharacteristics.SENSOR_INFO_TIMESTAMP_SOURCE]
        val realtime = timestampSource == CameraCharacteristics.SENSOR_INFO_TIMESTAMP_SOURCE_REALTIME
        val thermalBefore = options.powerSnapshot()
        val submittedAt = SystemClock.elapsedRealtimeNanos()
        val id = session.setRepeatingRequest(request, callback, handler)
        val firstAt = firstStart.get(4, TimeUnit.SECONDS)
        // Anchor the measurement to the first exposure callback so the initial
        // dispatch cost is reported separately instead of skewing frame cadence.
        val target = firstAt + TimeUnit.MILLISECONDS.toNanos(options.windowMs)
        SystemClock.sleep(TimeUnit.NANOSECONDS.toMillis((target - SystemClock.elapsedRealtimeNanos()).coerceAtLeast(0)))
        val stopAt = SystemClock.elapsedRealtimeNanos()
        session.stopRepeating()
        val thermalAfterWindow = options.powerSnapshot()
        val end = try {
            sequenceEnd.get(4, TimeUnit.SECONDS)
        } catch (timeout: TimeoutException) {
            null
        }
        val drain = CompletableFuture<Boolean>()
        val stopDrainAt = SystemClock.elapsedRealtimeNanos() + TimeUnit.SECONDS.toNanos(4)
        // Sequence completion fences capture-result callbacks, not deliveries on
        // the ImageReaders. Continue draining until each expected buffer arrives.
        val drainCheck = object : Runnable {
            override fun run() {
                val done = end?.lastFrame != null && frames.values.all { frame ->
                    val timestamp = frame.physicalTimestamp ?: frame.exposureStart
                    frame.resultAt != null && (!frame.buffersMayArrive ||
                        ((frame.rawLost || timestamp in raw.frames) &&
                            (jpeg == null || frame.jpegLost || timestamp in jpeg.frames)))
                }
                if (done || SystemClock.elapsedRealtimeNanos() >= stopDrainAt) drain.complete(done)
                else handler.postDelayed(this, 10L)
            }
        }
        handler.post(drainCheck)
        val drained = drain.get(5, TimeUnit.SECONDS)
        val drainAt = SystemClock.elapsedRealtimeNanos()
        val snapshot = CompletableFuture<CadenceSnapshot>()
        handler.post {
            snapshot.complete(CadenceSnapshot(frames.mapValues { (_, frame) -> frame.copy() },
                raw.snapshot(), jpeg?.snapshot()))
        }
        val observed = snapshot.get(1, TimeUnit.SECONDS)
        val thermalAfterDrain = options.powerSnapshot()
        val expectedTimestamps = observed.frames.values.mapNotNull { it.physicalTimestamp }.toSet()
        val steady = mutableListOf<Long>()
        val valid = mutableListOf<Long>()
        val resultDelay = mutableListOf<Long>()
        val rawDelay = mutableListOf<Long>()
        val readyDelay = mutableListOf<Long>()
        val jpegDelay = mutableListOf<Long>()
        val firstRaw = observed.raw.frames.values.minOfOrNull { it.acquiredAt }
        var firstVerified: Long? = null
        for ((number, frame) in observed.frames) {
            val timestamp = frame.physicalTimestamp
            val rawFrame = observed.raw.frames[timestamp]
            val jpegFrame = observed.jpeg?.frames?.get(timestamp)
            val physical = timestamp != null && timestamp > 0L &&
                frame.focalMm?.let { abs(it - 7f) <= 0.05f } == true
            val verified = physical && rawFrame?.valid == true && (jpeg == null || jpegFrame?.valid == true) &&
                !frame.rawLost && !frame.jpegLost && frame.failureReason == null
            val startedInWindow = frame.startedAt?.let { it in firstAt..stopAt } == true
            val readyAt = if (verified) maxOf(checkNotNull(rawFrame).releasedAt, checkNotNull(frame.resultAt),
                jpegFrame?.releasedAt ?: 0L) else null
            if (verified) {
                val verifiedAt = checkNotNull(readyAt)
                firstVerified = minOf(firstVerified ?: verifiedAt, verifiedAt)
                if (startedInWindow) {
                    steady += checkNotNull(timestamp)
                    valid += number
                    val origin = if (realtime) checkNotNull(timestamp) else checkNotNull(frame.startedAt)
                    resultDelay += checkNotNull(frame.resultAt) - origin
                    rawDelay += checkNotNull(rawFrame).acquiredAt - origin
                    readyDelay += verifiedAt - origin
                    jpegFrame?.let { jpegDelay += it.acquiredAt - origin }
                }
            }
            report("frame " + JSONObject()
                .put("mode", options.mode).put("preview", preview)
                .put("frameNumber", number).put("insideWindow", startedInWindow).put("verified", verified)
                .put("exposureStartNs", frame.exposureStart.json()).put("captureStartedHostNs", frame.startedAt.json())
                .put("readoutStartNs", frame.readoutStart.json())
                .put("physicalTimestampNs", timestamp.json()).put("resultHostNs", frame.resultAt.json())
                .put("raw", rawFrame?.json().json()).put("jpeg", jpegFrame?.json().json())
                .put("pairReadyHostNs", readyAt.json()).put("focalMm", frame.focalMm.json())
                .put("exposureNs", frame.exposureNs.json()).put("frameDurationNs", frame.frameDurationNs.json())
                .put("iso", frame.iso.json()).put("awbState", frame.awbState.json())
                .put("awbGainsRggb", frame.awbGains?.let { JSONArray(it) }.json())
                .put("pipelineDepth", frame.pipelineDepth.json())
                .put("captureFailureReason", frame.failureReason.json())
                .put("rawLost", frame.rawLost).put("jpegLost", frame.jpegLost).put("previewLost", frame.previewLost))
        }

        val phaseEvents = observed.frames.values.filter { it.startedAt != null }.flatMap { frame ->
            val resolved = frame.physicalTimestamp ?: frame.exposureStart
            val rawFrame = observed.raw.frames[resolved]
            val jpegFrame = observed.jpeg?.frames?.get(resolved)
            val resultAt = frame.resultAt
            val ready = if (rawFrame != null && (jpeg == null || jpegFrame != null) && resultAt != null)
                maxOf(rawFrame.releasedAt, resultAt, jpegFrame?.releasedAt ?: 0L) else null
            listOfNotNull(checkNotNull(frame.startedAt) to 1, ready?.let { it to -1 })
        }.sortedWith(compareBy<Pair<Long, Int>> { it.first }.thenByDescending { it.second })
        var pending = 0
        var peakPending = 0
        phaseEvents.forEach { (_, change) ->
            pending += change
            peakPending = maxOf(peakPending, pending)
        }
        val intervals = steady.sorted().zipWithNext { previous, next -> next - previous }
        val verifiedFps = if (intervals.isNotEmpty() && intervals.sum() > 0)
            (intervals.size * 1e9 / intervals.sum()) else null
        val summary = JSONObject()
            .put("mode", options.mode).put("preview", preview).put("copiedRawPayload", options.copyRaw)
            .put("device", Build.MODEL).put("firmware", Build.VERSION.INCREMENTAL)
            .put("logicalCameraId", "0").put("physicalCameraId", "6")
            .put("timestampSource", timestampSource.json())
            .put("deliveryOrigin", if (realtime) "physical_sensor_exposure_start" else "capture_started_callback")
            .put("rawAdvertised", limits(ImageFormat.RAW_SENSOR))
            .put("jpegAdvertised", jpeg?.let { limits(ImageFormat.JPEG) }.json())
            .put("maxPipelineDepth", info[CameraCharacteristics.REQUEST_PIPELINE_MAX_DEPTH]?.toInt()?.and(0xff).json())
            .put("thermalBefore", thermalBefore).put("thermalAfterWindow", thermalAfterWindow)
            .put("thermalAfterDrain", thermalAfterDrain)
            .put("openMs", ms(openNs)).put("configureMs", ms(configureNs)).put("previewWarmMs", ms(previewWarmNs))
            .put("requestedWindowMs", options.windowMs).put("observedWindowMs", ms(stopAt - firstAt))
            .put("firstStartFromCommandMs", ms(firstAt - submittedAt))
            .put("firstRawFromCommandMs", firstRaw?.let { ms(it - submittedAt) }.json())
            .put("firstVerifiedFromCommandMs", firstVerified?.let { ms(it - submittedAt) }.json())
            .put("sequenceEndFromStopMs", end?.let { ms(it.hostNs - stopAt) }.json())
            .put("sequenceId", id).put("sequenceLastFrame", end?.lastFrame.json())
            .put("frameNumberGaps", observed.frames.keys.sorted().zipWithNext { a, b -> b - a - 1L }.sum())
            .put("drained", drained).put("drainFromStopMs", ms(drainAt - stopAt))
            .put("startedWindow", observed.frames.values.count { it.startedAt?.let { ns -> ns in firstAt..stopAt } == true })
            .put("verifiedWindow", valid.size).put("timestampIntervalMs", stats(intervals))
            .put("verifiedSensorFps", verifiedFps.json())
            .put("rawDeliveryMs", stats(rawDelay)).put("jpegDeliveryMs", if (jpeg == null) JSONObject.NULL else stats(jpegDelay))
            .put("metadataDeliveryMs", stats(resultDelay)).put("captureReadyMs", stats(readyDelay))
            .put("peakPendingFramesWithCallbacks", peakPending)
            .put("failedResults", observed.frames.values.count { it.failureReason != null })
            .put("rawBufferLost", observed.frames.values.count { it.rawLost })
            .put("jpegBufferLost", observed.frames.values.count { it.jpegLost })
            .put("previewBufferLost", observed.frames.values.count { it.previewLost })
            .put("missingRawForPhysicalResult", expectedTimestamps.count { it !in observed.raw.frames })
            .put("missingJpegForPhysicalResult", observed.jpeg?.let { data ->
                expectedTimestamps.count { it !in data.frames }
            }.json())
            .put("missingPhysicalResults", observed.frames.values.count { it.physicalTimestamp == null })
            .put("rawReader", observed.raw.json(expectedTimestamps))
            .put("jpegReader", observed.jpeg?.json(expectedTimestamps).json())
        report("summary $summary")
        return valid.size >= 2 && drained && end?.let { it.id == id } == true
    }

    private data class CadenceOptions(val mode: String, val windowMs: Long, val copyRaw: Boolean,
                                      val powerSnapshot: () -> JSONObject)

    private data class SequenceEnd(val id: Int, val lastFrame: Long?, val hostNs: Long)

    private data class CadenceFrame(
        var startedAt: Long? = null, var exposureStart: Long? = null, var readoutStart: Long? = null,
        var physicalTimestamp: Long? = null, var resultAt: Long? = null, var focalMm: Float? = null,
        var exposureNs: Long? = null, var frameDurationNs: Long? = null, var iso: Int? = null,
        var awbState: Int? = null, var awbGains: List<Float>? = null, var pipelineDepth: Int? = null,
        var failureReason: Int? = null, var buffersMayArrive: Boolean = true, var rawLost: Boolean = false,
        var jpegLost: Boolean = false, var previewLost: Boolean = false
    )

    private data class CadenceSnapshot(
        val frames: Map<Long, CadenceFrame>, val raw: ReaderSnapshot, val jpeg: ReaderSnapshot?
    )

    private data class ReaderSnapshot(
        val frames: Map<Long, DeliveredBuffer>, val maxImages: Int, val callbackMaxDrain: Int,
        val duplicateTimestamps: Int, val readerErrors: Int
    ) {
        fun json(expected: Set<Long>) = JSONObject()
            .put("delivered", frames.size).put("maxImages", maxImages).put("maxDrainedPerCallback", callbackMaxDrain)
            .put("duplicateTimestamps", duplicateTimestamps).put("readerErrors", readerErrors)
            .put("unmatchedTimestampCount", frames.keys.count { it !in expected })
            .put("payloadBytesRead", frames.values.sumOf { it.copiedBytes.toLong() })
    }

    private data class DeliveredBuffer(
        val timestamp: Long, val callbackAt: Long, val acquiredAt: Long, val releasedAt: Long,
        val bytes: Int, val copiedBytes: Int, val rowStride: Int, val pixelStride: Int, val valid: Boolean
    ) {
        fun json() = JSONObject()
            .put("timestampNs", timestamp).put("callbackHostNs", callbackAt).put("acquiredHostNs", acquiredAt)
            .put("releasedHostNs", releasedAt).put("payloadBytes", bytes).put("copiedBytes", copiedBytes)
            .put("rowStride", rowStride).put("pixelStride", pixelStride).put("valid", valid)
    }

    private class CadenceReader(private val reader: ImageReader, handler: Handler, private val copyRaw: Boolean) {
        val frames = linkedMapOf<Long, DeliveredBuffer>()
        private var maxDrain = 0
        private var duplicateTimestamps = 0
        private var errors = 0
        private var scratch = ByteArray(0)

        init {
            reader.setOnImageAvailableListener({ active ->
                val callbackAt = SystemClock.elapsedRealtimeNanos()
                var count = 0
                try {
                    while (true) {
                        val image = active.acquireNextImage() ?: break
                        val acquiredAt = SystemClock.elapsedRealtimeNanos()
                        val timestamp = image.timestamp
                        val width = image.width
                        val height = image.height
                        val format = image.format
                        val plane = image.use {
                            val plane = it.planes.single()
                            val payload = plane.buffer
                            val bytes = payload.remaining()
                            if (copyRaw) {
                                if (scratch.size < bytes) scratch = ByteArray(bytes)
                                payload.get(scratch, 0, bytes)
                            }
                            Triple(bytes, plane.rowStride, plane.pixelStride)
                        }
                        val valid = timestamp > 0L && width == active.width && height == active.height &&
                            format == active.imageFormat && plane.first > 0
                        val frame = DeliveredBuffer(timestamp, callbackAt, acquiredAt, SystemClock.elapsedRealtimeNanos(),
                            plane.first, if (copyRaw) plane.first else 0, plane.second, plane.third, valid)
                        if (frames.putIfAbsent(timestamp, frame) != null) duplicateTimestamps++
                        count++
                    }
                } catch (_: RuntimeException) {
                    errors++
                }
                maxDrain = maxOf(maxDrain, count)
            }, handler)
        }

        fun snapshot() = ReaderSnapshot(frames.toMap(), reader.maxImages, maxDrain, duplicateTimestamps, errors)
    }

    private fun Any?.json(): Any = this ?: JSONObject.NULL

    private fun ms(ns: Long): Double = ns / 1e6

    private fun stats(values: List<Long>): JSONObject {
        val sorted = values.sorted()
        fun percentile(percent: Double): Any =
            if (sorted.isEmpty()) JSONObject.NULL else ms(sorted[(ceil(percent * sorted.size).toInt() - 1)])
        return JSONObject().put("n", sorted.size).put("p50", percentile(.5)).put("p95", percentile(.95))
            .put("min", sorted.firstOrNull()?.let(::ms).json())
            .put("max", sorted.lastOrNull()?.let(::ms).json())
    }

    private data class CaptureMetadata(val logical: TotalCaptureResult, val physical: TotalCaptureResult)
    private data class RetainedPair(val id: String, val dngBytes: Long, val directory: File)

    @RequiresApi(33)
    private fun retain(cache: File, info: CameraCharacteristics, result: CaptureMetadata,
                       request: CaptureRequest, raw: Image, jpeg: Jpeg, focal: Float, iso: Int,
                       exposure: Long, preview: Boolean, acquisitionMs: Long, burst: BurstEvidence? = null): RetainedPair {
        val id = UUID.randomUUID().toString()
        val directory = File(cache, "quality-pair-$id")
        check(directory.mkdir())
        val dngFile = File(directory, "source.dng")
        dngFile.outputStream().use { output ->
            DngCreator(info, result.physical).use { it.setOrientation(jpeg.orientation).writeImage(output, raw) }
        }
        check(dngFile.length() >= 2L * raw.width * raw.height)
        val jpegFile = File(directory, "source.jpg")
        jpegFile.writeBytes(checkNotNull(jpeg.bytes))
        // Keep the existing calibration replay input alongside the versioned bundle.
        File(directory, "exposure.txt").writeText("$iso\n$exposure\n")

        val physical = result.physical
        val crop = physical[CaptureResult.SCALER_CROP_REGION]?.let {
            JSONArray(listOf(it.left, it.top, it.right, it.bottom))
        }
        val noise = physical[CaptureResult.SENSOR_NOISE_PROFILE]?.let { pairs ->
            JSONArray(pairs.map { JSONArray(listOf(it.first, it.second)) })
        }
        val manifest = JSONObject()
            .put("schemaVersion", 1).put("pairId", id)
            .put("deviceModel", Build.MODEL).put("firmware", Build.VERSION.INCREMENTAL)
            .put("logicalCameraId", "0").put("physicalCameraId", "6")
            .put("logicalActivePhysicalId", result.logical[CaptureResult.LOGICAL_MULTI_CAMERA_ACTIVE_PHYSICAL_ID] ?: JSONObject.NULL)
            .put("focalLengthMm", focal.toDouble()).put("iso", iso).put("exposureNs", exposure)
            .put("sensorTimestampNs", raw.timestamp).put("frameNumber", result.logical.frameNumber)
            .put("timestampSource", info[CameraCharacteristics.SENSOR_INFO_TIMESTAMP_SOURCE] ?: JSONObject.NULL)
            .put("nominalOpticalZoom", 3.0)
            .put("digitalZoomRequested", request[CaptureRequest.CONTROL_ZOOM_RATIO]?.toDouble() ?: 1.0)
            .put("logicalZoomRatio", result.logical[CaptureResult.CONTROL_ZOOM_RATIO]?.toDouble() ?: JSONObject.NULL)
            .put("physicalZoomRatio", physical[CaptureResult.CONTROL_ZOOM_RATIO]?.toDouble() ?: JSONObject.NULL)
            .put("sensorCropRegion", crop ?: JSONObject.NULL).put("previewEnabled", preview)
            .put("previewDimensions", if (preview) JSONArray(listOf(1440, 1080)) else JSONObject.NULL)
            .put("rawAndJpegMs", acquisitionMs).put("sensorNoiseProfile", noise ?: JSONObject.NULL)
            .put("dng", artifact(dngFile, raw.width, raw.height, raw.timestamp, jpeg.orientation))
            .put("jpeg", artifact(jpegFile, jpeg.width, jpeg.height, jpeg.timestamp, jpeg.orientation)
                .put("focalLengthMm", jpeg.focalMm).put("exifIso", jpeg.iso ?: JSONObject.NULL)
                .put("exifExposureSeconds", jpeg.exposureSeconds ?: JSONObject.NULL))
        if (burst != null) {
            manifest.put("captureSessionId", burst.sessionId).put("captureSequenceId", burst.sequenceId)
                .put("burstIndex", burst.index).put("physicalResultTimestampNs", burst.physicalTimestamp)
                .put("captureStartedTimestampNs", burst.captureStartedTimestamp)
                .put("awbGainsRggb", JSONArray(burst.awbGains)).put("awbTransform", burst.awbTransform.asJson())
            manifest.getJSONObject("jpeg").put("exifCaptureTime", jpeg.exifCaptureTime)
            manifest.getJSONObject("dng").put("exifCaptureTime",
                captureTime(ExifInterface(dngFile.absolutePath), dng = true))
        }
        writeManifest(directory, manifest)
        return RetainedPair(id, dngFile.length(), directory)
    }

    private fun writeManifest(directory: File, manifest: JSONObject) {
        val temporary = File(directory, "manifest.tmp")
        temporary.writeText(manifest.toString(2) + "\n")
        check(temporary.renameTo(File(directory, "manifest.json")))
    }

    private fun artifact(file: File, width: Int, height: Int, timestamp: Long, orientation: Int): JSONObject {
        val digest = MessageDigest.getInstance("SHA-256")
        file.inputStream().buffered().use { input ->
            val buffer = ByteArray(64 * 1024)
            while (true) {
                val count = input.read(buffer)
                if (count < 0) break
                digest.update(buffer, 0, count)
            }
        }
        return JSONObject().put("filename", file.name).put("width", width).put("height", height)
            .put("timestampNs", timestamp).put("orientation", orientation).put("bytes", file.length())
            .put("sha256", digest.digest().joinToString("") { "%02x".format(it) })
    }

    private fun parseJpeg(image: Image, retainBytes: Boolean): Jpeg {
        val buffer = image.planes.single().buffer
        val bytes = ByteArray(buffer.remaining()).also(buffer::get)
        val exif = ExifInterface(bytes.inputStream())
        val focal = exif.getAttributeDouble(ExifInterface.TAG_FOCAL_LENGTH, -1.0)
        val orientation = exif.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL)
            .takeIf { it in 1..8 } ?: ExifInterface.ORIENTATION_NORMAL
        val iso = exif.getAttributeInt(ExifInterface.TAG_ISO_SPEED_RATINGS, 0).takeIf { it > 0 }
        val exposure = exif.getAttributeDouble(ExifInterface.TAG_EXPOSURE_TIME, 0.0).takeIf { it > 0.0 }
        return Jpeg(image.timestamp, image.width, image.height, focal, orientation, iso, exposure,
            bytes.takeIf { retainBytes }, captureTime(exif))
    }

    // EXIF records wall-clock time. Pairing uses the monotonic sensor timestamp.
    private fun captureTime(exif: ExifInterface, dng: Boolean = false) = JSONObject()
        .put("dateTimeOriginal", (exif.getAttribute(ExifInterface.TAG_DATETIME_ORIGINAL)
            ?: exif.getAttribute(ExifInterface.TAG_DATETIME).takeIf { dng }).json())
        .put("subSecTimeOriginal", exif.getAttribute(ExifInterface.TAG_SUBSEC_TIME_ORIGINAL).json())
        .put("offsetTimeOriginal", exif.getAttribute(ExifInterface.TAG_OFFSET_TIME_ORIGINAL).json())

    private data class Jpeg(val timestamp: Long, val width: Int, val height: Int, val focalMm: Double,
                            val orientation: Int, val iso: Int?, val exposureSeconds: Double?, val bytes: ByteArray?,
                            val exifCaptureTime: JSONObject)


    private class ByteCount : OutputStream() {
        var bytes = 0L
            private set
        override fun write(b: Int) { bytes++ }
        override fun write(b: ByteArray, off: Int, len: Int) { bytes += len }
    }
}
