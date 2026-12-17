"""浏览器实时双向编辑服务器文件；可直接 import，由已在运行的 server_http RPC 服务打开。

无需命令行启动：只要服务器（server_mqtt.py / server_http.py）已在跑，浏览器访问
URL 即代码，等价于执行 ``import realtime_editor;realtime_editor.html(response,file='/tmp/txt')``：

    http://192.168.1.12:1177/import%20realtime_editor;realtime_editor.html(response,file=/tmp/txt)

路径可不加引号：server_http.handle_rpc 对整段语法错误的代码有裸路径救援，
会把表达式起始位置的 /tmp/txt、C:/x/y 自动补引号后重试。

打开不存在的路径默认只提示“文件不存在”，不会自动创建；只有 new=True 才自动
创建（含父目录）。同一文件多次打开复用同一 Editor，多个标签页互相同步；不同文件
各得独立 WebSocket 路由 /ws/realtime_editor/<md5前12位>，
处理函数在首次打开时动态注册进 server_http.RPCRequestHandler.websocket_handlers
（类属性字典，请求期实时可见），因此模块被 URL import 的同时即可收 WebSocket
连接，不依赖启动参数 websocket_handler，也无需重启服务。

编辑页默认显示行号（与正文同字体同行高，随滚动同步，行数变化自动重建、宽度按位数自适应，
正文不软换行以免行号错位）；底部状态栏实时显示光标所在行/列（有选区时附带选中字数）。
状态栏最右侧的“文件树”按钮可让右侧整列（上下顶格）显示/隐藏当前文件所在目录的树状浏览，
点目录展开子目录、点文件在本页打开另一个文件；目录列表走同一条 WebSocket（type=tree），
允许的树根只由服务端登记（html 的 tree_root 或缺省目录），WS 消息里伪造 root 一律忽略，
浏览器改 rootDir 或直接发帧都只能看到登记过的目录；每行右侧显示大小与修改时间。
html(p, 文件, show_tree=True, tree_root=路径) 可指定文件树默认展开与树顶层目录；树里点文件
跳转时下个页面自动带上这两个参数，继续显示同一棵树并逐层展开到刚打开的文件。
第一个参数若是已存在的目录，则不打开文件，直接进入目录浏览模式（正文区只留提示，
文件树仍固定显示在右侧同宽的一列，不铺满整页）。
编辑页底部在文件名后显示可读权限（如 rw-r--r-- (644)）。写盘是写合并的：内存里的
content/revision 才是权威状态，一次 edit 只改内存并立即广播，落盘由后台线程防抖
（静止 0.5s 后刷，持续输入最长 2s，连接关闭时尽力刷一次），所以状态栏区分“已同步 ·
待落盘”和“已落盘 rN”；写盘仍是临时文件原子替换 + 权限 chmod 还原，Linux 下不会
因编辑把 755/600 改成 umask 默认值；权限读不到时显示“权限 --”，不影响打开与保存。
页面发送防抖 300ms（blur/切标签/关页面立即补发），协同更新能算出行级增量时只广播
patch（{at,del,ins}，客户端倒序应用并保光标），算不动或对不上版本时退回全量 content
或让客户端要一次快照（type=sync）。

RPC 入口（p / response 由 server_http.handle_rpc 注入）：
    realtime_editor.html(p)                  编辑默认文件 default_file
    realtime_editor.html(p, '/tmp/txt')      位置参数亦可
    realtime_editor.html(p, '/tmp/new', new=True)   不存在时先自动创建
    realtime_editor.status(p)                列出已打开文件、ws 路由、客户端数、revision

命令行独立跑（兼容旧用法）：
    python realtime_editor.py 文本文件 [--port 1133] [--host 0.0.0.0]
"""
import argparse
import difflib
import hashlib
import json
import logging
import os
import stat
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import server_http

logger = logging.getLogger(__name__)

# html(p) 未传 file 时编辑的文件；main() 会把它替换成命令行参数
default_file = 'realtime_editor.txt'

# 文件树单层最多返回多少项：目录里几百上千个文件时截断，页面提示剩余数量
TREE_ENTRY_LIMIT = 200

# 写合并（write-behind）：内存是权威状态，edit 只改内存 + 立即广播，磁盘由
# 后台线程防抖落盘——静止 FLUSH_DEBOUNCE 秒后刷，持续输入时最长延迟 FLUSH_MAX_DELAY 秒
FLUSH_DEBOUNCE = 0.5
FLUSH_MAX_DELAY = 2.0
FLUSH_TICK = 0.1

# 增量广播上限：超过这个体量退回全量 content（SequenceMatcher 在大文件上代价高，
# 宁可多发几 MB 也不能慢请求拖住协同）
PATCH_MAX_CHARS = 200000
PATCH_MAX_LINES = 4000

BOM_UTF8 = b'\xef\xbb\xbf'


class EditorLoadError(Exception):
    """文件读不出来、或不是可编辑的 UTF-8 文本。

    html() 捕到它渲染友好提示页，而不是把 UnicodeDecodeError 抛成 RPC 500；
    watch() 也捕它，外部把文件改成二进制时只告警、不断开编辑连接。
    """

    def __init__(self, path, reason):
        super().__init__(f'{path}: {reason}')
        self.path = path
        self.reason = reason


def _content_hash(text):
    """内容指纹（sha1 前 12 位），只用于日志/status/协议里比对，不参与判重。"""
    try:
        return hashlib.sha1(text.encode('utf-8')).hexdigest()[:12]
    except Exception:
        return None

# str(绝对路径) -> Editor；同一文件的多次打开复用同一实例
_editors = globals().setdefault('_editors', {})  # setdefault 防 importlib.reload：reload 复用同一模块 __dict__ 重执行顶层，普通赋值把名字重绑到空 dict——已开编辑器（带活 WS 推送连接）变孤儿、同一文件再开时新建第二个 Editor 双实例并发写
_editors_lock = globals().setdefault('_editors_lock', threading.RLock())  # 锁必须与表一起 setdefault：reload 重造新锁对象后，已攥旧锁的线程与拿新锁的线程互不排斥、同时进临界区


def _mode_info(path):
    """读取文件权限，返回 (rwxrwxrwx 可读串, 三位八进制串)。

    权限取不到（文件不存在、stat 被拒、平台不支持等）时返回 (None, None)，
    让页面显示“权限 --”，而不是让加载/保存流程抛异常。
    """
    try:
        bits = stat.S_IMODE(os.stat(path).st_mode)
    except Exception:
        return None, None
    try:
        # filemode 首字符是文件类型（- / d / l ...），这里只要后九位权限
        readable = stat.filemode(stat.S_IFREG | bits)[1:]
    except Exception:
        readable = None
    try:
        octal = format(bits, '03o')
    except Exception:
        octal = None
    return readable, octal


def _content_patch(old, new):
    """按行算增量，返回 [{at, del, ins}]（at/del 是**旧文本**里的字符坐标）。

    其他客户端倒序应用即可：先改高位，前面 op 的旧坐标就不会被前面改动挪掉。
    算不动或收益不明（文件太大、行太多）返回 None，由调用方退回全量 content。
    """
    if not isinstance(old, str) or not isinstance(new, str) or old == new:
        return None
    if max(len(old), len(new)) > PATCH_MAX_CHARS:
        return None
    old_lines = old.splitlines(keepends=True)
    new_lines = new.splitlines(keepends=True)
    if max(len(old_lines), len(new_lines)) > PATCH_MAX_LINES:
        return None
    starts = [0]
    total = 0
    for line in old_lines:
        total += len(line)
        starts.append(total)
    try:
        opcodes = difflib.SequenceMatcher(
            None, old_lines, new_lines, autojunk=False).get_opcodes()
    except Exception:
        return None
    ops = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == 'equal':
            continue
        at = starts[i1]
        ops.append({'at': at, 'del': starts[i2] - at, 'ins': ''.join(new_lines[j1:j2])})
    return ops or None


PAGE = r'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Realtime Editor</title>
<style>
:root { color-scheme: dark; --bg: #121619; --panel: #1b2226; --line: #344047; --text: #e8eeee; --muted: #91a1a5; --accent: #58c4b2; }
* { box-sizing: border-box; }
html, body { height: 100%; margin: 0; background: var(--bg); color: var(--text); font-family: ui-monospace, SFMono-Regular, Consolas, monospace; }
body { display: flex; flex-direction: column; overflow: hidden; }
header { height: 44px; flex: 0 0 44px; display: flex; align-items: center; padding: 0 16px; border-bottom: 1px solid var(--line); background: var(--panel); }
.title { font-size: 14px; font-weight: 700; letter-spacing: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 0 1 auto; min-width: 0; }
#mode { flex: 0 0 auto; white-space: nowrap; }
#row { flex: 1 1 auto; display: flex; min-height: 0; }
/* 目录模式（第一个参数是目录）：不打开文件，正文区只留提示，文件树仍在右侧同宽显示 */
#row.tree-only #gutter, #row.tree-only #editor { display: none; }
#row.tree-only main { align-items: center; justify-content: center; }
#row.tree-only main::after { content: '从右侧文件树选择文件'; color: #5f7176; font-size: 13px; }
main { flex: 1 1 auto; display: flex; min-height: 0; padding: 18px 0 0; overflow: hidden; background: #101416; }
/* 文件浏览树：右侧整列，上下顶格（从 header 下沿到 footer 上沿），默认隐藏 */
#tree { flex: 0 0 340px; min-width: 180px; max-width: 60vw; overflow: auto; padding: 6px 0; border-left: 1px solid var(--line); background: #161d21; font-size: 12px; scrollbar-width: thin; scrollbar-color: rgba(145, 161, 165, 0.35) transparent; }
#tree[hidden] { display: none; }
.tree-row { display: flex; align-items: center; gap: 4px; padding: 2px 10px; white-space: nowrap; cursor: pointer; user-select: none; color: var(--muted); }
.tree-row:hover { background: rgba(88, 196, 178, 0.10); color: var(--text); }
.tree-row.current { color: var(--accent); }
.tree-row.error { color: #ee8f82; cursor: default; }
.tree-arrow { flex: 0 0 10px; text-align: center; opacity: 0.75; }
/* 名字占满剩余宽度并省略号截断，大小/修改时间靠右固定列宽，行高不因内容跳动 */
.tree-name { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
.tree-size { flex: 0 0 6ch; text-align: right; color: #6d7d82; }
.tree-time { flex: 0 0 11ch; text-align: right; margin-left: 6px; color: #6d7d82; }
.tree-children[hidden] { display: none; }
/* 行号栏与 textarea 保持同一 font/line-height；垂直内边距由 main 提供，
   两边行首 y 完全一致，只需按 scrollTop 平移行号即可对齐 */
#gutter { flex: 0 0 auto; overflow: hidden; padding: 0 10px 0 12px; border-right: 1px solid var(--line); color: #5f7176; text-align: right; user-select: none; font: 14px/1.6 ui-monospace, SFMono-Regular, Consolas, monospace; tab-size: 4; }
#gutter-lines { white-space: pre; will-change: transform; }
#editor { flex: 1 1 auto; min-width: 0; resize: none; border: 0; outline: 0; padding: 0 20px; color: var(--text); background: transparent; font: 14px/1.6 ui-monospace, SFMono-Regular, Consolas, monospace; tab-size: 4; white-space: pre; overflow: auto; scrollbar-width: thin; scrollbar-color: rgba(145, 161, 165, 0.35) transparent; }
/* 滚动条半透明：轨道透明让底色透出，滑块低不透明度不抢眼 */
#editor::-webkit-scrollbar { width: 10px; height: 10px; }
#editor::-webkit-scrollbar-track { background: transparent; }
#editor::-webkit-scrollbar-thumb { background: rgba(145, 161, 165, 0.3); background-clip: content-box; border: 2px solid transparent; border-radius: 5px; }
#editor::-webkit-scrollbar-thumb:hover { background: rgba(145, 161, 165, 0.55); background-clip: content-box; }
#editor::-webkit-scrollbar-corner { background: transparent; }
footer { height: 30px; flex: 0 0 30px; display: flex; align-items: center; gap: 18px; padding: 0 12px; border-top: 1px solid rgba(52, 64, 71, 0.7); color: var(--muted); background: rgba(17, 23, 26, 0.88); backdrop-filter: blur(6px); font-size: 12px; flex-wrap: nowrap; overflow: hidden; }
footer > span { white-space: nowrap; }
#state { color: var(--accent); } .error { color: #ee8f82 !important; }
#caret { white-space: nowrap; }
#tree-toggle { flex: 0 0 auto; margin-left: auto; height: 22px; padding: 0 10px; border: 1px solid var(--line); border-radius: 4px; background: transparent; color: var(--muted); font: inherit; font-size: 12px; cursor: pointer; white-space: nowrap; }
#tree-toggle:hover, #tree-toggle.active { color: var(--text); border-color: var(--accent); }
/* 冲突时的两个显式选择：保留本地内容 / 采用服务端内容 */
#conflict-bar { flex: 0 0 auto; display: flex; gap: 6px; margin-left: auto; }
#conflict-bar[hidden] { display: none; }
#conflict-bar button { height: 22px; padding: 0 10px; border: 1px solid #ee8f82; border-radius: 4px; background: transparent; color: #ee8f82; font: inherit; font-size: 12px; cursor: pointer; white-space: nowrap; }
#conflict-bar button:hover { background: rgba(238, 143, 130, 0.12); }
</style>
</head>
<body>

<div id="row">
<main>
<div id="gutter" aria-hidden="true"><div id="gutter-lines">1</div></div>
<textarea id="editor" spellcheck="false" autofocus wrap="off"></textarea>
</main>
<aside id="tree" hidden><div id="tree-body"></div></aside>
</div>
<footer><span id="state">连接中...</span><span id="latency">延迟 --</span><span id="server-time">服务器时间 --</span><span id="caret">行 1, 列 1</span> <div class="title" id="filename"></div><span id="mode">权限 --</span> <span id="filetext">__FILE_TEXT__</span> <span id="conflict-bar" hidden><button id="conflict-mine" type="button" title="用本地内容覆盖服务端版本">保留我的</button><button id="conflict-theirs" type="button" title="放弃本地内容，采用服务端版本">用服务端</button></span> <button id="tree-toggle" type="button" title="显示/隐藏同目录文件树">文件树</button></footer>
<script>
const fileName = __FILE_NAME__;
document.title = fileName + ' - Realtime Editor';   // 标签页以正在编辑的文件名开头，多标签一眼区分
// 本页对应的 WebSocket 路由，按文件分发：/ws/realtime_editor/<md5前12位>
const wsPath = __WS_PATH__;
const fileMode = __FILE_MODE__;
const fileModeOctal = __FILE_MODE_OCTAL__;
// 文件树：根目录、默认是否展开、要逐层展开到当前文件的目录链，全部由服务端按
// html(p, 文件, show_tree=?, tree_root=?) 注入；rootDir 缺省是文件所在目录
const rootDir = __TREE_ROOT__;
const treeVisible = __TREE_VISIBLE__;
const treeOnly = __TREE_ONLY__;      // true = 参数是目录，只浏览不编辑
const treeReveal = __TREE_REVEAL__;
const openPrefix = __OPEN_PREFIX__;  // RPC 代码前缀（如 '/-'），用于拼打开其他文件的 URL
const editor = document.getElementById('editor');
const state = document.getElementById('state');
const latency = document.getElementById('latency');
const serverTime = document.getElementById('server-time');
const modeText = document.getElementById('mode');
const gutter = document.getElementById('gutter');
const gutterLines = document.getElementById('gutter-lines');
const caretText = document.getElementById('caret');
document.getElementById('filename').textContent = fileName;
const treePanel = document.getElementById('tree');
const treeBody = document.getElementById('tree-body');
const treeToggle = document.getElementById('tree-toggle');
let socket;
let revision = 0;
let reconnectTimer;
let localChange = false;
let gutterTotal = 0;
// 文件树：目录路径 -> 该目录的子项容器；根目录直接挂在 treeBody 上
const treeChildren = new Map([[rootDir, treeBody]]);
const treeExpanders = new Map();   // 目录路径 -> 展开函数（供“定位到当前文件”链式展开）
const treePending = new Set();
let treeRevealQueue = treeReveal.slice();
// Python 字符串字面量：路径里有反斜杠/单引号时也能安全塞进 RPC 代码
function pyStr(text) {
    return "'" + text.replace(/\\/g, '\\\\').replace(/'/g, "\\'") + "'";
}
// URL 里只转义真正会破坏路径的字符：逗号、斜杠、单引号、括号、等号原样显示
// （空格/#/&/?/% 和中文仍然转义，否则地址会被截断或解析错）
function treeUrlEncode(code) {
    return code.replace(/[^A-Za-z0-9\-_.~*'();/:=@,+$]/g, (ch) => encodeURIComponent(ch));
}
// 打开树里的文件/目录：带 show_tree/tree_root，下个页面继续显示同一棵树
function treeOpenUrl(path) {
    // Windows 路径在这里改成 /，Python 侧等价，URL 也不会出现一堆 %5C
    const shown = path.replace(/\\/g, '/');
    const code = 'import realtime_editor;realtime_editor.html(p,' + pyStr(shown)
        + ',show_tree=True,tree_root=' + pyStr(rootDir.replace(/\\/g, '/')) + ')';
    return openPrefix + treeUrlEncode(code);
}
// 目录列表走同一条 WebSocket，避免新增 HTTP 路由；返回 type=tree 的消息
function treeRequest(path) {
    if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: 'tree', path, root: rootDir }));
    } else {
        treePending.delete(path);
    }
}
// 文件大小：目录或取不到大小显示 --，其余按 1024 进位（B/KB/MB/GB）
function treeSizeText(bytes) {
    if (bytes === null || bytes === undefined) return '--';
    const units = ['B', 'KB', 'MB', 'GB', 'TB'];
    let value = bytes, unit = 0;
    while (value >= 1024 && unit < units.length - 1) { value /= 1024; unit += 1; }
    return (unit === 0 ? String(value) : value.toFixed(1)) + units[unit];
}
// 修改时间：本机时区的 MM-DD HH:MM，取不到显示 --
function treeTimeText(seconds) {
    if (!seconds) return '--';
    const d = new Date(seconds * 1000);
    const pad = (n) => String(n).padStart(2, '0');
    return pad(d.getMonth() + 1) + '-' + pad(d.getDate()) + ' ' + pad(d.getHours()) + ':' + pad(d.getMinutes());
}
function treeRow(entry, depth, container) {
    const node = document.createElement('div');
    const row = document.createElement('div');
    row.className = 'tree-row';
    row.style.paddingLeft = (10 + depth * 14) + 'px';
    const arrow = document.createElement('span');
    arrow.className = 'tree-arrow';
    const name = document.createElement('span');
    name.className = 'tree-name';
    name.textContent = entry.name;
    name.title = entry.path;
    const size = document.createElement('span');
    size.className = 'tree-size';
    size.textContent = entry.dir ? '--' : treeSizeText(entry.size);
    const time = document.createElement('span');
    time.className = 'tree-time';
    time.textContent = treeTimeText(entry.mtime);
    row.appendChild(arrow);
    row.appendChild(name);
    row.appendChild(size);
    row.appendChild(time);
    node.appendChild(row);
    if (entry.dir) {
        arrow.textContent = '▸';
        const kids = document.createElement('div');
        kids.className = 'tree-children';
        kids.hidden = true;
        node.appendChild(kids);
        treeChildren.set(entry.path, kids);
        // 首次展开才拉子项，之后靠折叠/展开，不重复请求
        const expand = () => {
            kids.hidden = false;
            arrow.textContent = '▾';
            if (!kids.dataset.loaded && !treePending.has(entry.path)) {
                treePending.add(entry.path);
                treeRequest(entry.path);
            }
        };
        treeExpanders.set(entry.path, expand);
        row.addEventListener('click', () => {
            if (kids.hidden) {
                expand();
            } else {
                kids.hidden = true;
                arrow.textContent = '▸';
            }
        });
    } else {
        if (entry.path === fileName) row.classList.add('current');
        row.addEventListener('click', () => { location.href = treeOpenUrl(entry.path); });
    }
    container.appendChild(node);
}
function treeListing(message) {
    treePending.delete(message.path);
    const kids = treeChildren.get(message.path);
    if (!kids) return;
    kids.dataset.loaded = '1';
    kids.textContent = '';
    const entries = message.entries || [];
    entries.forEach((entry) => treeRow(entry, message.depth || 0, kids));
    // 单层超过服务端上限时只显示前 N 项，这里说明还剩多少（防上千文件卡页面）
    const hidden = (message.total || 0) - entries.length;
    if (hidden > 0) {
        const row = document.createElement('div');
        row.className = 'tree-row';
        row.style.paddingLeft = (10 + (message.depth || 0) * 14) + 'px';
        row.style.cursor = 'default';
        row.textContent = '… 还有 ' + hidden + ' 项未显示（共 ' + message.total + ' 项）';
        kids.appendChild(row);
    }
    if (message.error) {
        const row = document.createElement('div');
        row.className = 'tree-row error';
        row.style.paddingLeft = (10 + (message.depth || 0) * 14) + 'px';
        row.textContent = message.error;
        kids.appendChild(row);
    }
    // 逐层展开到当前文件：每层列表回来后展开下一层，直到文件行出现（带 current 高亮）
    while (treeRevealQueue.length) {
        const next = treeExpanders.get(treeRevealQueue[0]);
        if (!next) break;
        treeRevealQueue.shift();
        next();
    }
}
// 面板在 WebSocket 还没连上时打开，等 onopen 再补请求
function treeEnsureRoot() {
    if (!treePanel.hidden && !treeBody.dataset.loaded && !treePending.has(rootDir)) {
        treePending.add(rootDir);
        treeRequest(rootDir);
    }
}
treeToggle.addEventListener('click', () => {
    treePanel.hidden = !treePanel.hidden;
    treeToggle.classList.toggle('active', !treePanel.hidden);
    treeEnsureRoot();
});
// show_tree=True 的页面（树里点文件跳过来的）默认就把右侧树打开并定位到当前文件
treePanel.hidden = !treeVisible;
treeToggle.classList.toggle('active', treeVisible);
// 目录模式：正文换成提示，文件树仍在右侧同宽显示（不铺满整页）
if (treeOnly) document.getElementById('row').classList.add('tree-only');

// 行号：行数变了才重建文本；宽度按最长行号位数自适应，避免 3→4 位被裁
function renderGutter() {
    const total = editor.value.split('\n').length;
    if (total === gutterTotal) return;
    gutterTotal = total;
    const numbers = new Array(total);
    for (let i = 0; i < total; i++) numbers[i] = i + 1;
    gutterLines.textContent = numbers.join('\n');
    gutter.style.width = 'calc(' + String(total).length + 'ch + 26px)';
}
// 行号栏不自己滚动，靠 translateY 跟随 textarea 的纵向滚动
function syncScroll() {
    gutterLines.style.transform = 'translateY(' + (-editor.scrollTop) + 'px)';
}
// 光标位置：按 \n 切分算行/列（都从 1 开始），有选区时附带选中字数
function updateCaret() {
    const before = editor.value.slice(0, editor.selectionStart);
    const lines = before.split('\n');
    const line = lines.length;
    const column = lines[lines.length - 1].length + 1;
    const selected = editor.selectionEnd - editor.selectionStart;
    caretText.textContent = '行 ' + line + ', 列 ' + column + (selected > 0 ? ' (选中 ' + selected + ' 字)' : '');
}
function refreshView() {
    renderGutter();
    syncScroll();
    updateCaret();
}

function showServerTime(value) {
    if (value) serverTime.textContent = '服务器时间 ' + new Date(value).toLocaleString();
}
// 权限来自服务器每次消息的 mode/mode_octal；null 表示服务器取不到，显示 -- 不报错
function showMode(mode, octal) {
    if (!mode) { modeText.textContent = '权限 --'; return; }
    modeText.textContent = '权限 ' + mode + (octal ? ' (' + octal + ')' : '');
}
showMode(fileMode, fileModeOctal);
function connect() {
    clearTimeout(reconnectTimer);
    socket = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + wsPath);
    socket.onopen = () => { state.textContent = '已连接'; state.className = ''; treeEnsureRoot(); };
    socket.onclose = () => {
        state.textContent = '连接断开，重连中'; state.className = 'error';
        reconnectTimer = setTimeout(connect, 1000);
    };
    socket.onerror = () => { state.textContent = '连接错误'; state.className = 'error'; };
    socket.onmessage = (event) => {
        const message = JSON.parse(event.data);
        showServerTime(message.server_time);
        if (message.mode !== undefined) showMode(message.mode, message.mode_octal);
        if (message.type === 'snapshot') {
            applySnapshot(message);
        } else if (message.type === 'saved') {
            revision = message.revision;
            // 发送后用户又敲了字，就还算“有未确认修改”
            if (editor.value === lastSentContent) localChange = false;
            state.textContent = message.flushed ? '已同步 · 已落盘' : '已同步 · 待落盘';
            state.className = '';
            if (message.sent_at) latency.textContent = '延迟 ' + Math.max(0, performance.now() - message.sent_at).toFixed(0) + ' ms';
        } else if (message.type === 'flushed') {
            flushedRevision = message.revision;
            if (!localChange) { state.textContent = '已落盘 r' + message.revision; state.className = ''; }
        } else if (message.type === 'pong') {
            if (message.sent_at) latency.textContent = '延迟 ' + Math.max(0, performance.now() - message.sent_at).toFixed(0) + ' ms';
        } else if (message.type === 'changed') {
            if (conflict) { requestSync(); return; }   // 冲突期间先不动本地内容
            // 版本对得上才吃增量（patch）或全量；本地还有未确认修改就点单要一次快照
            const baseOk = message.from_revision === revision && !localChange;
            if (baseOk && Array.isArray(message.patch)) {
                applyPatch(message.patch, message.revision);
                state.textContent = '已增量同步其他客户端修改';
            } else if (baseOk && typeof message.content === 'string') {
                replaceContent(message.content);
                revision = message.revision;
                state.textContent = '已同步其他客户端修改';
            } else {
                requestSync();
            }
        } else if (message.type === 'conflict') {
            showConflict(message);
        } else if (message.type === 'tree') {
            treeListing(message);
        } else if (message.type === 'error') {
            state.textContent = message.message; state.className = 'error';
        }
    };
}
// ---------------- 编辑同步：客户端防抖 + 服务端写合并 ----------------
// 每击键只更新界面，300ms 静默后才上传一次全量；blur/切标签/关页面立即补发，
// 不让人因为防抖丢字。服务端把多次 edit 合并成一次落盘。
const SEND_DEBOUNCE = 300;
let sendTimer = null;
let lastSentContent = '';
let flushedRevision = 0;
let syncPending = false;
let syncKeepsLocal = false;
// 本地有用户敲过、但还没成功上传的字：这种时候任何“以服务端为准”的覆盖都是丢数据
function hasUnsent() { return localChange && editor.value !== lastSentContent; }
// 冲突：服务端 revision 已不是本页的基线，等服务端现状 + 用户显式选择
let conflict = null;
const conflictBar = document.getElementById('conflict-bar');
function showConflict(message) {
    conflict = { revision: message.revision, content: message.content };
    conflictBar.hidden = false;
    state.textContent = '编辑冲突：服务端已到 r' + message.revision +
        '（本地基于 r' + message.base_revision + '）';
    state.className = 'error';
}
function clearConflict(hint) {
    conflict = null;
    conflictBar.hidden = true;
    if (hint) { state.textContent = hint; state.className = ''; }
}
function sendEdit() {
    if (sendTimer) { clearTimeout(sendTimer); sendTimer = null; }
    if (!socket || socket.readyState !== WebSocket.OPEN) return;
    // 冲突未裁决前继续上传只会反复触发 conflict，等用户选完再发
    if (conflict) return;
    lastSentContent = editor.value;
    // strict：让服务端校验 revision，不一致就回 conflict，不再无声最后写入获胜
    socket.send(JSON.stringify({ type: 'edit', content: lastSentContent, revision,
                                 strict: true, sent_at: performance.now() }));
    state.textContent = '同步中...';
}
function scheduleSend() {
    if (sendTimer) clearTimeout(sendTimer);
    sendTimer = setTimeout(sendEdit, SEND_DEBOUNCE);
}
function flushSend() {
    if (sendTimer) sendEdit();
}
// 本地已改但增量对不上号时，向服务端要一次全量（避免自己拼错位）
function requestSync() {
    if (syncPending || !socket || socket.readyState !== WebSocket.OPEN) return;
    syncPending = true;
    // 自己还有没上传的字：快照只当“服务端现状”记下来，绝不直接顶掉本地内容
    syncKeepsLocal = hasUnsent() || !!conflict;
    socket.send(JSON.stringify({ type: 'sync' }));
}
// 整体替换文本，尽量保住光标/选区，超长时夹到末尾
function replaceContent(text) {
    const start = editor.selectionStart;
    const end = editor.selectionEnd;
    editor.value = text;
    const limit = text.length;
    editor.setSelectionRange(Math.min(start, limit), Math.min(end, limit));
    refreshView();
}
// 增量应用：op 的 at/del 是旧文本坐标，倒序打补丁；光标按改动量平移
function applyPatch(ops, newRevision) {
    const start = editor.selectionStart;
    const end = editor.selectionEnd;
    const mapPos = (pos) => {
        let shift = 0;
        for (let i = 0; i < ops.length; i++) {
            const op = ops[i];
            if (op.at + op.del <= pos) { shift += op.ins.length - op.del; continue; }
            if (op.at >= pos) break;
            return op.at + shift + Math.min(pos - op.at, op.ins.length);
        }
        return pos + shift;
    };
    const mappedStart = mapPos(start);
    const mappedEnd = mapPos(end);
    let value = editor.value;
    for (let i = ops.length - 1; i >= 0; i--) {
        const op = ops[i];
        value = value.slice(0, op.at) + op.ins + value.slice(op.at + op.del);
    }
    editor.value = value;
    const limit = value.length;
    editor.setSelectionRange(Math.min(mappedStart, limit), Math.min(mappedEnd, limit));
    revision = newRevision;
    refreshView();
}
function applySnapshot(message) {
    if (conflict || syncKeepsLocal || hasUnsent()) {
        // 本地有未上传的字（含重连握手场景）：只记下服务端现状，交给用户裁决，
        // 旧实现会在这里把本地编辑静默吞掉
        conflict = { revision: message.revision, content: message.content };
        conflictBar.hidden = false;
        state.textContent = '本地有未同步修改，服务端已到 r' + message.revision + '：请选择保留哪一份';
        state.className = 'error';
        syncPending = false;
        syncKeepsLocal = false;
        return;
    }
    revision = message.revision;
    if (typeof message.flushed_revision === 'number') flushedRevision = message.flushed_revision;
    replaceContent(message.content);
    syncPending = false;
    localChange = false;
    refreshView();
}
// 冲突裁决：保留我的 = 用服务端最新 revision 做基准重新提交（显式覆盖）
document.getElementById('conflict-mine').addEventListener('click', () => {
    if (!conflict || !socket || socket.readyState !== WebSocket.OPEN) return;
    const base = conflict.revision;
    clearConflict('已用本地内容覆盖服务端 r' + base);
    localChange = true;
    lastSentContent = editor.value;
    socket.send(JSON.stringify({ type: 'edit', content: editor.value, revision: base,
                                 strict: true, sent_at: performance.now() }));
});
// 用服务端 = 放弃本地未同步内容
document.getElementById('conflict-theirs').addEventListener('click', () => {
    if (!conflict) return;
    replaceContent(conflict.content);
    revision = conflict.revision;
    localChange = false;
    clearConflict('已采用服务端内容 r' + revision);
    refreshView();
});
editor.addEventListener('input', () => {
    localChange = true;
    renderGutter();
    updateCaret();
    scheduleSend();
});
editor.addEventListener('blur', flushSend);
document.addEventListener('visibilitychange', () => { if (document.hidden) flushSend(); });
window.addEventListener('beforeunload', flushSend);
editor.addEventListener('scroll', syncScroll);
editor.addEventListener('click', updateCaret);
editor.addEventListener('keyup', updateCaret);
editor.addEventListener('focus', updateCaret);
// 鼠标拖选只产生 selectionchange，不产生 click/keyup，光标列也要跟着动
document.addEventListener('selectionchange', updateCaret);
setInterval(() => {
    if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: 'ping', sent_at: performance.now() }));
    }
}, 1000);
refreshView();
connect();
</script>
</body>
</html>'''


class Editor:
    def __init__(self, path, new=False, tree_only=False, tree_root=None):
        self.path = Path(path).expanduser().resolve()
        # tree_only：path 是目录，只提供文件树浏览（无正文、不可编辑）
        self.tree_only = tree_only
        # 仅 new=True 时自动创建（含父目录），等价 nano 新文件；默认不碰磁盘，
        # 不存在的文件交由调用方提示，避免只是打开一个路径就凭空造出空文件
        if new and not tree_only and not self.path.exists():
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text('', encoding='utf-8')
        # 按文件内容分发独立 ws 路由；md5 保证 URL 安全且跨进程稳定
        seed = ('tree:' if tree_only else '') + str(self.path)
        self.ws_path = '/ws/realtime_editor/' + hashlib.md5(seed.encode('utf-8')).hexdigest()[:12]
        self.lock = threading.RLock()
        self.clients = set()
        self.revision = 0
        # 编码保真：内存里的 content 一律是 LF 的 str（textarea 也只认 \n），
        # 原文件的 BOM 与换行风格记下来，落盘时原样还原，不做平台翻译
        self.bom = False
        self.newline = '\n'
        self.content = '' if tree_only else self._read()
        self.content_hash = _content_hash(self.content)
        self.disk_hash = None
        self.signature = self._signature()
        self.pending_signature = None
        # 文件树允许的根：只由服务端（html 的 tree_root / 缺省目录）登记，
        # 客户端 WS 消息里的 root 必须落在其中之一，否则回落到默认根
        self.allowed_roots = set()
        self.allow_tree_root(tree_root or (self.path if tree_only else self.path.parent))
        # 写合并状态：content/revision 是权威内存状态，flushed_revision 是已落盘的版本
        self.flushed_revision = 0
        self.dirty = False
        self.first_dirty = None
        self.last_change = 0.0
        self.save_error = None
        self.flush_stop = threading.Event()
        self.logger = logging.getLogger(__name__)
        threading.Thread(target=self._flush_loop,
                         name=f'RealtimeEditorFlush-{self.path.name}', daemon=True).start()
        self.logger.info(f"Editor initialized for file: {self.path}")

    def allow_tree_root(self, root):
        """登记一个允许浏览的树根；非目录/解析失败只返回 None，不抛异常。

        客户端能自己写消息里的 root，所以采纳前必须和这里登记过的根比对：
        相等或位于其下才认，杜绝 ``{"type":"tree","root":"/"}`` 遍历整台机器。
        """
        try:
            candidate = Path(root).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            return None
        if not candidate.is_dir():
            return None
        self.allowed_roots.add(candidate)
        return candidate

    def _read(self):
        """按字节读入，返回 LF 化的 str；同时记下 BOM 与原始换行风格。

        直接用 read_text() 会被 universal newlines 与平台的 newline 翻译双重
        改写：Linux 编辑 CRLF 文件会静默变 LF、Windows 编辑 LF 文件变 CRLF。
        这里先 read_bytes，自己判 BOM / 换行 / 是否二进制，落盘时再还原。
        不是 UTF-8 或含 NUL 抛 EditorLoadError，由调用方转成提示页/告警。
        """
        try:
            data = self.path.read_bytes()
        except OSError as e:
            raise EditorLoadError(self.path, f'读取失败: {e.strerror or e}') from e
        if b'\x00' in data:
            raise EditorLoadError(self.path, '含 NUL 字节，像是二进制文件，不支持在线编辑')
        self.bom = data.startswith(BOM_UTF8)
        try:
            text = data[len(BOM_UTF8) if self.bom else 0:].decode('utf-8')
        except UnicodeDecodeError as e:
            raise EditorLoadError(
                self.path,
                f'不是 UTF-8 文本（第 {e.start} 字节解码失败: {e.reason}），'
                f'可能是其他编码或二进制文件') from e
        if '\r\n' in text:
            self.newline = '\r\n'
        elif '\r' in text and '\n' not in text:
            self.newline = '\r'
        else:
            self.newline = '\n'
        return text.replace('\r\n', '\n').replace('\r', '\n')

    def _signature(self):
        try:
            stat = self.path.stat()
            return stat.st_mtime_ns, stat.st_size
        except FileNotFoundError:
            return None

    def _message(self, message_type, **values):
        mode, mode_octal = _mode_info(self.path)  # 每次都取，外部 chmod 也能随 ping/pong 秒级刷到页面
        return json.dumps({
            'type': message_type,
            'revision': self.revision,
            # 内容指纹：握手/快照/落盘各带一次，方便两端和 status 对账
            'hash': getattr(self, 'content_hash', None),
            'newline': 'CRLF' if getattr(self, 'newline', '\n') == '\r\n' else (
                'CR' if getattr(self, 'newline', '\n') == '\r' else 'LF'),
            'bom': bool(getattr(self, 'bom', False)),
            'server_time': datetime.now(timezone.utc).isoformat(),
            'mode': mode,
            'mode_octal': mode_octal,
            **values,
        }, ensure_ascii=False)

    def _tree(self, path, root=None):
        """文件树：列出 path 目录的直接子项（目录优先），root 之外的一律拒绝。

        root 来自 html(..., tree_root=...)（页面每层请求都会带上），缺省是
        当前文件所在目录；目标目录必须落在 root 之下，避免 ../ 遍历整台机器。
        列目录失败（权限、被删）只让这一层显示错误，不影响编辑主流程。
        单层最多返回 TREE_ENTRY_LIMIT 项，超出时带上 total，由页面提示
        “还有 N 项未显示”，避免上千文件的目录把一条 WS 消息撑爆。
        """
        # 旧实例（reload 之前创建、还挂在 _editors / 已注册 ws 路由上）没有
        # tree_only / allowed_roots 属性，一律按文件模式 + 默认根处理：
        # 文件树是附加功能，不能抛异常
        tree_only = getattr(self, 'tree_only', False)
        natural_root = self.path if tree_only else self.path.parent
        allowed = getattr(self, 'allowed_roots', None) or {natural_root}
        root_path = natural_root
        if root:
            try:
                candidate = Path(root).expanduser().resolve()
            except (OSError, RuntimeError, ValueError):
                candidate = None
            # 只认服务端登记过的根及其子目录；客户端说 root='/' 一律无效
            if candidate is not None and candidate.is_dir() and any(
                    candidate == base or base in candidate.parents for base in allowed):
                root_path = candidate
        try:
            target = Path(path).expanduser().resolve() if path else root_path
        except (OSError, RuntimeError, ValueError):
            target = root_path
        if target != root_path and root_path not in target.parents:
            target = root_path
        try:
            depth = len(target.relative_to(root_path).parts)
        except ValueError:
            target, depth = root_path, 0
        entries = []
        error = None
        try:
            children = list(target.iterdir())
        except OSError as e:
            children = []
            error = f'无法读取目录: {e.strerror or e}'
        for child in sorted(children, key=lambda c: (not c.is_dir(), c.name.lower())):
            if child.name.endswith('.realtime-editor.tmp'):
                continue  # 保存期间的临时文件不显示
            try:
                is_dir = child.is_dir()
            except OSError:
                is_dir = False
            # 大小/修改时间取不到（权限、竞态删除）就给 None，页面显示 --，不影响列目录
            size = mtime = None
            try:
                info = child.stat()
                size = None if is_dir else info.st_size
                mtime = info.st_mtime
            except OSError:
                pass
            entries.append({'name': child.name, 'path': str(child), 'dir': is_dir,
                            'size': size, 'mtime': mtime})
        total = len(entries)
        return self._message('tree', root=str(root_path), path=str(target), depth=depth,
                             entries=entries[:TREE_ENTRY_LIMIT], total=total,
                             error=error,
                             current='' if tree_only else str(self.path))

    # 增加 exclude 参数，用于在广播时跳过某个特定的客户端
    def broadcast(self, message, exclude=None):
        with self.lock:
            clients = tuple(self.clients)
        self.logger.debug(f"Broadcasting message type '{json.loads(message).get('type')}' to {len(clients)} client(s)")
        failed = []
        for client in clients:
            if client == exclude:
                continue
            try:
                client.send(message)
            except OSError:
                failed.append(client)
        if failed:
            with self.lock:
                self.clients.difference_update(failed)
            self.logger.warning(f"Removed {len(failed)} failed client(s) during broadcast")

    def _write_disk(self, content):
        """把一段内容原子落盘：临时文件 + 还原权限 + os.replace；失败直接抛异常。

        只负责磁盘写入，不碰内存状态（content / revision / signature 由调用方
        在锁内更新），因此可以被后台落盘线程在锁外调用。
        """
        temporary = self.path.with_name('.' + self.path.name + '.realtime-editor.tmp')
        # os.replace 会把临时文件这个新 inode 换到目标路径上，权限按当前 umask
        # （通常 644）重建。Linux 上原文件若是 755/600/…，编辑一次就被永久改掉。
        # 先记住原权限，写完临时文件后 chmod 回原值，再原子替换；取不到权限或
        # chmod 失败时只告警，仍按默认权限保存，不能因此让编辑功能报错。
        target_mode = None
        try:
            target_mode = stat.S_IMODE(os.stat(self.path).st_mode)
        except Exception:
            pass
        try:
            # 二进制写：内存里是 LF，先按原文件风格还原换行，再补回 BOM，
            # 避免 write_text 在 Windows 上把 \n 又翻成 \r\n
            text = content
            newline = getattr(self, 'newline', '\n')
            if newline != '\n':
                text = text.replace('\n', newline)
            payload = text.encode('utf-8')
            if getattr(self, 'bom', False):
                payload = BOM_UTF8 + payload
            temporary.write_bytes(payload)
            if target_mode is not None:
                try:
                    os.chmod(temporary, target_mode)
                except Exception as e:
                    self.logger.warning(f"恢复文件权限 0o{target_mode:o} 失败（继续保存）: {e}")
            os.replace(temporary, self.path)
        except Exception:
            # 失败必须清掉临时文件：目标只读时临时文件已被 chmod 成同样的只读，
            # 留着它下一次重试连 write_text 都过不去，永远补写不上
            try:
                os.chmod(temporary, stat.S_IWRITE | stat.S_IREAD)
                temporary.unlink()
            except Exception:
                pass
            raise

    def _changed_message(self, previous, previous_revision):
        """给其他客户端的更新消息：能算出行级增量就只发 patch，否则退回全量。"""
        patch = _content_patch(previous, self.content)
        if patch is None:
            return self._message('changed', from_revision=previous_revision,
                                 content=self.content)
        return self._message('changed', from_revision=previous_revision, patch=patch)

    def _flush_loop(self):
        """后台落盘线程：每 FLUSH_TICK 检查一次是否该刷盘。"""
        while not self.flush_stop.wait(FLUSH_TICK):
            try:
                self._maybe_flush()
            except Exception:
                self.logger.exception('落盘线程异常（下个周期重试，编辑连接不受影响）')

    def _maybe_flush(self, force=False):
        """把内存里的最新内容写盘（防抖 + 最长延迟）；返回是否真的写了。

        写失败只降级：保留 dirty 让下个周期重试，并给在线客户端发一条错误，
        不会断开连接、也不会丢内存里的编辑。
        """
        with self.lock:
            if not self.dirty:
                return False
            now = time.monotonic()
            if not force and now - self.last_change < FLUSH_DEBOUNCE \
                    and now - (self.first_dirty or now) < FLUSH_MAX_DELAY:
                return False
            content, revision = self.content, self.revision
        try:
            self._write_disk(content)
        except Exception as e:
            error = f'{type(e).__name__}: {e}'
            self.logger.warning(f"落盘失败（连接保持，稍后重试）: {error}")
            with self.lock:
                # 退避一个防抖窗口再试，并重置最长延迟计时：否则持续失败会每 0.1s
                # 重试一次，把日志和磁盘都刷爆
                self.last_change = time.monotonic()
                self.first_dirty = self.last_change
                first_seen = self.save_error != error
                self.save_error = error
            if first_seen:
                self.broadcast(self._message('error', message='保存失败: ' + error))
            return False
        with self.lock:
            self.flushed_revision = revision
            if self.revision == revision:      # 期间没有新编辑才清 dirty
                self.dirty = False
                self.first_dirty = None
            self.save_error = None
            self.signature = self._signature()
            # 落盘成功：记下这一版磁盘指纹，和内存指纹对账用
            self.disk_hash = _content_hash(content)
            message = self._message('flushed', revision=revision,
                                    disk_hash=self.disk_hash)
        self.logger.info(f"已落盘 revision={revision} chars={len(content)}")
        self.broadcast(message)
        return True

    def flush_best_effort(self):
        """WS 关闭/退场时尽力刷一次，任何异常都不外抛。"""
        try:
            self._maybe_flush(force=True)
        except Exception:
            self.logger.exception('关闭连接时落盘失败')

    def websocket(self, connection, _request):
        with self.lock:
            self.clients.add(connection)
            connection.send(self._message('snapshot', content=self.content,
                                         flushed_revision=self.flushed_revision))
        self.logger.info(f"WebSocket connection established, client count: {len(self.clients)}")
        try:
            while True:
                raw = connection.receive()
                if raw is None:
                    break
                message = json.loads(raw)
                msg_type = message.get('type')
                if msg_type == 'ping':
                    self.logger.debug("Processing ping, sending pong")
                    connection.send(self._message('pong', sent_at=message.get('sent_at')))
                    continue
                if msg_type == 'sync':
                    # 客户端增量对不上号（本地有未确认修改 / 版本落后）时点单要全量
                    with self.lock:
                        connection.send(self._message('snapshot', content=self.content,
                                                      flushed_revision=self.flushed_revision))
                    continue
                if msg_type == 'tree':
                    # 文件树查询是附加功能：出错只回一条错误消息，不中断编辑连接
                    try:
                        connection.send(self._tree(message.get('path'), message.get('root')))
                    except Exception as e:
                        self.logger.warning(f"List directory failed: {e}")
                        connection.send(self._message('tree', root=str(self.path.parent),
                                                       path=str(self.path.parent), depth=0,
                                                       entries=[], error='目录读取失败'))
                    continue
                if msg_type != 'edit' or not isinstance(message.get('content'), str):
                    self.logger.warning("Invalid message received (not edit or content not string), sending error")
                    connection.send(self._message('error', message='无效的编辑消息'))
                    continue
                if getattr(self, 'tree_only', False):
                    connection.send(self._message('error', message='目录浏览模式不支持编辑'))
                    continue

                self.logger.debug(f"Received edit len={len(message['content'])}")

                # 内存即权威：这里只更新状态并广播，落盘交给 _flush_loop 防抖处理，
                # 因此输入再快也只占内存 + 一条 WS 消息，磁盘写被合并
                with self.lock:
                    base = message.get('revision')
                    # 页面上报 strict 才做冲突检测：同一 revision 只允许一个编辑，
                    # 版本对不上就不吃这条 edit，把服务端现状回给页面显式处理
                    if message.get('strict') and isinstance(base, int) and base != self.revision:
                        connection.send(self._message('conflict', content=self.content,
                                                      base_revision=base))
                        continue
                    previous, previous_revision = self.content, self.revision
                    self.content = message['content']
                    self.content_hash = _content_hash(self.content)
                    self.revision += 1
                    self.dirty = True
                    now = time.monotonic()
                    if self.first_dirty is None:
                        self.first_dirty = now
                    self.last_change = now
                    flushed = self.flushed_revision >= self.revision
                    # 1. 仅给发送方回复 saved（synced，落盘状态用 flushed 表示）
                    connection.send(self._message('saved', sent_at=message.get('sent_at'),
                                                  flushed=flushed))
                    # 2. 给其他客户端发增量（能算 patch 就只发 patch）
                    update_msg = self._changed_message(previous, previous_revision)

                self.broadcast(update_msg, exclude=connection)

        except (ConnectionError, OSError, ValueError, json.JSONDecodeError) as e:
            self.logger.warning(f"WebSocket connection terminated due to exception: {e}")
        finally:
            with self.lock:
                self.clients.discard(connection)
            self.logger.info(f"WebSocket connection closed, client count: {len(self.clients)}")
            # 最后一个连接走掉时尽力刷一次，避免“刚敲完就关页面”丢编辑
            self.flush_best_effort()

    def watch(self):
        self.logger.info("File watcher thread started")
        while True:
            time.sleep(0.25)
            current_signature = self._signature()
            with self.lock:
                if self.dirty:
                    # 内存里有还没落盘的编辑：磁盘内容必然落后，别用旧文件覆盖内存
                    continue
                if current_signature != self.signature and current_signature != self.pending_signature:
                    self.pending_signature = current_signature
                    continue
                self.pending_signature = None
                if current_signature == self.signature:
                    continue
                self.logger.info(f"External file change detected, previous signature: {self.signature}, new: {current_signature}")
                try:
                    self.content = self._read()
                except (FileNotFoundError, UnicodeDecodeError, EditorLoadError) as e:
                    self.logger.warning(f"Failed to read file after change: {e}")
                    self.signature = current_signature
                    continue
                self.signature = current_signature
                self.content_hash = _content_hash(self.content)
                self.revision += 1
                self.flushed_revision = self.revision   # 内容来自磁盘，等同已落盘
                message = self._message('changed', content=self.content)
                self.logger.info(f"Broadcasting 'changed' message, revision now {self.revision}")
            self.broadcast(message)


def get_editor(path=None, new=False, tree_only=False, tree_root=None):
    """取（必要时创建）某文件的编辑器；tree_only=True 时 path 是目录，只做文件树。

    new=True 时文件不存在会先自动创建；默认不创建，文件缺失时 Editor 构造
    直接抛 FileNotFoundError，由 html() 转成“文件不存在”提示页。

    tree_root 只在**服务端**登记到 editor.allowed_roots（页面渲染时由 html
    传进来），浏览器 WS 里的 root 必须命中这里登记过的根才生效。

    首次创建时把 editor.websocket 动态注册进 server_http.RPCRequestHandler.
    websocket_handlers——类属性字典在每个请求期实时读取，因此对已在运行的
    RPC 服务器（如 server_mqtt.py 启动的 1177）即刻生效，无需重启或命令行；
    同时启动外部修改监视线程（目录浏览模式不盯盘）。
    """
    resolved = Path(path or default_file).expanduser().resolve()
    key = ('tree:' if tree_only else '') + str(resolved)
    with _editors_lock:
        editor = _editors.get(key)
        # importlib.reload 之后 _editors 里可能还是 reload 前旧类建的实例，缺新加
        # 的属性/方法（tree_only、_tree），复用会让页面 500；这种实例直接弃用换新，
        # 旧页面已建立的 WS 连接继续走旧实例，互不影响。
        if editor is not None and not isinstance(editor, Editor):
            editor = None
        if editor is None:
            editor = Editor(resolved, new=new, tree_only=tree_only, tree_root=tree_root)
            _editors[key] = editor
            server_http.RPCRequestHandler.websocket_handlers[editor.ws_path] = editor.websocket
            if not tree_only:
                threading.Thread(target=editor.watch,
                                 name=f'RealtimeEditorWatch-{editor.path.name}', daemon=True).start()
        elif tree_root is not None:
            # 同一文件可能被不同页面用不同树顶层打开：把新的根也登记进去，
            # 已有根继续有效，页面之间互不把对方的树收窄
            editor.allow_tree_root(tree_root)
        return editor


def _url_prefix(p):
    """当前 RPC 服务器的代码 URL 前缀（key 为空时是 '/'，key='-' 时是 '/-'）。

    文件树里点其他文件要用同一前缀拼 URL；p 是 server_http 注入的
    ResponseWrapper，真正的请求 handler 挂在 .handler 上，key 走 _conf
    才能拿到本服务器的配置。取不到就退回 '/'，不能让附加功能影响页面。
    """
    try:
        key = server_http._conf(getattr(p, 'handler', None), 'key')
    except Exception:
        key = ''
    return '/' + str(key) if key else '/'


def _as_bool(value):
    """URL 参数常以字符串形式传进来：'0'/'false'/'no'/'off'/空串都算 False。"""
    if isinstance(value, str):
        return value.strip().lower() not in ('', '0', 'false', 'no', 'off', 'none', 'null')
    return bool(value)


def _tree_reveal(path, root):
    """从 root 到 path 所在目录的目录链，页面据此逐层展开到当前文件。"""
    try:
        relative = path.parent.relative_to(root)
    except ValueError:
        return []           # 当前文件不在树根之内：只显示树根那一层
    chain, current = [], root
    for part in relative.parts:
        current = current / part
        chain.append(str(current))
    return chain


def _render(editor, prefix='/', show_tree=False, tree_root=None):
    mode, mode_octal = _mode_info(editor.path)
    # importlib.reload 后 _editors 里可能还留着旧版实例（没有 tree_only 属性），
    # 这里一律按属性缺失 = 文件模式处理，别让附加功能把页面打挂
    tree_only = getattr(editor, 'tree_only', False)
    default_root = editor.path if tree_only else editor.path.parent
    root = tree_root or default_root
    try:
        root = Path(root).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        root = default_root
    # 页面里的 rootDir 必须和服务端登记的允许根一致，否则树一打开就会被回落到默认根
    allowed = getattr(editor, 'allowed_roots', None)
    if allowed and not any(root == base or base in root.parents for base in allowed):
        root = default_root
    reveal = [] if tree_only else _tree_reveal(editor.path, root)
    # 状态栏里的编码信息：保存按原编码/换行还原，这里让用户一眼看到实际是什么
    if tree_only:
        file_text = ''
    else:
        newline = getattr(editor, 'newline', '\n')
        file_text = 'UTF-8' + (' BOM' if getattr(editor, 'bom', False) else '') + ' · ' + (
            'CRLF' if newline == '\r\n' else ('CR' if newline == '\r' else 'LF'))
    return (PAGE
            .replace('__FILE_TEXT__', file_text)
            .replace('__FILE_NAME__', json.dumps(str(editor.path), ensure_ascii=False))
            .replace('__WS_PATH__', json.dumps(editor.ws_path))
            .replace('__FILE_MODE__', json.dumps(mode))
            .replace('__FILE_MODE_OCTAL__', json.dumps(mode_octal))
            .replace('__TREE_ROOT__', json.dumps(str(root), ensure_ascii=False))
            .replace('__TREE_VISIBLE__', 'true' if (show_tree or tree_only) else 'false')
            .replace('__TREE_ONLY__', 'true' if tree_only else 'false')
            .replace('__TREE_REVEAL__', json.dumps(reveal, ensure_ascii=False))
            .replace('__OPEN_PREFIX__', json.dumps(prefix)))


# ------------------------------------------------------------------ #
# HTTP RPC 入口：p / response 由 server_http.handle_rpc 注入
# ------------------------------------------------------------------ #
def _missing_page(path):
    """文件不存在且没有要求新建时的提示页；只读，不创建任何文件或目录。"""
    name = json.dumps(str(path), ensure_ascii=False)
    return f'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>文件不存在</title>
<style>
body {{ margin: 0; padding: 40px; background: #121619; color: #e8eeee; font: 14px/1.7 ui-monospace, SFMono-Regular, Consolas, monospace; }}
code {{ color: #58c4b2; }}
</style>
</head>
<body>
<p>文件不存在，未自动创建：</p>
<p><code id="path"></code></p>
<p>确实要新建请加参数 <code>new=True</code>，例如 <code>realtime_editor.html(p, 路径, new=True)</code>。</p>
<script>document.getElementById('path').textContent = {name};</script>
</body>
</html>'''


def _load_error_page(path, reason):
    """读不了 / 不是 UTF-8 文本时的提示页：给出原因和文件头部字节，不抛裸 500。"""
    name = json.dumps(str(path), ensure_ascii=False)
    detail = json.dumps(str(reason), ensure_ascii=False)
    head = ''
    try:
        with open(path, 'rb') as fh:
            head = ' '.join(f'{b:02x}' for b in fh.read(32))
    except OSError:
        head = '(读不到文件头)'
    return f'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<title>无法编辑该文件</title>
<style>
body {{ margin: 0; padding: 40px; background: #121619; color: #e8eeee; font: 14px/1.7 ui-monospace, SFMono-Regular, Consolas, monospace; }}
h1 {{ font-size: 16px; color: #ee8f82; }}
code {{ color: #58c4b2; }}
.muted {{ color: #91a1a5; }}
</style>
</head>
<body>
<h1>无法打开编辑页</h1>
<p>文件：<code id="path"></code></p>
<p>原因：<span id="reason"></span></p>
<p class="muted">文件头 32 字节：<code id="head"></code></p>
<p class="muted">本工具只在线编辑 UTF-8 文本（可带 BOM）；二进制或其他编码请用其他工具处理。</p>
<script>
document.getElementById('path').textContent = {name};
document.getElementById('reason').textContent = {detail};
document.getElementById('head').textContent = {json.dumps(head)};
</script>
</body>
</html>'''


def html(p, file=None, new=False, show_tree=False, tree_root=None):
    """编辑页；file 缺省编辑 default_file，同一文件复用同一编辑器与 ws 路由。

    new=True 时文件不存在会自动创建（含父目录）；默认不创建，直接提示
    “文件不存在”，避免只打开一个路径就凭空生成空文件。

    show_tree=True 让右侧文件树默认展开；tree_root 指定树顶层目录（缺省为
    被编辑文件所在目录）。树里点文件跳转时页面会把这两个参数一起带上，
    因此下个页面继续显示同一棵树，并逐层展开到刚打开的文件。

    file 指向一个已存在的目录时不打开任何文件，直接进入目录浏览模式：正文区
    隐藏，右侧文件树占满整列，root 就是这个目录（tree_root 可另指定）。
    """
    resolved = Path(file or default_file).expanduser().resolve()
    tree_only = resolved.is_dir()
    if tree_only:
        show_tree = True
        tree_root = tree_root or resolved
    editor = None
    load_error = None
    if tree_only or new or resolved.exists():
        try:
            editor = get_editor(resolved, new=new, tree_only=tree_only, tree_root=tree_root)
        except FileNotFoundError:
            pass  # 检查后被外部删除：退化为提示页，不再凭空创建
        except EditorLoadError as e:
            load_error = e      # 二进制/非 UTF-8：给友好提示页，不抛 RPC 500
        except OSError as e:
            load_error = EditorLoadError(resolved, f'打开失败: {e.strerror or e}')
    p.set_header('Content-Type', 'text/html; charset=utf-8')
    p.set_header('Cache-Control', 'no-store')
    if editor is None:
        if load_error is not None:
            p.set_status(415)
            p.set_data(_load_error_page(resolved, load_error.reason))
        else:
            p.set_data(_missing_page(resolved))
        return
    p.set_data(_render(editor, _url_prefix(p), _as_bool(show_tree), tree_root))


preview_html = html


def status(p):
    """列出当前进程内所有编辑器：文件、ws 路由、在线客户端数、revision、落盘状态。"""
    return {str(e.path): {'ws_path': e.ws_path, 'clients': len(e.clients),
                          'revision': e.revision,
                          'flushed_revision': getattr(e, 'flushed_revision', None),
                          'dirty': getattr(e, 'dirty', None),
                          'save_error': getattr(e, 'save_error', None)}
            for e in list(_editors.values())}


def main():
    parser = argparse.ArgumentParser(description='浏览器实时双向编辑服务器文件')
    parser.add_argument('file', help='要编辑的 UTF-8 文本文件')
    parser.add_argument('--port', type=int, default=1133)
    parser.add_argument('--host', default='0.0.0.0')
    args = parser.parse_args()

    # 配置日志
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
    )

    global default_file
    default_file = args.file
    server = server_http.start_rpc_server(
        port=args.port,
        ip=args.host,
        globals=globals(),
        locals=locals(),
        redirect_root='/preview_html(p)',
    )
    # websocket_handlers 现为共享注册表、只合并不替换：注册与 start 的
    # 先后顺序已无约束（preview_html 也会惰性补注册）
    # 命令行显式给出文件路径即视为要求编辑该文件，缺失时按 nano 习惯新建
    editor = get_editor(args.file, new=True)
    print(f'Open http://127.0.0.1:{args.port}/preview_html(p)')
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        server.shutdown()

#import sys;'qgb.U' in sys.modules or sys.path.append('C:/QGB/miniforge3/Lib/site-packages/pythonwin/');from qgb import *
if __name__ == '__main__':
    main()
