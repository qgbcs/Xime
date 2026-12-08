# 百度输入法（Baidu IME）逆向与词库分析报告

> 目标：搞清「输入 生 → 联想 日 → 再点 → 快乐」的本地词库路径与代码逻辑，并给出可复现的 hook 方案。
>
> 分析对象：`com.baidu.input` 13.3.23.30（vcode 1195），设备 Nexus 6P (angler)，Android 8，Magisk 28.1 root。

## 0. 环境与获取过程

- 设备：Nexus 6P / Android 8 / Magisk 28.1，无线 adb `192.168.1.111:5555`，`su` 可用
- 应用 uid：`10247`（u0_a247），进程 `com.baidu.input`（单进程，含 `:home`）
- APK 来源：豌豆荚直链（25pp CDN），93.5 MB，MD5 `035348d0f41437e97469132b152bd526`  https://ucdl.25pp.com/fs08/2026/12/01/5/106_476f77d4657a98bec4efdafe23b714a3.apk
- 安装：`pm install -r /data/local/tmp/BaiduInput_13.3.23.30.apk`
- 安装路径：`/data/app/com.baidu.input-Gna9z_cDgqhyr5E07B0SuQ==/base.apk`
- 词库由首次启动时从 APK `assets/dict/*` 释放到 `/data/data/com.baidu.input/files/`
- 取证方式：`su -c 'tar -czf /data/local/tmp/baidu_data.tgz files databases'` 后 `adb pull`；运行时看 `/proc/<pid>/fd`、`/proc/<pid>/maps`

## 1. 词库文件清单

路径前缀 `/data/data/com.baidu.input/files/`，括号内为运行时状态：

| 文件 | 大小 | MD5 | 用途 | 运行时 |
|---|---|---|---|---|
| `sylian.bin` | 19184 | a0f5171a7ee340aa70cfa6a2406a09a6 | **联想短语库（本次核心）** | fd 102 常驻，mmap r--p |
| `bayesian_sylian.bin` | 221244 | c3f2b099d1a7f4c7650819fc67eca57b | 贝叶斯联想排序模型 | 空闲时未加载，按需 |
| `cz5.bin` | 4965496 | 716e476595b15c78ab6492e942ea4038 | 主中文词库（cz5 格式） | fd 94，mmap r--p |
| `en5.bin` | 1041469 | 140fa886889f7a11ffc92a66159105b3 | 英文词库 | fd 98，mmap r--p |
| `xhy2.bin` | 147456 | 39cc33b6074133a6d1b06cb43e0430f5 | 拼音音节/映射数据 | fd 106，mmap rw-s |
| `kwd_keyword.bin` | 212992 | fb8e4aff385a2deb58a2df381704365d | 关键词库（也含生日/快乐） | fd 108，mmap rw-s |
| `usr3user.bin` | 32768 | b982ab09669fe5ffcdbb09e4c84ecc33 | 用户词（学习） | fd 100，mmap rw-s |
| `usr3cell.bin` | 32768 | 949e7c20f67b35a6a4c716bdba9bfec1 | 用户 cell（学习） | fd 99，mmap rw-s |
| `usr3phrase.bin` | 20480 | ff3124d78eb9d7155111125a67e9ddf1 | 用户短语 | fd 96，mmap rw-s |
| `usr3phrase_quote.bin` | 16384 | - | 用户短语引用 | fd 104，mmap rw-s |
| `cloud_black.bin` | 1024 | - | 云端黑名单 | fd 101，mmap rw-s |
| `en_user.bin` | - | - | 英文用户词 | fd 105 |
| `sent_pre.bin` | 50176 | - | 句子推荐/语录（含「快乐」文案） | 未 mmap |
| `setting` | - | - | 引擎二进制配置 | - |
| `log` | 2900 | - | 引擎二进制日志（非文本） | - |
| `databases/WordCountStats` | - | - | 词频统计 DB | - |

`sylian.bin` 与 APK 内 `assets/dict/sylian.bin` 字节一致（MD5 相同，19184 B）；`bayesian_sylian.bin` 也与 assets 完全一致（221244 B）。

## 2. sylian.bin 格式详解

### 2.1 头部（0x000 - 0x4A0）

```
0x000  ~ 0x013  20 字节全 0
0x014  u32 = 1217      # 头部计数（含索引/触发类条目，大于短语数）
0x018  u32 = 19184     # 文件总大小
0x01C  u32 = 1         # version
0x020  u32 = 128
0x024  u32 = 1024
0x028  u32 = 8
0x02C  u32 表（285 项）… 至 0x49F
0x4A0  = 1184，记录区起点
```

`0x02C..0x49F` 为偏移/索引表（285 个 u32，其中 219 个非 0；尾部若干值明显不是偏移，说明表长度或含义尚未完全确定）。

### 2.2 记录结构

UTF-16LE，记录在 `0x4A0..0x4AF0`（19184）之间连续排布：

```
[u16 next_ptr] [u16 flags] [u16 x] [u16 tag]  # 6~8 字节头，长度有变体
[UTF-16LE 短语，如 生 日]
[u16 标点码 0x3002/0xFF0C/0xFF01/0xFF1F]
[u16 0x0000]
```

实测样例（hexdump，文件偏移 0x1C32 附近）：

```
1C32: 28 1C 00 0C 20 00 6F 9A | 1F 75 E5 65 | 0C FF | 00 00
       next  flags   x    tag  |  生   日   |   ，   | 结束
```

字段观察：

- `next_ptr`：同桶链指针（值均落在文件内）
- `flags`：与长度相关，观察到 2 字≈0x0800、3 字≈0x0C00、5 字≈0x1000（具体位域未完全解出）
- 第 3 个 u16：0x0000 / 0x0020 / 0x0060 等，疑似附加标志/分值
- `tag`：0x966E / 0x976E / 0x9A6F / 0xA016 等，2 字节哈希/校验值；按 UTF-16 解码会呈现为 0x9xxx 生僻字

### 2.3 提取结果与统计

- 物理记录：766 条；按 (word, ending) 去重后 **764 条**
- 长度分布：1 字 85，2 字 595，3 字 65，4 字 7，5 字 4，6 字 8
- 关键条目偏移：
  - `生日，` @ 7224（0x1C38）
  - `生日快乐。` @ 7878（0x1EC6）
  - `生日快乐！` @ 7988（0x1F34）
  - `节日快乐，` @ 8020
  - `节日快乐！` @ 8056
- 导出文件：同目录 `baidu_sylian.tsv`（`word / ending / offset`，764 行数据）

### 2.4 提取脚本（可复现）

```python
b = open('sylian.bin', 'rb').read()
PUNCT = {0x3002, 0xFF01, 0xFF0C, 0xFF1F, 0x3001, 0xFF1B, 0xFF1A, 0x2026, 0xFF0E}
valid = lambda c: 0x4E00 <= c <= 0x9FFF or 0x20 <= c <= 0x7E or 0xFF00 <= c <= 0xFFEF
out = []
for i in range(1184, len(b) - 3, 2):
    cp = b[i] | (b[i+1] << 8)
    if cp not in PUNCT or b[i+2:i+4] != b'\x00\x00':
        continue
    j, chars = i, []
    while j - 2 >= 1184:
        c = b[j-2] | (b[j-1] << 8)
        if c == 0 or not valid(c):
            break
        chars.append(chr(c)); j -= 2
    chars.reverse()
    while chars and chars[0] == ' ':
        chars.pop(0)
    if len(chars) >= 2 and 0x9000 <= ord(chars[0]) <= 0xA0FF:
        chars = chars[1:]          # 剥掉 tag 伪字符
    w = ''.join(chars)
    if w:
        out.append((w, chr(cp), j))
```

## 3. bayesian_sylian.bin

- 221244 B，头部 `01 00 00 00 …`，二进制概率模型（非文本）
- 推断用途：对联想候选做贝叶斯加权/排序；**不提供词条**
- 启动空闲阶段未出现在 `/proc/<pid>/maps` 与 fd 中，判断为按需加载（或仅在特定输入场景启用）
- 验证方法：hook `openat` 后实际输入「生」，观察是否打开该文件（见第 8 节）

## 4. 其他词库补充

- `cz5.bin`：魔数 `cz5 `（6.2.3.7 字节），4.9 MB，主词典；安装器里硬编码大小校验 `== 4965496`
- `xhy2.bin`：拼音音节/映射，可写共享映射（运行时会被更新）
- `usr3user.bin / usr3cell.bin / usr3phrase.bin / usr3phrase_quote.bin`：用户学习数据，`rw-s` mmap；热替换前必须停进程，否则会被回写覆盖
- `kwd_keyword.bin`：关键词库，同样含「生日/快乐/生日快乐」条目，供快捷搜索/关键词联想
- `sent_pre.bin`：句子推荐（「快乐」类文案），与候选联想不是同一路

## 5. Android 侧代码链路

### 5.1 词库清单常量

`com.baidu.iptcore.IptCoreInterface`（classes5.dex）`<clinit>` 构建 `iptFiles[63]`：

```
[0] hz2.bin          [1] usr2.bin         [2] Cell.bin
[7] sylian.bin       [25] xhy2.bin        [37] cz5.bin
[46] usr3user.bin    [51] usr3cell.bin    [53] en5.bin
```

同 dex 中 `com.baidu.iptcore.dependency.AbsBuiltinIptFilesProvider.a[]` 列出内置文件名：`sylian.bin`、`bayesian_sylian.bin`、`cz5.bin`、`en5.bin`、`xhy2.bin`、`hw7.bin`、`kwd_keyword.bin` 等。

### 5.2 安装/校验

`com.baidu.input.ime.newcore.operator.CoreHandler2$DefaultDictInstaller`：

- `a(Context, name, …, path)`：
  - 用 `IptCoreInterface.iptFiles` 找槽位
  - `CoreFileValidator.b(...)` 校验
  - 失败则 `File.delete()`，再由 `AssetsManager.c(ctx, name)` 释放并写入 `files/`
  - 大小校验常量：`hw7.bin == 3002182`、`cz5.bin == 4965496`
- `c()`：安装后自检 `cz5.bin/hz2.bin` 的 exists + length
- `d()`：旧核心迁移；`is_new_core_usrdict_inheritated == false` 时
  - `usr2.bin → StrGroup.j[1]`
  - `sylian.bin → StrGroup.j[7]`

### 5.3 JNI 门面

`com.baidu.input.PlumCore`（native 声明）：

```java
PlInit(String[] paths, String[] names, PackageInfo, AssetManager)
PlFindLian(char[] ctx, int len)            // 联想查询
PlFindLianbyHW(char[] ctx, int len)        // 手写联想
PlKeywordFindLian(String, int)             // 关键词联想
PlSylianImport(String, boolean)            // 导入用户联想
PlSymAdjustSylianRelation(String, int, String, int)  // 调整联想关系
```

Java→native 的调用被混淆：`com.baidu.j3.get()` 以字符串（`"sylianImport"` 等）反射分发，因此常规 invoke 调用图里看不到目标方法。

### 5.4 native 引擎

`lib/armeabi-v7a/libiptcore.so`：

- 集中引用全部词库文件名（`sylian.bin`、`bayesian_sylian.bin`、`cz5.bin`…）与 `sylian` 系列 JNI
- `.dynsym` 中未找到 `Java_*`/`Pl*` 符号（已 strip），native 方法通过 `RegisterNatives` 注册；hook 时优先走 Java 层或 hook `JNI_OnLoad`/`RegisterNatives`

### 5.5 时序

```
启动 → DefaultDictInstaller 安装/校验词库
     → PlumCore.PlInit(files 路径列表)
     → 用户输入 → PlFindLian / PlFindLianbyHW / PlKeywordFindLian
     → 候选上屏 → PlSylianImport / PlSymAdjustSylianRelation（学习/关系调整）
```

## 6. 运行时证据

进程 `com.baidu.input`（pid 23199 采样时）fd：

```
 94 -> files/cz5.bin           r--p
 96 -> files/usr3phrase.bin    rw-s
 98 -> files/en5.bin           r--p
 99 -> files/usr3cell.bin      rw-s
100 -> files/usr3user.bin      rw-s
101 -> files/cloud_black.bin   rw-s
102 -> files/sylian.bin        r--p   ← 联想库常驻
103 -> files/usr3quote.bin
104 -> files/usr3phrase_quote.bin
105 -> files/en_user.bin
106 -> files/xhy2.bin
108 -> files/kwd_keyword.bin
```

`/proc/<pid>/maps` 片段：

```
c18c3000-c1d80000 r--p  .../files/cz5.bin
c1f81000-c2080000 r--p  .../files/en5.bin
c8ba3000-c8bc7000 rw-s  .../files/xhy2.bin
c8bc7000-c8bfb000 rw-s  .../files/kwd_keyword.bin
c92aa000-c92af000 rw-s  .../files/usr3phrase.bin
c92af000-c92b7000 rw-s  .../files/usr3cell.bin
c931a000-c9322000 rw-s  .../files/usr3user.bin
e6451000-e6455000 rw-s  .../files/usr3phrase_quote.bin
```

说明：`cz5/en5/sylian` 只读映射；`usr3*/xhy2/kwd_keyword` 可写共享映射（学习数据会落盘）。

## 7.「生 → 日 → 快乐」拆解

1. 上屏「生」：引擎以「生」为前缀查联想表 → 命中 `生日，`（偏移 7224）→ 候选「日」
2. 上屏「日」，上下文变「生日」→ 命中 `生日快乐。`（偏移 7878）/`生日快乐！` → 候选「快乐」
3. `bayesian_sylian.bin` 只参与排序，不提供词条
4. 全程本地，无网络请求；断网实测同样成立

## 8. Hook 详情

### 8.1 环境准备

设备已有 Magisk；`/data/local/tmp/re.frida.server/` 下存在 `frida-agent-32.so`、`frida-agent-64.so`、`frida-helper-32` 等注入组件，说明此前用过 frida。当前无常驻 frida-server，首次需要部署：

```bash
# PC 侧
adb push frida-server-16.x.x-android-arm64 /data/local/tmp/frida-server
adb shell su -c "chmod 755 /data/local/tmp/frida-server"
adb shell su -c "/data/local/tmp/frida-server -D"
adb forward tcp:27042 tcp:27042
frida-ps -U | grep baidu
```

注意：应用是 `armeabi-v7a`（32 位），设备内核 64 位；推 arm64 的 frida-server 即可，注入时会自动用 32 位 agent。

### 8.2 Hook 文件访问（确认 sylian/bayesian 加载时机）

```javascript
// hook_file.js
// frida -U -f com.baidu.input -l hook_file.js
const fdmap = {};
function hookOpen(name) {
  const p = Module.findExportByName('libc.so', name);
  if (!p) return;
  Interceptor.attach(p, {
    onEnter(args) {
      try {
        const path = (name === 'openat' ? args[1] : args[0]).readCString();
        if (!path) return;
        if (/sylian|bayesian|usr3|cz5|en5|xhy2|kwd_|sent_pre/.test(path)) {
          console.log(`[${name}] ${path}`);
        }
      } catch (e) {}
    },
    onLeave(retval) {
      const fd = retval.toInt32();
      if (fd >= 0) {
        try {
          const path = (name === 'openat' ? this.args[1] : this.args[0]).readCString();
          if (path) fdmap[fd] = path;
        } catch (e) {}
      }
    }
  });
}
['open', 'openat', 'fopen', 'access', 'stat'].forEach(hookOpen);

// 绑定 mmap：看哪个文件被映射
const mmap = Module.findExportByName('libc.so', 'mmap');
if (mmap) {
  Interceptor.attach(mmap, {
    onEnter(args) {
      this.fd = args[4].toInt32();
    },
    onLeave(retval) {
      if (fdmap[this.fd]) console.log(`[mmap] ${fdmap[this.fd]}`);
    }
  });
}
```

验证点：输入「生」前后 `bayesian_sylian.bin` 是否出现；`sylian.bin` 是否只在启动时打开。

### 8.3 Hook Java 层联想 API

```javascript
// hook_plum.js
Java.perform(function () {
  const P = Java.use('com.baidu.input.PlumCore');
  ['PlInit', 'PlFindLian', 'PlFindLianbyHW', 'PlKeywordFindLian',
   'PlSylianImport', 'PlSymAdjustSylianRelation'].forEach(function (n) {
    if (!P[n]) { console.log('missing', n); return; }
    P[n].overloads.forEach(function (ov) {
      ov.implementation = function () {
        const a = Array.prototype.slice.call(arguments).map(function (x) {
          try { return x === null ? null : String(x); } catch (e) { return typeof x; }
        });
        const r = ov.apply(this, arguments);
        console.log(n, JSON.stringify(a), '->', r);
        return r;
      };
    });
  });
});
```

### 8.4 反射分发补偿

如果 `PlumCore` 没命中（被 `com.baidu.j3` 反射调用），补 hook 反射入口：

```javascript
Java.perform(function () {
  const Method = Java.use('java.lang.reflect.Method');
  Method.invoke.overload('java.lang.Object', '[Ljava.lang.Object;').implementation = function (obj, args) {
    const name = String(this.getName());
    const r = this.invoke(obj, args);
    if (/sylian|PlFindLian|PlInit/i.test(name)) {
      console.log('[reflect]', name, '->', r);
    }
    return r;
  };
});
```

### 8.5 native 层（如需）

`libiptcore.so` 符号已 strip，`Java_*` 不可见，两条路：

1. 先 hook `JNI_OnLoad`/`RegisterNatives` 记录 `(class, name, fnPtr)`，再 `Interceptor.attach(fnPtr, …)`
2. 在 `PlFindLian` Java 命中后，用 `Module.findBaseAddress('libiptcore.so')` + 偏移硬编码（需先逆出偏移，成本高）

建议优先 8.2/8.3，足够回答「读哪个文件、什么时候读」。

### 8.6 风险提示

- 输入法进程长期驻留，hook 后需 `am force-stop com.baidu.input` 再验证
- `usr3*` 是 rw mmap，frida 注入本身也会让进程重启，注意学习数据写入时机
- 该机型 Android 8 + Magisk，SELinux 可能限制 frida-helper 启动，必要时 `setenforce 0` 临时排查

## 9. 复现命令合集

```bash
# 文件/md5
adb shell "su -c 'ls -l /data/data/com.baidu.input/files/'"
adb shell "su -c 'md5sum /data/data/com.baidu.input/files/sylian.bin'"
# 期望 a0f5171a7ee340aa70cfa6a2406a09a6

# 运行时 fd / maps
adb shell "su -c 'ls -l /proc/$(pidof com.baidu.input)/fd'"
adb shell "su -c 'cat /proc/$(pidof com.baidu.input)/maps' | grep baidu"

# 词库打包拉取
adb shell "su -c 'cd /data/data/com.baidu.input && tar -czf /data/local/tmp/baidu_data.tgz files databases'"
adb pull /data/local/tmp/baidu_data.tgz .
```

## 10. 迁移到 xime 的建议

- `sylian.bin` 是「短语级」联想表，不是双字 bigram；迁移时展开为**前缀 → 候选**：
  - `生日` → 前缀 `生` 给出 `日`
  - `生日快乐` → 前缀 `生日` 给出 `快乐`
- `ending` 列可作为「上屏后追加标点」策略，不与词条强绑定
- 文件内无显式频次：默认权重；若需还原排序，再逆 `bayesian_sylian.bin`
- 用户学习可映射到 xime 的 user dict；注意 `usr3*` 是可写 mmap，热替换先停进程

## 11. 未闭环问题

1. 头部 count=1217 与物理记录 766 的差异：1217 可能包含索引/触发词条目，头部 44B 后的 285 项表语义未完全解出
2. 记录 `flags/x/tag` 位域含义：仅确认与长度/排序相关，未完全还原
3. `bayesian_sylian.bin` 的概率模型格式与加载时机（需 8.2 hook 实测）
4. 是否存在云端联想兜底：断网实测未触发，但未穷举所有输入场景

## 12. 附录：files/ 目录全量分析（65 个文件）

> 本节基于 2026-12-08 11:58 拉取的完整 `files/` 快照（65 个文件）。
> 状态标注：**已解** = 结构/字段有实证；**部分** = 头部/段表可读但记录编码未完全还原；**未解** = 压缩/加密/模型，只给出用途判断。

### 12.1 六类容器格式

**A. 分页 cell 存储（可写词库）**

适用于 `usr3user / usr3cell / usr3phrase / usr3phrase_quote / en_user / phrase3 / xhy2 / kwd_keyword / cloud_black / idmap / cj2dict`：

```
0x00 u32 page_size      // 32768 / 16384 / 1024
0x04 u32 flags          // 0x01000000 旧版 | 0x02000000 新版
0x08 u32 used_bytes
0x0C u32 file_size
0x10 u32 file_size
0x14 u32 page_size / 2
0x18 u32 0
0x1C u32 0
0x20 char[16] 名称      // 如 "usr3user" / "biptemoj"
0x30 u32 mtime × 3
0x40 起的页数据（页 0 为元信息页，后续页存 cell）
```

实证：`usr3user.bin` 头 `00800000 00000001 20400000 00800000 00800000 40000000` + `"usr3user"` + 三个 `0x6B177E03`（epoch）。`xhy2/kwd_keyword` 头为 `0x02000000` 变体，末字段固定 `20848`。

**B. "biptemoj" 词表容器（.kwd / 表情 / 快捷输入）**

适用于 `emoji.kwd / emojiextend.kwd / emoticon.kwd / emoticon_voice.kwd / emoji_voice.kwd / fast_input.kwd / nijigen.kwd / idmap.idm`：

```
0x00 char[8] "biptemoj"
0x08 u32 0
0x0C u32 hash
0x10 u32 dict_id      // 1001 基础表情 / 1005 快捷输入 / 1009 颜文字
                      // 1010 二次元 / 1012 语音表情 / 1013 语音颜文字
0x14 u32 0 …
记录：[u16 n][u16 flags][u16 emoji_id][UTF-16 文本][u16 0xE001]
```

实证：`emoji.kwd` 在 198 字节处出现 `02 00 02 46 | d8 d6 | 3f 56 3f 56 | 01 E0`（=「嘿嘿」），下一条「嘻嘻」「ok」同构。

**C. hw7 打包资源（手写 + OCR）**

`hw7.bin` 头 20B 后是 ASCII TOC，随后是各段；`verify-resource` 段长度等于文件大小：

```
verify-resource   0        3002162
config            5000     996
id2word           5996     124596
id2wubi           130592   43002
wubi2word         173594   238652
ocr_model         412246   2589916
```

**D. 排序字符表（五笔/简繁/盲打）**

`fanti3 / blind_assistance / wb486 / wb498 / wb4new`：32B 头（第 4/5 个 u32 为条目数与文件大小）+ 段偏移表 + 按序 UTF-16 字符流。

**E. 概率/模型/压缩表**

`bayesian_sylian / py3transprob / py3corr2_tone / num_lian2 / name_mode / iec3dict / vuf1 / bh4 / en5 / sens / hw7_dz`：自有二进制（段表/概率/模型），只能确认头部与规模。

**F. 文本/配置**：`otherword.txt`（UTF-16，`[拆字] [通用] [品牌词26键]` 三段）、`sp26.ini`（拼音音节规则）、`ttffilter.ini`（UTF-16 过滤词）、`scene_data`（UTF-16 场景配置）、`voice_input_mode`（JSON 风格语音模式配置）。

**G. 加密/压缩黑名单**：`black_white_dict3.bin`、`cloud_black_dict2.bin` 共用前缀 `66 c2 ad 69 b6 b3 bf 9a …`，内容高熵，判定为加密或压缩词表；`black_white_list.bin`、`cloud_black_list.bin` 则是明文拼音串（`zuoa / zangnr0 / chouzg0 / woyemod0 …`）。

### 12.2 逐文件用途与格式

| 文件 | 大小 | 作用 | 格式/证据 | 状态 |
|---|---|---|---|---|
| cz5.bin | 4965496 | 主中文词库 | 魔数 `cz5 ` + v5 + 大小 + 段偏移（292396/101182/38109/194784/194992/143368/338360…） | 已解头部 |
| en5.bin | 1041469 | 英文词库 | 自有索引（头 hash 0xE0…），含例句 `We love Marisa.` | 部分 |
| sylian.bin | 19184 | 联想短语库 | 见 §2，766 条记录 | 已解 |
| bayesian_sylian.bin | 221244 | 联想候选排序 | v1，训练日期 `20190116`，36 个段 | 已解头部 |
| xhy2.bin | 147456 | 拼音音节/映射 | 新版分页存储（0x02000000） | 已解容器 |
| kwd_keyword.bin | 212992 | 关键词库 | 新版分页存储 + `biptemoj` 段 | 已解容器 |
| hw7.bin | 3002182 | 手写识别 + OCR 模型 | 6 段 TOC，见 12.1-C | 已解 |
| hw7_dz.bin | 1200340 | 单字手写模型 | v1 + 48000 条 32B 索引 + 段表（0x119534…） | 部分 |
| hw_lic7.bin | 512 | 手写模块授权/校验串 | 40 字节 hex `48142cbaaa…` | 已解 |
| bh4.bin | 337201 | 笔画输入词库 | 头 `0xAA81F710`，u32 32767 上限表 | 未解 |
| fanti3.bin | 83832 | 简繁对照 | 3147 条，段偏移 112/6296/6408/12588/18996/9855 | 部分 |
| blind_assistance.bin | 175356 | 盲打/形近字辅助 | 18940 条，段偏移 96/37880/37976/75760/113736/61620 | 部分 |
| wb486.bin | 178216 | 五笔 86 词库 | 42304 条排序字符表 | 部分 |
| wb498.bin | 177680 | 五笔 98 词库 | 42260 条排序字符表 | 部分 |
| wb4new.bin | 172292 | 新版五笔词库 | 41394 条排序字符表 | 部分 |
| iec3dict.bin | 243556 | 智能纠错/编码词典 | 段偏移 144/95240/95384/148172 | 未解 |
| name_mode.bin | 240916 | 姓名模式词库 | 头部 `19 5B 28 61`，段表 1668/37512/39180/201736 | 未解 |
| py3transprob.bin | 108584 | 拼音转移概率 | 段 91316/17268，概率编码表 | 部分 |
| py3corr2_tone.bin | 92364 | 带调纠错表 | 2961 条，段偏移 | 部分 |
| num_lian2.bin | 35502 | 数字联想 | 段表 1909/828/143/128/4968/5096/624/5720 | 部分 |
| vuf1.bin | 109576 | 语音用户模型/词表 | 段头含 `0x80000001` 标记 | 未解 |
| sens.bin | 65680 | 敏感词库 | 魔数 `0x239E694E`，1032 条 | 部分 |
| ta_special_word.bin | 6280 | 特殊词表 | 魔数 `TASW`（偏移 4），204 条 | 部分 |
| sent_pre.bin | 50176 | 句子推荐 | 592 条，UTF-16 `提示语|句子` | 已解 |
| phrase3.bin | 16384 | 默认短语库 | 旧版分页存储（16384/0x01000000/10056） | 已解容器 |
| usr3phrase.bin | 20480 | 用户短语 | 与 phrase3 同结构，用户副本 | 已解容器 |
| usr3phrase_quote.bin | 16384 | 用户短语引用 | 旧版分页存储 | 已解容器 |
| usr3quote.bin | 2 | 用户引用 | 仅 UTF-16 BOM，空库 | 已解 |
| usr3user.bin | 32768 | 用户词（学习） | 分页 cell，名称 `usr3user` + mtime | 已解容器 |
| usr3cell.bin | 32768 | 用户 cell（学习） | 同上 | 已解容器 |
| en_user.bin | 32768 | 英文用户词 | 同上 | 已解容器 |
| cj2dict.bin | 65536 | 仓颉/形码词库（推断） | 旧版分页存储，1576 条 | 部分 |
| cloud_black.bin | 1024 | 云端黑名单缓存 | 1024B 分页存储（64 槽） | 已解容器 |
| black_white_dict3.bin | 3860 | 黑白名单词表（加密） | 前缀 `66 c2 ad 69…`，高熵 | 未解 |
| cloud_black_dict2.bin | 9304 | 云端黑名单词表（加密） | 与前项同前缀 | 未解 |
| black_white_list.bin | 933 | 黑白名单（拼音） | 明文拼音串 `zuoa/zangnr0/chouzg0…` | 已解 |
| cloud_black_list.bin | 4296 | 云端黑名单（拼音） | 同上前缀 `10 da a9 d9…` | 已解 |
| app_map2.bin | 24684 | 应用包名→名称映射 | UTF-8 包名（`com.baidu.tieba`…）+ 词条 | 部分 |
| idmap.bin | 36636 | emoji/短语 id 映射 | 分页存储 + `biptemoj` 段 | 已解容器 |
| idmap.idm | 25316 | 同上（直接 idm 版） | `biptemoj` 容器 | 已解容器 |
| ipt3sym_sys.bin | 23412 | 系统符号/快捷短语 | 3008 条，含「最近/中文/英文/表情」 | 部分 |
| emoji.kwd | 6978 | 基础 emoji 词表 | `biptemoj`，dict_id 1001 | 已解容器 |
| emojiextend.kwd | 204 | emoji 扩展 | dict_id 1001 | 已解容器 |
| emoticon.kwd | 5964 | 颜文字 | dict_id 1009 | 已解容器 |
| emoticon_voice.kwd | 26508 | 语音颜文字 | dict_id 1013 | 已解容器 |
| emoji_voice.kwd | 6832 | 语音表情 | dict_id 1012 | 已解容器 |
| fast_input.kwd | 1454 | 快捷输入（箭头/人民币等） | dict_id 1005 | 已解容器 |
| nijigen.kwd | 23528 | 二次元词库 | dict_id 1010 | 已解容器 |
| emoji_invert_id | 6 | emoji 反查 id | `3;-1;0` | 已解 |
| sym_cell_id | 1 | 符号 cell id | `6` | 已解 |
| llr1.bin | 248 | LRU 最近使用词表 | 魔数 `1RLL` + v1 + 时间戳(11:58) + 7 条 48B 记录 | 已解头部 |
| setting | 3076 | 引擎二进制配置 | `02 00 0C 00 …` | 未解 |
| log | 2900 | 引擎二进制日志 | 非文本，含时间/事件 | 未解 |
| scene_data | 5120 | 场景配置 | UTF-16（BOM FF FE） | 已解 |
| voice_input_mode | 5115 | 语音输入模式配置 | JSON 风格 UTF-8（`"abbre": "…`） | 已解 |
| sp26.ini | 364 | 拼音音节切分规则 | 文本 `[sheng] c=c sh=u zh=v …` | 已解 |
| ttffilter.ini | 164 | 过滤词（UTF-16） | BOM FF FE + 词项 | 已解 |
| otherword.txt | 6612 | 附加词表 | UTF-16，`[拆字] [通用] [品牌词26键]` | 已解 |
| phrase_plus.ini | 6 | 短语增强占位 | UTF-16 `Yuzz`（空配置） | 已解 |
| cfrom | 8 | 渠道来源 | `1002496e` | 已解 |
| channel | 8 | 渠道号 | 同 cfrom | 已解 |
| logomenu_order_new | 280 | 菜单顺序 | Java 序列化流 `AC ED 00 05`（MenuBean/HashMap） | 已解 |
| libcuid.so | 109 | cuid 设备标识 | 109B base64 文本（伪 .so） | 已解 |
| utrc.log / utrc_fb.log | 0 / 16 | 运行追踪日志 | 空 / `2TUF…` | 已解 |

### 12.3 关键结论

1. 词库分三层：**只读系统库**（cz5/en5/hw7/sylian/bayesian…，来自 assets）、**可写用户库**（usr3*/llr1/cj2dict，运行时增长）、**运行状态**（setting/log/scene_data/channel…）。
2. 11:58 被更新的文件：`usr3user.bin`、`cj2dict.bin`、`llr1.bin`、`setting`、`log` —— 说明这些是活跃写入路径，热替换前必须先停 `com.baidu.input`。
3. 联想链实际只依赖 `sylian.bin`（词条）+ `bayesian_sylian.bin`（排序）；其余文件不影响「生→日→快乐」。
4. 头部自带 mtime 与名称的分页存储是百度自研通用容器（旧版 0x01000000 / 新版 0x02000000），xime 若要复用，建议把这套分页 cell 格式单独实现，而不是把 `.bin` 当纯二进制词典。
