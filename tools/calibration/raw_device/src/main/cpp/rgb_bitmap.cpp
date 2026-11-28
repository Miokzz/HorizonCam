#include <android/bitmap.h>
#include <jni.h>
#include <cstdint>

// Laboratory RGB888 is packed, from the first byte of the direct buffer.
// Respect the Bitmap's row stride, including any platform padding.
extern "C" JNIEXPORT jboolean JNICALL
Java_com_miokzz_rawbench_RawJpegProbe_copyToBitmap(JNIEnv* env, jclass, jobject source, jobject bitmap) {
    AndroidBitmapInfo info{};
    if (AndroidBitmap_getInfo(env, bitmap, &info) != ANDROID_BITMAP_RESULT_SUCCESS ||
        info.format != ANDROID_BITMAP_FORMAT_RGBA_8888 || info.width == 0 || info.height == 0 ||
        info.stride < uint64_t(info.width) * 4) return JNI_FALSE;
    const auto* rgb = static_cast<const uint8_t*>(env->GetDirectBufferAddress(source));
    const jlong size = env->GetDirectBufferCapacity(source);
    if (!rgb || size < 0 || uint64_t(size) / 3 / info.width < info.height) return JNI_FALSE;
    void* pixels = nullptr;
    if (AndroidBitmap_lockPixels(env, bitmap, &pixels) != ANDROID_BITMAP_RESULT_SUCCESS) return JNI_FALSE;
    for (uint32_t y = 0; y < info.height; ++y) {
        auto* row = static_cast<uint8_t*>(pixels) + size_t(y) * info.stride;
        for (uint32_t x = 0; x < info.width; ++x) {
            *row++ = *rgb++;
            *row++ = *rgb++;
            *row++ = *rgb++;
            *row++ = 255;
        }
    }
    return AndroidBitmap_unlockPixels(env, bitmap) == ANDROID_BITMAP_RESULT_SUCCESS;
}
