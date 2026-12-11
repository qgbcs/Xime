# -*- coding: utf-8 -*-
"""xime_record —— 安卓环境声阈值录音（VAD 门控，仅有声段写盘）。

采集与编码全部在 app 侧的麦克风前台服务 `MicVadService` 里完成，本模块只是
RPC 侧的薄封装：

    import xime_record as r
    r.start()                      # 默认 /sdcard/msc，AAC-LC 32kbps 16k 单声道
    r.start(start_db=-40, hangover_s=3)
    r.status()                     # 运行状态 / 当前电平 / 已生成文件
    r.stop()

原理：AudioRecord(16k/mono/16bit) 单流采集 → 每 40ms 帧算 RMS(dBFS)
→ 双阈值 + 迟滞 + hangover + pre-roll 判活 → 仅活跃段用 MediaCodec(AAC-LC)
+ MediaMuxer 写 .m4a；无声期间不建文件、不编码。

耗电：服务只在 `start()` 被调用时创建；未开启录音（包括 RPC 未启动）时
本模块不会创建任何对象、线程或唤醒锁，对耗电与系统性能零影响。
"""

import json

# Kotlin 侧入口：companion 里的 @JvmStatic，Chaquopy 可直接 jclass 调用
SERVICE_CLASS = "com.kingzcheung.xime.service.MicVadService"
DIR_DEFAULT = "/sdcard/msc"


def _jclass(name):
    from java import jclass
    return jclass(name)


def _app():
    return _jclass("com.chaquo.python.Python").getPlatform().getApplication()


def _loads(text):
    try:
        return json.loads(str(text))
    except Exception as exc:  # 只降级：把原始返回当错误信息透出
        return {"ok": False, "running": False, "last_error": "%s: %s" % (type(exc).__name__, str(text)[:200])}


def start(**params):
    """启动阈值录音。参数同 Kotlin 侧：dir / rate / frame_ms / start_db /
    stop_db / hangover_s / preroll_s / min_len_s / max_len_s / bitrate / prefix。"""
    params.setdefault("dir", DIR_DEFAULT)
    return _loads(_jclass(SERVICE_CLASS).start(_app(), json.dumps(params)))


def status():
    """查询运行状态；未启动时返回 running=False，不会创建录音对象。"""
    return _loads(_jclass(SERVICE_CLASS).status())


def stop():
    """停止录音并结束前台服务。"""
    return _loads(_jclass(SERVICE_CLASS).stop(_app()))


def pause():
    """暂停采集但保留前台服务（拔电急停用，恢复不需新的前台启动许可）。"""
    return _loads(_jclass(SERVICE_CLASS).pause(_app()))


def resume(**params):
    """在已存在的前台服务上恢复采集；服务不在时自动降级为前台启动。"""
    params.setdefault("dir", DIR_DEFAULT)
    return _loads(_jclass(SERVICE_CLASS).resume(_app(), json.dumps(params)))
