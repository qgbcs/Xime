package com.qgb.qrscan;

import android.content.Context;
import android.graphics.Bitmap;
import android.graphics.ImageFormat;
import android.graphics.Rect;
import android.graphics.YuvImage;
import android.hardware.camera2.CameraCaptureSession;
import android.hardware.camera2.CameraCharacteristics;
import android.hardware.camera2.CameraDevice;
import android.hardware.camera2.CameraManager;
import android.hardware.camera2.CaptureRequest;
import android.hardware.camera2.params.MeteringRectangle;
import android.hardware.camera2.params.StreamConfigurationMap;
import android.media.Image;
import android.media.ImageReader;
import android.os.Handler;
import android.os.HandlerThread;
import android.os.SystemClock;
import android.util.Range;
import android.util.Size;
import android.view.Surface;

import com.google.zxing.BarcodeFormat;
import com.google.zxing.BinaryBitmap;
import com.google.zxing.DecodeHintType;
import com.google.zxing.LuminanceSource;
import com.google.zxing.PlanarYUVLuminanceSource;
import com.google.zxing.RGBLuminanceSource;
import com.google.zxing.Result;
import com.google.zxing.common.GlobalHistogramBinarizer;
import com.google.zxing.common.HybridBinarizer;
import com.google.zxing.qrcode.QRCodeReader;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.nio.ByteBuffer;
import java.text.SimpleDateFormat;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Date;
import java.util.EnumMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/**
 * 二维码扫描引擎（Camera2 + ZXing），只暴露 String/int/Object 的静态方法，
 * 便于 Python 通过 DexClassLoader + 反射调用；所有耗时都在这里计时。
 */
public final class QrBridge {

    private static final String VERSION = "qrscan/11";
    private static final Object LOCK = new Object();
    private static final Object EV_LOCK = new Object();
    private static final Object RETAIN_LOCK = new Object();

    private static final JSONArray EVENTS = new JSONArray();
    private static final int MAX_EVENTS = 120;
    /** 事件总序号（单调递增）：多个读者各按自己的 since 取，互不抢。 */
    private static long evAdded = 0;
    private static final long[] RECENT = new long[30];
    private static int recentIdx = 0;
    private static int recentCount = 0;

    private static Context app;
    private static CameraManager manager;
    private static CameraDevice device;
    private static CameraCaptureSession session;
    private static ImageReader reader;
    private static HandlerThread thread;
    private static Handler handler;
    private static Surface previewSurface;
    private static CaptureRequest.Builder requestBuilder;

    private static String cameraIdStr = "";
    private static int sensorOrientation = 0;
    private static boolean torchSupported = false;
    private static volatile boolean torchOn = false;

    private static volatile String state = "idle";
    private static volatile String lastError = "";

    private static long tStart = 0;
    private static long tOpened = 0;
    private static long tSession = 0;
    private static long tFirstFrame = 0;

    private static int imgW = 0;
    private static int imgH = 0;
    private static int frames = 0;
    private static int decodedFrames = 0;
    private static int failStreak = 0;

    private static long lastCopyUs = 0;
    private static long lastDecodeUs = 0;
    private static long lastTotalUs = 0;
    private static long sumDecodeUs = 0;
    private static long minDecodeUs = 0;
    private static long maxDecodeUs = 0;
    private static int nDecode = 0;
    private static long lastRoiPixels = 0;

    private static volatile String resultText = null;
    private static String resultFormat = "";
    private static long resultAtMs = 0;
    private static long resultFrame = 0;
    private static long resultCopyUs = 0;
    private static long resultDecodeUs = 0;
    private static long resultTotalUs = 0;
    private static String resultRoi = "";
    private static int resultCount = 0;
    private static int roiPercent = 75;
    /** ROI 裁剪 + 放大档位 {百分比, 放大倍数}：小码单像素信息不足时按帧轮换试。 */
    private static final int[][] ROI_UPSCALE = {{50, 2}, {35, 3}, {25, 4}};
    private static int lastUpscaleFactor = 0;
    /** 本次会话期望/实际分析尺寸（reqW/reqH 为 0 时用默认 1920x1080）。 */
    private static int reqWUsed = 0;
    private static int reqHUsed = 0;
    // 吞吐与内存埋点（分辨率变化时用来看代价）
    private static long copyBytesTotal = 0;
    private static long spanFirstMs = 0;
    private static int spanFrames = 0;
    private static double engineFps = 0;
    // 微距：机型没有 MACRO 档时退化为固定近距焦距（屈光度最大 = 最近对焦点）
    private static boolean macroSupported = false;
    private static boolean macroFallback = false;
    private static double minFocusDistance = 0;
    /** 1080p 会话配不上就降级回 720p 一次，不把扫码卡死在 error。 */
    private static boolean sizeDegraded = false;

    private static byte[] lum = new byte[0];
    private static int lastRowStride = 0;
    private static int lastPixelStride = 0;
    private static int lastSharpness = 0;

    // ---- 原生解码（libqrjni.so，Python 侧 ctypes 取用） ----
    private static volatile int nativeFrame = 0;
    private static volatile int nativeWidth = 0;
    private static volatile int nativeHeight = 0;
    private static volatile int nativeStride = 0;

    // ---- 相机参数（半透明面板可控） ----
    private static Rect activeArray = null;
    private static float maxZoomRatio = 1f;
    private static int zoomPercent = 100;
    // 裁剪窗口中心（阵列归一化 0..1）：捏合时把手指下的点在变焦过程中钉住
    private static double cropCx = 0.5;
    private static double cropCy = 0.5;
    // 最近一次变焦/平移时刻（ms）：这段时间内跳过解码，把相机线程让给预览（捏合才跟手）
    private static volatile long lastZoomAt = 0;
    private static int evComp = 0;
    private static Range<Integer> evRange = null;
    private static int afMode = CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE;
    private static String afModeName = "连续";
    private static boolean aggressive = true;
    private static long lastApplyMs = 0;
    private static String strategyName = "";
    private static int[] afRegionsSet = null;

    // ---- 帧保留（命中/调试）：落盘位置、命名、元数据全部由 Python 决定 ----
    private static volatile boolean retainHit = true;
    private static byte[] retainLuma = null;
    private static int retainW = 0;
    private static int retainH = 0;
    private static int retainRs = 0;
    private static long retainAt = 0;
    private static String lastTrace = "";
    private static final Object DUMP_LOCK = new Object();
    private static volatile boolean dumpRequest = false;
    private static volatile boolean dumpReady = false;
    private static byte[] dumpLuma = new byte[0];
    private static int dumpW = 0;
    private static int dumpH = 0;
    private static int dumpStride = 0;
    private static String dumpState = "";

    private static final QRCodeReader READER = new QRCodeReader();
    private static final Map<DecodeHintType, Object> HINTS = new EnumMap<DecodeHintType, Object>(DecodeHintType.class);
    private static final Map<DecodeHintType, Object> HINTS_HARD = new EnumMap<DecodeHintType, Object>(DecodeHintType.class);

    static {
        HINTS.put(DecodeHintType.POSSIBLE_FORMATS, new ArrayList<BarcodeFormat>(Arrays.asList(BarcodeFormat.QR_CODE)));
        HINTS.put(DecodeHintType.CHARACTER_SET, "UTF-8");
        HINTS.put(DecodeHintType.TRY_HARDER, Boolean.FALSE);
        HINTS_HARD.putAll(HINTS);
        HINTS_HARD.put(DecodeHintType.TRY_HARDER, Boolean.TRUE);
        try {
            HINTS.put(DecodeHintType.ALSO_INVERTED, Boolean.TRUE);
            HINTS_HARD.put(DecodeHintType.ALSO_INVERTED, Boolean.TRUE);
        } catch (Throwable ignored) {
        }
    }

    private QrBridge() {
    }

    // ------------------------------------------------------------------ 工具

    private static long nowMs() {
        return SystemClock.elapsedRealtime();
    }

    private static long nowUs() {
        return SystemClock.elapsedRealtimeNanos() / 1000L;
    }

    private static void log(String message) {
        String line = String.format("[%6d ms] %s", (tStart == 0 ? 0 : nowMs() - tStart), message);
        synchronized (EV_LOCK) {
            EVENTS.put(line);
            evAdded++;
            int over = EVENTS.length() - MAX_EVENTS;
            for (int i = 0; i < over; i++) {
                EVENTS.remove(0);
            }
        }
    }

    private static void setState(String value) {
        state = value;
        log("state=" + value);
    }

    private static void fail(String where, Throwable error) {
        String detail = where + " 失败: " + error.getClass().getSimpleName() + ": " + error.getMessage();
        lastError = detail;
        setState("error");
        log(detail);
    }

    private static double us2ms(long us) {
        return Math.round(us / 10.0) / 100.0;
    }

    private static String traceItem(String name, long us, boolean hit) {
        return name + "=" + us2ms(us) + "ms" + (hit ? "命中" : "空") + "; ";
    }

    // ------------------------------------------------------------------ 对外 API

    public static String buildTag() {
        return VERSION;
    }

    /** 相机能力：机型、相机 id、传感器方向、YUV/预览尺寸、对焦与闪光灯支持。 */
    public static String caps(Object context) {
        JSONObject out = new JSONObject();
        try {
            Context ctx = (Context) context;
            CameraManager cm = (CameraManager) ctx.getSystemService(Context.CAMERA_SERVICE);
            JSONArray rows = new JSONArray();
            for (String id : cm.getCameraIdList()) {
                CameraCharacteristics cc = cm.getCameraCharacteristics(id);
                Integer facing = cc.get(CameraCharacteristics.LENS_FACING);
                JSONObject row = new JSONObject();
                row.put("id", id);
                row.put("facing", facing == null ? -1 : facing.intValue());
                row.put("lens", facing == null ? "?" : (facing == CameraCharacteristics.LENS_FACING_BACK ? "back"
                        : (facing == CameraCharacteristics.LENS_FACING_FRONT ? "front" : "external")));
                StreamConfigurationMap map = cc.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
                JSONArray sizes = new JSONArray();
                if (map != null) {
                    Size[] list = map.getOutputSizes(ImageFormat.YUV_420_888);
                    if (list != null) {
                        for (Size s : list) {
                            sizes.put(s.getWidth() + "x" + s.getHeight());
                        }
                    }
                }
                row.put("yuv_sizes", sizes);
                Integer orient = cc.get(CameraCharacteristics.SENSOR_ORIENTATION);
                row.put("sensor_orientation", orient == null ? 0 : orient.intValue());
                Boolean flash = cc.get(CameraCharacteristics.FLASH_INFO_AVAILABLE);
                row.put("torch", flash != null && flash.booleanValue());
                JSONArray afModes = new JSONArray();
                int[] af = cc.get(CameraCharacteristics.CONTROL_AF_AVAILABLE_MODES);
                if (af != null) {
                    for (int mode : af) {
                        afModes.put(mode);
                    }
                }
                row.put("af_modes", afModes);
                rows.put(row);
            }
            out.put("ok", true);
            out.put("version", VERSION);
            out.put("cameras", rows);
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    private static void mainFail(JSONObject out, Throwable error) {
        try {
            out.put("ok", false);
            out.put("error", error.getClass().getSimpleName() + ": " + error.getMessage());
        } catch (Throwable ignored) {
        }
        lastError = error.getClass().getSimpleName() + ": " + error.getMessage();
        log("api 失败: " + lastError);
    }

    /**
     * 启动扫描。surface 可为 null（无预览），reqW/reqH 是期望的分析尺寸（0 表示默认 1920x1080）。
     */
    public static String start(Object context, Object surface, int reqW, int reqH) {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                stopInner();
                app = (Context) context;
                manager = (CameraManager) app.getSystemService(Context.CAMERA_SERVICE);
                tStart = nowMs();
                tOpened = 0;
                tSession = 0;
                tFirstFrame = 0;
                frames = 0;
                decodedFrames = 0;
                failStreak = 0;
                copyBytesTotal = 0;
                spanFirstMs = 0;
                spanFrames = 0;
                engineFps = 0;
                lastUpscaleFactor = 0;
                macroFallback = false;
                nDecode = 0;
                sumDecodeUs = 0;
                minDecodeUs = 0;
                maxDecodeUs = 0;
                lastCopyUs = 0;
                lastDecodeUs = 0;
                lastTotalUs = 0;
                recentIdx = 0;
                recentCount = 0;
                resultText = null;
                resultFormat = "";
                resultAtMs = 0;
                resultFrame = 0;
                resultCopyUs = 0;
                resultDecodeUs = 0;
                resultTotalUs = 0;
                resultRoi = "";
                resultCount = 0;
                lastError = "";
                torchOn = false;
                synchronized (EV_LOCK) {
                    while (EVENTS.length() > 0) {
                        EVENTS.remove(0);
                    }
                }
                log("启动 " + VERSION);

                thread = new HandlerThread("qgb-qr");
                thread.start();
                handler = new Handler(thread.getLooper());

                String picked = pickCamera();
                if (picked == null) {
                    throw new IllegalStateException("没有可用相机");
                }
                cameraIdStr = picked;
                CameraCharacteristics cc = manager.getCameraCharacteristics(picked);
                Integer orient = cc.get(CameraCharacteristics.SENSOR_ORIENTATION);
                sensorOrientation = orient == null ? 0 : orient.intValue();
                Boolean flash = cc.get(CameraCharacteristics.FLASH_INFO_AVAILABLE);
                torchSupported = flash != null && flash.booleanValue();
                StreamConfigurationMap map = cc.get(CameraCharacteristics.SCALER_STREAM_CONFIGURATION_MAP);
                Float minFocus = cc.get(CameraCharacteristics.LENS_INFO_MINIMUM_FOCUS_DISTANCE);
                minFocusDistance = minFocus == null ? 0 : minFocus.doubleValue();
                macroSupported = false;
                int[] afAvail = cc.get(CameraCharacteristics.CONTROL_AF_AVAILABLE_MODES);
                if (afAvail != null) {
                    for (int i = 0; i < afAvail.length; i++) {
                        if (afAvail[i] == CaptureRequest.CONTROL_AF_MODE_MACRO) {
                            macroSupported = true;
                        }
                    }
                }
                reqWUsed = reqW > 0 ? reqW : 1920;
                reqHUsed = reqH > 0 ? reqH : 1080;
                if (reqW >= 1920) {
                    sizeDegraded = false;
                }
                Size target = pickYuvSize(map, reqW, reqH);
                if (target == null) {
                    throw new IllegalStateException("相机不支持 YUV_420_888 输出");
                }
                imgW = target.getWidth();
                imgH = target.getHeight();
                previewSurface = (Surface) surface;
                activeArray = cc.get(CameraCharacteristics.SENSOR_INFO_ACTIVE_ARRAY_SIZE);
                Float maxZoom = cc.get(CameraCharacteristics.SCALER_AVAILABLE_MAX_DIGITAL_ZOOM);
                maxZoomRatio = maxZoom == null ? 1f : maxZoom.floatValue();
                evRange = cc.get(CameraCharacteristics.CONTROL_AE_COMPENSATION_RANGE);
                zoomPercent = 100;
                evComp = 0;
                aggressive = true;
                afMode = CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE;
                afModeName = "连续";
                afRegionsSet = null;
                strategyName = "";
                log("相机 " + picked + " 尺寸 " + imgW + "x" + imgH + "（期望 " + reqWUsed + "x" + reqHUsed
                        + "）方向 " + sensorOrientation + " 预览=" + (previewSurface != null));
                log("能力 变焦=" + String.format("%.1f", maxZoomRatio) + "x 曝光="
                        + (evRange == null ? "?" : evRange.toString()) + " 阵列="
                        + (activeArray == null ? "?" : activeArray.width() + "x" + activeArray.height())
                        + " 微距=" + (macroSupported ? "原生" : (minFocusDistance > 0 ? "近距固定" : "不支持")));

                reader = ImageReader.newInstance(imgW, imgH, ImageFormat.YUV_420_888, 2);
                reader.setOnImageAvailableListener(new ImageReader.OnImageAvailableListener() {
                    @Override
                    public void onImageAvailable(ImageReader source) {
                        handleImage(source);
                    }
                }, handler);

                setState("opening");
                manager.openCamera(picked, new CameraDevice.StateCallback() {
                    @Override
                    public void onOpened(CameraDevice camera) {
                        device = camera;
                        tOpened = nowMs();
                        if (tStart > 0 && tOpened > 0) {
                            log("相机已打开 +" + (tOpened - tStart) + " ms");
                        }
                        setState("opened");
                        try {
                            createSession();
                        } catch (Throwable error) {
                            fail("createSession", error);
                        }
                    }

                    @Override
                    public void onDisconnected(CameraDevice camera) {
                        log("相机断开");
                        try {
                            camera.close();
                        } catch (Throwable ignored) {
                        }
                        device = null;
                        setState("disconnected");
                    }

                    @Override
                    public void onError(CameraDevice camera, int code) {
                        log("相机错误 code=" + code);
                        try {
                            camera.close();
                        } catch (Throwable ignored) {
                        }
                        device = null;
                        lastError = "camera_error_" + code;
                        setState("error");
                    }
                }, handler);

                out.put("ok", true);
                out.put("camera", cameraIdStr);
                out.put("size", imgW + "x" + imgH);
                out.put("sensor_orientation", sensorOrientation);
                out.put("torch", torchSupported);
                out.put("preview", previewSurface != null);
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /** 预览面后到（SurfaceView 回调）时补挂预览，重建一次会话。 */
    public static String attachPreview(Object surface) {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                previewSurface = (Surface) surface;
                log("挂载预览面 " + (previewSurface != null));
                if (device != null) {
                    createSession();
                }
                out.put("ok", true);
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    private static void createSession() throws Exception {
        if (device == null || reader == null) {
            return;
        }
        List<Surface> targets = new ArrayList<Surface>();
        if (previewSurface != null) {
            targets.add(previewSurface);
        }
        targets.add(reader.getSurface());
        final long begin = nowMs();
        setState("configuring");
        device.createCaptureSession(targets, new CameraCaptureSession.StateCallback() {
            @Override
            public void onConfigured(CameraCaptureSession value) {
                session = value;
                tSession = nowMs();
                log("会话就绪 +" + (tSession - tStart) + " ms, 建会话耗时 " + (tSession - begin) + " ms");
                try {
                    requestBuilder = device.createCaptureRequest(CameraDevice.TEMPLATE_PREVIEW);
                    if (previewSurface != null) {
                        requestBuilder.addTarget(previewSurface);
                    }
                    requestBuilder.addTarget(reader.getSurface());
                    applyRequest(false);
                    value.setRepeatingRequest(requestBuilder.build(), null, handler);
                    setState("streaming");
                } catch (Throwable error) {
                    fail("setRepeatingRequest", error);
                }
            }

            @Override
            public void onConfigureFailed(CameraCaptureSession value) {
                lastError = "configure_failed";
                log("会话配置失败（尺寸 " + imgW + "x" + imgH + " 可能不被支持）");
                if (!sizeDegraded && imgW * imgH > 1280 * 720) {
                    sizeDegraded = true;
                    log("会话配置降级重试 1280x720");
                    setState("degrading");
                    try {
                        start(app, previewSurface, 1280, 720);
                    } catch (Throwable error) {
                        fail("降级重试", error);
                    }
                    return;
                }
                setState("error");
            }
        }, handler);
    }

    // ------------------------------------------------------------------ 参数应用

    /** 把当前参数（对焦模式 / 曝光补偿 / 变焦 / 手电筒 / 测光区域）写进请求并可选立即生效。 */
    private static void applyRequest(boolean repeat) {
        if (requestBuilder == null) {
            return;
        }
        long t0 = nowUs();
        requestBuilder.set(CaptureRequest.CONTROL_MODE, CaptureRequest.CONTROL_MODE_AUTO);
        requestBuilder.set(CaptureRequest.CONTROL_AF_MODE, afMode);
        requestBuilder.set(CaptureRequest.CONTROL_AF_TRIGGER, CaptureRequest.CONTROL_AF_TRIGGER_IDLE);
        if (macroFallback) {
            // AF 关掉后必须自己给焦距，否则镜头停在无限远，20cm 的码永远是糊的
            try {
                requestBuilder.set(CaptureRequest.LENS_FOCUS_DISTANCE, (float) minFocusDistance);
            } catch (Throwable ignored) {
            }
        }
        requestBuilder.set(CaptureRequest.CONTROL_AE_MODE, CaptureRequest.CONTROL_AE_MODE_ON);
        if (evRange != null) {
            int value = Math.max(evRange.getLower(), Math.min(evRange.getUpper(), evComp));
            requestBuilder.set(CaptureRequest.CONTROL_AE_EXPOSURE_COMPENSATION, value);
        }
        requestBuilder.set(CaptureRequest.FLASH_MODE,
                torchOn ? CaptureRequest.FLASH_MODE_TORCH : CaptureRequest.FLASH_MODE_OFF);
        // 变焦：优先用裁剪区域（可按捏合中心偏移），没有阵列信息时才退回 ZOOM_RATIO
        float ratio = Math.max(1f, Math.min(maxZoomRatio, zoomPercent / 100f));
        if (activeArray != null) {
            if (ratio <= 1.001f) {
                cropCx = 0.5;
                cropCy = 0.5;
                requestBuilder.set(CaptureRequest.SCALER_CROP_REGION, activeArray);
            } else {
                int cw = (int) (activeArray.width() / ratio);
                int ch = (int) (activeArray.height() / ratio);
                double halfX = 0.5 * (cw / (double) activeArray.width());
                double halfY = 0.5 * (ch / (double) activeArray.height());
                double cx = Math.max(halfX, Math.min(1.0 - halfX, cropCx));
                double cy = Math.max(halfY, Math.min(1.0 - halfY, cropCy));
                cropCx = cx;
                cropCy = cy;
                int centerX = activeArray.left + (int) Math.round(cx * activeArray.width());
                int centerY = activeArray.top + (int) Math.round(cy * activeArray.height());
                int left = Math.max(activeArray.left,
                        Math.min(activeArray.right - cw, centerX - cw / 2));
                int top = Math.max(activeArray.top,
                        Math.min(activeArray.bottom - ch, centerY - ch / 2));
                requestBuilder.set(CaptureRequest.SCALER_CROP_REGION,
                        new Rect(left, top, left + cw, top + ch));
            }
        } else {
            try {
                requestBuilder.set(CaptureRequest.CONTROL_ZOOM_RATIO, ratio);
            } catch (Throwable ignored) {
            }
        }
        if (afRegionsSet == null) {
            requestBuilder.set(CaptureRequest.CONTROL_AF_REGIONS, null);
            requestBuilder.set(CaptureRequest.CONTROL_AE_REGIONS, null);
        } else if (activeArray != null) {
            int side = Math.min(activeArray.width(), activeArray.height()) / 6;
            int cx = Math.max(activeArray.left + side / 2, Math.min(activeArray.right - side / 2, afRegionsSet[0]));
            int cy = Math.max(activeArray.top + side / 2, Math.min(activeArray.bottom - side / 2, afRegionsSet[1]));
            MeteringRectangle rect = new MeteringRectangle(cx - side / 2, cy - side / 2, side, side,
                    MeteringRectangle.METERING_WEIGHT_MAX);
            requestBuilder.set(CaptureRequest.CONTROL_AF_REGIONS, new MeteringRectangle[]{rect});
            requestBuilder.set(CaptureRequest.CONTROL_AE_REGIONS, new MeteringRectangle[]{rect});
        }
        if (repeat && session != null) {
            try {
                session.setRepeatingRequest(requestBuilder.build(), null, handler);
            } catch (Throwable error) {
                log("参数生效失败: " + error.getClass().getSimpleName());
            }
        }
        lastApplyMs = (nowUs() - t0) / 1000L;
    }

    /** 变焦：percent=100 为 1x。 */
    public static String setZoom(int percent) {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                int maxPercent = (int) Math.floor(maxZoomRatio * 100f);
                zoomPercent = Math.max(100, Math.min(Math.max(100, maxPercent), percent));
                float ratio = Math.max(1f, Math.min(maxZoomRatio, zoomPercent / 100f));
                lastZoomAt = nowMs();
                applyRequest(true);
                out.put("ok", true);
                out.put("zoom_percent", zoomPercent);
                out.put("zoom", Math.round(ratio * 10) / 10.0);
                out.put("max_percent", maxPercent);
                out.put("apply_ms", us2ms(lastApplyMs));
                log("变焦 " + out.get("zoom") + "x 生效 " + us2ms(lastApplyMs) + " ms");
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /** 曝光补偿，单位 0.1EV（ev=5 表示 +0.5EV）。 */
    public static String setExposure(int ev10) {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                int lo = evRange == null ? -20 : evRange.getLower();
                int hi = evRange == null ? 20 : evRange.getUpper();
                evComp = Math.max(lo, Math.min(hi, ev10));
                applyRequest(true);
                out.put("ok", true);
                out.put("ev", evComp);
                out.put("min", lo);
                out.put("max", hi);
                out.put("apply_ms", us2ms(lastApplyMs));
                log("曝光补偿 " + (evComp / 10.0) + "EV 范围[" + (lo / 10.0) + "," + (hi / 10.0) + "]");
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /** 对焦模式：0 连续、1 微距、2 锁定。没有 MACRO 档的机型用固定近距焦距代替。 */
    public static String setFocusMode(int mode) {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                macroFallback = false;
                if (mode == 1) {
                    if (macroSupported) {
                        afMode = CaptureRequest.CONTROL_AF_MODE_MACRO;
                        afModeName = "微距";
                    } else if (minFocusDistance > 0) {
                        // MACRO 档不存在：关掉自动对焦，把镜头手动推到最近对焦点
                        // （LENS_FOCUS_DISTANCE 单位是屈光度，最小值 0=无限远，最大值=最近）
                        afMode = CaptureRequest.CONTROL_AF_MODE_OFF;
                        afModeName = "微距/近距";
                        macroFallback = true;
                    } else {
                        afMode = CaptureRequest.CONTROL_AF_MODE_MACRO;
                        afModeName = "微距";
                    }
                } else if (mode == 2) {
                    afMode = CaptureRequest.CONTROL_AF_MODE_OFF;
                    afModeName = "锁定";
                } else {
                    afMode = CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE;
                    afModeName = "连续";
                }
                applyRequest(true);
                out.put("ok", true);
                out.put("mode", mode);
                out.put("name", afModeName);
                out.put("macro_supported", macroSupported);
                out.put("focus_distance", macroFallback ? minFocusDistance : 0);
                log("对焦 " + afModeName + " 生效 " + us2ms(lastApplyMs) + " ms"
                        + (macroFallback ? "（近距固定焦距 " + minFocusDistance + " D）" : ""));
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /** 硬解模式：多二值化 + 反色 + 2x 放大 + TRY_HARDER。 */
    public static String setAggressive(int on) {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                aggressive = on != 0;
                out.put("ok", true);
                out.put("aggressive", aggressive);
                log("硬解模式 " + (aggressive ? "开" : "关"));
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /**
     * 点击对焦：viewX/viewY 是预览控件内的像素坐标，viewW/viewH 是控件尺寸。
     * 换算到传感器坐标系（含旋转与当前变焦裁剪），设置 AF/AE 测光区域并触发一次对焦。
     */
    /** 显示坐标 → 传感器阵列归一化坐标（未变焦语义，0..1）。 */
    private static double[] arrayNorm(int viewX, int viewY, int viewW, int viewH) {
        double nx = Math.max(0.0, Math.min(1.0, viewX / (double) viewW));
        double ny = Math.max(0.0, Math.min(1.0, viewY / (double) viewH));
        // 1) 显示坐标 → 传感器归一化坐标（传感器图像按 sensorOrientation 旋转后显示）
        double sx;
        double sy;
        if (sensorOrientation == 90) {
            sx = 1.0 - ny;
            sy = nx;
        } else if (sensorOrientation == 180) {
            sx = 1.0 - nx;
            sy = 1.0 - ny;
        } else if (sensorOrientation == 270) {
            sx = ny;
            sy = 1.0 - nx;
        } else {
            sx = nx;
            sy = ny;
        }
        // 2) 分析流长宽比与传感器阵列不同：流是阵列的居中裁剪窗口
        if (imgW > 0 && imgH > 0 && activeArray != null
                && activeArray.width() > 0 && activeArray.height() > 0) {
            double streamAspect = (double) imgW / imgH;
            double arrayAspect = (double) activeArray.width() / activeArray.height();
            if (streamAspect > arrayAspect) {
                double cover = arrayAspect / streamAspect;
                sy = 0.5 + (sy - 0.5) * cover;
            } else if (streamAspect < arrayAspect) {
                double cover = streamAspect / arrayAspect;
                sx = 0.5 + (sx - 0.5) * cover;
            }
        }
        return new double[]{sx, sy};
    }

    /**
     * 变焦并把显示坐标 (viewX,viewY) 处的画面钉在手指下（原生相机手感）。
     * 每走一步都用当前裁剪中心重算，手指不动画面就不会漂。
     */
    public static String setZoomAt(int percent, int viewX, int viewY, int viewW, int viewH) {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                if (activeArray == null || viewW <= 0 || viewH <= 0) {
                    out.put("ok", false);
                    out.put("error", "no_camera");
                    return out.toString();
                }
                long t0 = nowUs();
                int maxPercent = (int) Math.floor(maxZoomRatio * 100f);
                double z0 = Math.max(1.0, Math.min(maxZoomRatio, zoomPercent / 100.0));
                int next = Math.max(100, Math.min(Math.max(100, maxPercent), percent));
                double z1 = Math.max(1.0, Math.min(maxZoomRatio, next / 100.0));
                double[] s = arrayNorm(viewX, viewY, viewW, viewH);
                // 手指下的阵列点（用旧中心/旧倍率反算）
                double px = cropCx + (s[0] - 0.5) / z0;
                double py = cropCy + (s[1] - 0.5) / z0;
                // 新倍率下让该点仍在同一位置：c' = p - (p - c) * z0/z1
                double k = z0 / z1;
                double cx = px - (px - cropCx) * k;
                double cy = py - (py - cropCy) * k;
                double halfX = 0.5 / z1;
                double halfY = 0.5 / z1;
                cropCx = Math.max(halfX, Math.min(1.0 - halfX, cx));
                cropCy = Math.max(halfY, Math.min(1.0 - halfY, cy));
                zoomPercent = next;
                lastZoomAt = nowMs();
                applyRequest(true);
                out.put("ok", true);
                out.put("zoom_percent", zoomPercent);
                out.put("zoom", Math.round(z1 * 100) / 100.0);
                out.put("crop", Math.round(cropCx * 1000) / 10.0 + "," + Math.round(cropCy * 1000) / 10.0);
                out.put("apply_ms", us2ms(lastApplyMs));
                out.put("cost_ms", us2ms(nowUs() - t0));
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /** 显示坐标的位移 → 阵列归一化位移（含旋转与 cover 缩放，不含倍率）。 */
    private static double[] viewDelta(double dnx, double dny) {
        double dsx;
        double dsy;
        if (sensorOrientation == 90) {
            dsx = -dny;
            dsy = dnx;
        } else if (sensorOrientation == 180) {
            dsx = -dnx;
            dsy = -dny;
        } else if (sensorOrientation == 270) {
            dsx = dny;
            dsy = -dnx;
        } else {
            dsx = dnx;
            dsy = dny;
        }
        if (imgW > 0 && imgH > 0 && activeArray != null
                && activeArray.width() > 0 && activeArray.height() > 0) {
            double streamAspect = (double) imgW / imgH;
            double arrayAspect = (double) activeArray.width() / activeArray.height();
            if (streamAspect > arrayAspect) {
                dsy *= arrayAspect / streamAspect;
            } else if (streamAspect < arrayAspect) {
                dsx *= streamAspect / arrayAspect;
            }
        }
        return new double[]{dsx, dsy};
    }

    /** 单指拖动平移取景（放大后有效）：dx,dy 是手指在显示区上的位移像素。 */
    public static String panBy(int dx, int dy, int viewW, int viewH) {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                if (activeArray == null || viewW <= 0 || viewH <= 0) {
                    out.put("ok", false);
                    out.put("error", "no_camera");
                    return out.toString();
                }
                double zoom = Math.max(1.0, Math.min(maxZoomRatio, zoomPercent / 100.0));
                if (zoom <= 1.001) {
                    out.put("ok", false);
                    out.put("error", "not_zoomed");
                    return out.toString();
                }
                double[] d = viewDelta(dx / (double) viewW, dy / (double) viewH);
                double oldCx = cropCx;
                double oldCy = cropCy;
                cropCx -= d[0] / zoom;
                cropCy -= d[1] / zoom;
                double half = 0.5 / zoom;
                cropCx = Math.max(half, Math.min(1.0 - half, cropCx));
                cropCy = Math.max(half, Math.min(1.0 - half, cropCy));
                boolean moved = Math.abs(cropCx - oldCx) > 1e-6 || Math.abs(cropCy - oldCy) > 1e-6;
                if (moved) {
                    lastZoomAt = nowMs();
                    applyRequest(true);
                }
                out.put("ok", true);
                out.put("moved", moved);
                out.put("zoom", Math.round(zoom * 100) / 100.0);
                out.put("crop", Math.round(cropCx * 1000) / 10.0 + "," + Math.round(cropCy * 1000) / 10.0);
                out.put("apply_ms", us2ms(lastApplyMs));
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    public static String focusAt(int viewX, int viewY, int viewW, int viewH) {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                long t0 = nowUs();
                if (activeArray == null || viewW <= 0 || viewH <= 0) {
                    out.put("ok", false);
                    out.put("error", "no_camera");
                    return out.toString();
                }
                double[] s = arrayNorm(viewX, viewY, viewW, viewH);
                // 3) 数字变焦：可见区域是裁剪窗口，中心可能被捏合偏移
                double zoom = Math.max(1.0, Math.min(maxZoomRatio, zoomPercent / 100.0));
                double sx = cropCx + (s[0] - 0.5) / zoom;
                double sy = cropCy + (s[1] - 0.5) / zoom;
                int px = (int) Math.round(activeArray.left + sx * activeArray.width());
                int py = (int) Math.round(activeArray.top + sy * activeArray.height());
                afRegionsSet = new int[]{px, py};
                if (afMode == CaptureRequest.CONTROL_AF_MODE_OFF && !macroFallback) {
                    afMode = CaptureRequest.CONTROL_AF_MODE_CONTINUOUS_PICTURE;
                    afModeName = "连续";
                }
                applyRequest(true);
                requestAutoFocus();
                long costUs = nowUs() - t0;
                out.put("ok", true);
                out.put("sensor_x", px);
                out.put("sensor_y", py);
                out.put("array", activeArray.width() + "x" + activeArray.height());
                out.put("cost_ms", us2ms(costUs));
                log("点按对焦 (" + viewX + "," + viewY + ")→阵列(" + px + "," + py + ") 映射 "
                        + us2ms(costUs) + " ms");
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /** 把当前帧亮度落盘成灰度 JPEG（供外部核对画面），同时做一次整幅硬解。 */
    public static String snapshot(String path) {
        JSONObject out = new JSONObject();
        try {
            int w;
            int h;
            int rs;
            synchronized (LOCK) {
                w = imgW;
                h = imgH;
                rs = lastRowStride;
            }
            if (w <= 0 || h <= 0 || lum.length < (long) rs * h) {
                out.put("ok", false);
                out.put("error", "no_frame");
                return out.toString();
            }
            long t0 = nowUs();
            byte[] nv21 = new byte[w * h * 3 / 2];
            for (int y = 0; y < h; y++) {
                System.arraycopy(lum, y * rs, nv21, y * w, w);
            }
            Arrays.fill(nv21, w * h, nv21.length, (byte) 128);
            ByteArrayOutputStream bos = new ByteArrayOutputStream(w * h / 4);
            new YuvImage(nv21, ImageFormat.NV21, w, h, null)
                    .compressToJpeg(new Rect(0, 0, w, h), 92, bos);
            byte[] jpeg = bos.toByteArray();
            long t1 = nowUs();
            FileOutputStream fos = new FileOutputStream(path);
            try {
                fos.write(jpeg);
                fos.flush();
            } finally {
                fos.close();
            }
            long t2 = nowUs();
            String decoded = null;
            long decodeMs = 0;
            if (aggressive) {
                long d0 = nowUs();
                Result r = decodeHard(w, h, 0, 0, w, h);
                decodeMs = (nowUs() - d0) / 1000L;
                decoded = r == null ? null : r.getText();
            }
            out.put("ok", true);
            out.put("path", path);
            out.put("bytes", jpeg.length);
            out.put("size", w + "x" + h);
            out.put("jpeg_ms", us2ms(t1 - t0));
            out.put("write_ms", us2ms(t2 - t1));
            out.put("decode_ms", decodeMs);
            if (decoded != null) {
                out.put("text", decoded);
                out.put("length", decoded.length());
            }
            log("抓帧 " + path + " " + jpeg.length + "B 编码 " + us2ms(t1 - t0) + " ms 写盘 "
                    + us2ms(t2 - t1) + " ms" + (decoded == null ? " 硬解未命中" : " 硬解命中"));
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    // ------------------------------------------------------------ 帧保留（存档/调试原语）

    /** 保留一帧原始数据；是否保留、存到哪、叫什么名字都由 Python 决定。 */
    private static void retain(byte[] src, int w, int h, int rs) {
        if (src == null || w <= 0 || h <= 0 || rs < w) {
            return;
        }
        long need = (long) rs * h;
        if (src.length < need) {
            return;
        }
        byte[] copy = new byte[(int) need];
        System.arraycopy(src, 0, copy, 0, copy.length);
        synchronized (RETAIN_LOCK) {
            retainLuma = copy;
            retainW = w;
            retainH = h;
            retainRs = rs;
            retainAt = nowMs();
        }
    }

    /**
     * 通用落盘原语：把保留帧编码成 JPEG（可选附带无填充灰度灰度图）写到指定路径。
     * 只做像素 → 字节，缺目录就建；命名、分类、元数据 JSON 全部在 Python 侧。
     */
    public static String saveRetained(String dirPath, String base, int gray) {
        JSONObject out = new JSONObject();
        try {
            byte[] src;
            int w;
            int h;
            int rs;
            synchronized (RETAIN_LOCK) {
                src = retainLuma;
                w = retainW;
                h = retainH;
                rs = retainRs;
                retainLuma = null;
                retainW = 0;
                retainH = 0;
                retainRs = 0;
            }
            if (src == null || base == null || base.length() == 0) {
                out.put("ok", false);
                out.put("error", src == null ? "no_frame" : "bad_base");
                return out.toString();
            }
            File dir = new File(dirPath);
            if (!dir.isDirectory() && !dir.mkdirs()) {
                out.put("ok", false);
                out.put("error", "mkdir_failed");
                out.put("dir", dirPath);
                return out.toString();
            }
            long t0 = nowUs();
            File jpg = new File(dir, base + ".jpg");
            writeBytes(jpg, lumaToJpeg(src, w, h, rs, 92));
            JSONObject paths = new JSONObject();
            paths.put("jpg", jpg.getAbsolutePath());
            if (gray != 0) {
                File grayFile = new File(dir, base + ".gray");
                writeBytes(grayFile, packedGray(src, w, h, rs));
                paths.put("gray", grayFile.getAbsolutePath());
            }
            out.put("ok", true);
            out.put("width", w);
            out.put("height", h);
            out.put("row_stride", rs);
            out.put("bytes", jpg.length());
            out.put("write_ms", us2ms(nowUs() - t0));
            out.put("paths", paths);
            return out.toString();
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /** Y 平面 → 灰度 JPEG（UV 填 128，灰度图不受色度影响）。 */
    private static byte[] lumaToJpeg(byte[] src, int w, int h, int rs, int quality) {
        byte[] nv21 = new byte[w * h * 3 / 2];
        for (int y = 0; y < h; y++) {
            System.arraycopy(src, y * rs, nv21, y * w, w);
        }
        Arrays.fill(nv21, w * h, nv21.length, (byte) 128);
        ByteArrayOutputStream bos = new ByteArrayOutputStream(w * h / 4);
        new YuvImage(nv21, ImageFormat.NV21, w, h, null)
                .compressToJpeg(new Rect(0, 0, w, h), quality, bos);
        return bos.toByteArray();
    }

    /** 打包成无行填充的紧密灰度图（离线分析可直接 reshape）。 */
    private static byte[] packedGray(byte[] src, int w, int h, int rs) {
        if (rs == w) {
            return Arrays.copyOf(src, w * h);
        }
        byte[] out = new byte[w * h];
        for (int y = 0; y < h; y++) {
            System.arraycopy(src, y * rs, out, y * w, w);
        }
        return out;
    }

    private static void writeBytes(File file, byte[] data) throws Throwable {
        FileOutputStream fos = new FileOutputStream(file);
        try {
            fos.write(data);
            fos.flush();
        } finally {
            fos.close();
        }
    }

    /** 引擎整体状态（相机参数、能力、耗时聚合），命中与调试存档共用。 */
    private static JSONObject engineState() throws Throwable {
        JSONObject out = new JSONObject();
        out.put("app", VERSION);
        out.put("state", state);
        out.put("error", lastError);
        out.put("frames", frames);
        out.put("zoom_percent", zoomPercent);
        out.put("zoom_max", Math.round(maxZoomRatio * 10) / 10.0);
        out.put("ev", evComp);
        out.put("ev_min", evRange == null ? -20 : evRange.getLower());
        out.put("ev_max", evRange == null ? 20 : evRange.getUpper());
        out.put("af_mode", afModeName);
        out.put("torch", torchOn);
        out.put("af_region", afRegionsSet == null ? "全幅" : (afRegionsSet[0] + "," + afRegionsSet[1]));
        out.put("aggressive", aggressive);
        out.put("roi_percent", roiPercent);
        out.put("sensor_array", activeArray == null ? "" : (activeArray.width() + "x" + activeArray.height()));
        out.put("sensor_orientation", sensorOrientation);
        JSONObject timings = new JSONObject();
        timings.put("copy_ms", us2ms(lastCopyUs));
        timings.put("decode_ms", us2ms(lastDecodeUs));
        timings.put("total_ms", us2ms(lastTotalUs));
        out.put("timings", timings);
        JSONObject agg = new JSONObject();
        agg.put("n", nDecode);
        agg.put("min_ms", us2ms(minDecodeUs));
        agg.put("avg_ms", nDecode == 0 ? 0 : us2ms(sumDecodeUs / nDecode));
        agg.put("max_ms", us2ms(maxDecodeUs));
        out.put("decode_agg", agg);
        return out;
    }

    /** 命中时是否保留一帧原始数据（默认开；是否落盘由 Python 决定）。 */
    public static String setRetainHit(int on) {
        retainHit = on != 0;
        return "{\"ok\":true,\"retain_hit\":" + retainHit + "}";
    }

    /**
     * 未识别调试：捕获一帧原图，连同程序内部状态（每步耗时、尝试过的解码策略、
     * 相机参数、能力）写盘，供离线分析为什么没识别。
     */
    public static String debugDump() {
        JSONObject out = new JSONObject();
        try {
            byte[] src;
            int w;
            int h;
            int rs;
            String trace;
            String frameState;
            if (resultText == null) {
                synchronized (DUMP_LOCK) {
                    dumpReady = false;
                    dumpRequest = true;
                }
                long waitUntil = System.currentTimeMillis() + 900;
                while (System.currentTimeMillis() < waitUntil) {
                    synchronized (DUMP_LOCK) {
                        if (dumpReady) {
                            break;
                        }
                    }
                    try {
                        Thread.sleep(8);
                    } catch (InterruptedException ignored) {
                    }
                }
            }
            synchronized (DUMP_LOCK) {
                dumpRequest = false;
                if (dumpW > 0 && dumpH > 0 && dumpLuma.length >= dumpStride * dumpH) {
                    w = dumpW;
                    h = dumpH;
                    rs = dumpStride;
                    src = new byte[rs * h];
                    System.arraycopy(dumpLuma, 0, src, 0, src.length);
                    frameState = dumpState;
                } else {
                    w = imgW;
                    h = imgH;
                    synchronized (LOCK) {
                        rs = lastRowStride;
                        if (w <= 0 || h <= 0 || lum.length < (long) rs * h) {
                            out.put("ok", false);
                            out.put("error", "no_frame");
                            return out.toString();
                        }
                        src = new byte[rs * h];
                        System.arraycopy(lum, 0, src, 0, src.length);
                    }
                    frameState = "";
                }
            }
            JSONObject frame = frameState == null || frameState.length() == 0
                    ? new JSONObject() : new JSONObject(frameState);
            frame.put("sharpness", lastSharpness);
            frame.put("strategy_trace", lastTrace);
            frame.put("roi_last", lastRoiPixels);
            // 只保留这一帧 + 内部状态，落盘与命名交给 Python
            retain(src, w, h, rs);
            out.put("ok", true);
            out.put("width", w);
            out.put("height", h);
            out.put("row_stride", rs);
            out.put("frame", frame);
            out.put("engine", engineState());
            return out.toString();
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /** 指定区域的清晰度（相邻像素梯度均值，衡量是否合焦）。 */
    private static int sharpnessOf(byte[] data, int rowStride, int left, int top, int width, int height) {        long sum = 0;
        int count = 0;
        int xEnd = Math.min(rowStride - 1, left + width);
        int yEnd = Math.min(height - 1, top + height);
        for (int y = Math.max(0, top); y < yEnd; y += 4) {
            int row = y * rowStride;
            for (int x = Math.max(0, left); x < xEnd; x += 4) {
                int v = data[row + x] & 0xFF;
                sum += Math.abs(v - (data[row + x + 1] & 0xFF));
                sum += Math.abs(v - (data[row + rowStride] & 0xFF));
                count += 2;
            }
        }
        return count == 0 ? 0 : (int) Math.min(9999, sum / count);
    }

    /** 解码一张本地图片（走与相机帧相同的 ROI + 多策略路径），用于离线核对。 */
    public static String decodeFile(String path) {
        JSONObject out = new JSONObject();
        try {
            Bitmap bmp = android.graphics.BitmapFactory.decodeFile(path);
            if (bmp == null) {
                out.put("ok", false);
                out.put("error", "decode_failed");
                return out.toString();
            }
            int w = bmp.getWidth();
            int h = bmp.getHeight();
            int[] pixels = new int[w * h];
            long t0 = nowUs();
            bmp.getPixels(pixels, 0, w, 0, 0, w, h);
            byte[] data = new byte[w * h];
            for (int i = 0; i < pixels.length; i++) {
                int c = pixels[i];
                int r = (c >> 16) & 0xFF;
                int g = (c >> 8) & 0xFF;
                int b = c & 0xFF;
                data[i] = (byte) ((r * 77 + g * 151 + b * 28) >> 8);
            }
            long t1 = nowUs();
            byte[] keep = lum;
            int keepStride = lastRowStride;
            lum = data;
            lastRowStride = w;
            Result found = decodeRegion(w, h, 0, 0, w, h);
            String used = "full/hybrid";
            if (found == null) {
                found = decodeEx(w, h, 0, 0, w, h, true, false, true);
                used = "full/invert";
            }
            if (found == null) {
                found = decodeEx(w, h, 0, 0, w, h, false, true, true);
                used = "full/global";
            }
            if (found == null) {
                found = decodeUpscaled(0, 0, w, h, 2);
                used = "full/x2";
            }
            long t2 = nowUs();
            lum = keep;
            lastRowStride = keepStride;
            out.put("ok", found != null);
            out.put("size", w + "x" + h);
            out.put("convert_ms", us2ms(t1 - t0));
            out.put("decode_ms", us2ms(t2 - t1));
            out.put("sharpness", sharpnessOf(data, w, 0, 0, w, h));
            if (found != null) {
                out.put("text", found.getText());
                out.put("format", String.valueOf(found.getBarcodeFormat()));
                out.put("strategy", used);
                out.put("length", found.getText() == null ? 0 : found.getText().length());
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    private static String pickCamera() throws Exception {
        String fallback = null;
        for (String id : manager.getCameraIdList()) {
            CameraCharacteristics cc = manager.getCameraCharacteristics(id);
            Integer facing = cc.get(CameraCharacteristics.LENS_FACING);
            if (facing != null && facing == CameraCharacteristics.LENS_FACING_BACK) {
                return id;
            }
            if (fallback == null) {
                fallback = id;
            }
        }
        return fallback;
    }

    private static Size pickYuvSize(StreamConfigurationMap map, int reqW, int reqH) {
        if (map == null) {
            return null;
        }
        Size[] sizes = map.getOutputSizes(ImageFormat.YUV_420_888);
        if (sizes == null || sizes.length == 0) {
            sizes = map.getOutputSizes(ImageFormat.JPEG);
        }
        if (sizes == null || sizes.length == 0) {
            return null;
        }
        int wantW = reqW > 0 ? reqW : 1920;
        int wantH = reqH > 0 ? reqH : 1080;
        Size best = null;
        double bestScore = Double.MAX_VALUE;
        for (Size s : sizes) {
            int w = s.getWidth();
            int h = s.getHeight();
            if (w * h > 1920 * 1080) {
                continue;
            }
            double areaScore = Math.abs((double) (w * h) - (double) (wantW * wantH)) / (double) (wantW * wantH);
            double ratioWant = (double) Math.max(wantW, wantH) / Math.min(wantW, wantH);
            double ratioHave = (double) Math.max(w, h) / Math.min(w, h);
            double score = areaScore + Math.abs(ratioHave - ratioWant) * 0.8;
            if (score < bestScore) {
                bestScore = score;
                best = s;
            }
        }
        return best;
    }

    // ------------------------------------------------------------------ 解码

    private static void handleImage(ImageReader source) {
        Image image = null;
        try {
            image = source.acquireLatestImage();
        } catch (Throwable ignored) {
            return;
        }
        if (image == null) {
            return;
        }
        long beginUs = nowUs();
        try {
            frames++;
            long frameAtMs = nowMs();
            if (spanFirstMs == 0) {
                spanFirstMs = frameAtMs;
                spanFrames = 0;
            }
            spanFrames++;
            if (frameAtMs - spanFirstMs >= 1000) {
                engineFps = spanFrames * 1000.0 / (frameAtMs - spanFirstMs);
                spanFirstMs = frameAtMs;
                spanFrames = 0;
            }
            if (tFirstFrame == 0) {
                tFirstFrame = nowMs();
                log("首帧到达 +" + (tFirstFrame - tStart) + " ms");
                setState("scanning");
            }
            if (resultText != null) {
                return;
            }
            Image.Plane plane = image.getPlanes()[0];
            ByteBuffer buffer = plane.getBuffer();
            int width = image.getWidth();
            int height = image.getHeight();
            int rowStride = plane.getRowStride();
            int pixelStride = plane.getPixelStride();
            // 调试存档：直接从相机缓冲区取一份原图，避免被后续解码路径影响
            synchronized (DUMP_LOCK) {
                if (dumpRequest) {
                    dumpRequest = false;
                    if (pixelStride == 1 && rowStride >= width) {
                        int bytes = Math.min(buffer.capacity(), rowStride * height);
                        if (dumpLuma.length < bytes) {
                            dumpLuma = new byte[bytes];
                        }
                        buffer.position(0);
                        buffer.get(dumpLuma, 0, bytes);
                        dumpW = width;
                        dumpH = height;
                        dumpStride = rowStride;
                        dumpReady = true;
                    }
                }
            }
            int need = rowStride * height;
            if (lum.length < need) {
                lum = new byte[need];
            }
            long c0 = nowUs();
            lastRowStride = copyLuma(buffer, lum, width, height, rowStride, pixelStride);
            long c1 = nowUs();
            lastCopyUs = c1 - c0;
            lastPixelStride = pixelStride;
            copyBytesTotal += (long) lastRowStride * height;

            // 正在捏合/拖动：这一帧不解码，把相机线程让给下一帧的请求（手感优先）
            if (nowMs() - lastZoomAt < 300) {
                strategyName = "变焦中";
                lastDecodeUs = 0;
                return;
            }

            int side = Math.min(width, height) * roiPercent / 100;
            int left = (width - side) / 2;
            int top = (height - side) / 2;
            lastUpscaleFactor = 0;
            lastSharpness = sharpnessOf(lum, rowStride, left, top, side, side);
            long d0 = nowUs();
            long deadline = d0 + 90000L; // 单帧解码预算 90ms，超了就不再试后续策略
            StringBuilder trace = new StringBuilder();
            long s0 = nowUs();
            Result found = decodeRegion(rowStride, height, left, top, side, side);
            String used = "roi/hybrid";
            trace.append(traceItem(used, nowUs() - s0, found != null));
            lastRoiPixels = (long) side * side;
            if (found == null && (frames % 3) == 0) {
                s0 = nowUs();
                found = decodeRegion(rowStride, height, 0, 0, width, height);
                used = "full/hybrid";
                trace.append(traceItem(used, nowUs() - s0, found != null));
                lastRoiPixels = (long) width * height;
            }
            if (found == null && aggressive && nowUs() < deadline) {
                // 反色（深底浅码 / 屏幕反光）+ 全局二值化（匀光/曲面打印更稳）
                s0 = nowUs();
                found = decodeEx(rowStride, height, left, top, side, side, true, false, true);
                used = "roi/invert";
                trace.append(traceItem(used, nowUs() - s0, found != null));
                if (found == null && nowUs() < deadline) {
                    s0 = nowUs();
                    found = decodeEx(rowStride, height, left, top, side, side, false, true, true);
                    used = "roi/global";
                    trace.append(traceItem(used, nowUs() - s0, found != null));
                    if (found == null && (frames % 2) == 0 && nowUs() < deadline) {
                        s0 = nowUs();
                        found = decodeEx(rowStride, height, 0, 0, width, height, false, true, true);
                        used = "full/global";
                        trace.append(traceItem(used, nowUs() - s0, found != null));
                        lastRoiPixels = (long) width * height;
                    }
                    if (found == null && (frames % 4) == 0 && nowUs() < deadline) {
                        // ROI 裁剪 + 2/3/4 倍放大：码在画面里只有几十像素时，原像素不够ZXing
                        // 定标。中心裁 50%/35%/25% 再放 2/3/4 倍，每档解出的像素量都压在
                        // 1.1M~1.3M（与源分辨率无关），按帧轮换，单帧最多只多花一次。
                        int tier = (frames / 4) % ROI_UPSCALE.length;
                        int percent = ROI_UPSCALE[tier][0];
                        int factor = ROI_UPSCALE[tier][1];
                        int us = Math.max(64, Math.min(width, height) * percent / 100);
                        int ul = (width - us) / 2;
                        int ut = (height - us) / 2;
                        s0 = nowUs();
                        found = decodeUpscaled(ul, ut, us, us, factor);
                        used = "roi/" + percent + "%x" + factor;
                        lastUpscaleFactor = factor;
                        lastRoiPixels = (long) us * us * factor * factor;
                        trace.append(traceItem(used, nowUs() - s0, found != null));
                    }
                }
            }
            lastTrace = trace.toString();
            long d1 = nowUs();
            lastDecodeUs = d1 - d0;
            lastTotalUs = d1 - beginUs;
            if (lastDecodeUs > 0) {
                nDecode++;
                sumDecodeUs += lastDecodeUs;
                if (minDecodeUs == 0 || lastDecodeUs < minDecodeUs) {
                    minDecodeUs = lastDecodeUs;
                }
                if (lastDecodeUs > maxDecodeUs) {
                    maxDecodeUs = lastDecodeUs;
                }
                decodedFrames++;
                RECENT[recentIdx] = lastDecodeUs;
                recentIdx = (recentIdx + 1) % RECENT.length;
                if (recentCount < RECENT.length) {
                    recentCount++;
                }
            }
            // 调试存档：本帧的解码尝试与耗时随原图一起留档（原图在上方直接从缓冲区抓取）
            synchronized (DUMP_LOCK) {
                if (dumpReady) {
                    JSONObject frameJson = new JSONObject();
                    frameJson.put("frame_no", frames);
                    frameJson.put("size", width + "x" + height);
                    frameJson.put("roi", left + "," + top + "," + side + "," + side);
                    frameJson.put("trace", lastTrace);
                    frameJson.put("sharpness", lastSharpness);
                    dumpState = frameJson.toString();
                }
            }
            if (found != null) {
                resultText = found.getText();
                resultFormat = found.getBarcodeFormat() == null ? "QR_CODE" : found.getBarcodeFormat().toString();
                resultAtMs = nowMs() - tStart;
                resultFrame = frames;
                resultCount++;
                resultCopyUs = lastCopyUs;
                resultDecodeUs = lastDecodeUs;
                resultTotalUs = lastTotalUs;
                resultRoi = used;
                strategyName = used;
                log("命中 " + used + " 帧#" + frames + " 解码 " + us2ms(lastDecodeUs) + " ms 首帧起 "
                        + resultAtMs + " ms 长度 " + (resultText == null ? 0 : resultText.length()));
                setState("found");
                requestAutoFocus();
                if (retainHit) {
                    // 只留一帧，不碰磁盘：写盘/命名/分类由 Python 在 UI 线程做，
                    // 相机线程必须立刻回到取帧，避免 40ms 的写盘把预览卡住。
                    try {
                        retain(lum, width, height, rowStride);
                    } catch (Throwable retainError) {
                        log("保留命中帧失败 " + retainError.getMessage());
                    }
                }
            } else {
                failStreak++;
                if (failStreak % 10 == 0) {
                    log("扫描中 帧#" + frames + " 拷贝 " + us2ms(lastCopyUs) + " ms 解码 "
                            + us2ms(lastDecodeUs) + " ms");
                    requestAutoFocus();
                }
            }
        } catch (Throwable error) {
            fail("handleImage", error);
        } finally {
            try {
                image.close();
            } catch (Throwable ignored) {
            }
        }
    }

    /** 取 Y 平面到 lum；返回 lum 里实际的行跨度（pixelStride>1 时是紧密打包 width）。 */
    private static int copyLuma(ByteBuffer buffer, byte[] dst, int width, int height, int rowStride, int pixelStride) {
        if (pixelStride == 1 && rowStride >= width) {
            int need = rowStride * height;
            buffer.position(0);
            int limit = Math.min(buffer.capacity(), need);
            buffer.get(dst, 0, limit);
            return rowStride;
        }
        int offset = 0;
        for (int y = 0; y < height; y++) {
            int rowStart = y * rowStride;
            for (int x = 0; x < width; x++) {
                dst[offset + x] = buffer.get(rowStart + x * pixelStride);
            }
            offset += width;
        }
        return width;
    }

    private static Result decodeRegion(int dataWidth, int dataHeight, int left, int top, int width, int height) {
        return decodeEx(dataWidth, dataHeight, left, top, width, height, false, false, false);
    }

    /**
     * 指定策略解码一块区域。invert=反色源（深底浅码），global=全局直方图二值化（匀光/曲面更稳），
     * hard=TRY_HARDER。
     */
    private static Result decodeEx(int dataWidth, int dataHeight, int left, int top, int width, int height,
                                  boolean invert, boolean global, boolean hard) {
        try {
            // 注意：第 8 个参数是 reverseHorizontal，会在原地翻转 lum 的裁剪区，
            // 反色必须用 InvertedLuminanceSource 包装，绝不能走那个参数。
            LuminanceSource source =
                    new PlanarYUVLuminanceSource(lum, dataWidth, dataHeight, left, top, width, height, false);
            if (invert) {
                source = source.invert();
            }
            BinaryBitmap bitmap = global
                    ? new BinaryBitmap(new GlobalHistogramBinarizer(source))
                    : new BinaryBitmap(new HybridBinarizer(source));
            return READER.decode(bitmap, hard ? HINTS_HARD : HINTS);
        } catch (Throwable ignored) {
            return null;
        }
    }

    private static byte[] upsampleBuf = new byte[0];
    private static final Object UPSAMPLE_LOCK = new Object();

    /** ROI 最近邻放大 factor 倍再解码（factor 2~4，对付模块只有 1~3px 的小码/远距离）。 */
    private static Result decodeUpscaled(int left, int top, int width, int height, int factor) {
        try {
            int f = Math.max(2, Math.min(4, factor));
            int dw = width * f;
            int dh = height * f;
            synchronized (UPSAMPLE_LOCK) {
                int need = dw * dh;
                if (upsampleBuf.length < need) {
                    // 复用放大缓冲区：每帧新建 1MB 会把 GC 带起来（调用频率已限为每 4 帧一次）
                    upsampleBuf = new byte[need];
                }
                byte[] big = upsampleBuf;
                for (int y = 0; y < height; y++) {
                    int src = (top + y) * lastRowStride + left;
                    int row0 = (y * f) * dw;
                    for (int x = 0; x < width; x++) {
                        byte value = lum[src + x];
                        int dst = row0 + x * f;
                        for (int k = 0; k < f; k++) {
                            big[dst + k] = value;
                        }
                    }
                    for (int r = 1; r < f; r++) {
                        System.arraycopy(big, row0, big, row0 + r * dw, dw);
                    }
                }
                PlanarYUVLuminanceSource source =
                        new PlanarYUVLuminanceSource(big, dw, dh, 0, 0, dw, dh, false);
                return READER.decode(new BinaryBitmap(new HybridBinarizer(source)), HINTS_HARD);
            }
        } catch (Throwable ignored) {
            return null;
        }
    }

    /** 抓帧后使用的整幅硬解：把所有策略跑一遍。 */
    private static Result decodeHard(int dataWidth, int dataHeight, int left, int top, int width, int height) {
        Result r = decodeEx(dataWidth, dataHeight, left, top, width, height, false, false, true);
        if (r == null) {
            r = decodeEx(dataWidth, dataHeight, left, top, width, height, true, false, true);
        }
        if (r == null) {
            r = decodeEx(dataWidth, dataHeight, left, top, width, height, false, true, true);
        }
        if (r == null) {
            r = decodeUpscaled(left, top, width, height, 2);
        }
        return r;
    }

    private static void requestAutoFocus() {
        try {
            if (requestBuilder == null || session == null) {
                return;
            }
            requestBuilder.set(CaptureRequest.CONTROL_AF_TRIGGER, CaptureRequest.CONTROL_AF_TRIGGER_START);
            session.capture(requestBuilder.build(), null, handler);
            requestBuilder.set(CaptureRequest.CONTROL_AF_TRIGGER, CaptureRequest.CONTROL_AF_TRIGGER_IDLE);
        } catch (Throwable ignored) {
        }
    }

    public static String setTorch(int on) {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                torchOn = on != 0;
                if (requestBuilder != null && session != null) {
                    requestBuilder.set(CaptureRequest.FLASH_MODE,
                            torchOn ? CaptureRequest.FLASH_MODE_TORCH : CaptureRequest.FLASH_MODE_OFF);
                    session.setRepeatingRequest(requestBuilder.build(), null, handler);
                }
                out.put("ok", true);
                out.put("torch", torchOn);
                out.put("supported", torchSupported);
                log("手电筒 " + (torchOn ? "开" : "关"));
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    public static String reset() {
        JSONObject out = new JSONObject();
        try {
            resultText = null;
            resultFormat = "";
            resultAtMs = 0;
            resultFrame = 0;
            failStreak = 0;
            lastError = "";
            if (state.startsWith("found")) {
                setState("scanning");
            }
            out.put("ok", true);
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /** 统计快照：各阶段耗时、每帧解码耗时、命中结果。 */
    public static String stats() {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                out.put("state", state);
                out.put("error", lastError);
                out.put("version", VERSION);
                out.put("camera", cameraIdStr);
                out.put("size", imgW + "x" + imgH);
                out.put("req_size", reqWUsed + "x" + reqHUsed);
                out.put("sensor_orientation", sensorOrientation);
                out.put("torch", torchOn);
                out.put("torch_supported", torchSupported);
                out.put("frames", frames);
                out.put("decoded_frames", decodedFrames);
                out.put("uptime_ms", tStart == 0 ? 0 : nowMs() - tStart);
                out.put("t_open_ms", tOpened == 0 ? 0 : tOpened - tStart);
                out.put("t_session_ms", tSession == 0 ? 0 : tSession - tStart);
                out.put("t_first_frame_ms", tFirstFrame == 0 ? 0 : tFirstFrame - tStart);
                out.put("roi_percent", roiPercent);
                out.put("roi_pixels", lastRoiPixels);
                out.put("zoom_percent", zoomPercent);
                out.put("zoom_max", Math.round(maxZoomRatio * 10) / 10.0);
                out.put("ev", evComp);
                out.put("ev_min", evRange == null ? -20 : evRange.getLower());
                out.put("ev_max", evRange == null ? 20 : evRange.getUpper());
                out.put("af_mode", afModeName);
                out.put("aggressive", aggressive);
                out.put("apply_ms", us2ms(lastApplyMs));
                out.put("af_region", afRegionsSet == null ? "全幅"
                        : (afRegionsSet[0] + "," + afRegionsSet[1]));
                out.put("strategy", strategyName);
                out.put("strategy_trace", lastTrace);
                out.put("sharpness", lastSharpness);
                out.put("auto_save", retainHit);
                out.put("frame_ready", retainLuma != null);
                out.put("row_stride", lastRowStride);
                out.put("pixel_stride", lastPixelStride);
                out.put("lum_bytes", lum.length);
                // 分辨率代价埋点：每帧 Y 字节、流字节、累计拷贝、引擎侧 fps、进程内存
                long uptimeMs = tStart == 0 ? 0 : nowMs() - tStart;
                out.put("frame_bytes", (long) lastRowStride * imgH);
                out.put("stream_bytes", (long) imgW * imgH * 3 / 2);
                out.put("copy_mb", Math.round(copyBytesTotal / 1048576.0 * 10) / 10.0);
                out.put("copy_mb_s", uptimeMs <= 0 ? 0
                        : Math.round(copyBytesTotal / 1048576.0 * 1000.0 / uptimeMs * 10) / 10.0);
                out.put("fps", Math.round(engineFps * 10) / 10.0);
                out.put("upscale", lastUpscaleFactor);
                Runtime rt = Runtime.getRuntime();
                out.put("mem_used_mb", Math.round((rt.totalMemory() - rt.freeMemory()) / 1048576.0 * 10) / 10.0);
                out.put("mem_max_mb", Math.round(rt.maxMemory() / 1048576.0 * 10) / 10.0);
                out.put("macro_supported", macroSupported);
                out.put("macro_fallback", macroFallback);
                out.put("focus_distance", macroFallback ? minFocusDistance : 0);
                JSONObject last = new JSONObject();
                last.put("copy_ms", us2ms(lastCopyUs));
                last.put("decode_ms", us2ms(lastDecodeUs));
                last.put("total_ms", us2ms(lastTotalUs));
                out.put("last", last);
                JSONObject agg = new JSONObject();
                agg.put("n", nDecode);
                agg.put("min_ms", us2ms(minDecodeUs));
                agg.put("avg_ms", nDecode == 0 ? 0 : us2ms(sumDecodeUs / nDecode));
                agg.put("max_ms", us2ms(maxDecodeUs));
                out.put("decode", agg);
                JSONArray recent = new JSONArray();
                for (int i = 0; i < recentCount; i++) {
                    int idx = (recentIdx - recentCount + i + RECENT.length * 2) % RECENT.length;
                    recent.put(us2ms(RECENT[idx]));
                }
                out.put("recent_ms", recent);
                if (resultText != null) {
                    JSONObject result = new JSONObject();
                    result.put("text", resultText);
                    result.put("format", resultFormat);
                    result.put("at_ms", resultAtMs);
                    result.put("frame", resultFrame);
                    result.put("count", resultCount);
                    result.put("length", resultText.length());
                    result.put("copy_ms", us2ms(resultCopyUs));
                    result.put("decode_ms", us2ms(resultDecodeUs));
                    result.put("total_ms", us2ms(resultTotalUs));
                    result.put("roi", resultRoi);
                    out.put("result", result);
                }
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    /** 按序号取事件（不消费）：since < 0 表示要缓冲区里的全部。 */
    public static String poll(int since) {
        JSONObject out = new JSONObject();
        JSONArray lines = new JSONArray();
        try {
            synchronized (EV_LOCK) {
                long base = evAdded - EVENTS.length();
                long from = since < 0 ? base : Math.max(base, since);
                for (long seq = from; seq < evAdded; seq++) {
                    int index = (int) (seq - base);
                    if (index >= 0 && index < EVENTS.length()) {
                        lines.put(EVENTS.get(index));
                    }
                }
                out.put("seq", evAdded);
                out.put("lines", lines);
            }
        } catch (Throwable error) {
            try {
                out.put("error", String.valueOf(error.getMessage()));
            } catch (Throwable ignored) {
            }
        }
        return out.toString();
    }

    /** 现编一个二维码 Bitmap，给桌面图标用（避免 Python 侧碰 Paint/Canvas）。 */
    public static Object iconBitmap(int px) {
        try {
            int size = px <= 0 ? 192 : px;
            com.google.zxing.common.BitMatrix matrix = new com.google.zxing.qrcode.QRCodeWriter()
                    .encode("xime qrscan", BarcodeFormat.QR_CODE, size, size);
            int width = matrix.getWidth();
            int height = matrix.getHeight();
            int[] pixels = new int[width * height];
            for (int y = 0; y < height; y++) {
                int row = y * width;
                for (int x = 0; x < width; x++) {
                    pixels[row + x] = matrix.get(x, y) ? 0xFF0B0D10 : 0xFFFFFFFF;
                }
            }
            return Bitmap.createBitmap(pixels, width, height, Bitmap.Config.ARGB_8888);
        } catch (Throwable error) {
            return null;
        }
    }

    /** 静态图片解码（相册/截图）：Bitmap 直接走 RGBLuminanceSource。 */
    public static String decodeBitmap(Object bitmap) {
        JSONObject out = new JSONObject();
        try {
            Bitmap bmp = (Bitmap) bitmap;
            int w = bmp.getWidth();
            int h = bmp.getHeight();
            int[] pixels = new int[w * h];
            long t0 = nowUs();
            bmp.getPixels(pixels, 0, w, 0, 0, w, h);
            long t1 = nowUs();
            RGBLuminanceSource source = new RGBLuminanceSource(w, h, pixels);
            BinaryBitmap binary = new BinaryBitmap(new HybridBinarizer(source));
            Result found = READER.decode(binary, HINTS);
            long t2 = nowUs();
            out.put("ok", found != null);
            out.put("convert_ms", us2ms(t1 - t0));
            out.put("decode_ms", us2ms(t2 - t1));
            out.put("size", w + "x" + h);
            if (found != null) {
                out.put("text", found.getText());
                out.put("format", String.valueOf(found.getBarcodeFormat()));
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    public static String stop() {
        JSONObject out = new JSONObject();
        try {
            synchronized (LOCK) {
                stopInner();
                out.put("ok", true);
            }
        } catch (Throwable error) {
            mainFail(out, error);
        }
        return out.toString();
    }

    private static void stopInner() {
        setState("stopping");
        try {
            if (session != null) {
                session.close();
            }
        } catch (Throwable ignored) {
        }
        session = null;
        requestBuilder = null;
        try {
            if (device != null) {
                device.close();
            }
        } catch (Throwable ignored) {
        }
        device = null;
        try {
            if (reader != null) {
                reader.close();
            }
        } catch (Throwable ignored) {
        }
        reader = null;
        try {
            if (thread != null) {
                thread.quitSafely();
            }
        } catch (Throwable ignored) {
        }
        thread = null;
        handler = null;
        previewSurface = null;
        state = "idle";
        log("已停止");
        tStart = 0;
    }
}
