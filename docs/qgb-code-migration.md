# qgb 个人代码迁移记录（2026-12-06 第一批）

> 目的：把 qgb 分支独有的代码从上游 main 也存在的文件里抽出来，放到独立文件，降低每次同步上游的冲突面。
> 本文记录第一批的做法、踩坑、验证与剩余计划；后续每批迁移都追加到本文。

## 1. 背景与目标

qgb 是个人自用分支，长期要跟进上游 `ximeiorg/Xime`。历史上每次同步都会在 Kotlin 文件里产生大量“两边同一位置插入”的冲突，冲突解决后又容易出现缺括号、缺 `apply()`、`Unresolved reference` 等次生问题（见 2026-11-16 同步记录）。

迁移原则：

1. 上游默认行为不改；个人逻辑尽量放进新文件（同包扩展函数、独立 object），上游文件只留极少量 hook。
2. 调用方式尽量不变（例如仍写 `SettingsPreferences.xxx(ctx)`），调用方只补 import，不做大范围改名。
3. 每批迁移必须完整走：编译 → APK 对比 → upgit 上传 → 真机 e2e → 提交推送。
4. 一批只动一个主题，失败可整批回滚（`git checkout -- <文件>`）。

## 2. 仓库现状（`origin/main..qgb` 实测）

- 上游基线：`8c72c498`（2026-11-15，main 顶端；qgb 正好基于该提交）。
- 领先提交：52 个（不含 merge）。
- 总差异：260 个文件，+55412/−14096 行。
- Kotlin：111 个文件，+19180/−11018 行；其中新增 50 个左右、修改 71 个。
- 其他大头：`scripts` +9536、`plugins` +1572、`app/build.gradle.kts`/`build.sh`/`debug_build_secexp.sh`/`apk_sign.py` 等构建链、`docs` +1724。

已独立的新文件（示例）：`task/*`（事件任务系统）、`service/XimeAccessibilityService.kt`、`settings/SchemaManifestManager.kt`、`settings/WebDavSyncHelper.kt`、`ui/settings/PermissionSettingsScreen.kt`、`ui/keyboard/NumberKeyboardLayout.kt`、`ui/keyboard/CommonSymbolKeyboardLayout.kt`、`util/RpcUiController.kt`、`speech/AudioArchive.kt`、`service/FloatingVoiceLabel.kt`、`storage/*` 等。

仍然纠缠较重的上游文件（按新增行排序）：

| 文件 | +/− | 主要个人内容 |
|---|---|---|
| `service/XimeInputMethodService.kt` | +796/−1915 | RPC 事件、语音/剪贴板/任务接入、权限与浮窗 |
| `service/ImeKeyRouter.kt` | +565/−744 | 按键路由、快捷发送、RPC 按键事件 |
| `speech/SpeechRecognitionManager.kt` | +480/−223 | 静音其他音频、悬浮标签、归档、RPC 开关 |
| `ui/keyboard/KeyboardView.kt` | +452/−821 | 工具栏、菜单、手写/九键/符号布局接线 |
| `ui/settings/SettingsComponents.kt` | +444/−153 | 个人设置项组件 |
| `ui/settings/DictionarySettingsScreen.kt` | +436/−120 | 词库/学习词/合并搜索 |
| `ui/settings/SettingsMainScreen.kt` | +419/−131 | 个人设置入口编排 |
| `ui/settings/SpeechToTextSettingsScreen.kt` | +377/−252 | STT 个人选项 |
| `ui/settings/LayoutDisplaySettingsScreen.kt` | +282/−243 | 布局/提示/气泡 |
| `ui/keyboard/CandidateBar.kt` | +272/−478 | logo、RPC 角标、手写候选 |
| `settings/SettingsPreferences.kt` | +257/−5 → 本次 −247 | 个人偏好项（已迁移） |
| `viewmodel/KeyboardViewModel.kt` | 约 22 行 | `applySchemaLayout`（九键切换补丁） |

## 3. 第一批迁移（本次完成）

### 3.1 范围

1. `SettingsPreferences` 中 47 个个人设置项（RPC 日志、桌面图标隐藏、剪贴板清空按钮、STT 静音/悬浮标签、手写停笔/过滤、后台采集、设置项可见性、部署状态、Rime 资源版本、上划/下划提示、按压气泡、WebDAV 四个字段、市场安装列表、手写等待时间常量等）。
2. `PersonalDictManager` 的自动学习词存储（`loadAutoPhrases` / `saveAutoPhrases`）。

### 3.2 做法

- 新建 `settings/QgbSettingsExt.kt`：同包 `fun SettingsPreferences.xxx(...)` 扩展函数 + 私有 key 常量。原对象里的函数体删除，调用方写法不变（`SettingsPreferences.xxx(ctx)`）。
- 新建 `settings/AutoPhraseStore.kt`：独立 `object AutoPhraseStore { load/save }`，`UserPhraseManager` 两处调用改为 `AutoPhraseStore`。
- 原文件保留：公开常量 `HANDWRITING_STROKE_WAIT_MS_MIN/MAX`（被设置页引用）、`DEFAULT_PAGE_SIZE` 引用、3 处默认值 hook（默认方案 `pinyin_simp`、声音默认关、STT 默认开）。
- 跨包调用方补 `import com.kingzcheung.xime.settings.*`，共 18 个文件。
- 扩展函数内部用公开的 `getPrefsPublic(context)` 取 SharedPreferences，避免暴露私有字段。

### 3.3 结果

- 共 24 个文件，+315/−283。
- `SettingsPreferences.kt` 减少 247 行（1230 → 约 983 行），`PersonalDictManager.kt` 减少 34 行。
- 行为不变：编译通过，真机 e2e 全绿（见第 5 节）。

## 4. 踩坑与错误尝试

1. **浅克隆导致分支关系误判**：仓库最初是 shallow（graft 在 `e13f502`），`git merge-base origin/main qgb` 为空，`rev-list` 误报 main 独有 277 个提交。执行 `git fetch --deepen=400 origin qgb` 后 merge-base 正常解析为 `8c72c498`。结论：对比分支前先 `cat .git/shallow`，必要时 deepen。
2. **抽取脚本吃掉函数收尾 `}`**：第一版按“下一行是 `    fun/const/}`”判断成员边界，把函数自己的 `}` 当成下一成员，导致两个文件括号都不平衡。已 `git checkout` 回滚重做，边界判断改为“`    }` 属于当前块”。
3. **多行调用漏补 import**：`KeyboardView.kt` 写成 `SettingsPreferences\n.isHandwritingFilterSymbolsEnabled(...)`，按单行 `SettingsPreferences.xxx(` 匹配时漏掉，首次编译报 3 个 `Unresolved reference`。改为“文件里出现任一扩展函数名即补 import”。
4. **写文件时的转义二次转义**：`AutoPhraseStore` 里 `'\r'`、`joinToString("\n")` 被脚本多转义成 `'\\r'`、`"\\n"`，用原始字符串重写该文件修正。
5. **APK 差异不可能只有时间戳**：同源码重复构建只差签名块里的固定长度时间戳（本次参考对比 4 字节）；一旦搬代码，dex/压缩区必然变化（本次 2000+ 字节，已截断）。验收时把“时间戳差异”和“代码差异”分开看。
6. **e2e 依赖输入框为空**：候选栏左上角菜单 logo 只在 `CandidateBarState.Idle` 显示；输入框残留组合串（如 `hh`）时 logo 消失，脚本点不到菜单，`panel_en` / `schema_t9` 连锁失败。清空输入后全部通过。
7. **符号页返回箭头坐标漂移**：Nexus 6P 上箭头实际在 y≈0.594，脚本默认 `--symbolbacky 0.635` 会点空且不报错，导致后续一直停在全集符号页。重跑时加 `--symbolbacky 0.594`。

## 5. 验证记录

- 构建：`./debug_build_secexp.sh` 成功，产物 `out/com.qgb.xime-20261203-arm64-v8a.apk`（72,737,784 字节）。
- APK 对比（`scripts/diff.py /tmp/3.apk`）：差异 2000+ 字节，集中在 dex 压缩区，符合代码迁移预期。
- upgit：`https://ghfast.top/https://github.com/wxsb-web/f/raw/refs/heads/main/out/com.qgb.xime-20261203-arm64-v8a.apk`。
- 设备：`ENU7N16322378460`（Nexus 6P，1440x2560，API27），USB 安装 `versionName=20261203`；设备端 APK sha256 与本地一致。
- e2e：`scripts/qgb_device_test.py --skip-install --serial ENU7N16322378460`，29 项分两段全部 PASS（26 键、符号面板 10/10/9/6、全集符号页 8 列、英文 ?123、九键、九键符号面板、logcat 无崩溃）。
- 提交：`49103286`，已推送 `origin/qgb`。

## 6. 迁移规范（后续批次必须遵守）

1. 新文件命名：`QgbXxxExt.kt`（同包扩展函数）、`XxxStore.kt` / `XxxSupport.kt`（独立 object）。
2. 能不改编排就不改：优先扩展函数/委托；必须改调用点时，只加 import 或单行调用。
3. 公开常量留在原对象（外部按 `SettingsPreferences.KEY_*` 引用），私有 key 跟着实现走。
4. 每批开始前 `git status --porcelain` 必须干净；中途出错整批 `git checkout -- <文件>` 回滚。
5. 每批结束记录：文件清单、行数变化、编译结果、APK 差异、e2e 结果。

## 7. 剩余迁移计划

| 批次 | 主题 | 主要文件（+/−） | 预期新文件 | 风险 |
|---|---|---|---|---|
| 2 | 语音/STT | `SpeechRecognitionManager` (+480/−223)、`VoiceRecognitionHandler` (+136/−325) | `QgbSpeechExt.kt` / `QgbSpeechRuntime.kt` | 中：音频焦点、RPC 开关、生命周期 |
| 3 | 词库/Rime | `PersonalDictManager` 剩余的 packs/词库解析、`ImeSchemaController` (+184/−130)、`RimeEngine` (+223/−214)、`RimeConfigHelper` | `QgbPersonalDictExt.kt`、`QgbRimeExt.kt` | 中高：解析逻辑与部署状态耦合 |
| 4 | 键盘 UI | `KeyboardView` (+452/−821)、`CandidateBar` (+272/−478)、`CandidatePage` (+251/−761)、`HandwritingKeyboardLayout` (+130/−263)、`KeyboardResizeOverlay` (+126/−257) | `QgbKeyboardHooks.kt`、独立布局文件 | 高：Compose 组合与坐标断言 |
| 5 | 设置页 | `SettingsComponents` (+444/−153)、`DictionarySettingsScreen` (+436/−120)、`SettingsMainScreen` (+419/−131)、`SpeechToTextSettingsScreen` (+377/−252)、`LayoutDisplaySettingsScreen` (+282/−243)、`SetupWizardScreen` (+255/−462)、`MarketHubScreen` (+152/−582) | `QgbSettingsEntries.kt` 等 | 中：纯 Compose，易回归但冲突低 |
| 6 | 输入法核心 | `XimeInputMethodService` (+796/−1915)、`ImeKeyRouter` (+565/−744)、`ImeKeyboardCallbacks` (+234/−252)、`ImeSessionController` (+123/−223)、`ImeTextCommit` (+115/−64) | `QgbImeOnboarding.kt` / `QgbImeEvents.kt` | 最高：生命周期、输入事务、Rime 会话 |

每批验收标准：编译通过；APK 差异可解释；upgit 上传；真机 e2e 29 项全 PASS；提交推送且工作区干净。

## 8. 风险与回滚

- 迁移属于纯结构调整，但 Kotlin 扩展函数会改变编译产物（`QgbSettingsExtKt` 类），因此 APK 必然变化；不要拿“只差时间戳”当验收标准。
- 若某批出现难以定位的行为变化，直接整批回滚，不带着问题继续下一批。
- 涉及输入事务、Rime 会话、音频焦点的批次（2/3/6）优先写最小可回滚的适配层，再做搬运。
