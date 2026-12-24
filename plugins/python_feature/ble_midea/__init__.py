# -*- coding: utf-8 -*-
"""美的空调 BLE 直连（开发用包结构）。

线上部署的仍是单文件 ``plugins/python_feature/feature_midea.py``：
本包是**唯一编辑入口**，改完执行 ``generate_single_file.py --check`` 校验、
``-f`` 拼回单文件。

模块划分（组装顺序即此顺序）：
    base    基础工具：会话缓存、日志、主线程投递、Toast
    aes     AES-128（纯 Python）
    ccm     AES-128-CCM（L=7、tag=8）
    kdf     HKDF-SHA256 + P-256 ECDH
    frames  三层帧编解码 + 握手状态机
    ac      空调业务帧：状态模型、控制/属性帧
    bridge  Java 桥：DEX 动态加载、dynamic_proxy 缓存
    link    BleLink：扫描 / GATT 连接
    engine  协议引擎（后台线程）
    ui      界面公共资源（配色、代理工厂）
    page    原生界面 _Page
    auto    自动连接配置与扫描启动
    api     对外入口（build_view / RPC）

为包导入而新增的每一行都带 ``@pkg`` 标记，组装时会整行剔除，
因此单文件与拆分前逐字节一致。
"""
from . import base, aes, ccm, kdf, frames, ac, bridge, link, engine, ui, page, auto, api
from .api import (
    build_view,
    release_page,
    close_page,
    init,
    on_activity_result,
    state,
    get_auto,
    set_auto,
    clear_auto,
    scan,
    connect,
    disconnect,
    refresh,
    power,
    mode,
    temperature,
    fan,
    swing,
    wind_angle,
    query_angle,
    feature,
    timing,
    curve_start,
    curve_stop,
    curve_watchdog,
    open_midea,
    _rpc,
    _launch_host,
)

__all__ = [
    "build_view",
    "release_page",
    "close_page",
    "init",
    "on_activity_result",
    "state",
    "get_auto",
    "set_auto",
    "clear_auto",
    "scan",
    "connect",
    "disconnect",
    "refresh",
    "power",
    "mode",
    "temperature",
    "fan",
    "swing",
    "wind_angle",
    "query_angle",
    "feature",
    "timing",
    "curve_start",
    "curve_stop",
    "curve_watchdog",
    "open_midea",
]
