#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$PROJECT_DIR"
WORKSPACE_DIR="$(dirname "$PROJECT_DIR")"

if (($#)); then
    echo "错误: 本脚本不使用命令行参数，请修改文件开头的“构建参数”配置区。" >&2
    exit 2
fi

# Python 运行时版本在解析 BUILD_ABIS 后确定（arm32 需要 3.11）

# ============================================================
# 构建参数：需要调整时只修改本段。
# APP_ICON_PATH 默认使用项目原始矢量图标；可改为 PNG、WebP 或矢量 XML 文件。
# ============================================================
# 注：BUILD_ABIS 可用环境变量覆盖（如 BUILD_ABIS=armeabi-v7a ./debug_build_secexp.sh 出 arm32 包），默认 arm64-v8a。
unset APPLICATION_ID VERSION_CODE VERSION_NAME APP_NAME
VERSION_CODE="${VERSION_CODE:-20261211}"

APP_CHINESE_NAME="${APP_CHINESE_NAME:-随手}"
APP_NAME="${APP_CHINESE_NAME}输入法"
#APP_ICON_PATH="${APP_ICON_PATH:-$PROJECT_DIR/app/icons/iFly_xunfei/official_app_high_icon.png}"
# 图标模式：auto=按文件自动判断；legacy=强制旧式位图；adaptive=强制自适应图标。
APP_ICON_MODE="${APP_ICON_MODE:-adaptive}"

#APP_NAME="${VERSION_CODE: -4}输入法"
APP_ICON_PATH="${APP_ICON_PATH:-$PROJECT_DIR/app/icons/suishou/adaptive.xml}"

PROJECT_NAME="${PROJECT_DIR##*/}"

SECEXP="${SECEXP:-1}"
APPLICATION_ID="${APPLICATION_ID:-com.qgb.${PROJECT_NAME}}"
VERSION_NAME="${VERSION_NAME:-${VERSION_CODE}有问题请联系作者  }"

APK_BASENAME="${APPLICATION_ID}"
BUILD_ABIS="${BUILD_ABIS:-arm64-v8a}"

# Chaquopy 限制：Python 3.12+ 只支持 64 位，armeabi-v7a 只能用 3.11。
if [[ "$BUILD_ABIS" == *"armeabi-v7a"* ]]; then
    PYTHON_VERSION="${PYTHON_VERSION:-3.11}"
else
    PYTHON_VERSION="${PYTHON_VERSION:-3.13}"
fi
if [[ ! -x "/usr/bin/python${PYTHON_VERSION}" ]]; then
    if [[ "$PYTHON_VERSION" == "3.13" ]]; then
        "$PROJECT_DIR/scripts/install-python313.sh"
    else
        echo "错误: 缺少 /usr/bin/python${PYTHON_VERSION}（arm32 需要 Python 3.11）" >&2
        exit 1
    fi
fi
# v3 签名块声明的 minSdk 必须与应用实际 minSdk 一致，直接从 Gradle 配置读取；
# 读不到时退回 24（与 apk_sign.py 的默认值保持一致）。
MIN_SDK="$(sed -n 's/^[[:space:]]*minSdk[[:space:]]*=[[:space:]]*\([0-9]\+\).*/\1/p' "$PROJECT_DIR/app/build.gradle.kts" 2>/dev/null | head -n 1)"
MIN_SDK="${MIN_SDK:-24}"

OUT_DIR="${OUT_DIR:-$PROJECT_DIR/out}"

GRADLE_USER_HOME="$WORKSPACE_DIR/.gradle"
ANDROID_USER_HOME="$WORKSPACE_DIR/.android"
# ============================================================

if [[ ! -f "$APP_ICON_PATH" || ! -r "$APP_ICON_PATH" || ! -s "$APP_ICON_PATH" ]]; then
    echo "错误: 图标文件不存在、不可读或为空：$APP_ICON_PATH" >&2
    exit 1
fi

APP_ICON_PATH="$(realpath -- "$APP_ICON_PATH")"
printf '%s 应用图标文件：%s\n' $VERSION_CODE "$APP_ICON_PATH"

# ============================================================
# 桌面启动图标：自动判断旧式位图 / 自适应图标，统一生成为 @mipmap/app_launcher_icon。
#   legacy   : mipmap-xxhdpi/app_launcher_icon.png（位图/矢量，走 legacy 渲染）
#   adaptive : mipmap-anydpi-v26/app_launcher_icon.xml（自适应图标）
# 判定：XML 含 <adaptive-icon> => adaptive；位图与普通 XML 矢量 => legacy。
# 位图会先裁掉透明留白并居中到正方形，避免 Launcher 二次缩放后视觉偏小。
# 可用 APP_ICON_MODE=legacy|adaptive 强制覆盖 auto。
# ============================================================
# 桌面启动图标 + debug 启动前景：统一由 scripts/icon.py 生成（模式判定、裁切、缩放）。
# 图标属于边缘资源：PIL 缺失或处理失败只降级为复制，不阻断构建。
ICON_DEBUG_RES="$PROJECT_DIR/app/src/debug/res"
ICON_MODE="$(python3 "$PROJECT_DIR/scripts/icon.py" apply \
    --icon "$APP_ICON_PATH" \
    --mode "$APP_ICON_MODE" \
    --res-dir "$ICON_DEBUG_RES" \
    --main-res-dir "$PROJECT_DIR/app/src/main/res" \
    --version-code "$VERSION_CODE")"

# ============================================================
# 新增环境隔离：强制让 Gradle 和 Android 工具依赖外层工作区目录
# 显式 mkdir -p 预先创建目录，防止 AGP 的 AndroidDirectoryCreator 崩溃。
# ============================================================
export GRADLE_USER_HOME ANDROID_USER_HOME

mkdir -p "$GRADLE_USER_HOME" "$ANDROID_USER_HOME"
# ============================================================

# 任何一次变更都必须显式传入；禁止把 SECEXP 或构建环境写进版本名/包名。
export APP_NAME APP_CHINESE_NAME APK_BASENAME APPLICATION_ID VERSION_CODE VERSION_NAME BUILD_ABIS SECEXP

mkdir -p "$OUT_DIR"

# 1) 定位 Android SDK（兼容 build.sh 的默认路径）；找不到直接失败。
ANDROID_HOME_DEFAULT="$(python3 "$PROJECT_DIR/scripts/toolchain.py" sdk --project-dir "$PROJECT_DIR")" || {
    echo "错误: 未找到 Android SDK，请先设置 ANDROID_HOME 或确保存在 android-36 平台。" >&2
    exit 1
}
export ANDROID_HOME="$ANDROID_HOME_DEFAULT"
export ANDROID_SDK_ROOT="${ANDROID_SDK_ROOT:-$ANDROID_HOME_DEFAULT}"

# ============================================================
# 可重复构建：工具链指纹检测（只告警，永不阻断构建）
# 首次运行写入 repro_env_baseline.json；以后不一致只提醒。
# ============================================================
python3 "$PROJECT_DIR/scripts/toolchain.py" fingerprint \
    --project-dir "$PROJECT_DIR" \
    --sdk "$ANDROID_HOME_DEFAULT" \
    --python "/usr/bin/python${PYTHON_VERSION}" \
    || echo "警告: 工具链指纹检测失败，继续构建。" >&2


# ============================================================
# 子模块同步：只认 .gitmodules 里的 path/url，rsync 权威覆盖
# ============================================================
relpath=.gradle/wrapper/dists/gradle-9.5.0-bin/estug5qhtw5xqrldjyqnn9yr5
# 由于设置了 GRADLE_USER_HOME 为外层目录，在 WORKSPACE_DIR 确保对应的目录结构存在
mkdir -p "$WORKSPACE_DIR/$relpath"

SUBMODULE_SECTION="[submodule \"app/src/main/python/multi_mqtt\"]"
SUBMODULE_PATH_VALUE=""
SUBMODULE_URL_VALUE=""
current_section=""

if [[ -f "$PWD/.gitmodules" ]]; then
    while IFS= read -r line; do
        if [[ "$line" =~ ^\[submodule\ \".*\"\]$ ]]; then
            current_section="$line"
        fi
        if [[ "$current_section" == "$SUBMODULE_SECTION" ]]; then
            if [[ "$line" =~ ^[[:space:]]*path[[:space:]]*=[[:space:]]*(.*)$ ]]; then
                # 用捕获组取完整值；不能用 ${line##*=}，那是最长前缀匹配，
                # 会截断含 '=' 的值（如带查询参数的 URL token=abc 只剩 abc）。
                SUBMODULE_PATH_VALUE="${BASH_REMATCH[1]}"
                SUBMODULE_PATH_VALUE="${SUBMODULE_PATH_VALUE//[[:space:]]/}"
            elif [[ "$line" =~ ^[[:space:]]*url[[:space:]]*=[[:space:]]*(.*)$ ]]; then
                SUBMODULE_URL_VALUE="${BASH_REMATCH[1]}"
                SUBMODULE_URL_VALUE="${SUBMODULE_URL_VALUE//[[:space:]]/}"
            fi
        fi
    done < "$PWD/.gitmodules"
fi

if [[ -z "$SUBMODULE_PATH_VALUE" || -z "$SUBMODULE_URL_VALUE" ]]; then
    echo "错误: 无法从 .gitmodules 解析 app/src/main/python/multi_mqtt 的 path/url，构建中止。" >&2
    exit 1
fi

target_dir="$PWD/$SUBMODULE_PATH_VALUE"
source_dir="$SUBMODULE_URL_VALUE"
# 相对路径统一转成绝对路径（相对脚本所在目录）
if [[ "$source_dir" != /* ]]; then
    source_dir="$PWD/$source_dir"
fi
# 规范化路径（去掉 ../ 之类）
if [[ -d "$source_dir" ]]; then
    source_dir="$(cd "$source_dir" && pwd)"
fi

if [[ -d "$source_dir" ]]; then
    echo "同步目录: $source_dir -> $target_dir"
    mkdir -p "$target_dir"
    # 清掉目标里可能残留的 .git（旧的 submodule 痕迹），否则它还是个 git 仓库
    rm -rf "$target_dir/.git"
    rsync --delete-excluded \
          --include='/*.py' --exclude='*' \
          -a "$source_dir/" "$target_dir/" \
        || echo "警告: rsync 返回非零，忽略并继续构建。" >&2
    # 强制清理：同步后只保留根级 .py，删除子目录和其他文件
    find "$target_dir" -mindepth 1 -maxdepth 1 ! -name "*.py" -exec rm -rf -- {} +
else
    echo "警告: 同步源目录不存在: $source_dir，跳过 rsync。" >&2
fi

# ============================================================
# 可重复构建：统一 Python 源码 mtime、清理 __pycache__
# Chaquopy 打包 assets/chaquopy/app.imy 时会带上源文件时间戳，mtime 不稳
# 会让同一份源码产出不同的 app.imy。在 gradle 之前钉死时间。
# ============================================================
normalize_python_sources() {
    local stamp="2026-11-11 00:00:00 UTC"
    local roots=("$PROJECT_DIR/app/src/main/python")
    # site-packages 如果被解包到源码树，一并纳入（当前默认由 chaquopy 管理）
    [[ -d "$PROJECT_DIR/app/src/main/python/site-packages" ]] && \
        roots+=("$PROJECT_DIR/app/src/main/python/site-packages")
    local root
    for root in "${roots[@]}"; do
        [[ -d "$root" ]] || continue
        find "$root" -type d -name '__pycache__' -prune -exec rm -rf -- {} + 2>/dev/null || true
        find "$root" -type f \( -name '*.pyc' -o -name '*.pyo' \) -delete 2>/dev/null || true
        find "$root" -type f -name '*.py' -exec touch -d "$stamp" -- {} + 2>/dev/null || true
    done
    echo "已统一 Python 源码 mtime: $stamp，并清理 __pycache__"
}
normalize_python_sources

ensure_native_dependency() {
    local repository="$1"
    local destination="$2"
    local marker="$destination/CMakeLists.txt"
    if [[ -f "$marker" ]]; then
        return 0
    fi

    local temporary_directory
    temporary_directory="$(mktemp -d)"
    # 显式清理，不用 RETURN trap：本函数在 `|| true` 下调用，set -e 会被禁用，
    # trap 一旦在异常路径残留，之后每次函数返回都会误执行 rm -rf。
    echo "缺少 native 依赖，正在下载: $repository"
    if ! git clone --depth 1 --recurse-submodules "$repository" "$temporary_directory/source"; then
        echo "警告: 下载 native 依赖失败: $repository" >&2
        rm -rf "$temporary_directory"
        return 1
    fi
    mkdir -p "$destination"
    if ! cp -a "$temporary_directory/source/." "$destination/"; then
        echo "警告: 复制 native 依赖失败: $repository -> $destination" >&2
        rm -rf "$temporary_directory"
        return 1
    fi
    rm -rf "$temporary_directory"
    return 0
}

ensure_native_dependency "https://github.com/google/snappy.git" "app/src/main/jni/snappy" || true

# ============================================================
# librime 与插件源码准备（曾在全新构建机上直接导致 CMake/编译失败）
#   1) librime 必须使用主仓 index 记录的提交（ximeiorg fork），
#      不能拉上游 rime/librime 的 master：上游 core 的 Dictionary/Candidate
#      API 与 librime-correction、librime-t9 不匹配，会报
#      “no member named 'LookupAll' / only virtual member functions can be marked 'override'”。
#   2) librime/plugins 只跟踪 CMakeLists 和适配代码，真正插件源码在主仓
#      兄弟目录（librime-octagram/predict/lua 等）。这些目录是子模块，
#      没初始化时是空目录，plugins 下也不是软链，CMake 的 add_subdirectory
#      会直接报 “does not contain a CMakeLists.txt file”。
# ============================================================
librime_git_url() {
    local url origin_url credential
    url="$(git config -f .gitmodules --get submodule.librime.url 2>/dev/null || true)"
    # .gitmodules 里是 git@github.com: 形式，构建机通常没有 SSH key，改成带凭据的 https
    if [[ "$url" == git@github.com:* ]]; then
        url="https://github.com/${url#git@github.com:}"
    fi
    if [[ "$url" == https://github.com/* ]]; then
        origin_url="$(git remote get-url origin 2>/dev/null || true)"
        if [[ "$origin_url" =~ ^https://([^@/]+)@github\.com/ ]]; then
            credential="${BASH_REMATCH[1]}"
            url="https://${credential}@github.com/${url#https://github.com/}"
        fi
    fi
    printf '%s\n' "$url"
}

prepare_librime() {
    local path=app/src/main/jni/librime
    local commit url
    commit="$(git ls-tree HEAD "$path" | awk '{print $3}')"
    [[ -n "$commit" ]] || return 0
    url="$(librime_git_url)"

    if [[ -d "$path/.git" ]]; then
        git -C "$path" fetch --depth 1 "$url" "$commit" >/dev/null 2>&1 || true
        git -C "$path" checkout -f "$commit" >/dev/null 2>&1 || true
    fi

    # 目录为空、不是 git 仓库，或提交仍对不上时，按 index 提交重新拉取
    if [[ "$(git -C "$path" rev-parse HEAD 2>/dev/null || true)" != "$commit" ]]; then
        echo "重新获取 librime 源码: $commit"
        rm -rf "$path"
        git config "submodule.librime.url" "$url"
        git submodule update --init --depth 1 "$path" || true
        git -C "$path" checkout -f "$commit" >/dev/null 2>&1 || true
    fi

    # librime 自身依赖（glog/leveldb/marisa-trie/opencc/yaml-cpp 等）
    git -C "$path" submodule update --init --depth 1 --recursive >/dev/null 2>&1 || true
}

link_librime_plugin() {
    local name="$1"
    local source_name="${2:-$1}"
    local source="$PWD/app/src/main/jni/$source_name"
    local destination="$PWD/app/src/main/jni/librime/plugins/$name"
    [[ -d "$source" ]] || return 0
    if [[ -e "$destination" && ! -L "$destination" ]]; then
        rm -rf "$destination"
    fi
    if [[ ! -L "$destination" ]]; then
        ln -s "../../$source_name" "$destination"
    fi
}

prepare_librime || echo "警告: librime 源码准备失败，继续尝试构建。" >&2

# 插件子模块：octagram / predict / lua（含 lua 运行时依赖）
for plugin_path in librime-octagram librime-predict librime-lua librime-lua-deps; do
    git submodule update --init --depth 1 "app/src/main/jni/$plugin_path" || true
done

# plugins 目录软链（correction/t9 是主仓普通目录，其余是上面的子模块）
link_librime_plugin librime-correction
link_librime_plugin librime-t9
link_librime_plugin librime-octagram
link_librime_plugin librime-predict
link_librime_plugin lua librime-lua

[ ! -f "$PWD/app/src/main/python/aliyun_git.py" ] && wget -q -O "$PWD/app/src/main/python/aliyun_git.py" https://github.com/QGB/git.bat/raw/refs/heads/master/aliyun_git.py || true

# 构建缓存恢复后复用原生产物：
# 1) 缓存里的 app/.cxx 用 pax 格式原样保留了构建时的纳秒 mtime，AGP 的
#    configure_fingerprint.bin 和 ninja 的 .ninja_deps 都依赖这些时间戳，所以
#    这里不能再统一 touch 产物或 .cxx 目录；
# 2) restore 之后才 clone 的 snappy/librime 等原生源码、以及新机器刚 clone 的
#    主仓源码，mtime 都是当前时间，比缓存里的 .o 新，ninja 会误判需要重编。
#    这里把 app/src/main/jni 下所有文件 mtime 调旧，再按 configure_fingerprint.bin
#    把 CMakeLists/.cmake 还原成缓存构建时的时间（AGP configure 指纹要求）。
# 只有 restore 写了标记且缓存提交与当前 HEAD 一致才执行，正常构建不受影响。
CACHE_RESTORED_MARKER="$WORKSPACE_DIR/.xime_build_cache_restored"
if [[ -f "$CACHE_RESTORED_MARKER" ]]; then
    if [[ "$(cat "$CACHE_RESTORED_MARKER" 2>/dev/null || true)" == "1" ]]; then
        # 跳过 CMake configure 时，补齐 configure 阶段会做的源码补丁与 thirdparty 拷贝
        if [[ -d "$PROJECT_DIR/.xime_cache_overrides" ]]; then
            cp -a "$PROJECT_DIR/.xime_cache_overrides/app/src/main/jni/." "$PROJECT_DIR/app/src/main/jni/" 2>/dev/null || true
            rm -rf "$PROJECT_DIR/.xime_cache_overrides" || true
        fi
        if [[ ! -d "$PROJECT_DIR/app/src/main/jni/librime-lua/thirdparty" && -d "$PROJECT_DIR/app/src/main/jni/librime-lua-deps" ]]; then
            cp -a "$PROJECT_DIR/app/src/main/jni/librime-lua-deps" "$PROJECT_DIR/app/src/main/jni/librime-lua/thirdparty" || true
        fi
        NATIVE_OLD_STAMP="2020-01-01 00:00:00 UTC"
        find "$PROJECT_DIR/app/src/main/jni" -type f -exec touch -d "$NATIVE_OLD_STAMP" -- {} + 2>/dev/null || true
        python3 "$PROJECT_DIR/scripts/push_build_cache.py" apply-mtimes || echo "警告: 还原 CMake configure mtime 失败，原生部分可能重新编译。" >&2
        echo "已调旧原生源码 mtime 并还原 CMake configure mtime（复用构建缓存）"
    else
        rm -rf "$PROJECT_DIR/.xime_cache_overrides" || true
        echo "构建缓存提交与当前 HEAD 不一致，原生产物会重新编译"
    fi
    rm -f "$CACHE_RESTORED_MARKER" || true
fi
# ============================================================

# 3a) APK 内 pip 依赖锁定：同主版本沿用上次锁定版本，主版本跃迁才升级。
#     结果写入 build/pip-app-requirements.txt，供 app/build.gradle.kts 的 pip{} 读取。
#     联网/解析失败只告警：有旧清单就沿用，没有就回退无版本依赖，绝不阻断构建。
python3 "$PROJECT_DIR/scripts/apk/pip_lock.py" resolve "$PROJECT_DIR" \
    || echo "警告: pip 依赖锁定失败，沿用现有清单或回退无版本依赖。" >&2
# ============================================================


# 2) 清理旧产物，确保输出是这个 secexp 对应的新包
find "$OUT_DIR" -maxdepth 1 -type f -name "${APK_BASENAME}-*.apk*" -delete 2>/dev/null || true

# 3) 先清理并编译 debug APK，确保同一输入输出一致。
rm -rf "$PROJECT_DIR/app/build/outputs/apk/debug" "$PROJECT_DIR/out/debug-secexp"
# 启动图标保证：清掉资源合并/打包中间产物。
# 历史问题：资源任务判定 up-to-date，packaged_res 还停留在旧状态，
# 导致 app/src/debug/res 里的图标没进 APK（即使 mergeDebugResources 已执行）。
rm -rf "$PROJECT_DIR/app/build/intermediates/merged_res" \
       "$PROJECT_DIR/app/build/intermediates/packaged_res" \
       "$PROJECT_DIR/app/build/intermediates/incremental/debug/mergeDebugResources" \
       "$PROJECT_DIR/app/build/intermediates/incremental/debug/packageDebugResources"
#mkdir -p "$PROJECT_DIR/out/debug-secexp"
./gradlew --no-daemon assembleDebug \
  --quiet \
  -PappName="$APP_NAME" \
  -PappChineseName="$APP_CHINESE_NAME" \
  -PapplicationId="$APPLICATION_ID" \
  -PversionCode="$VERSION_CODE" \
  -PversionName="$VERSION_NAME" \
  -PbuildAbis="$BUILD_ABIS" \
  -PpythonVersion="$PYTHON_VERSION" \
  -PappIconPath="$APP_ICON_PATH"

# 4) 找到编译出的 APK
APK_PATH="$(find "$PROJECT_DIR/app/build/outputs/apk/debug" -maxdepth 1 -type f -name "${APK_BASENAME}-${VERSION_CODE}-*.apk" -print -quit)"
if [[ -z "$APK_PATH" ]]; then
    APK_PATH="$(find "$PROJECT_DIR/app/build/outputs/apk/debug" -maxdepth 1 -type f -name '*.apk' -print -quit)"
fi
if [[ -z "$APK_PATH" ]]; then
    echo "错误: 未找到 debug APK，编译失败或输出命名和预期不一致。" >&2
    exit 1
fi

# 4b) 回写 pip 锁：以 APK 内实际安装的 dist-info 为准（Chaquopy 自己解析依赖，
#     可能与主机解析不同，锁必须记录真正进包的那一套）。失败只告警，不影响出包。
python3 "$PROJECT_DIR/scripts/apk/pip_lock.py" writeback "$APK_PATH" "$PROJECT_DIR" \
    || echo "警告: 回写 APK pip 锁失败（不影响出包）。" >&2

# 5) 先把 ZIP 元数据归一化，消除时间戳和文件顺序造成的差异，再对齐并签名。
#    Chaquopy 的 imy 内嵌 .pyc，头部带源码 mtime（等于构建时刻），不归一
#    app.imy/requirements-*.imy 永远对不上；改完 imy 必须同步 build.json 的 sha1。
REPACKED_APK="$PROJECT_DIR/app/build/outputs/apk/debug/repacked-${VERSION_CODE}-${BUILD_ABIS}.apk"
python3 "$PROJECT_DIR/scripts/apk/apk_pack.py" "$APK_PATH" "$REPACKED_APK"
rm -f "$APK_PATH"
APK_PATH="$REPACKED_APK"

# 6) 对齐 + 签名 + 导出一步完成：zipalign 必须在写入签名块之前，这个顺序已经
#    钉在 scripts/apk/apk_sign.py --align 内部，不再由脚本拼多个中间文件。
#    --out 直接落最终交付路径：内部先写 .tmp，apksigner verify 通过后才原子改名，
#    失败不会在 out/ 留下未验签的成品，也省掉一次整包拷贝。
#    构建时间与 git 短哈希由签名脚本写入签名块内的自定义 pair（不在 v2/v3 摘要范围），
#    改这两个字段不改变签名值，也不进 dex；同一份源码跳 commit 构建时 dex 完全一致。
#    BUILD_TIME_VALUE 可固定时间（可重复性测试），缺省取当前构建机本地时间。
SIGN_TIME_ARGS=()
if [[ -n "${BUILD_TIME_VALUE:-}" ]]; then
  SIGN_TIME_ARGS+=(--build-time "$BUILD_TIME_VALUE")
fi
GIT_HASH_VALUE="$(git -C "$PROJECT_DIR" rev-parse --short HEAD 2>/dev/null || printf 'unknown')"
OUT_APK="$OUT_DIR/${APK_BASENAME}-${VERSION_CODE}-${BUILD_ABIS}.apk"
python3 "$PROJECT_DIR/scripts/apk/apk_sign.py" "$APK_PATH" \
  --out "$OUT_APK" \
  --align \
  --mode secexp \
  --secexp "$SECEXP" \
  --sdk "$ANDROID_HOME_DEFAULT" \
  --min-sdk "$MIN_SDK" \
  --git-hash "$GIT_HASH_VALUE" \
  "${SIGN_TIME_ARGS[@]}"
rm -f "$APK_PATH"

echo
echo "SECEXP=$SECEXP"
# 构建后自检：输出 APK 实际生效的桌面图标资源，确认与选定模式一致
AAPT_BIN="$(find "$ANDROID_HOME_DEFAULT/build-tools" -maxdepth 2 -type f -name aapt -print 2>/dev/null | sort -V | tail -n 1)"
if [[ -n "$AAPT_BIN" ]]; then
    ICON_RES="$("$AAPT_BIN" dump badging "$OUT_APK" | sed -n "s/^application: .* icon='\([^']*\)'.*/\1/p" | head -n 1)"
    echo "ICON_RES=$ICON_RES"
fi
echo "ICON_MODE=$ICON_MODE"
echo "APK=$OUT_APK"



# 可选安装：INSTALL_APK=1 且本机有 adb 时直接覆盖安装
if [[ "${INSTALL_APK:-0}" == "1" ]]; then
    if command -v adb >/dev/null 2>&1; then
        adb install -r "$OUT_APK"
    else
        echo "警告: 未找到 adb，跳过安装（在带 adb 的机器上用 INSTALL_APK=1 可自动安装）" >&2
    fi
fi