package com.kingzcheung.xime.ui.keyboard
import com.kingzcheung.xime.settings.*

import android.content.res.Configuration
import androidx.compose.foundation.background
import androidx.compose.foundation.clickable
import androidx.compose.foundation.interaction.MutableInteractionSource
import androidx.compose.foundation.gestures.awaitEachGesture
import androidx.compose.foundation.gestures.awaitFirstDown
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material3.Icon
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.SideEffect
import androidx.compose.runtime.State
import androidx.compose.runtime.compositionLocalOf
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableFloatStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberUpdatedState
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.layout.onGloballyPositioned
import androidx.compose.ui.layout.positionInWindow
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import com.kingzcheung.xime.handwriting.HandwritingCandidate
import com.kingzcheung.xime.task.ImeEventBridge
import com.kingzcheung.xime.keyboard.KeyboardPage
import com.kingzcheung.xime.rime.RimeEngine
import com.kingzcheung.xime.keyboard.MainType
import com.kingzcheung.xime.keyboard.OverlayRoute
import com.kingzcheung.xime.keyboard.PanelType
import com.kingzcheung.xime.keyboard.ToolbarAction
import com.kingzcheung.xime.keyboard.ToolbarButton
import com.kingzcheung.xime.rime.T9InputController
import com.kingzcheung.xime.service.CandidateState
import com.kingzcheung.xime.settings.KeysConfigHelper
import com.kingzcheung.xime.settings.SettingsPreferences
import com.kingzcheung.xime.ui.feedback.FeedbackActivity
import com.kingzcheung.xime.ui.menubar.ClipboardView
import com.kingzcheung.xime.ui.menubar.SchemaListView
import com.kingzcheung.xime.ui.menubar.ToolbarCustomizeView
import com.kingzcheung.xime.ui.theme.KeyboardThemes
import com.kingzcheung.xime.ui.theme.keyboardBackground
import com.kingzcheung.xime.util.FileLogger
import com.kingzcheung.xime.util.PermissionHelper
import com.kingzcheung.xime.util.UiOverrides
import com.kingzcheung.xime.viewmodel.KeyboardUiState
import com.kingzcheung.xime.viewmodel.KeyboardViewModel
import kotlin.math.abs
import kotlin.math.roundToInt

val LocalStretchFactor = compositionLocalOf { 1f }
val LocalSuppressCursorMove = compositionLocalOf { mutableStateOf(false) }
val LocalCursorGestureActive = compositionLocalOf { mutableStateOf(false) }

@Composable
fun KeyboardView(
    viewModel: KeyboardViewModel,
    state: KeyboardUiState,
    callbacks: KeyboardCallbacks,
    modifier: Modifier = Modifier,
    inlineSuggestions: List<*> = listOf<Any>(),
    onCardPositioned: (left: Int, top: Int, right: Int, bottom: Int) -> Unit = { _: Int, _: Int, _: Int, _: Int -> },
    candidateState: State<CandidateState> = remember { mutableStateOf(CandidateState()) },
    voiceAmplitudeState: State<Float> = remember { mutableFloatStateOf(0f) },
    voiceSpectrumState: State<FloatArray> = remember { mutableStateOf(FloatArray(16)) },
) {
    val isShifted by viewModel.isShifted.collectAsStateWithLifecycle()
    val keyboardState by viewModel.keyboardState.collectAsStateWithLifecycle()
    val page by viewModel.page.collectAsStateWithLifecycle()
    val viewState by viewModel.viewState.collectAsStateWithLifecycle()
    val isLandscape = if (state.isFloatingMode) false
        else LocalConfiguration.current.orientation == Configuration.ORIENTATION_LANDSCAPE

    SideEffect {
        val isHandwriting = page is KeyboardPage.Main && (page as KeyboardPage.Main).type == MainType.HANDWRITING
        val active = isHandwriting || (
            (keyboardState is KeyboardLayoutState.Chinese || keyboardState is KeyboardLayoutState.Stroke || keyboardState is KeyboardLayoutState.T9Pinyin)
            && page is KeyboardPage.Main && (page as KeyboardPage.Main).type == MainType.FULL
        )
        callbacks.onKeyboardModeChange?.invoke(active)
    }

    val context = LocalContext.current
    val t9Controller = remember {
        T9InputController(
            context = context,
            onCompositionRefresh = { composition ->
                callbacks.onT9RefreshComposition?.invoke(composition)
            },
            onRightCommitUndone = callbacks.onT9RightCommitUndone,
        )
    }

    LaunchedEffect(state.inputSessionId) {
        t9Controller.reset()
        FileLogger.i("XimeKeyboard", "InputSessionStarted: isAsciiMode=${state.isAsciiMode}, schemaId=${state.currentSchemaId}, kb=$keyboardState, vs=$viewState, page=$page")
        viewModel.asciiStateMachine.reset()
        viewModel.dispatch(
            KeyboardDispatchAction.InputSessionStarted(state.isAsciiMode, state.currentSchemaId)
        )
    }

    LaunchedEffect(state.isAsciiMode, state.currentSchemaId) {
        FileLogger.i("XimeKeyboard", "AsciiModeChanged: isAsciiMode=${state.isAsciiMode}, schemaId=${state.currentSchemaId}, kb=$keyboardState, vs=$viewState, page=$page")
        viewModel.dispatch(
            KeyboardDispatchAction.AsciiModeChanged(state.isAsciiMode, state.currentSchemaId)
        )
    }

    // 键盘 ascii 同步点（attach/detach）：键盘上下文切换时，
    // 先保存离开键盘的记忆，再按进入键盘的记忆同步引擎。
    var lastAsciiContext by remember { mutableStateOf<AsciiKeyboardContext?>(null) }
    LaunchedEffect(viewState) {
        val prevContext = lastAsciiContext
        val curContext = viewState.asciiContext()
        lastAsciiContext = curContext
        if (prevContext == null || prevContext == curContext) return@LaunchedEffect
        val prev = prevContext ?: return@LaunchedEffect
        viewModel.asciiStateMachine.saveMemory(prev, state.isAsciiMode)
        val target = viewModel.asciiStateMachine.targetFor(curContext, state.isAsciiMode)
        if (target != null) {
            FileLogger.i("XimeKeyboard", "ascii sync: ${prev.name}(${state.isAsciiMode}) -> ${curContext.name}($target)")
            callbacks.onKeyPress("ime_switch", false)
        }
    }

    SideEffect {
        callbacks.onT9RightCandidateWillBeSelected = { pinyin, text, textLength ->
            // 返回 C++ T9RightCommitHandler 的 full_commit 权威标志，
            // 不依赖 RIME 引擎 input（full_commit 后引擎 input 可能残留，判断会失真）
            if (pinyin.isNullOrBlank()) {
                t9Controller.onRightCandidateSelectedByDirectCommit()
            } else {
                t9Controller.onRightCandidateSelected(pinyin, text, textLength)
            }
        }
        callbacks.onT9ForceSendToRime = {
            t9Controller.forceSendToRime()
        }
        callbacks.onFilterT9Candidates = { candidates, comments ->
            Pair(candidates, comments)  // no-op: t9_processor handles filtering
        }
    }

    LaunchedEffect(state.t9ResetSignal) {
        t9Controller.reset()
    }

    LaunchedEffect(keyboardState) {
        FileLogger.i("XimeKeyboard", "keyboardState switched: $keyboardState, vs=$viewState, page=$page, ascii=${state.isAsciiMode}")
    }

    val kbColors = KeysConfigHelper.getKeyboardColors()
    val kbShadow = KeysConfigHelper.getKeyboardShadow()
    val kbKey = KeysConfigHelper.getKeyboardKeyConfig()
    val longToColor: (Long) -> androidx.compose.ui.graphics.Color = { if (it > 0xFFFFFF) androidx.compose.ui.graphics.Color(it) else androidx.compose.ui.graphics.Color(0xFF000000 or it) }
    val keyboardBgColor = KeyboardThemes.getKeyboardBackgroundColor(state.themeId, state.isDarkTheme)
    val keyBgColor = KeyboardThemes.getKeyBgColorOverride(state.themeId, state.isDarkTheme)
        ?: if (state.isDarkTheme) longToColor(kbColors.keyBgColorDark)
        else longToColor(kbColors.keyBgColor)
    val keyTextColor = KeyboardThemes.getKeyTextColorOverride(state.themeId, state.isDarkTheme)
        ?: if (state.isDarkTheme) longToColor(kbColors.keyTextColorDark)
        else longToColor(kbColors.keyTextColor)
    val accentColor = KeyboardThemes.getAccentColor(state.themeId, state.isDarkTheme)
    val themeScheme = KeyboardThemes.getThemeById(state.themeId)
    val themeSpecialKeyColor = KeyboardThemes.getSpecialKeyColor(state.themeId, state.isDarkTheme)
    val specialKeyBgColor = if (state.isDarkTheme) kbColors.specialKeyBgColorDark?.let { longToColor(it) }
        ?: themeSpecialKeyColor
        else kbColors.specialKeyBgColor?.let { longToColor(it) } ?: themeSpecialKeyColor
    val specialKeyTextColor = if (state.isDarkTheme) androidx.compose.ui.graphics.Color.White
        else KeyboardThemes.getSpecialKeyTextColor(state.themeId, false)
    val candidateTextColor = KeyboardThemes.getCandidateTextColorOverride(state.themeId, state.isDarkTheme)
        ?: if (state.isDarkTheme) longToColor(kbColors.candidateTextColorDark)
        else longToColor(kbColors.candidateTextColor)
    val candidateSelectedTextColor = KeyboardThemes.getCandidateSelectedTextColorOverride(state.themeId, state.isDarkTheme)
        ?: KeyboardThemes.getCandidateSelectedTextColor(state.themeId, state.isDarkTheme)
    val dividerColor = if (state.isDarkTheme) androidx.compose.ui.graphics.Color(0xFF3C4043) else androidx.compose.ui.graphics.Color(0xFFDADCE0)

    val clipboardTab = (page as? KeyboardPage.Overlay)?.let {
        (it.route as? OverlayRoute.Clipboard)?.tab
    } ?: 0
    val screenW = LocalConfiguration.current.screenWidthDp
    val screenH = LocalConfiguration.current.screenHeightDp
    val portraitScreenWidth = minOf(screenW, screenH)
    val cardWidthDp = (portraitScreenWidth * 0.85f).roundToInt()
    val floatScaleFactor = if (state.isFloatingMode) cardWidthDp.toFloat() / screenW.toFloat() else 0.85f
    val floatFontScale = if (state.isFloatingMode) cardWidthDp.toFloat() / portraitScreenWidth.toFloat() else 1f

    val contentModifier = if (state.isFloatingMode) {
        modifier.keyboardBackground(themeScheme.keyboardBackground, state.isDarkTheme, keyboardBgColor)
    } else {
        // 非浮动模式：渐变背景由 XimeInputMethodService 外层 Box 统一绘制（含导航栏区，
        // 保证延伸到屏幕底部时渐变连续），此处不再叠加第二层背景。
        modifier
    }
    FloatingKeyboardContainer(
        isFloatingMode = state.isFloatingMode,
        scaleFactor = floatScaleFactor,
        fontScaleFactor = floatFontScale,
        offsetX = state.floatingOffsetX,
        offsetY = state.floatingOffsetY,
        minOffsetY = state.floatingMinOffsetY,
        backgroundColor = keyboardBgColor,
        onDrag = { dx, dy -> callbacks.onFloatingKeyboardDrag?.invoke(dx, dy) },
        onDragEnd = { callbacks.onFloatingKeyboardDragEnd?.invoke() },
        onCardPositioned = onCardPositioned,
    ) {
    Box(modifier = contentModifier) {
        // 剪贴板历史搜索态：页面为剪贴板覆盖层且搜索开启时，IME 窗口撑满全屏，
        // 候选栏下方用全部剩余高度展示剪贴板面板（搜索结果），下方保留 QWERTY 键盘，
        // 按键走 RIME 引擎可输中文，上屏文本由服务层重定向写入搜索框。
        // 定义在 Box 层：Column 内主键盘区与 Column 外的 Overlay 分支都要访问。
        val clipboardOverlayRoute = (page as? KeyboardPage.Overlay)?.route as? OverlayRoute.Clipboard
        val showClipboardSearchPanel = clipboardOverlayRoute?.tab == 0 && state.clipboardSearchActive
        // 切到快捷发送 tab、关闭覆盖层或跳转其他页面时，自动退出搜索态并恢复窗口高度
        LaunchedEffect(page, state.clipboardSearchActive) {
            if (state.clipboardSearchActive &&
                ((page as? KeyboardPage.Overlay)?.route as? OverlayRoute.Clipboard)?.tab != 0) {
                callbacks.onClipboardSearchToggle?.invoke(false)
            }
        }
        val clipboardPanel: @Composable (Modifier) -> Unit = { panelModifier ->
            ClipboardView(
                clipboardItems = state.clipboardItems,
                quickSendItems = state.quickSendItems,
                selectedTab = clipboardOverlayRoute?.tab ?: 0,
                backgroundColor = keyboardBgColor,
                keyTextColor = keyTextColor,
                keyBgColor = keyBgColor,
                viewModel = viewModel,
                onSelectItem = { text ->
                    // 必须先同步退出搜索态：否则 commitText 重定向会把待粘贴文本吞进搜索框
                    if (state.clipboardSearchActive) {
                        callbacks.onClipboardSearchToggle?.invoke(false)
                    }
                    callbacks.onClipboardSelect?.invoke(text)
                    viewModel.closeOverlay()
                },
                onSplitWords = { text, _ -> viewModel.pushOverlay(OverlayRoute.SplitWords(text)) },
                onBack = { viewModel.closeOverlay() },
                onClipboardTabChange = { viewModel.pushOverlay(OverlayRoute.Clipboard(it)) },
                // 搜索态面板下方紧接自研键盘（键盘自带底部留白），面板内不再重复留白
                bottomPaddingDp = if (state.clipboardSearchActive) 0 else state.keyboardBottomPaddingDp,
                modifier = panelModifier,
                onQuickSendAddClick = {
                    viewModel.closeOverlay()
                    callbacks.onShowQuickSendForm?.invoke()
                },
                onQuickSendEditItem = { id, text ->
                    viewModel.closeOverlay()
                    callbacks.onQuickSendEditItem?.invoke(id, text)
                },
                onPullRemote = callbacks.onClipboardPullRemote,
                pullRemoteAvailable = state.clipboardSyncEnabled,
                searchActive = state.clipboardSearchActive,
                searchQuery = state.clipboardSearchQuery,
                onSearchActiveChange = callbacks.onClipboardSearchToggle,
                onSearchQueryChange = callbacks.onClipboardSearchQueryChange,
            )
        }
        Column(
            modifier = Modifier
                .fillMaxWidth()
        ) {
            var handwritingCandidates by remember { mutableStateOf<List<String>>(emptyList()) }
            var handwritingComments by remember { mutableStateOf<List<String>>(emptyList()) }
            var handwritingClearSignal by remember { mutableIntStateOf(0) }
            var isHandwritingLookup by remember { mutableStateOf(false) }

            // 手写候选/注释/找字态/笔迹都是本组合内的本地状态，不随 service 的 CandidateState 重置。
            // 收键盘（onWindowHidden）或结束输入时服务层递增 resetSignal，这里显式清理，
            // 避免再次点输入框时上一次的候选仍然显示。
            LaunchedEffect(state.inputSessionId, state.handwritingResetSignal) {
                handwritingCandidates = emptyList()
                handwritingComments = emptyList()
                isHandwritingLookup = false
                handwritingClearSignal++
            }

            val isHandwritingPage = page is KeyboardPage.Main && (page as KeyboardPage.Main).type == MainType.HANDWRITING
            val showHandwritingCandidates = (isHandwritingPage || isHandwritingLookup) && handwritingCandidates.isNotEmpty()

            val cs = candidateState.value
            val candidateBarState = remember(
                cs.candidates, cs.candidateComments, cs.inputText, cs.preeditText, cs.isComposing,
                cs.associationCandidates, cs.pendingEnglishText, cs.isShowingRecentClipboard, cs.hasNextPage,
                cs.candidateSources, state.isCalculatorMode, handwritingCandidates, handwritingComments,
                showHandwritingCandidates,
            ) {
                if (showHandwritingCandidates) {
                    CandidateBarState.AssociationOnly(
                        candidates = handwritingCandidates,
                        comments = handwritingComments,
                        highlightIndex = 0,
                    )
                } else {
                    CandidateBarState.from(
                        candidates = cs.candidates,
                        candidateComments = cs.candidateComments,
                        inputText = cs.inputText,
                        preeditText = cs.preeditText,
                        isComposing = cs.isComposing,
                        associationCandidates = if (cs.pendingEnglishText.isNotEmpty()) {
                            listOf(cs.pendingEnglishText) + cs.associationCandidates
                        } else {
                            cs.associationCandidates
                        },
                        isShowingRecentClipboard = cs.isShowingRecentClipboard,
                        hasNextPage = cs.hasNextPage,
                        isCalculatorActive = state.isCalculatorMode,
                        candidateSources = cs.candidateSources,
                    )
                }
            }

            if (state.showQuickSendForm) {
                QuickSendFormArea(
                    backgroundColor = Color.Transparent,
                    textColor = keyTextColor,
                    accentColor = accentColor,
                    isFocused = state.quickSendFormFocused,
                    initialText = state.quickSendEditingItemText,
                    cardBgColor = keyBgColor,
                    editingItemId = state.quickSendEditingItemId,
                    onClose = { text: String ->
                        if (text.isNotBlank()) {
                            val editingId = state.quickSendEditingItemId
                            if (editingId != null) {
                                viewModel.updateQuickSendItem(editingId, text)
                            } else {
                                viewModel.addQuickSendText(text)
                            }
                        }
                        callbacks.onHideQuickSendForm?.invoke()
                    },
                    onFocusChange = { focused: Boolean ->
                        callbacks.onQuickSendFormFocusChange?.invoke(focused)
                    },
                )
            }

            // 剪贴板搜索态：面板占满键盘上方全部空间，候选栏放到面板下面紧贴按键区。
            // 否则候选栏位于 IME 窗口最顶部（搜索框上方、屏幕顶边处），中文候选字看不见。
            if (showClipboardSearchPanel) {
                val searchPanelHeightDp = state.clipboardSearchExtraDp.coerceAtLeast(200)
                clipboardPanel(Modifier.fillMaxWidth().height(searchPanelHeightDp.dp))
            }

            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .onGloballyPositioned { coords ->
                        // 键盘区（候选栏+按键）顶部绝对位置：搜索面板在其上方展开时此位置
                        // 不变，上报给服务层作为稳定的 contentTopInsets，防止宿主被重排。
                        callbacks.onKeyboardTopPositioned
                            ?.invoke(coords.positionInWindow().y.toInt())
                    }
            ) {
            CandidateBar(
                state = candidateBarState,
                page = page,
                isFloatingMode = state.isFloatingMode,
                isVoiceSticky = state.voiceSticky,
                voiceAmplitude = voiceAmplitudeState.value,
                voiceSpectrum = voiceSpectrumState.value,
                voiceRecognitionState = state.voiceRecognitionState,
                voicePluginName = state.voicePluginName,
                toolbarActions = state.toolbarButtons.mapNotNull { id ->
                    val button = ToolbarButton.fromId(id) ?: return@mapNotNull null
                    if (button == ToolbarButton.HANDWRITING_LOOKUP) {
                        if (!com.kingzcheung.xime.handwriting.HandwritingEngine.hasModel(LocalContext.current)) return@mapNotNull null
                    }
                    val toolbarContext = LocalContext.current
                    val onClick: () -> Unit = when (button) {
                        ToolbarButton.EMOJI -> ({ viewModel.showOverlay(OverlayRoute.Emoji) })
                        ToolbarButton.CLIPBOARD -> ({ viewModel.showOverlay(OverlayRoute.Clipboard(0)) })
                        ToolbarButton.SCHEMA -> ({ viewModel.showOverlay(OverlayRoute.SchemaList, listOf(OverlayRoute.Menu)) })
                        ToolbarButton.QUICK_PHRASE -> ({ viewModel.showOverlay(OverlayRoute.Clipboard(1)) })
                        ToolbarButton.SYMBOL -> ({ viewModel.showOverlay(OverlayRoute.Symbol) })
                        ToolbarButton.SELECT_ALL -> ({ callbacks.onToolbarEditingAction?.invoke("select_all") })
                        ToolbarButton.COPY -> ({ callbacks.onToolbarEditingAction?.invoke("copy") })
                        ToolbarButton.PASTE -> ({ callbacks.onToolbarEditingAction?.invoke("paste") })
                        ToolbarButton.HOME -> ({ callbacks.onToolbarEditingAction?.invoke("home") })
                        ToolbarButton.END -> ({ callbacks.onToolbarEditingAction?.invoke("end") })
                        ToolbarButton.FLOAT -> ({ callbacks.onFloatingModeChange?.invoke(!state.isFloatingMode) })
                        ToolbarButton.HANDWRITING_LOOKUP -> ({ isHandwritingLookup = !isHandwritingLookup })
                        ToolbarButton.EDIT -> ({ viewModel.showOverlay(OverlayRoute.Edit) })
                        ToolbarButton.VOICE -> ({
                            if (PermissionHelper.hasRecordAudioPermission(toolbarContext)) {
                                callbacks.onVoiceStickyToggle?.invoke()
                            } else {
                                android.widget.Toast.makeText(toolbarContext, "需要麦克风权限才能使用语音输入", android.widget.Toast.LENGTH_SHORT).show()
                                PermissionHelper.requestRecordAudioPermission(toolbarContext)
                            }
                        })
                    }
                    ToolbarAction(button, onClick)
                },
                visuals = CandidateBarVisuals(
                    backgroundColor = Color.Transparent,
                    textColor = candidateTextColor,
                    dividerColor = dividerColor,
                    accentColor = accentColor,
                    selectedTextColor = candidateSelectedTextColor,
                    isDarkTheme = state.isDarkTheme
                ),
                callbacks = CandidateBarCallbacks(
                    onCandidateSelect = { index, candidate ->
                        if (showHandwritingCandidates && index in handwritingCandidates.indices) {
                            ImeEventBridge.handwritingPicked(index)
                            callbacks.onHandwritingReplacePending?.invoke(candidate)
                            handwritingCandidates = emptyList()
                            handwritingComments = emptyList()
                            handwritingClearSignal++
                        } else {
                            callbacks.onCandidateSelect(index, candidate)
                        }
                    },
                    onClearAssociation = {
                        if (showHandwritingCandidates) {
                            handwritingCandidates = emptyList()
                            handwritingComments = emptyList()
                            handwritingClearSignal++
                        } else {
                            callbacks.onClearAssociation?.invoke()
                        }
                    },
                    onLogoClick = { viewModel.showOverlay(OverlayRoute.Menu) },
                    onBack = {
                        if (showHandwritingCandidates) {
                            handwritingCandidates = emptyList()
                            handwritingComments = emptyList()
                            handwritingClearSignal++
                        } else {
                            when (page) {
                                is KeyboardPage.Overlay -> {
                                    if ((page as KeyboardPage.Overlay).backStack.isEmpty())
                                        viewModel.closeOverlay()
                                    else viewModel.popOverlay()
                                }
                                is KeyboardPage.Panel -> viewModel.exitPanel()
                                is KeyboardPage.Main -> {}
                            }
                        }
                    },
                    onHideKeyboard = {
                        callbacks.onHideKeyboard?.invoke()
                        viewModel.resetKeyboard(state.isAsciiMode, state.currentSchemaId)
                    },
                    onShowMoreCandidates = { viewModel.showOverlay(OverlayRoute.CandidatePage) },
                    onInputTextClick = {
                        val rawInput = candidateState.value.inputText
                        if (rawInput.isNotEmpty()) {
                            if (state.clipboardSearchActive) {
                                // 搜索态：点原始编码把字母并入搜索框（不走剪贴板选中/复制副作用）
                                callbacks.onClipboardSearchQueryChange?.invoke(
                                    state.clipboardSearchQuery + rawInput
                                )
                                callbacks.onKeyPress?.invoke("clear_composition", false)
                            } else {
                                callbacks.onClipboardSelect?.invoke(rawInput)
                            }
                        }
                    },
                    onAssociationSelect = { index, candidate ->
                        val handwritingIndex = handwritingCandidates.indexOf(candidate)
                        if (showHandwritingCandidates && handwritingIndex >= 0) {
                            ImeEventBridge.handwritingPicked(handwritingIndex)
                            val ch = handwritingCandidates[handwritingIndex]
                            callbacks.onHandwritingReplacePending?.invoke(ch)
                            handwritingCandidates = emptyList()
                            handwritingComments = emptyList()
                            handwritingClearSignal++
                        } else {
                            callbacks.onAssociationSelect?.invoke(index, candidate)
                        }
                    },
                    onCustomPhraseAction = { word, action ->
                        // 服务层写文件；UserPhraseManager 写盘成功后递增 phraseRevision，
                        // 本组件观察到变化会自动重新加载词条集合，无需在此手动刷新。
                        callbacks.onCustomPhraseAction?.invoke(word, action)
                    },
                    onUiDiagnosticEvent = callbacks.onUiDiagnosticEvent,
                ),
                inlineSuggestions = inlineSuggestions,
            )
            }

            val isMainKeyboard = page is KeyboardPage.Main || showClipboardSearchPanel
            if (isMainKeyboard) {
                val mainType = (page as? KeyboardPage.Main)?.type ?: MainType.FULL
                when (mainType) {
                    MainType.FULL -> {
                        val currentOnCursorMove = rememberUpdatedState(callbacks.onCursorMove)
                        val suppressCursorMove = remember { mutableStateOf(false) }
                        val cursorMod = if (callbacks.onCursorMove != null) {
                            Modifier.pointerInput(Unit) {
                                val stepThresholdPx = 25.dp.toPx()
                                val activationThresholdPx = 60.dp.toPx()
                                awaitEachGesture {
                                    suppressCursorMove.value = false
                                    val down = awaitFirstDown(requireUnconsumed = false)
                                    var isCursorGesture = false
                                    var lastSteps = 0
                                    var activationAnchorX = down.position.x

                                    do {
                                        val event = awaitPointerEvent()
                                        val change = event.changes.firstOrNull { it.id == down.id } ?: break
                                        val dx = change.position.x - down.position.x
                                        val dy = change.position.y - down.position.y

                                        if (!change.pressed) {
                                            if (isCursorGesture) {
                                                event.changes.forEach { it.consume() }
                                            }
                                            break
                                        }
                                        if (suppressCursorMove.value) break
                                        if (abs(dx) > abs(dy) * 4f) {

                                            if (!isCursorGesture && abs(dx) > activationThresholdPx) {
                                                isCursorGesture = true
                                                activationAnchorX = change.position.x
                                            }

                                            if (isCursorGesture) {
                                                event.changes.forEach { it.consume() }
                                                val dxFromAnchor = change.position.x - activationAnchorX
                                                val steps = (dxFromAnchor / stepThresholdPx).toInt()
                                                if (steps != lastSteps) {
                                                    val delta = steps - lastSteps
                                                    currentOnCursorMove.value?.invoke(delta)
                                                    lastSteps = steps
                                                }
                                            }
                                        }
                                    } while (true)
                                }
                            }
                        } else {
                            Modifier
                        }

                        val context = LocalContext.current

                        var modeChangeTarget: KeyboardLayoutAction by remember {
                            mutableStateOf(
                                if (SettingsPreferences.getModeChangeTargetIsNumber(context))
                                    KeyboardLayoutAction.SwitchToNumber
                                else
                                    KeyboardLayoutAction.SwitchToCommonSymbol
                            )
                        }

                        val fullScreenOnKeyPress: (String) -> Unit = { key ->
                            when (key) {
                                "shift" -> viewModel.toggleShift()
                                "shift_single" -> viewModel.singleTapShift()
                                "shift_caps" -> viewModel.doubleTapShift()
                                "mode_change" -> {
                                    callbacks.onCommitCandidateBeforeModeChange?.invoke()
                                    viewModel.setKeyboardState(keyboardState.transition(
                                        modeChangeTarget, state.isAsciiMode
                                    ))
                                    callbacks.onKeyPress("clear_composition", false)
                                }
                                "mode_change_symbol" -> viewModel.showOverlay(OverlayRoute.Symbol)
                                "mode_change_number" -> {
                                    callbacks.onCommitCandidateBeforeModeChange?.invoke()
                                    modeChangeTarget = KeyboardLayoutAction.SwitchToNumber
                                    SettingsPreferences.setModeChangeTargetIsNumber(context, true)
                                    viewModel.setKeyboardState(KeyboardLayoutState.Number)
                                }
                                "mode_change_common_symbol" -> {
                                    callbacks.onCommitCandidateBeforeModeChange?.invoke()
                                    modeChangeTarget = KeyboardLayoutAction.SwitchToCommonSymbol
                                    SettingsPreferences.setModeChangeTargetIsNumber(context, false)
                                    viewModel.setKeyboardState(keyboardState.transition(
                                        KeyboardLayoutAction.SwitchToCommonSymbol, state.isAsciiMode
                                    ))
                                }
                                "emoji" -> viewModel.showOverlay(OverlayRoute.Emoji)
                                else -> {
                                    callbacks.onKeyPress(key, isShifted)
                                    viewModel.onCharacterTyped()
                                }
                            }
                        }
                        val numberOnKeyPress: (String) -> Unit = { key ->
                            when (key) {
                                "abc" -> {
                                    callbacks.onKeyPress("abc", false)
                                    if (page is KeyboardPage.Panel) {
                                        viewModel.exitPanel()
                                    } else {
                                        val mainTarget = viewModel.asciiStateMachine.targetFor(
                                            AsciiKeyboardContext.MAIN, state.isAsciiMode
                                        ) ?: state.isAsciiMode
                                        viewModel.setKeyboardState(
                                            initialKeyboardLayoutState(mainTarget, state.currentSchemaId)
                                        )
                                    }
                                }
                                "symbol" -> {
                                    viewModel.showOverlay(OverlayRoute.Symbol)
                                }
                                "emoji" -> {
                                    viewModel.showOverlay(OverlayRoute.Emoji)
                                }
                                else -> callbacks.onKeyPress(key, false)
                            }
                        }
                        val symbolOnKeyPress: (String) -> Unit = { key ->
                            when (key) {
                                "abc" -> {
                                    if (page is KeyboardPage.Panel) {
                                        viewModel.exitPanel()
                                    } else {
                                        val mainTarget = viewModel.asciiStateMachine.targetFor(
                                            AsciiKeyboardContext.MAIN, state.isAsciiMode
                                        ) ?: state.isAsciiMode
                                        viewModel.setKeyboardState(
                                            initialKeyboardLayoutState(mainTarget, state.currentSchemaId)
                                        )
                                    }
                                }
                                "?123" -> {
                                    callbacks.onCommitCandidateBeforeModeChange?.invoke()
                                    viewModel.setKeyboardState(keyboardState.transition(
                                        KeyboardLayoutAction.SwitchToNumber, state.isAsciiMode
                                    ))
                                    callbacks.onKeyPress("clear_composition", false)
                                }
                                else -> callbacks.onKeyPress(key, false)
                            }
                        }
                        val commonSymbolOnKeyPress: (String) -> Unit = { key ->
                            when (key) {
                                "abc" -> {
                                    // 返回主键盘：面板内 ascii 模式不应影响主键盘布局，
                                    // 用主键盘记忆（或恢复进入面板前状态），避免"先英文后切回中文"闪变。
                                    if (page is KeyboardPage.Panel) {
                                        viewModel.exitPanel()
                                    } else {
                                        val mainTarget = viewModel.asciiStateMachine.targetFor(
                                            AsciiKeyboardContext.MAIN, state.isAsciiMode
                                        ) ?: state.isAsciiMode
                                        viewModel.setKeyboardState(
                                            initialKeyboardLayoutState(mainTarget, state.currentSchemaId)
                                        )
                                    }
                                }
                                "number" -> {
                                    viewModel.setKeyboardState(keyboardState.transition(
                                        KeyboardLayoutAction.SwitchToNumber, state.isAsciiMode
                                    ))
                                }
                                "symbol" -> {
                                    viewModel.showOverlay(OverlayRoute.Symbol)
                                }
                                "emoji" -> {
                                    viewModel.showOverlay(OverlayRoute.Emoji)
                                }
                                else -> callbacks.onKeyPress(key, false)
                            }
                        }
                        val strokeOnKeyPress: (String) -> Unit = { key ->
                            when (key) {
                                "abc" -> viewModel.setKeyboardState(keyboardState.transition(
                                    KeyboardLayoutAction.SwitchToFull, state.isAsciiMode
                                ))
                                "number" -> viewModel.setKeyboardState(keyboardState.transition(
                                    KeyboardLayoutAction.SwitchToNumber, state.isAsciiMode
                                ))
                                "symbol" -> viewModel.showOverlay(OverlayRoute.Symbol)
                                "emoji" -> viewModel.showOverlay(OverlayRoute.Emoji)
                                else -> callbacks.onKeyPress(key, false)
                            }
                        }
                        val t9OnKeyPress: (String) -> Unit = { key ->
                            when (key) {
                                "abc" -> viewModel.setKeyboardState(
                                    initialKeyboardLayoutState(state.isAsciiMode, state.currentSchemaId)
                                )
                                "number" -> {
                                    callbacks.onT9SwitchAway?.invoke()
                                    viewModel.setKeyboardState(keyboardState.transition(
                                        KeyboardLayoutAction.SwitchToNumber, state.isAsciiMode
                                    ))
                                }
                                "symbol" -> viewModel.showOverlay(OverlayRoute.Symbol)
                                "emoji" -> viewModel.showOverlay(OverlayRoute.Emoji)
                                "ime_switch" -> {
                                    callbacks.onT9SwitchAway?.invoke()
                                    callbacks.onKeyPress(key, false)
                                }
                                else -> callbacks.onKeyPress(key, false)
                            }
                        }
                        val currentOnKeyPress = when (keyboardState) {
                            is KeyboardLayoutState.Chinese,
                            is KeyboardLayoutState.English -> fullScreenOnKeyPress
                            is KeyboardLayoutState.Number -> numberOnKeyPress
                            is KeyboardLayoutState.CommonSymbol -> commonSymbolOnKeyPress
                            is KeyboardLayoutState.Stroke -> strokeOnKeyPress
                            is KeyboardLayoutState.T9Pinyin -> t9OnKeyPress
                            is KeyboardLayoutState.Symbol -> symbolOnKeyPress
                        }
                        CompositionLocalProvider(
                            LocalSuppressCursorMove provides suppressCursorMove,
                        ) {
                            KeyboardLayoutScreen(
                                keyboardState = keyboardState,
                                uiState = state,
                                candidateState = candidateState,
                                viewModel = viewModel,
                                callbacks = callbacks,
                                onKeyPress = currentOnKeyPress,
                                modifier = Modifier.weight(1f).then(cursorMod),
                                isHandwritingLookup = isHandwritingLookup,
                                onHandwritingCandidates = { candidates ->
                                    val rawChars = candidates.map { it.char }
                                    // 手写候选过滤：默认只保留汉字，去掉符号/字母/数字与康熙部首
                                    val chars = if (SettingsPreferences
                                            .isHandwritingFilterSymbolsEnabled(context)
                                    ) filterHandwritingCandidates(rawChars) else rawChars
                                    handwritingCandidates = chars
                                    handwritingComments = chars.map { RimeEngine.getInstance().lookupText(it) }
                                },
                                onHandwritingButtonFeedback = { key -> callbacks.onKeyPressDown?.invoke(key) },
                                handwritingClearSignal = handwritingClearSignal,
                                onHandwritingLookupExit = { isHandwritingLookup = false },
                                t9Controller = t9Controller,
                            )
                            if (state.keyboardBottomPaddingDp > 0) {
                                Spacer(modifier = Modifier.height(state.keyboardBottomPaddingDp.dp))
                            }
                        }
                    }

                    MainType.HANDWRITING -> {
                        HandwritingKeyboardLayout(
                            onKeyPress = { key ->
                                when (key) {
                                    "delete" -> {
                                        if (handwritingCandidates.isNotEmpty()) {
                                            // 等待态：删除键直接删掉等待字，并清候选/联想（不再定稿后回填联想）
                                            callbacks.onHandwritingDeletePending?.invoke()
                                            handwritingCandidates = emptyList()
                                            handwritingComments = emptyList()
                                            handwritingClearSignal++
                                        } else {
                                            callbacks.onKeyPress("delete", false)
                                        }
                                    }
                                    "symbol" -> viewModel.enterPanel(PanelType.COMMON_SYMBOL)
                                    "number" -> viewModel.enterPanel(PanelType.NUMBER)
                                    "ime_switch" -> {
                                        viewModel.switchMain(MainType.FULL)
                                        callbacks.onKeyPress("ime_switch", false)
                                    }
                                    "space" -> {
                                        if (handwritingCandidates.isNotEmpty()) {
                                            // 首选已在停笔时自动上屏，空格只负责定稿
                                            callbacks.onHandwritingFinishPending?.invoke()
                                            handwritingCandidates = emptyList()
                                            handwritingComments = emptyList()
                                            handwritingClearSignal++
                                        } else {
                                            callbacks.onKeyPress("space", false)
                                        }
                                    }
                                    "enter" -> callbacks.onKeyPress("enter", false)
                                    else -> callbacks.onCommitText?.invoke(key)
                                }
                            },
                            onCandidates = { candidates ->
                                val rawChars = candidates.map { it.char }
                                // 默认过滤特殊符号与纯部首字形，保留「一」等普通汉字
                                val chars = if (SettingsPreferences
                                        .isHandwritingFilterSymbolsEnabled(context)
                                ) filterHandwritingCandidates(rawChars) else rawChars
                                ImeEventBridge.handwritingCandidates("write", candidates, chars)
                                handwritingCandidates = chars
                                handwritingComments = emptyList()
                                // 停笔等待时间到：首选自动上屏为“等待态”，可再点候选替换
                                chars.firstOrNull()?.let { callbacks.onHandwritingCommitPending?.invoke(it) }
                            },
                            onStrokeStart = { callbacks.onHandwritingFinishPending?.invoke() },
                            strokeWaitMs = SettingsPreferences
                                .getHandwritingStrokeWaitMs(LocalContext.current)
                                .toLong(),
                            onButtonFeedback = { key ->
                                callbacks.onKeyPressDown?.invoke(key)
                            },
                            clearSignal = handwritingClearSignal,
                            keyBackgroundColor = keyBgColor,
                            keyTextColor = keyTextColor,
                            specialKeyBackgroundColor = specialKeyBgColor,
                            specialKeyTextColor = specialKeyTextColor,
                            modifier = Modifier.weight(1f),
                        )
                        if (state.keyboardBottomPaddingDp > 0) {
                            Spacer(modifier = Modifier.height(state.keyboardBottomPaddingDp.dp))
                        }
                    }

                    MainType.STROKE -> {
                        // Stroke is handled via keyboardState within FULL for now
                    }

                    MainType.VOICE -> {
                        VoiceKeyboardLayout(
                            keyBackgroundColor = keyBgColor,
                            keyTextColor = keyTextColor,
                            specialKeyBackgroundColor = specialKeyBgColor,
                            keyboardBackgroundColor = keyboardBgColor,
                            modifier = Modifier.weight(1f),
                            isDarkTheme = state.isDarkTheme,
                            themeId = state.themeId,
                            bottomActive = state.voiceBottomActive,
                            leftActive = state.voiceLeftActive,
                            rightActive = state.voiceRightActive,
                            muteActive = state.voiceMuteActive,
                            muteOthersEnabled = state.sttMuteOthers,
                            pluginName = state.voicePluginName,
                            recognitionState = state.voiceRecognitionState,
                            recognizedText = state.voiceRecognizedText,
                            amplitude = voiceAmplitudeState.value,
                            spectrum = voiceSpectrumState.value
                        )
                    }
                }
            }

            val isPanelKeyboard = page is KeyboardPage.Panel
            if (isPanelKeyboard) {
                val panelType = (page as KeyboardPage.Panel).type
                when (panelType) {
                    PanelType.NUMBER -> NumberKeyboardLayout(
                        onKeyPress = { key ->
                            when (key) {
                                "abc" -> viewModel.exitPanel()
                                "symbol" -> {
                                    viewModel.showOverlay(OverlayRoute.Symbol)
                                }
                                "emoji" -> {
                                    viewModel.showOverlay(OverlayRoute.Emoji)
                                }
                                else -> callbacks.onKeyPress(key, false)
                            }
                        },
                        keyBackgroundColor = keyBgColor,
                        keyTextColor = keyTextColor,
                        specialKeyBackgroundColor = specialKeyBgColor,
                        bubbleBackgroundColor = themeSpecialKeyColor,
                        keyboardBackgroundColor = keyboardBgColor,
                        shadowEnabled = kbShadow.enabled,
                        shadowElevation = kbShadow.elevation.dp,
                        shadowShapeRadius = kbShadow.shapeRadius.dp,
                        keyCornerRadius = kbKey.cornerRadius.dp,
                        onKeyPressDown = callbacks.onKeyPressDown,
                        isFloatingMode = state.isFloatingMode,
                        specialKeyTextColor = specialKeyTextColor,
                        modifier = Modifier.weight(1f).fillMaxWidth()
                    )

                    PanelType.COMMON_SYMBOL -> CommonSymbolKeyboardLayout(
                        onKeyPress = { key ->
                            when (key) {
                                "abc" -> {
                                    viewModel.exitPanel()
                                }
                                "number" -> {
                                    viewModel.enterPanel(PanelType.NUMBER)
                                }
                                "symbol" -> {
                                    viewModel.showOverlay(OverlayRoute.Symbol)
                                }
                                "emoji" -> {
                                    viewModel.showOverlay(OverlayRoute.Emoji)
                                }
                                else -> callbacks.onKeyPress(key, false)
                            }
                        },
                        isAsciiMode = state.isAsciiMode,
                        initialAsciiMode = viewModel.asciiStateMachine.targetFor(
                            AsciiKeyboardContext.SYMBOL_PANEL, state.isAsciiMode
                        ) ?: state.isAsciiMode,
                        keyBackgroundColor = keyBgColor,
                        keyTextColor = keyTextColor,
                        specialKeyBackgroundColor = specialKeyBgColor,
                        bubbleBackgroundColor = themeSpecialKeyColor,
                        keyboardBackgroundColor = keyboardBgColor,
                        shadowEnabled = kbShadow.enabled,
                        shadowElevation = kbShadow.elevation.dp,
                        shadowShapeRadius = kbShadow.shapeRadius.dp,
                        keyCornerRadius = kbKey.cornerRadius.dp,
                        onKeyPressDown = callbacks.onKeyPressDown,
                        isFloatingMode = state.isFloatingMode,
                        specialKeyTextColor = specialKeyTextColor,
                        modifier = Modifier.weight(1f).fillMaxWidth()
                    )

                }
            }

            val configuration = LocalConfiguration.current
            val isLandscapeBottom = configuration.orientation == Configuration.ORIENTATION_LANDSCAPE
        }

        // 语音状态悬浮标签：半透明覆盖在输入工具栏上方，只显示文本状态，
        // 不拦截触摸（无 pointerInput/clickable，事件穿透到工具栏与语音按钮区）。
        // 长按空格时键盘切到 MainType.VOICE 语音页（频谱+松开结束），标签同样
        // 浮在该页工具栏上方；非语音态状态为 IDLE，标签自动隐藏，不影响其他页面。
        // 系统悬浮窗生效时（开关开+已授权）状态由键盘外悬浮卡片展示，键盘内胶囊让位避免重复
        if (page is KeyboardPage.Main && !state.floatingVoiceLabel) {
            VoiceStatusLabel(
                recognitionState = state.voiceRecognitionState,
                recognizedText = state.voiceRecognizedText,
                modifier = Modifier.align(Alignment.TopCenter)
            )
        }

        if (state.isDeploying) {
            val isError = state.deploymentMessage.contains("超时") || state.deploymentMessage.contains("失败")
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .fillMaxHeight()
                    .background(keyboardBgColor.copy(alpha = 0.9f))
                    .clickable(enabled = isError && callbacks.onDismissDeploying != null) {
                        callbacks.onDismissDeploying?.invoke()
                    },
                contentAlignment = Alignment.Center
            ) {
                Column(
                    horizontalAlignment = Alignment.CenterHorizontally
                ) {
                    Text(
                        text = state.deploymentMessage.ifEmpty { "正在初始�?.." },
                        color = keyTextColor,
                        style = androidx.compose.material3.MaterialTheme.typography.bodyLarge
                    )
                    if (isError) {
                        Spacer(modifier = Modifier.height(12.dp))
                        Text(
                            text = "点击关闭",
                            color = keyTextColor.copy(alpha = 0.5f),
                            style = androidx.compose.material3.MaterialTheme.typography.bodySmall,
                            textAlign = TextAlign.Center
                        )
                    } else {
                        Text(
                            text = "???",
                            color = keyTextColor.copy(alpha = 0.7f),
                            style = androidx.compose.material3.MaterialTheme.typography.bodyMedium
                        )
                    }
                }
            }
        }

        if (page is KeyboardPage.Overlay && !showClipboardSearchPanel) {
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .fillMaxHeight()
                    .clickable(
                    interactionSource = remember { MutableInteractionSource() },
                    indication = null
                ) { }
            ) {
            when (val p = page) {
                is KeyboardPage.Overlay -> when (p.route) {
                    is OverlayRoute.Menu -> MenuBar(
                        state = MenuBarState(
                            isVisible = true,
                            isDarkTheme = state.isDarkTheme,
                            darkMode = state.darkMode,
                            backgroundColor = keyboardBgColor,
                            keyBgColor = keyBgColor,
                            keyTextColor = keyTextColor,
                            isFloatingMode = state.isFloatingMode,
                            schemaSwitches = state.schemaSwitches,
                        ),
                        callbacks = MenuBarCallbacks(
                            onDismiss = { viewModel.closeOverlay() },
                            onClipboard = { viewModel.showOverlay(OverlayRoute.Clipboard(0)); callbacks.onClipboard?.invoke() },
                            onQuickSend = { viewModel.showOverlay(OverlayRoute.Clipboard(1)); callbacks.onQuickSend?.invoke() },
                            onKeyboardResize = { callbacks.onKeyboardResize?.invoke(); viewModel.closeOverlay() },
                            onEmoji = { viewModel.showOverlay(OverlayRoute.Emoji) },
                            onFeedback = {
                                // 点击反馈入口即消耗红点链路，然后打开独立的 Python 自绘页面
                                UiOverrides.clearBadgeChain()
                                viewModel.closeOverlay()
                                FeedbackActivity.start(context)
                            },
                            onReloadConfig = { callbacks.onReloadConfig?.invoke(); viewModel.closeOverlay() },
                            onSettings = { callbacks.onSettings?.invoke(); viewModel.closeOverlay() },
                            onSchemaList = { viewModel.pushOverlay(OverlayRoute.SchemaList) },
                            onToggleDarkMode = { callbacks.onToggleDarkMode?.invoke() },
                            onToolbarCustomize = { viewModel.showOverlay(OverlayRoute.ToolbarCustomize) },
                            onFloatingModeToggle = { callbacks.onFloatingModeChange?.invoke(!state.isFloatingMode); viewModel.closeOverlay() },
                            onToggleSchemaSwitch = { sw -> callbacks.onToggleSchemaSwitch?.invoke(sw); viewModel.closeOverlay() },
                        ),
                        modifier = Modifier.fillMaxWidth().fillMaxHeight()
                    )
                    is OverlayRoute.SchemaList -> SchemaListView(
                        schemas = state.schemas,
                        currentSchemaId = state.currentSchemaId,
                        backgroundColor = keyboardBgColor,
                        accentColor = accentColor,
                        keyTextColor = keyTextColor,
                        keyBgColor = keyBgColor,
                        onSelectSchema = { schemaId ->
                            callbacks.onSwitchSchema?.invoke(schemaId)
                            viewModel.closeOverlay()
                        },
                        onBack = { viewModel.popOverlay() },
                        modifier = Modifier.fillMaxWidth().fillMaxHeight()
                    )
                    is OverlayRoute.Clipboard -> clipboardPanel(
                        Modifier.fillMaxWidth().fillMaxHeight()
                    )
                    is OverlayRoute.ToolbarCustomize -> ToolbarCustomizeView(
                        toolbarButtons = state.toolbarButtons,
                        keyTextColor = keyTextColor,
                        backgroundColor = keyboardBgColor,
                        accentColor = accentColor,
                        keyBgColor = keyBgColor,
                        onUpdateToolbarButtons = callbacks.onUpdateToolbarButtons,
                        onDismiss = { viewModel.closeOverlay() },
                        bottomPaddingDp = state.keyboardBottomPaddingDp,
                        modifier = Modifier.fillMaxWidth().fillMaxHeight()
                    )
                    is OverlayRoute.Edit -> {
                        val editAction: (String) -> Unit = { action ->
                            when (action) {
                                "delete" -> callbacks.onKeyPress("delete", false)
                                "enter" -> callbacks.onKeyPress("enter", false)
                                else -> callbacks.onToolbarEditingAction?.invoke(action)
                            }
                        }
                        EditKeyboardLayout(
                            onAction = editAction,
                            onBack = { viewModel.closeOverlay() },
                            backgroundColor = keyboardBgColor,
                            textColor = keyTextColor,
                            accentColor = accentColor,
                            keyBgColor = keyBgColor,
                            bottomPaddingDp = state.keyboardBottomPaddingDp,
                            modifier = Modifier.fillMaxWidth().fillMaxHeight()
                        )
                    }
                    is OverlayRoute.Emoji -> EmojiKeyboardLayout(
                        onEmojiSelect = { emoji ->
                            if (emoji == "delete") {
                                callbacks.onKeyPress("delete", false)
                            } else {
                                callbacks.onCommitText?.invoke(emoji)
                            }
                        },
                        onImageEmojiSelect = callbacks.onCommitImage,
                        onBack = { viewModel.closeOverlay() },
                        backgroundColor = keyboardBgColor,
                        textColor = keyTextColor,
                        accentColor = accentColor,
                        bottomPaddingDp = state.keyboardBottomPaddingDp,
                        modifier = Modifier.fillMaxWidth().fillMaxHeight()
                    )
                    is OverlayRoute.Symbol -> SymbolKeyboardLayout(
                        onSelect = { symbol ->
                            if (symbol == "delete") {
                                callbacks.onKeyPress("delete", false)
                            } else {
                                callbacks.onCommitText?.invoke(symbol)
                            }
                        },
                        onBack = { viewModel.closeOverlay() },
                        backgroundColor = keyboardBgColor,
                        textColor = keyTextColor,
                        accentColor = accentColor,
                        keyBgColor = keyBgColor,
                        bottomPaddingDp = state.keyboardBottomPaddingDp,
                        modifier = Modifier.fillMaxWidth().fillMaxHeight()
                    )
                    is OverlayRoute.CandidatePage -> CandidatePage(
                        state = CandidatePageState(
                            candidates = candidateState.value.candidates.toList(),
                            candidateComments = candidateState.value.candidateComments.toList(),
                            associationCandidates = candidateState.value.associationCandidates.toList(),
                            backgroundColor = keyboardBgColor,
                            textColor = candidateTextColor,
                            hasNextPage = candidateState.value.hasNextPage,
                            hasPrevPage = candidateState.value.hasPrevPage,
                            bottomPaddingDp = state.keyboardBottomPaddingDp,
                            candidateSources = candidateState.value.candidateSources,
                        ),
                        callbacks = CandidatePageCallbacks(
                            onCandidateSelect = { index, candidate ->
                                callbacks.onCandidateSelect(index, candidate)
                                viewModel.closeOverlay()
                            },
                            onCustomPhraseAction = { word, action ->
                                callbacks.onCustomPhraseAction?.invoke(word, action)
                            },
                            onUiDiagnosticEvent = callbacks.onUiDiagnosticEvent,
                            onAssociationSelect = { index, candidate ->
                                callbacks.onAssociationSelect?.invoke(index, candidate)
                                viewModel.closeOverlay()
                            },
                            onPageDown = callbacks.onPageDown,
                            onPageUp = callbacks.onPageUp,
                            onBack = { viewModel.closeOverlay() },
                        ),
                        modifier = Modifier.fillMaxWidth().fillMaxHeight()
                    )
                    is OverlayRoute.SplitWords -> SplitWordsView(
                        text = p.route.text,
                        backgroundColor = keyboardBgColor,
                        viewModel = viewModel,
                        onBack = { viewModel.popOverlay() },
                        onNavigateToQuickSend = { viewModel.pushOverlay(OverlayRoute.Clipboard(1)) },
                        onSelectChar = { char -> callbacks.onCommitText?.invoke(char) },
                        onDeleteText = { count -> callbacks.onDeleteText?.invoke(count) },
                        bottomPaddingDp = state.keyboardBottomPaddingDp,
                        modifier = Modifier.fillMaxWidth().fillMaxHeight()
                    )
                    // 上游新增路由：用户树尚未接入对应面板，暂不处理以保持原行为
                    is OverlayRoute.SchemaSwitches -> {}
                    is OverlayRoute.ToolPanel -> {}
                }
                else -> {}
            }
        }
        }
    }
}
}

/**
 * 语音输入过程状态悬浮标签（临时可观测性 UI）：
 * 半透明覆盖在输入工具栏上方，仅显示文本；不设置任何点击/手势修饰符，
 * 不参与触摸命中，工具栏按钮点击完全不受影响。
 * 抬手后 UI 保持 PROCESSING（service 层 finalizing 标志驱动）直到最终结果上屏，
 * 冷按等模型的数秒内也持续可见，消除"录音→计算→上屏"黑箱。
 */
@androidx.compose.runtime.Composable
private fun VoiceStatusLabel(
    recognitionState: com.kingzcheung.xime.speech.RecognitionState,
    recognizedText: String,
    modifier: Modifier = Modifier
) {
    var heldText by remember { mutableStateOf("") }
    // 本次会话是否已进入过聆听态：区分"按下初始准备"与"抬手后计算中"两种 PROCESSING
    var seenListening by remember { mutableStateOf(false) }
    SideEffect {
        when (recognitionState) {
            com.kingzcheung.xime.speech.RecognitionState.LISTENING -> {
                seenListening = true
                if (recognizedText.isNotEmpty()) heldText = recognizedText
            }
            com.kingzcheung.xime.speech.RecognitionState.IDLE -> seenListening = false
            else -> {}
        }
    }
    LaunchedEffect(recognitionState) {
        if (recognitionState == com.kingzcheung.xime.speech.RecognitionState.IDLE) {
            kotlinx.coroutines.delay(800)
            heldText = ""
        }
    }

    val visible = recognitionState == com.kingzcheung.xime.speech.RecognitionState.PROCESSING ||
        recognitionState == com.kingzcheung.xime.speech.RecognitionState.LISTENING ||
        (recognitionState == com.kingzcheung.xime.speech.RecognitionState.IDLE && heldText.isNotEmpty())
    if (!visible) return

    val label = when (recognitionState) {
        com.kingzcheung.xime.speech.RecognitionState.PROCESSING ->
            if (seenListening) {
                if (heldText.isNotEmpty()) "识别中：$heldText" else "识别中…"
            } else {
                "正在准备录音…"
            }
        com.kingzcheung.xime.speech.RecognitionState.LISTENING ->
            if (recognizedText.isEmpty()) "正在聆听…" else "录音中：$recognizedText"
        else -> "识别中：$heldText"
    }

    androidx.compose.material3.Surface(
        modifier = modifier
            .padding(horizontal = 24.dp, vertical = 2.dp),
        shape = RoundedCornerShape(16.dp),
        color = Color(0xB3000000)
    ) {
        Text(
            text = label,
            color = Color.White,
            fontSize = 12.sp,
            maxLines = 1,
            overflow = androidx.compose.ui.text.style.TextOverflow.Ellipsis,
            modifier = Modifier.padding(horizontal = 12.dp, vertical = 5.dp)
        )
    }
}

/**
 * 手写候选过滤：只保留 CJK 统一汉字码位。
 * 这样会去掉标点/字母/数字等特殊符号，以及康熙部首（U+2F00–U+2FDF）、
 * 部首补充（U+2E80–U+2EFF）、笔画（U+31C0–U+31EF）这类纯部首字形；
 * 而“一”“二”等在统一汉字区内的常用字不受影响。
 */
private fun isCjkIdeographCodePoint(cp: Int): Boolean =
    cp in 0x4E00..0x9FFF ||    // CJK 统一汉字
        cp in 0x3400..0x4DBF ||  // 扩展 A
        cp in 0xF900..0xFAFF ||  // 兼容汉字
        cp in 0x20000..0x323AF   // 扩展 B 及以后

/** 统一汉字区内的纯偏旁/笔画字形（常见手写候选里的“部首字”），默认过滤；不含「一」等常用字。 */
private val HANDWRITING_RADICAL_ONLY = setOf(
    '丶', '丿', '丨', '亅', '乚', '乛',
    '亻', '氵', '扌', '忄', '阝', '刂', '讠', '钅', '纟',
    '艹', '辶', '宀', '犭', '饣', '礻', '衤', '疒',
    '卩', '廴', '匚', '匸', '凵', '冂', '冖', '勹'
)

private fun filterHandwritingCandidates(candidates: List<String>): List<String> {
    val kept = candidates.filter { s ->
        s.isNotEmpty() &&
            s.codePoints().allMatch { cp -> isCjkIdeographCodePoint(cp) } &&
            s.none { it in HANDWRITING_RADICAL_ONLY }
    }
    // 全部被过滤时退回原列表，避免没有任何候选可选
    return kept.ifEmpty { candidates }
}
