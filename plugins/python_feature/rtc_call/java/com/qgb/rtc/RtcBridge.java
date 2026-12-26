package com.qgb.rtc;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.hardware.camera2.CameraManager;
import android.os.Build;
import android.util.Base64;
import android.view.Surface;

import org.json.JSONArray;
import org.json.JSONObject;

import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.nio.charset.Charset;
import java.util.ArrayDeque;
import java.util.Collections;
import java.util.List;

/**
 * Python 侧唯一入口：全部静态方法、参数只用 String / int / Object，
 * 返回值全部是 JSON 字符串（Python 只轮询 stats 和 pollCtrl，不做任何回跳回调）。
 */
public final class RtcBridge {

    private static final Charset UTF8 = Charset.forName("UTF-8");
    private static final int CTRL_MAX = 64;

    private static volatile RtcNet net;
    private static volatile AudioEngine audio;
    // 0=前置 1=后置，双流时两个非 null；每个实例自带一路编解码
    private static final VideoEngine[] videos = new VideoEngine[2];
    private static final String[] videoCsd = new String[]{"", ""};
    private static volatile String lastError = "";
    /** 最近一次拿到的 Context：手电筒要在没开相机的那一路也能拨。 */
    private static volatile Context appCtx;

    private static final Object CTRL_LOCK = new Object();
    private static final Object VIDEO_LOCK = new Object();
    private static final ArrayDeque<String> CTRL = new ArrayDeque<String>();
    private static long ctrlRx = 0;
    private static long ctrlDropped = 0;

    private RtcBridge() {
    }

    public static String buildTag() {
        return "rtc/1 audio=pcm16k mono20ms net=udp1200";
    }

    // ------------------------------------------------------------------ 能力探测

    public static String caps(Object ctxObj) {
        JSONObject out = new JSONObject();
        try {
            Context c = (Context) ctxObj;
            appCtx = c;
            out.put("sdk", Build.VERSION.SDK_INT);
            out.put("model", Build.MODEL);
            out.put("record", granted(c, Manifest.permission.RECORD_AUDIO));
            out.put("camera", granted(c, Manifest.permission.CAMERA));
            out.put("ips", localIpsArray());
            out.put("tag", buildTag());
            out.put("ok", true);
        } catch (Throwable e) {
            try {
                out.put("ok", false);
                out.put("error", describe(e));
            } catch (Throwable ignore) {
            }
        }
        return out.toString();
    }

    public static String localIps() {
        return localIpsArray().toString();
    }

    private static JSONArray localIpsArray() {
        JSONArray out = new JSONArray();
        try {
            List<NetworkInterface> list = Collections.list(NetworkInterface.getNetworkInterfaces());
            for (NetworkInterface ni : list) {
                if (ni == null || !ni.isUp() || ni.isLoopback()) {
                    continue;
                }
                for (InetAddress addr : Collections.list(ni.getInetAddresses())) {
                    if (addr instanceof Inet4Address && !addr.isLoopbackAddress()) {
                        String ip = addr.getHostAddress();
                        if (ip != null && !ip.startsWith("169.254.")) {
                            out.put(ip);
                        }
                    }
                }
            }
        } catch (Throwable ignore) {
        }
        return out;
    }

    private static boolean granted(Context c, String perm) {
        try {
            return c.checkSelfPermission(perm) == PackageManager.PERMISSION_GRANTED;
        } catch (Throwable e) {
            return false;
        }
    }

    // ------------------------------------------------------------------ 网络

    public static String start(int port) {
        JSONObject out = new JSONObject();
        try {
            RtcNet n = new RtcNet();
            n.setSink(new RtcNet.Sink() {
                public void onFrame(int type, int seq, long ts, byte[] data, int off, int len, boolean key) {
                    if (type == RtcNet.TYPE_AUDIO) {
                        AudioEngine a = audio;
                        if (a != null) {
                            a.enqueue(data, off, len);
                        }
                    } else if (type == RtcNet.TYPE_CTRL) {
                        pushCtrl(new String(data, off, len, UTF8));
                    } else if (type == RtcNet.TYPE_VIDEO) {
                        VideoEngine v = videos[0];
                        if (v != null) {
                            v.onRemoteFrame(data, off, len, key);
                        }
                    } else if (type == RtcNet.TYPE_VIDEO2) {
                        VideoEngine v = videos[1];
                        if (v != null) {
                            v.onRemoteFrame(data, off, len, key);
                        }
                    }
                }
            });
            n.start(port);
            net = n;
            out.put("ok", true);
            out.put("port", n.port());
        } catch (Throwable e) {
            lastError = describe(e);
            try {
                out.put("ok", false);
                out.put("error", lastError);
            } catch (Throwable ignore) {
            }
        }
        return out.toString();
    }

    public static String setPeer(String host, int port) {
        JSONObject out = new JSONObject();
        try {
            RtcNet n = net;
            if (n == null) {
                out.put("ok", false);
                out.put("error", "网络未启动");
                return out.toString();
            }
            n.setPeer(host, port);
            out.put("ok", n.peerReady());
            out.put("host", host == null ? "" : host);
            out.put("port", port);
            if (!n.peerReady()) {
                out.put("error", n.error());
            }
        } catch (Throwable e) {
            try {
                out.put("ok", false);
                out.put("error", describe(e));
            } catch (Throwable ignore) {
            }
        }
        return out.toString();
    }

    // ------------------------------------------------------------------ 信令

    private static void pushCtrl(String text) {
        if (text == null || text.length() == 0) {
            return;
        }
        synchronized (CTRL_LOCK) {
            ctrlRx++;
            while (CTRL.size() >= CTRL_MAX) {
                CTRL.pollFirst();
                ctrlDropped++;
            }
            CTRL.addLast(text);
        }
    }

    /** 发一条 JSON 信令（type=3 控制帧）；成功返回 1。 */
    public static int sendCtrl(String text) {
        try {
            RtcNet n = net;
            if (n == null || text == null || text.length() == 0) {
                return 0;
            }
            n.sendCtrl(text.getBytes(UTF8), System.nanoTime() / 1000000L);
            return 1;
        } catch (Throwable e) {
            lastError = describe(e);
            return 0;
        }
    }

    /** 取一条来信令；无则返回空串。 */
    public static String pollCtrl() {
        synchronized (CTRL_LOCK) {
            String text = CTRL.pollFirst();
            return text == null ? "" : text;
        }
    }

    // ------------------------------------------------------------------ 语音

    public static String audioStart(Object ctxObj) {
        JSONObject out = new JSONObject();
        try {
            Context c = (Context) ctxObj;
            appCtx = c;
            if (net == null) {
                out.put("ok", false);
                out.put("error", "网络未启动");
                return out.toString();
            }
            if (!granted(c, Manifest.permission.RECORD_AUDIO)) {
                out.put("ok", false);
                out.put("error", "缺少录音权限");
                out.put("need", "RECORD_AUDIO");
                return out.toString();
            }
            audioStopQuiet();
            AudioEngine a = new AudioEngine();
            a.setSink(new AudioEngine.Sink() {
                public void onPcm(short[] samples, long tsMs) {
                    RtcNet n = net;
                    if (n != null) {
                        n.sendAudio(samples, tsMs);
                    }
                }
            });
            a.open(c);
            audio = a;
            out.put("ok", true);
        } catch (Throwable e) {
            lastError = describe(e);
            try {
                out.put("ok", false);
                out.put("error", lastError);
            } catch (Throwable ignore) {
            }
        }
        return out.toString();
    }

    public static String audioStop() {
        audioStopQuiet();
        return "{\"ok\":true}";
    }

    private static void audioStopQuiet() {
        AudioEngine a = audio;
        audio = null;
        if (a != null) {
            try {
                a.close();
            } catch (Throwable ignore) {
            }
        }
    }

    public static String setMute(int mute) {
        AudioEngine a = audio;
        if (a != null) {
            a.setMute(mute);
        }
        return "{\"ok\":true}";
    }

    public static String setSpeaker(int on) {
        try {
            AudioEngine a = audio;
            if (a != null) {
                // 音轨建好之后再切路由，不同步可能被系统重置
                a.setSpeaker(on);
            }
        } catch (Throwable ignore) {
        }
        return "{\"ok\":true}";
    }

    // ------------------------------------------------------------------ 视频

    /** cam: 0=前置 1=后置，同时也是流编号（双流就是两个 cam 各开一套）。 */
    public static String videoStart(int cam, Object ctxObj, Object previewObj, Object remoteObj,
                                    int w, int h, int fps, int kbps) {
        JSONObject out = new JSONObject();
        final int idx = cam == 1 ? 1 : 0;
        try {
            Context c = (Context) ctxObj;
            appCtx = c;
            if (net == null) {
                out.put("ok", false);
                out.put("error", "网络未启动");
                return out.toString();
            }
            if (!granted(c, Manifest.permission.CAMERA)) {
                out.put("ok", false);
                out.put("error", "缺少相机权限");
                out.put("need", "CAMERA");
                return out.toString();
            }
            // 停旧引擎与开新引擎必须同一把锁：否则并发 start 会出现两个 CameraDevice 抢同一个相机
            synchronized (VIDEO_LOCK) {
                stopCam(idx);
                try {
                    Thread.sleep(300);
                } catch (InterruptedException ignore) {
                }
                VideoEngine v = new VideoEngine(idx);
                v.setSink(new VideoEngine.Sink() {
                    public void onEncoded(byte[] data, int off, int len, boolean key) {
                        RtcNet n = net;
                        if (n != null) {
                            n.sendVideo(idx, data, off, len, System.currentTimeMillis(), key);
                        }
                    }

                    public void onCsd(byte[] csd) {
                        if (csd != null && csd.length > 0) {
                            videoCsd[idx] = Base64.encodeToString(csd, Base64.NO_WRAP);
                        }
                    }
                });
                // 先登记再 open：open 中途失败（会话配置失败等）也要能被 stopCam 回收，
                // 否则 CameraDevice 泄漏会永久占住相机，后续切换全部失败
                videos[idx] = v;
                try {
                    v.open(c, (Surface) previewObj, (Surface) remoteObj, w, h, fps, kbps);
                } catch (Throwable openError) {
                    stopCam(idx);
                    throw openError;
                }
                out.put("ok", true);
                out.put("cam", idx);
                out.put("w", v.width());
                out.put("h", v.height());
                // 成功即清历史错误：否则切过一次镜头失败后，界面会一直显示那行红字
                lastError = "";
            }
        } catch (Throwable e) {
            lastError = describe(e);
            try {
                out.put("ok", false);
                out.put("cam", idx);
                out.put("error", lastError);
            } catch (Throwable ignore) {
            }
        }
        return out.toString();
    }

    public static String videoCsd(int cam, String b64) {
        JSONObject out = new JSONObject();
        int idx = cam == 1 ? 1 : 0;
        try {
            if (b64 != null && b64.length() > 0) {
                videoCsd[idx] = b64;
                VideoEngine v = videos[idx];
                if (v != null) {
                    v.setCsd(Base64.decode(b64, Base64.NO_WRAP));
                }
            }
            out.put("ok", true);
        } catch (Throwable e) {
            try {
                out.put("ok", false);
                out.put("error", describe(e));
            } catch (Throwable ignore) {
            }
        }
        return out.toString();
    }

    /** 只停一路（语音↔视频切换、单独关副摄）。 */
    public static String videoStopCam(int cam) {
        stopCam(cam == 1 ? 1 : 0);
        return "{\"ok\":true}";
    }

    public static String videoStop() {
        stopCam(0);
        stopCam(1);
        return "{\"ok\":true}";
    }

    /** 只解码这一路（本机不推流，仅显示对端画面）。已有完整引擎时直接复用。 */
    public static String videoDecode(int cam, Object surfaceObj) {
        JSONObject out = new JSONObject();
        int idx = cam == 1 ? 1 : 0;
        try {
            Surface surface = (Surface) surfaceObj;
            if (surface == null || !surface.isValid()) {
                out.put("ok", false);
                out.put("error", "没有可用的显示面");
                return out.toString();
            }
            synchronized (VIDEO_LOCK) {
                VideoEngine old = videos[idx];
                if (old != null) {
                    // 页面重建后 Surface 会换新的：不重绑就一直是黑屏
                    old.bindRemote(surface);
                    out.put("ok", true);
                    out.put("existing", true);
                    out.put("decode", old.decodeOnly());
                    return out.toString();
                }
                VideoEngine v = new VideoEngine(idx);
                v.openDecodeOnly(surface);
                videos[idx] = v;
                if (videoCsd[idx].length() > 0) {
                    // 对端 SPS/PPS 可能先到：补进去，否则这个解码器出不了图
                    v.setCsd(Base64.decode(videoCsd[idx], Base64.NO_WRAP));
                }
            }
            out.put("ok", true);
            out.put("existing", false);
            out.put("decode", true);
        } catch (Throwable e) {
            lastError = describe(e);
            try {
                out.put("ok", false);
                out.put("error", lastError);
            } catch (Throwable ignore) {
            }
        }
        return out.toString();
    }

    /** 手电筒：优先走已开相机那一路的 session；那一路没开就走 setTorchMode，
     *  这样“不管当前在开前摄还是后摄，点灯都立刻有效”。 */
    public static String setTorch(int cam, int on) {
        JSONObject out = new JSONObject();
        int idx = cam == 1 ? 1 : 0;
        boolean want = on != 0;
        try {
            VideoEngine v = videos[idx];
            if (v != null && !v.decodeOnly()) {
                v.setTorch(want);
                if (v.error().length() == 0) {
                    out.put("ok", true);
                    out.put("path", "session");
                    out.put("torch", v.torch());
                    return out.toString();
                }
            }
            // 这一路没开相机（或只解码）：用 CameraManager.setTorchMode，不占相机
            Context c = appCtx;
            if (c == null) {
                out.put("ok", false);
                out.put("error", "上下文未就绪");
                return out.toString();
            }
            CameraManager cm = (CameraManager) c.getSystemService(Context.CAMERA_SERVICE);
            String id = VideoEngine.pickCamera(cm, idx);
            cm.setTorchMode(id, want);
            out.put("ok", true);
            out.put("path", "manager");
            out.put("torch", want);
            out.put("camera", id);
        } catch (Throwable e) {
            try {
                out.put("ok", false);
                out.put("error", describe(e));
            } catch (Throwable ignore) {
            }
        }
        return out.toString();
    }

    private static void stopCam(int idx) {
        VideoEngine v;
        synchronized (VIDEO_LOCK) {
            v = videos[idx];
            videos[idx] = null;
            videoCsd[idx] = "";
        }
        if (v != null) {
            try {
                v.close();
            } catch (Throwable ignore) {
            }
        }
    }

    private static void videoStopQuiet() {
        stopCam(0);
        stopCam(1);
    }

    /** 让 RtcNet 马上发一个 ping（RTT 由 Java 侧在收包线程算，不受 Python 轮询粒度影响）。 */
    public static int ping() {
        RtcNet n = net;
        if (n == null) {
            return 0;
        }
        try {
            n.sendPing();
            return 1;
        } catch (Throwable e) {
            return 0;
        }
    }

    // ------------------------------------------------------------------ 状态

    /** 固定桌面图标（点一下直接进 RTC 页面）；失败只返回 JSON 错误。 */
    public static String pinShortcut(Object ctxObj, String label) {
        try {
            return com.qgb.rtc.ShortcutHelper.pin((android.content.Context) ctxObj, label);
        } catch (Throwable error) {
            return "{\"ok\":false,\"error\":\"" + error.getClass().getSimpleName()
                    + "\"}";
        }
    }

    public static String stats() {
        JSONObject out = new JSONObject();
        try {
            RtcNet n = net;
            AudioEngine a = audio;
            out.put("net", n != null);
            out.put("audio", a != null);
            out.put("video", videos[0] != null || videos[1] != null);
            if (n != null) {
                out.put("port", n.port());
                out.put("peer", n.peerReady());
                out.put("txPackets", n.stat("txPackets"));
                out.put("txBytes", n.stat("txBytes"));
                out.put("rxPackets", n.stat("rxPackets"));
                out.put("rxBytes", n.stat("rxBytes"));
                out.put("rxFrames", n.stat("rxFrames"));
                out.put("rxLost", n.stat("rxLost"));
                out.put("rxBad", n.stat("rxBad"));
                out.put("rxAsmDrop", n.stat("rxAsmDrop"));
                out.put("jitterMs", n.jitter());
                out.put("rttMs", n.rtt());
                out.put("rxAgeMs", n.lastRxAgeMs());
                out.put("audioAgeMs", n.lastAudioAgeMs());
                out.put("videoAgeMs", n.lastVideoAgeMs());
                out.put("ctrlFromIp", n.fromIp());
                out.put("ctrlFromPort", n.fromPort());
                synchronized (CTRL_LOCK) {
                    out.put("ctrlRx", ctrlRx);
                    out.put("ctrlPend", CTRL.size());
                    out.put("ctrlDropped", ctrlDropped);
                }
                if (n.error().length() > 0) {
                    out.put("netError", n.error());
                }
            }
            if (a != null) {
                out.put("capFrames", a.stat("capFrames"));
                out.put("capErrors", a.stat("capErrors"));
                out.put("playFrames", a.stat("playFrames"));
                out.put("underruns", a.stat("underruns"));
                out.put("drops", a.stat("drops"));
                out.put("queue", a.stat("queue"));
                if (a.error().length() > 0) {
                    out.put("audioError", a.error());
                }
            }
            if (lastError.length() > 0) {
                out.put("lastError", lastError);
            }
            for (int i = 0; i < 2; i++) {
                VideoEngine v = videos[i];
                if (v == null) {
                    continue;
                }
                JSONObject o = new JSONObject();
                o.put("cam", v.cam());
                o.put("w", v.width());
                o.put("h", v.height());
                o.put("encFrames", v.stat("encFrames"));
                o.put("encBytes", v.stat("encBytes"));
                o.put("encErrors", v.stat("encErrors"));
                o.put("encMs", v.stat("encMs"));
                o.put("decFrames", v.stat("decFrames"));
                o.put("decLastMs", v.stat("decLastMs"));
                o.put("decDrops", v.stat("decDrops"));
                o.put("decErrors", v.stat("decErrors"));
                o.put("decMs", v.stat("decMs"));
                o.put("torch", v.torch());
                o.put("decodeOnly", v.decodeOnly());
                try {
                    Surface rs = v.remoteSurface();
                    o.put("remoteValid", rs != null && rs.isValid());
                    o.put("remoteHash", rs == null ? 0 : rs.hashCode());
                } catch (Throwable ignore) {
                }
                if (v.error().length() > 0) {
                    o.put("error", v.error());
                }
                if (videoCsd[i].length() > 0) {
                    o.put("csd", videoCsd[i]);
                }
                out.put("video" + i, o);
            }
            out.put("ok", true);
        } catch (Throwable e) {
            try {
                out.put("ok", false);
                out.put("error", describe(e));
            } catch (Throwable ignore) {
            }
        }
        return out.toString();
    }

    public static String stop() {
        audioStopQuiet();
        videoStopQuiet();
        RtcNet n = net;
        net = null;
        if (n != null) {
            try {
                n.stop();
            } catch (Throwable ignore) {
            }
        }
        synchronized (CTRL_LOCK) {
            CTRL.clear();
        }
        return "{\"ok\":true}";
    }

    private static String describe(Throwable e) {
        String msg = e.getMessage();
        return e.getClass().getSimpleName() + (msg == null ? "" : ": " + msg);
    }
}
