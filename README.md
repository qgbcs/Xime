# Xime（qgb 分支）

这是 [qgbcs/Xime](https://github.com/qgbcs/Xime) 的 `qgb` 分支：基于上游 [ximeiorg/Xime](https://github.com/ximeiorg/Xime) 的个人自用构建。

分支目标：**保留个人改动（Chaquopy Python 运行时、RPC/任务/语音/手写等功能、输入法修复），同时把个人代码尽量收敛到独立文件，让每次跟进上游的冲突面最小。**

> 个人代码迁移的做法、踩坑、第一批结果与剩余批次计划：见 [docs/qgb-code-migration.md](docs/qgb-code-migration.md)。

## 目录

- [1. 概览](#1-概览)
- [2. 构建](#2-构建)
- [3. 代码组织与迁移](#3-代码组织与迁移)
- [4. 真机回归](#4-真机回归)
- [5. 与上游同步](#5-与上游同步)
- [6. 注意点](#6-注意点)
- [7. 常见问题](#7-常见问题)
- [8. 文档与脚本索引](#8-文档与脚本索引)

## 1. 概览

| 项 | 值 |
|---|---|
| 上游基线 | `8c72c498`（2026-11-15，上游 main 顶端） |
| 当前 qgb | main + 52 个提交（截至 2026-12-06） |
| 包名 | `com.qgb.xime` |
| 构建脚本 | `debug_build_secexp.sh`（参数集中在文件开头“构建参数”区） |
| 产物 | `out/com.qgb.xime-<VERSION_CODE>-arm64-v8a.apk` |
| 真机回归 | `scripts/qgb_device_test.py` |
| 迁移文档 | [docs/qgb-code-migration.md](docs/qgb-code-migration.md) |

本分支相对上游的主要改动（不含 multi_mqtt 运行时库）：

- **构建/可复现**：Chaquopy + Python 3.13；APK 可重复构建（mtime 归一、固定长度时间戳写入签名块、固定签名块、pip 依赖锁、工具链指纹）；`buildInfo` 输出 git hash / 子模块 / 构建时间。
- **任务/RPC**：事件任务系统（串行有界队列、持久化、定时一次性任务）；HTTP RPC 运行期启停；剪贴板/语音归档/按键改为 RPC 事件；无障碍与 GPS 事件监听。
- **输入法**：拼音九键切换补丁（`applySchemaLayout`）；手写方案（停笔时间可配、首选等待态、候选换字、过滤符号）；学习词对齐 RIME userdb；Rime 原生分段选词修复。
- **UI/设置**：RPC 日志面板、WebDAV 同步、权限引导、快捷发送、工具栏/菜单、自定义图标、英文长按气泡。
- **发布/运维**：upgit、发布/撤销脚本、插件示例、个人文档。

## 2. 构建

```bash
./debug_build_secexp.sh                          # 默认 arm64-v8a
BUILD_ABIS=armeabi-v7a ./debug_build_secexp.sh   # arm32（Chaquopy 需 Python 3.11）
```

- 版本号 / app 名 / 图标 / ABI 只改脚本开头的“构建参数”区，不要改 `strings.xml` 字面量。
- 构建机无 python3.13 时先跑 `scripts/install-python313.sh`。
- 构建产物不入库：`out/`、`app/src/main/jniLibs/`、`app/src/main/jni/third_party/`、`__pycache__/`。

## 3. 代码组织与迁移

设计原则：**上游默认行为不改；个人逻辑尽量进独立文件；上游文件只留极少量 hook。**

- 已独立：`task/*`、`service/XimeAccessibilityService.kt`、`settings/SchemaManifestManager.kt`、`settings/WebDavSyncHelper.kt`、`settings/UserPhraseManager.kt`、`ui/settings/PermissionSettingsScreen.kt`、`ui/keyboard/NumberKeyboardLayout.kt`、`ui/keyboard/CommonSymbolKeyboardLayout.kt`、`util/RpcUiController.kt`、`speech/AudioArchive.kt`、`service/FloatingVoiceLabel.kt`、`storage/*` 等。
- 第一批迁移（2026-12-06）：`SettingsPreferences` 47 个个人项 → `settings/QgbSettingsExt.kt`（同包扩展函数，调用方式不变）；自动学习词 → `settings/AutoPhraseStore.kt`。共 24 文件 +315/−283。
- 仍纠缠较重的文件与后续批次计划：见迁移文档第 2、7 节。

新个人代码约定：

1. 优先新建 `Qgb*Ext.kt`（同包扩展函数）或 `*Store.kt` / `*Support.kt`（独立 object）。
2. 调用方尽量只加 import，不改写调用形式；公开常量继续留在原对象。
3. 一批只动一个主题；编译 + 真机回归通过后再进下一批。

## 4. 真机回归

`scripts/qgb_device_test.py` 把历史翻车问题固化成可重复、可筛选的用例：

| 用例 | 历史问题 | 断言 |
|---|---|---|
| `panel_26_ok` | 26 键按 `?123` 整块空白 | 边缘占比 + 与主键盘 diff |
| `panel_en_ok` | 英文 `?123` 空白 / 未真正切英文 | 语言切换 diff + 面板 diff |
| `panel_compact` | 符号“太大”，旧版更紧凑 | 自动定位 4 行，键数必须 `10/10/9/6` |
| `t9_ok` / `t9_symbol_ok` | 拼音九键切不过去 / 符号面板空白 | 与 26 键 diff + 非空白 |
| `symbol_page_ok` | 全集符号页空白 / 列数变化 | 非空白 + 竖屏 8 列 |
| `version` / `logcat` | 装错版本 / 运行期崩溃 | versionName 子串 + FATAL 检查 |

```bash
python3 scripts/qgb_device_test.py --list-cases
python3 scripts/qgb_device_test.py --skip-install --serial ENU7N16322378460 \
    --expect-version 20261203 --symbolbacky 0.594
```

注意事项：

- 默认坐标按 Nexus 6P（1440x2560，API27）校准；`symbolbacky` 默认 0.635 在该机上会点空，建议用 `0.594`。
- 跑之前清空短信输入框：候选栏左上角菜单 logo 只在空闲态显示，残留组合串会导致菜单点不开。
- 一次性跑完整套件若个别失败，先看 `--out` 截图；常见原因是坐标或动画时序，可用 `--cases` 分段重跑。

## 5. 与上游同步

```bash
git remote add upstream https://github.com/ximeiorg/Xime.git   # 只需一次
git fetch upstream --tags
git switch qgb
git merge upstream/main        # 或合并最近的 nightly tag
```

冲突处理顺序：

1. **`xime.yaml`：先取上游整份，再重放个人差异**（`swipe_up → long_press.values`、主题名、`common_symbols` 紧凑段）。不要保留缺段的旧配置：缺 `keyboard.number` / `keyboard.common_symbols` / `keyboard.t9` 会让 `?123` 面板整块空白。
2. **Kotlin：以上游为基底，再重放个人改动**。推荐 `git checkout --theirs <file>` 取上游，再 `git diff <merge-base> HEAD -- <file> | git apply --3way` 重放；两边插在同一位置时，合并后必须做括号配平检查。
3. **`strings.xml`：以上游为准**，只保留 `app_name` 引用与 subtype 变量化。
4. 除个人独有文件（e2e、个人脚本/文档）外，不要整文件“用我的版本”覆盖。

同步后必做：

```bash
python3 -c "import yaml;yaml.safe_load(open('app/src/main/assets/xime.yaml'))"
./debug_build_secexp.sh
python3 scripts/qgb_device_test.py --skip-install --serial <序列号> --expect-version <VERSION_CODE> --symbolbacky 0.594
```

历史经验：2026-11-16 同步 `8c72c49` 时冲突 31 个文件（Kotlin 21 个）；`SettingsPreferences` 曾一次丢 200 多行个人 API，导致十几处 `Unresolved reference`。这正是推动“个人代码迁移到独立文件”的原因。

## 6. 注意点

1. `app/src/main/assets/rime` 是 submodule；本机常用软链，`git status` 会报 `expected submodule path ... not to be a symbolic link`，用 `git status --ignore-submodules=all` 看改动，不要把软链或数据提交进去。
2. `xime.yaml` 是非 qwerty 面板的唯一来源：符号字形完全由 yaml 值决定（半角 ASCII 才是紧凑关键），改面板只改 yaml。
3. 改键数/行数要同步改 e2e 期望 `--rowcounts`（默认 `10,10,9,6`）。
4. 全集符号页默认英文分类、竖屏 8 列是预期行为，不是 bug。
5. `app/src/main/python/multi_mqtt` 是构建时从工作区同步的权威副本，不要手改。
6. 真机测试会拉起短信 App 并切换输入法，结束后停在拼音九键方案属正常。
7. 浅克隆（`.git/shallow` 非空）会让 `merge-base` / `rev-list` 失真，对比分支前先 `git fetch --deepen=<N>`。

## 7. 常见问题

**Q：按 `?123` 一片空白？**
→ 检查 `app/src/main/assets/xime.yaml` 是否有 `keyboard.number` / `keyboard.common_symbols` 段；改错位置（例如只改根目录副本）不会生效。

**Q：拼音九键点了没反应？**
→ 确认 `KeyboardViewModel.dispatch` 开头调用了 `applySchemaLayout(action, schemaId)`；同步上游时这条最容易被冲掉。

**Q：符号还是很大？**
→ 看 `common_symbols.rows` 是否 4 行、符号是否半角 ASCII；跑 `--cases panel_compact` 验证 `10/10/9/6`。

**Q：e2e 个别用例失败但界面正常？**
→ 先看 `--out` 截图；通常是坐标比例不匹配、动画未结束，或输入框有残留文本导致菜单 logo 隐藏。

**Q：APK 对比为什么不是只差时间戳？**
→ 只有同源码重复构建才可能只差签名块时间戳；迁移/改代码后 dex 与压缩区必然变化，“仅时间戳差异”不是代码改动后的验收标准。

## 8. 文档与脚本索引

- 迁移记录与剩余计划：[docs/qgb-code-migration.md](docs/qgb-code-migration.md)
- 构建：`debug_build_secexp.sh`、`scripts/install-python313.sh`
- 复现/签名：`repro_env_baseline.json`、`scripts/apk/`（pip-lock.json、requirements.in、apk_sign.py、apk_pack.py、verify_apk_cert_hash.py、extract_apk_icon.py）
- 真机回归：`scripts/qgb_device_test.py`
- 发布/同步：`scripts/upgit.py`、`scripts/publish_apk.py`、`scripts/unpublish_apk.py` 等
- 插件示例：`plugins/*`（webdav-clipboard-sync、volc-asr、ximed-clipboard-sync、meme-bunny 等）
