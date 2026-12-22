#!/usr/bin/env python3
"""应用图标资源生成：桌面启动图标 + debug 启动前景。

  icon.py apply --icon <png|xml> --mode auto|legacy|adaptive --res-dir DIR [--version-code CODE]

动作：
  1. 判定模式：auto 时 XML 含 <adaptive-icon> 才用 adaptive，位图与普通 XML 矢量走 legacy
  2. 桌面图标：legacy -> mipmap-xxhdpi/app_launcher_icon.png（裁掉透明留白并居中到正方形）
                adaptive -> mipmap-anydpi-v26/app_launcher_icon.xml
  3. 启动前景：drawable-nodpi/ic_launcher_foreground.png（缩到 432px）

最终生效的模式打到 stdout（供 shell 记录），其余进度信息走 stderr。
PIL 缺失或处理异常时降级为直接复制并告警：图标属于边缘资源，不阻断构建。
"""

import argparse
import shutil
import sys
from pathlib import Path


FOREGROUND_MAX_SIZE = 432
MODE_LABELS = {"legacy": "legacy（旧式位图/矢量）", "adaptive": "adaptive（自适应图标 XML）"}


def log(message: str) -> None:
    print(message, file=sys.stderr)


def detect_mode(icon: Path, forced: str) -> str:
    if forced not in ("auto", "legacy", "adaptive"):
        raise SystemExit(f"错误: APP_ICON_MODE 只能是 auto/legacy/adaptive，当前: {forced}")
    if forced != "auto":
        return forced
    if icon.suffix.lower() == ".xml":
        data = icon.read_text(encoding="utf-8", errors="ignore")
        return "adaptive" if "<adaptive-icon" in data else "legacy"
    return "legacy"


def drop_legacy_icon_resource(res_dir: Path) -> None:
    """清掉旧版构建遗留的图标资源，避免同名资源互相覆盖。"""
    (res_dir / "drawable-xxhdpi" / "app_high_icon.png").unlink(missing_ok=True)
    try:
        (res_dir / "drawable-xxhdpi").rmdir()
    except OSError:
        pass


def write_launcher_icon(icon: Path, res_dir: Path, mode: str) -> None:
    mipmap_dir = res_dir / "mipmap-xxhdpi"
    adaptive_dir = res_dir / "mipmap-anydpi-v26"
    mipmap_dir.mkdir(parents=True, exist_ok=True)
    adaptive_dir.mkdir(parents=True, exist_ok=True)
    icon_png = mipmap_dir / "app_launcher_icon.png"
    icon_xml = mipmap_dir / "app_launcher_icon.xml"
    adaptive_xml = adaptive_dir / "app_launcher_icon.xml"

    if mode == "legacy":
        adaptive_xml.unlink(missing_ok=True)
        icon_xml.unlink(missing_ok=True)
        if icon.suffix.lower() == ".xml":
            shutil.copyfile(icon, icon_xml)
            icon_png.unlink(missing_ok=True)
            return
        try:
            from PIL import Image

            with Image.open(icon) as source:
                image = source.convert("RGBA")
            bbox = image.getchannel("A").getbbox()
            if not bbox:
                raise SystemExit(f"错误: 图标内容全透明: {icon}")
            if bbox == (0, 0, image.width, image.height):
                shutil.copyfile(icon, icon_png)
                return
            image = image.crop(bbox)
            side = max(image.width, image.height)
            canvas = Image.new("RGBA", (side, side), (0, 0, 0, 0))
            canvas.alpha_composite(
                image, ((side - image.width) // 2, (side - image.height) // 2)
            )
            canvas.save(icon_png, "PNG", optimize=True)
            return
        except SystemExit:
            raise
        except Exception as error:
            log(f"警告: 桌面图标裁切失败，直接复制原图: {error}")
        shutil.copyfile(icon, icon_png)
        return

    icon_png.unlink(missing_ok=True)
    icon_xml.unlink(missing_ok=True)
    if icon.suffix.lower() != ".xml":
        raise SystemExit("错误: adaptive 模式要求图标为 <adaptive-icon> XML")
    shutil.copyfile(icon, adaptive_xml)


def write_foreground(icon: Path, res_dir: Path, version_code: str) -> None:
    """启动图标直接落到 debug 专属资源目录，保证一定参与资源合并。"""
    foreground_dir = res_dir / "drawable-nodpi"
    foreground_dir.mkdir(parents=True, exist_ok=True)
    for stale in foreground_dir.glob("ic_launcher_foreground.*"):
        stale.unlink(missing_ok=True)
    target = foreground_dir / "ic_launcher_foreground.png"
    if icon.suffix.lower() == ".xml":
        log(f"{version_code} 图标为 XML，跳过 debug 前景位图注入（沿用主资源）")
        return
    try:
        from PIL import Image

        with Image.open(icon) as source:
            image = source.convert("RGBA")
        scale = FOREGROUND_MAX_SIZE / max(image.size)
        if scale < 1:
            size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
            image = image.resize(size, Image.LANCZOS)
        image.save(target, "PNG")
    except Exception as error:
        log(f"警告: 前景图标缩放失败，直接复制原图: {error}")
        shutil.copyfile(icon, target)
    log(f"{version_code} 已注入 debug 启动图标：{target}")


def apply(args) -> str:
    icon = args.icon.resolve()
    if not icon.is_file() or icon.stat().st_size == 0:
        raise SystemExit(f"错误: 图标文件不存在、不可读或为空：{icon}")

    mode = detect_mode(icon, args.mode)
    drop_legacy_icon_resource(args.res_dir)
    write_launcher_icon(icon, args.res_dir, mode)
    log(f"{args.version_code} 桌面图标模式: {MODE_LABELS[mode]}")
    write_foreground(icon, args.res_dir, args.version_code)
    return mode


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="生成应用图标资源（桌面图标 + debug 启动前景）")
    sub = parser.add_subparsers(dest="command", required=True)
    apply_parser = sub.add_parser("apply", help="一次性生成全部图标资源")
    apply_parser.add_argument("--icon", type=Path, required=True, help="源图标（PNG/WebP/矢量 XML）")
    apply_parser.add_argument("--mode", default="auto", help="auto|legacy|adaptive")
    apply_parser.add_argument("--res-dir", type=Path, required=True, help="debug 资源目录")
    apply_parser.add_argument("--version-code", default="", help="日志前缀")

    args = parser.parse_args(argv)
    print(apply(args))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
