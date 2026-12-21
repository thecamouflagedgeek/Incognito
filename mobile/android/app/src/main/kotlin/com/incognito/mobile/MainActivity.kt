package com.incognito.mobile

import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.pdf.PdfRenderer
import android.os.ParcelFileDescriptor
import com.google.mlkit.vision.common.InputImage
import com.google.mlkit.vision.text.TextRecognition
import com.google.mlkit.vision.text.latin.TextRecognizerOptions
import com.google.android.gms.tasks.Tasks
import io.flutter.embedding.android.FlutterFragmentActivity
import io.flutter.embedding.engine.FlutterEngine
import io.flutter.plugin.common.MethodChannel
import java.io.File
import java.util.concurrent.Executors
import java.util.concurrent.TimeUnit

class MainActivity : FlutterFragmentActivity() {
    private val worker = Executors.newSingleThreadExecutor()

    override fun configureFlutterEngine(engine: FlutterEngine) {
        super.configureFlutterEngine(engine)
        MethodChannel(engine.dartExecutor.binaryMessenger, "incognito/privacy").setMethodCallHandler { call, result ->
            if (call.method != "ocr") {
                result.notImplemented()
                return@setMethodCallHandler
            }
            val path = call.argument<String>("path")
            val pdf = call.argument<Boolean>("pdf") == true
            worker.execute {
                val text = try {
                    readText(File(requireNotNull(path)), pdf)
                } catch (_: Exception) {
                    null
                }
                runOnUiThread { result.success(text) }
            }
        }
    }

    private fun readText(file: File, pdf: Boolean): String {
        require(file.length() in 1..20L * 1024 * 1024)
        val reader = TextRecognition.getClient(TextRecognizerOptions.DEFAULT_OPTIONS)
        fun recognize(bitmap: Bitmap): String = try {
            Tasks.await(reader.process(InputImage.fromBitmap(bitmap, 0)), 15, TimeUnit.SECONDS)
                .text.take(32000)
        } finally {
            bitmap.recycle()
        }
        try {
            if (!pdf) {
                val options = BitmapFactory.Options().apply { inJustDecodeBounds = true }
                file.inputStream().use { BitmapFactory.decodeStream(it, null, options) }
                require(options.outWidth > 0 && options.outHeight > 0)
                while (maxOf(options.outWidth, options.outHeight) / options.inSampleSize > 2048) {
                    options.inSampleSize *= 2
                }
                options.inJustDecodeBounds = false
                return recognize(file.inputStream().use { requireNotNull(BitmapFactory.decodeStream(it, null, options)) })
            }
            ParcelFileDescriptor.open(file, ParcelFileDescriptor.MODE_READ_ONLY).use { fd ->
                PdfRenderer(fd).use { doc ->
                    require(doc.pageCount > 0)
                    return (0 until minOf(3, doc.pageCount)).joinToString("\n") { i ->
                        doc.openPage(i).use { page ->
                            val scale = 1600.0 / maxOf(page.width, page.height)
                            val bitmap = Bitmap.createBitmap(maxOf(1, (page.width * scale).toInt()),
                                maxOf(1, (page.height * scale).toInt()), Bitmap.Config.ARGB_8888)
                            bitmap.eraseColor(android.graphics.Color.WHITE)
                            page.render(bitmap, null, null, PdfRenderer.Page.RENDER_MODE_FOR_DISPLAY)
                            recognize(bitmap)
                        }
                    }
                }
            }
        } finally {
            reader.close()
        }
    }

    override fun onDestroy() {
        worker.shutdown()
        super.onDestroy()
    }
}
