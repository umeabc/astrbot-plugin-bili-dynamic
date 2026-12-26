"""用 Pillow 把动态卡片模型渲染成图片（不依赖浏览器 / Node）。"""

from __future__ import annotations

import asyncio
import io
import math
import os
import re
import weakref
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

try:
    from .dynamic_parser import (
        DynamicCard,
        ImageItem,
        VideoBlock,
        collect_image_urls,
        format_pub_time,
    )
except ImportError:  # pragma: no cover - 松散模块加载
    from dynamic_parser import (
        DynamicCard,
        ImageItem,
        VideoBlock,
        collect_image_urls,
        format_pub_time,
    )

PINK = "#FB7299"
TEXT_MAIN = "#18191C"
TEXT_MUTED = "#9499A0"
TEXT_SUB = "#61666D"
PANEL_BG = "#F6F7F8"
DIVIDER = "#EBEEF2"
CANVAS_BG = "#F2F4F8"
BLUE = "#5087EC"

_FONT_CANDIDATES_REGULAR = [
    # 自动下载缓存的 Noto Sans SC 与插件目录字体（由 _resolve_font_paths 放到更前）
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/Deng.ttf",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsun.ttc",
    "C:/Windows/Fonts/NotoSansSC-VF.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/noto-cjk/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/opentype/source-han-sans/SourceHanSansSC-Regular.otf",
    "/usr/share/fonts/adobe-source-han-sans/SourceHanSansCN-Regular.otf",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/wqy-microhei/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
]

_FONT_CANDIDATES_BOLD = [
    "C:/Windows/Fonts/msyhbd.ttc",
    "C:/Windows/Fonts/Dengb.ttf",
    "C:/Windows/Fonts/simhei.ttf",
    "C:/Windows/Fonts/simsunb.ttf",
    "C:/Windows/Fonts/NotoSansSC-VF.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Bold.otf",
    "/usr/share/fonts/opentype/source-han-sans/SourceHanSansSC-Bold.otf",
    "/usr/share/fonts/adobe-source-han-sans/SourceHanSansCN-Bold.otf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/System/Library/Fonts/PingFang.ttc",
]

_TUNA_BASE = (
    "https://mirrors.tuna.tsinghua.edu.cn/adobe-fonts/source-han-sans/OTF/SimplifiedChinese"
)

_VARIABLE_FONT_URLS = [
    "https://testingcf.jsdelivr.net/gh/google/fonts@main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf",
    "https://cdn.jsdelivr.net/gh/google/fonts@main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf",
    "https://fastly.jsdelivr.net/gh/google/fonts@main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf",
    "https://gcore.jsdelivr.net/gh/google/fonts@main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf",
    "https://raw.githubusercontent.com/google/fonts/main/ofl/notosanssc/NotoSansSC%5Bwght%5D.ttf",
]

_CJK_NAME_RE = re.compile(
    r"(cjk|notosanssc|sourcehan|wqy|wenquanyi|droid|simhei|msyh|simsun|songti|heiti)",
    re.IGNORECASE,
)


def _font_has_cjk(path: str) -> bool:
    """确认字体文件真的能渲染中文字符“中”（排除纯拉丁字体）。"""
    try:
        f = ImageFont.truetype(path, 20)
        m_cjk = bytes(f.getmask("中", mode="1"))
        m_miss = bytes(f.getmask("\u0378", mode="1"))
        return bool(m_cjk) and (not m_miss or m_cjk != m_miss)
    except Exception:
        return False


def _astrbot_data_fonts() -> tuple[list[str], list[str]]:
    dirs: list[Path] = []
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        dirs.append(Path(get_astrbot_data_path()))
    except Exception:
        pass
    dirs.extend([Path("/AstrBot/data"), Path.cwd() / "data"])
    regs: list[str] = []
    bolds: list[str] = []
    for d in dirs:
        r, b = d / "font.ttf", d / "font-bold.ttf"
        if str(r) not in regs:
            regs.append(str(r))
            bolds.append(str(b))
    return regs, bolds


def _scan_linux_fonts() -> list[str]:
    root = Path("/usr/share/fonts")
    if not root.is_dir():
        return []
    found: list[str] = []
    for dirpath, _, filenames in os.walk(root):
        for name in filenames:
            if name.lower().endswith((".ttf", ".ttc", ".otf")) and _CJK_NAME_RE.search(name):
                found.append(str(Path(dirpath) / name))
                if len(found) >= 20:
                    return found
    return found


def _resolve_font_paths(
    custom_path: str = "", data_dir: Path | None = None
) -> tuple[str | None, str | None]:
    reg_candidates: list[str] = []
    bold_candidates: list[str] = []

    if custom_path and Path(custom_path).is_file():
        p = Path(custom_path)
        reg_candidates.append(str(p))
        bold_candidates.extend(
            [
                str(p.with_name(p.stem + "-Bold" + p.suffix)),
                str(p),
            ]
        )

    # 插件目录内已下载/用户放置的字体优先
    if data_dir is not None:
        reg_candidates.extend(
            [
                str(data_dir / "fonts" / "SourceHanSansSC-Regular.otf"),
                str(data_dir / "fonts" / "NotoSansSC-VF.ttf"),
                str(data_dir / "font.ttf"),
            ]
        )
        bold_candidates.extend(
            [
                str(data_dir / "fonts" / "SourceHanSansSC-Bold.otf"),
                str(data_dir / "fonts" / "NotoSansSC-VF.ttf"),
                str(data_dir / "font-bold.ttf"),
            ]
        )

    ab_reg, ab_bold = _astrbot_data_fonts()
    reg_candidates.extend(ab_reg)
    bold_candidates.extend(ab_bold)
    reg_candidates.extend(_FONT_CANDIDATES_REGULAR)
    bold_candidates.extend(_FONT_CANDIDATES_BOLD)
    reg_candidates.extend(_scan_linux_fonts())

    reg: str | None = None
    for p in reg_candidates:
        if Path(p).is_file() and _font_has_cjk(p):
            reg = p
            break
    if reg is None:
        return None, None

    bold: str | None = None
    for p in bold_candidates:
        if Path(p).is_file() and (p == reg or _font_has_cjk(p)):
            bold = p
            break
    return reg, bold or reg


async def _fetch_font_file(url: str, dest: Path) -> bool:
    tmp = dest.with_name(dest.name + ".part")
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(90.0, connect=12.0), follow_redirects=True
        ) as client:
            async with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    return False
                with open(tmp, "wb") as f:
                    async for chunk in resp.aiter_bytes(256 * 1024):
                        f.write(chunk)
        if tmp.stat().st_size > 1_000_000 and _font_has_cjk(str(tmp)):
            os.replace(tmp, dest)
            return True
    except Exception:
        pass
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return False


async def _download_cjk_fonts(fonts_dir: Path) -> bool:
    """下载开源中文字体（思源黑体/Noto Sans SC），优先国内直连镜像。"""
    fonts_dir.mkdir(parents=True, exist_ok=True)
    reg = fonts_dir / "SourceHanSansSC-Regular.otf"
    bold = fonts_dir / "SourceHanSansSC-Bold.otf"
    if not (reg.is_file() and _font_has_cjk(str(reg))):
        if await _fetch_font_file(f"{_TUNA_BASE}/SourceHanSansSC-Regular.otf", reg):
            # 常规字体拿到后即可出图；粗体尽力下载
            await _fetch_font_file(f"{_TUNA_BASE}/SourceHanSansSC-Bold.otf", bold)
            return True
    elif bold.is_file():
        return True

    var_dest = fonts_dir / "NotoSansSC-VF.ttf"
    for url in _VARIABLE_FONT_URLS:
        if await _fetch_font_file(url, var_dest):
            return True
    return False


def _load_resized_image(data: bytes, max_side: int = 1500) -> Image.Image | None:
    try:
        with Image.open(io.BytesIO(data)) as src:
            if getattr(src, "is_animated", False):
                src.seek(0)
            src.load()
            # 提前缩放到卡片所需尺寸以内，避免大图原尺寸解码占爆 Docker 内存
            src.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
            return src.convert("RGBA").copy()
    except Exception:
        return None


class FontBank:
    def __init__(self, custom_path: str = "", data_dir: Path | None = None) -> None:
        self.custom_path = custom_path
        self.data_dir = data_dir
        reg, bold = _resolve_font_paths(custom_path, data_dir)
        self.reg_path = reg
        self.bold_path = bold
        self._cache: dict[tuple[int, bool], ImageFont.ImageFont] = {}

    @property
    def available(self) -> bool:
        return self.reg_path is not None

    def reload(self) -> None:
        self._cache.clear()
        self.reg_path, self.bold_path = _resolve_font_paths(
            self.custom_path, self.data_dir
        )

    def get(self, size: int, bold: bool = False) -> ImageFont.ImageFont:
        key = (int(size), bool(bold))
        if key in self._cache:
            return self._cache[key]
        if not self.reg_path:
            raise RuntimeError("未找到可用的中文字体")
        path = self.bold_path if bold else self.reg_path
        font: ImageFont.ImageFont | None = None
        try:
            font = ImageFont.truetype(str(path), key[0], index=0)
        except OSError:
            font = None
        # 单文件可变字体（或 Bold 与正文同一文件）：显式指定 wght 轴字重
        if font is not None:
            target_wght = 700 if bold else 400
            try:
                for a in font.get_variation_axes():
                    nm = a.get("name", b"")
                    nm_str = (
                        nm.decode("utf-8", errors="ignore")
                        if isinstance(nm, bytes)
                        else str(nm)
                    ).lower()
                    if "weight" in nm_str:
                        font.set_variation_by_axes([target_wght])
                        break
            except Exception:
                pass
        if font is None:
            font = ImageFont.load_default()
        self._cache[key] = font
        return font


def text_width(text: str, font: ImageFont.ImageFont) -> int:
    if not text or text == "\n":
        return 0
    # Pillow 的 RAQM 引擎对包含换行符的字符串调用 getlength 会直接抛 raqm_layout() failed
    s = text.replace("\r", "").replace("\n", "")
    if not s:
        return 0
    try:
        return int(math.ceil(font.getlength(s)))
    except Exception:
        try:
            bbox = font.getbbox(s)
            return max(0, bbox[2] - bbox[0])
        except Exception:
            size = int(getattr(font, "size", 20) or 20)
            return len(s) * size


_TOKEN_RE = re.compile(
    r"\n|[ \t]+|[\u2e80-\u9fff\uf900-\ufaff\uff00-\uffef]|[A-Za-z0-9_]+(?:['’\-][A-Za-z0-9_]+)*|[^\s]"
)

_MISSING_SIG_CACHE: "weakref.WeakKeyDictionary[Any, bytes]" = weakref.WeakKeyDictionary()


def clean_unsupported_chars(text: str, font: ImageFont.ImageFont) -> str:
    """剔除当前字体完全不支持的字形（避免画成豆腐块方框）。"""
    if not text:
        return text
    try:
        sig = _MISSING_SIG_CACHE.get(font)
    except TypeError:
        sig = None
    if sig is None:
        try:
            sig = bytes(font.getmask("\u0378", mode="1"))
        except Exception:
            return text
        try:
            _MISSING_SIG_CACHE[font] = sig
        except TypeError:
            pass
    if not sig:
        return text
    out = []
    for ch in text:
        try:
            keep = ch.isspace() or bytes(font.getmask(ch, mode="1")) != sig
        except Exception:
            keep = ch.isspace()  # 控制字符若导致 RAQM 异常且非空白则剔除
        if keep:
            out.append(ch)
    return "".join(out)


def _ellipsize(text: str, font: ImageFont.ImageFont, max_width: int) -> str:
    text = clean_unsupported_chars(text, font)
    if text_width(text, font) <= max_width:
        return text
    ell = "…"
    ell_w = text_width(ell, font)
    lo, hi = 0, len(text)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if text_width(text[:mid], font) + ell_w <= max_width:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return text[:best] + ell


def wrap_plain_lines(
    text: str,
    font: ImageFont.ImageFont,
    max_width: int,
    max_lines: int,
) -> list[str]:
    text = clean_unsupported_chars(text, font)
    lines: list[str] = []
    for para in str(text or "").split("\n"):
        cur = ""
        for m in _TOKEN_RE.finditer(para):
            tok = m.group(0)
            if not tok.strip() and not cur:
                continue
            if text_width(cur + tok, font) <= max_width:
                cur += tok
                continue
            if cur:
                lines.append(cur.rstrip())
                if len(lines) >= max_lines:
                    lines[-1] = _ellipsize(lines[-1], font, max_width)
                    return lines
            # 超长单词硬切
            rem = tok.lstrip(" ")
            while rem and text_width(rem, font) > max_width:
                cut = 1
                for i in range(1, len(rem) + 1):
                    if text_width(rem[:i], font) <= max_width:
                        cut = i
                    else:
                        break
                lines.append(rem[:cut])
                if len(lines) >= max_lines:
                    lines[-1] = _ellipsize(lines[-1], font, max_width)
                    return lines
                rem = rem[cut:]
            cur = rem
        if cur or not para:
            if para.strip():
                lines.append(cur.rstrip())
        if len(lines) >= max_lines:
            return lines[:max_lines]
    return lines[:max_lines] if lines else []


def _rounded_paste(
    canvas: Image.Image,
    img: Image.Image,
    box: tuple[int, int, int, int],
    radius: int = 12,
) -> None:
    x0, y0, x1, y1 = box
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    fitted = ImageOps.fit(
        img.convert("RGBA"), (w, h), method=Image.Resampling.LANCZOS
    )
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)
    canvas.paste(fitted, (x0, y0), mask)


def _circle_paste(
    canvas: Image.Image, img: Image.Image | None, x: int, y: int, size: int
) -> None:
    mask = Image.new("L", (size, size), 0)
    ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
    if img is not None:
        fitted = ImageOps.fit(
            img.convert("RGBA"), (size, size), method=Image.Resampling.LANCZOS
        )
        canvas.paste(fitted, (x, y), mask)
        return
    tile = Image.new("RGBA", (size, size), PINK)
    canvas.paste(tile, (x, y), mask)


def _fmt_duration(d: str) -> str:
    s = str(d or "").strip()
    if not s:
        return ""
    if s.isdigit() and int(s) < 86400:
        sec = int(s)
        return f"{sec // 60:02d}:{sec % 60:02d}"
    if re.fullmatch(r"\d+:\d{1,2}(:\d{1,2})?", s):
        return s
    return ""


def _open_images(raw_map: dict[str, bytes]) -> dict[str, Image.Image]:
    out: dict[str, Image.Image] = {}
    for url, data in raw_map.items():
        if not data:
            continue
        im = _load_resized_image(data, max_side=1500)
        if im is not None:
            out[url] = im
    return out


class DynamicCardRenderer:
    def __init__(
        self,
        client: Any,
        width: int = 800,
        max_text_lines: int = 14,
        font_path: str = "",
        data_dir: Path | None = None,
    ) -> None:
        self.client = client
        self.width = max(640, min(1080, int(width or 800)))
        self.max_text_lines = max(4, min(40, int(max_text_lines or 14)))
        self.fonts = FontBank(font_path, data_dir=data_dir)
        self.data_dir = data_dir
        self._font_lock = asyncio.Lock()

    @property
    def font_description(self) -> str:
        if self.fonts.available:
            return f"{self.fonts.reg_path} (bold={self.fonts.bold_path})"
        return "未找到（将自动下载 Noto Sans SC）"

    async def ensure_font(self) -> bool:
        """确保有可用的中文字体；系统无中文字体时自动下载思源黑体/Noto Sans SC。"""
        if self.fonts.available:
            return True
        async with self._font_lock:
            self.fonts.reload()
            if self.fonts.available:
                return True
            base = self.data_dir or Path.cwd()
            ok = await _download_cjk_fonts(base / "fonts")
            self.fonts.reload()
            return bool(ok and self.fonts.available)

    async def render(self, card: DynamicCard) -> bytes:
        if not await self.ensure_font():
            raise RuntimeError(
                "系统缺少中文字体，且自动下载 Noto Sans SC 失败（网络受限）。"
                "请将中文字体放入插件数据目录 data/font.ttf，或在插件配置 font_path 指定字体路径，"
                "或安装系统字体 fonts-noto-cjk。"
            )
        urls = collect_image_urls(card)[:60]
        sem = asyncio.Semaphore(6)

        async def fetch(u: str) -> tuple[str, bytes]:
            async with sem:
                try:
                    return u, await self.client.download_image(u)
                except Exception:
                    return u, b""

        pairs = await asyncio.gather(*(fetch(u) for u in urls))
        raw_map = dict(pairs)
        try:
            return await asyncio.to_thread(self._render_sync, card, raw_map)
        except Exception:
            # 主卡片渲染遇到意外版式/数据问题时，降级为精简图片卡片（仍是图片而不是纯文字）
            import logging

            logging.getLogger("astrbot").exception(
                "[bili_dynamic] 主卡片版式渲染异常，启用精简图片卡片兜底"
            )
            return await asyncio.to_thread(
                self._render_emergency_card, card, raw_map
            )

    def _render_emergency_card(
        self, card: DynamicCard, raw_map: dict[str, bytes]
    ) -> bytes:
        loaded = _open_images(raw_map)
        width = self.width
        margin, pad = 20, 24
        cw = width - (margin + pad) * 2
        canvas = Image.new("RGB", (width, 6000), CANVAS_BG)
        draw = ImageDraw.Draw(canvas)
        draw.rectangle((margin, margin, width - margin, 5980), fill="#FFFFFF")

        y = margin + pad
        x = margin + pad
        f_name = self.fonts.get(26, bold=True)
        f_body = self.fonts.get(23)
        f_small = self.fonts.get(18)

        avatar = loaded.get(card.author_face)
        _circle_paste(canvas, avatar, x, y, 56)
        draw.text(
            (x + 72, y + 4),
            _ellipsize(card.author_name or "B站动态", f_name, cw - 80),
            font=f_name,
            fill=card.vip_color if card.is_vip else TEXT_MAIN,
        )
        draw.text(
            (x + 72, y + 38),
            f"{format_pub_time(card.pub_ts)} · {card.action_label}",
            font=f_small,
            fill=TEXT_MUTED,
        )
        y += 84

        body = card.body_text.strip() or card.title or (card.video.title if card.video else "") or card.notice or "动态卡片"
        for line in wrap_plain_lines(body, f_body, cw, 14):
            draw.text((x, y), line, font=f_body, fill=TEXT_MAIN)
            y += 38
        y += 14

        imgs = [i for i in card.images[:4] if loaded.get(i.url)] or (
            [ImageItem(url=card.video.cover)] if card.video and loaded.get(card.video.cover) else []
        )
        for item in imgs:
            im = loaded.get(item.url)
            if im is None:
                continue
            cell = min(cw, 460)
            ratio = min(1.5, max(0.5, im.height / max(1, im.width)))
            h = int(cell * ratio)
            _rounded_paste(canvas, im, (x, y, x + cell, y + h), radius=10)
            y += h + 12
        if card.repost:
            rtext = f"转发自 {card.repost.author_name}：{card.repost.plain_summary(160)}"
            for line in wrap_plain_lines(rtext, f_small, cw - 20, 5):
                draw.text((x + 10, y), line, font=f_small, fill=TEXT_SUB)
                y += 28
            y += 8

        draw.text((x, y), card.url, font=f_small, fill=BLUE)
        final_h = min(5980, int(y + 50))
        out = Image.new("RGB", (width, final_h), "#FFFFFF")
        out.paste(canvas.crop((0, 0, width, final_h)), (0, 0))
        buf = io.BytesIO()
        out.save(buf, format="PNG", compress_level=6)
        return buf.getvalue()

    # ------------------------------------------------------------------
    # 同步绘制部分（在线程中执行）
    # ------------------------------------------------------------------

    def _draw_author_header(
        self,
        canvas: Image.Image,
        draw: ImageDraw.ImageDraw,
        card: DynamicCard,
        x: int,
        y: int,
        width: int,
        images: dict[str, Image.Image],
        avatar_size: int = 64,
    ) -> int:
        name_font = self.fonts.get(round(avatar_size * 0.41), bold=True)
        sub_font = self.fonts.get(round(avatar_size * 0.30))

        _circle_paste(
            canvas, images.get(card.author_face), x, y, avatar_size
        )
        if not card.author_face and card.author_name:
            # 头像下载失败时画首字
            ch = card.author_name[0]
            f = self.fonts.get(round(avatar_size * 0.45), bold=True)
            tw = text_width(ch, f)
            draw.text(
                (x + (avatar_size - tw) / 2, y + avatar_size * 0.24),
                ch,
                font=f,
                fill="#FFFFFF",
            )

        tx = x + avatar_size + 16
        ty = y - 2
        name = card.author_name or "未知用户"
        name_color = card.vip_color if card.is_vip else TEXT_MAIN
        max_name_w = width - avatar_size - 130
        disp_name = _ellipsize(name, name_font, max_name_w)
        draw.text((tx, ty), disp_name, font=name_font, fill=name_color)
        name_w = text_width(disp_name, name_font)

        if card.is_vip:
            bx = tx + name_w + 10
            by = ty + 4
            draw.rounded_rectangle(
                (bx, by, bx + 58, by + 24), radius=6, fill=PINK
            )
            vf = self.fonts.get(15, bold=True)
            draw.text((bx + 8, by + 1), "大会员", font=vf, fill="#FFFFFF")

        sub = f"{format_pub_time(card.pub_ts)} · {card.action_label}"
        draw.text(
            (tx, ty + round(avatar_size * 0.58)),
            _ellipsize(sub, sub_font, max_name_w),
            font=sub_font,
            fill=TEXT_MUTED,
        )

        brand_f = self.fonts.get(24, bold=True)
        brand = "bilibili"
        bw = text_width(brand, brand_f)
        if bw < width - avatar_size - 20:
            draw.text(
                (x + width - bw, y + 4),
                brand,
                font=brand_f,
                fill=PINK,
            )
        return y + avatar_size + 20

    def _draw_rich_text(
        self,
        canvas: Image.Image,
        draw: ImageDraw.ImageDraw,
        segments: list[Any],
        x: int,
        y: int,
        width: int,
        images: dict[str, Image.Image],
        font_size: int = 24,
        max_lines: int | None = None,
    ) -> int:
        max_lines = max_lines or self.max_text_lines
        line_height = round(font_size * 1.62)
        font = self.fonts.get(font_size)
        line_bottom_pad = round(font_size * 0.55)

        # 展平成可排版的 token：(kind, payload, font, color, width)
        tokens: list[tuple[str, Any, Any, str, int]] = []
        for seg in segments:
            color = seg.color or TEXT_MAIN
            em_img = images.get(seg.emoji_url) if seg.kind == "emoji" else None
            if seg.kind == "emoji" and em_img is not None:
                es = font_size + 4
                es_w = max(8, int(em_img.width * (es / max(1, em_img.height))))
                tokens.append(("img", em_img.resize((es_w, es), Image.Resampling.LANCZOS), font, color, es_w))
                continue
            seg_text = seg.text.replace("\r\n", "\n").replace("\r", "\n")
            for tok in _TOKEN_RE.findall(seg_text):
                tok = clean_unsupported_chars(tok, font)
                if tok:
                    w = 0 if tok == "\n" else text_width(tok, font)
                    tokens.append(("text", tok, font, color, w))

        lines: list[list[tuple[str, Any, Any, str, int]]] = []
        cur: list[tuple[str, Any, Any, str, int]] = []
        cur_w = 0
        truncated = False

        def flush() -> bool:
            nonlocal cur, cur_w, truncated
            if len(lines) >= max_lines:
                truncated = True
                cur = []
                cur_w = 0
                return False
            lines.append(cur)
            cur = []
            cur_w = 0
            return True

        for t in tokens:
            kind, payload, fnt, col, tw = t
            if kind == "text" and payload == "\n":
                if cur:
                    if not flush():
                        break
                continue
            if kind == "text" and payload.isspace() and not cur:
                continue
            if cur and cur_w + tw > width:
                if not flush():
                    break
                if kind == "text" and payload.isspace():
                    continue
            cur.append(t)
            cur_w += tw

        if not truncated and cur:
            flush()
        if truncated:
            # 最后一行末尾追加省略号
            while lines and text_width("".join(str(t[1]) for t in lines[-1] if t[0] == "text"), font) + text_width(" …", font) > width and lines[-1]:
                lines[-1].pop()
            if lines:
                lines[-1].append(("text", " …", font, TEXT_MUTED, text_width(" …", font)))
            else:
                lines = [[("text", "…", font, TEXT_MUTED, text_width("…", font))]]

        ty = y
        for line in lines:
            tx = x
            for kind, payload, fnt, col, tw in line:
                if kind == "img":
                    py = ty + (line_height - line_bottom_pad - payload.height) // 2
                    canvas.paste(payload, (tx, py), payload)
                else:
                    draw.text((tx, ty), payload, font=fnt, fill=col)
                tx += tw
            ty += line_height

        return y + len(lines) * line_height + line_bottom_pad if lines else y

    def _draw_title(
        self,
        draw: ImageDraw.ImageDraw,
        title: str,
        x: int,
        y: int,
        width: int,
        size: int = 28,
        max_lines: int = 3,
    ) -> int:
        font = self.fonts.get(size, bold=True)
        lines = wrap_plain_lines(title, font, width, max_lines)
        lh = round(size * 1.45)
        ty = y
        for line in lines:
            draw.text((x, ty), line, font=font, fill=TEXT_MAIN)
            ty += lh
        return y + len(lines) * lh + 6 if lines else y

    def _draw_gallery(
        self,
        canvas: Image.Image,
        draw: ImageDraw.ImageDraw,
        images_list: list[ImageItem],
        x: int,
        y: int,
        width: int,
        loaded: dict[str, Image.Image],
    ) -> int:
        if not images_list:
            return y
        y += 8
        total = len(images_list)
        if total == 1:
            item = images_list[0]
            im = loaded.get(item.url)
            if im is not None:
                iw, ih = im.size
            else:
                iw, ih = max(1, item.width), max(1, item.height)
            ratio = max(0.35, min(2.8, ih / max(1, iw)))
            box_w = min(width, int(width * 0.88))
            box_h = min(840, max(160, int(box_w * ratio)))
            if box_h / box_w > 1.6 and item.height and item.width:
                # 超长截图限高展示，提示完整图点链接
                box_h = int(box_w * 1.6)
            bx = x
            by = y
            if im is not None:
                scale = min(box_w / im.width, box_h / im.height)
                tw = max(1, int(im.width * scale))
                th = max(1, int(im.height * scale))
                resized = im.resize((tw, th), Image.Resampling.LANCZOS)
                mask = Image.new("L", (tw, th), 0)
                ImageDraw.Draw(mask).rounded_rectangle(
                    (0, 0, tw - 1, th - 1), radius=12, fill=255
                )
                canvas.paste(resized, (bx, by), mask)
                used_w, used_h = tw, th
            else:
                draw.rounded_rectangle(
                    (bx, by, bx + box_w, by + box_h), radius=12, fill=PANEL_BG
                )
                draw.text(
                    (bx + 20, by + 20), "图片加载失败", font=self.fonts.get(20), fill=TEXT_MUTED
                )
                used_w, used_h = box_w, box_h
            draw.rounded_rectangle(
                (bx, by, bx + used_w, by + used_h), radius=12, outline=DIVIDER, width=2
            )
            if item.is_gif:
                self._badge(draw, bx + used_w - 76, by + used_h - 38, "GIF")
            return by + used_h + 14

        show = images_list[:9]
        cols = 2 if total in (2, 4) else 3
        gap = 12
        cell = (width - gap * (cols - 1)) // cols
        rows = math.ceil(len(show) / cols)
        for idx, item in enumerate(show):
            r, c = divmod(idx, cols)
            cx = x + c * (cell + gap)
            cy = y + r * (cell + gap)
            im = loaded.get(item.url)
            if im is not None:
                _rounded_paste(canvas, im, (cx, cy, cx + cell, cy + cell), radius=10)
            else:
                draw.rounded_rectangle(
                    (cx, cy, cx + cell, cy + cell), radius=10, fill="#E8EAEE"
                )
            if idx == 8 and total > 9:
                dark = Image.new("RGBA", (cell, cell), (0, 0, 0, 0))
                dm = Image.new("L", (cell, cell), 0)
                ImageDraw.Draw(dm).rounded_rectangle((0, 0, cell - 1, cell - 1), radius=10, fill=120)
                dark.paste((0, 0, 0, 120), (0, 0, cell, cell), dm)
                canvas.paste(dark, (cx, cy), dark)
                label = f"+{total - 9}"
                f = self.fonts.get(30, bold=True)
                draw.text(
                    (cx + (cell - text_width(label, f)) / 2, cy + cell / 2 - 22),
                    label,
                    font=f,
                    fill="#FFFFFF",
                )
            elif item.is_gif:
                self._badge(draw, cx + cell - 70, cy + cell - 34, "GIF")
        return y + rows * (cell + gap) + 8

    def _badge(self, draw: ImageDraw.ImageDraw, x: int, y: int, text: str) -> None:
        draw.rounded_rectangle((x, y, x + 62, y + 26), radius=6, fill="#40444C")
        draw.text((x + 11, y + 1), text, font=self.fonts.get(17, bold=True), fill="#FFFFFF")

    def _draw_video(
        self,
        canvas: Image.Image,
        draw: ImageDraw.ImageDraw,
        video: VideoBlock,
        x: int,
        y: int,
        width: int,
        loaded: dict[str, Image.Image],
    ) -> int:
        y += 8
        cover_w = width - 20
        cover_h = int(cover_w * 9 / 16)
        cover_h = min(cover_h, 420)

        title_f = self.fonts.get(23, bold=True)
        title_lines = wrap_plain_lines(video.title or "视频动态", title_f, cover_w, 2)
        desc_f = self.fonts.get(19)
        desc_text = video.description.strip()
        desc_lines = (
            wrap_plain_lines(desc_text, desc_f, cover_w, 2)
            if desc_text and desc_text != video.title.strip()
            else []
        )
        stats_parts = []
        if video.play:
            stats_parts.append(f"播放 {video.play}")
        if video.danmaku:
            stats_parts.append(f"弹幕 {video.danmaku}")
        stats_line = " · ".join(stats_parts)

        inner_h = 16
        inner_h += len(title_lines) * 32
        if desc_lines:
            inner_h += 6 + len(desc_lines) * 28
        if stats_line or video.bvid:
            inner_h += 32
        inner_h += 14
        panel_h = 10 + cover_h + inner_h

        draw.rounded_rectangle((x, y, x + width, y + panel_h), radius=16, fill=PANEL_BG)
        bx, by = x + 10, y + 10
        im = loaded.get(video.cover)
        if im is not None:
            _rounded_paste(canvas, im, (bx, by, bx + cover_w, by + cover_h), radius=12)
        else:
            draw.rounded_rectangle(
                (bx, by, bx + cover_w, by + cover_h), radius=12, fill="#E3E6EA"
            )

        # 左上角标签
        tag = "视频"
        tf = self.fonts.get(16, bold=True)
        draw.rounded_rectangle((bx + 12, by + 12, bx + 68, by + 40), radius=6, fill=PINK)
        draw.text((bx + 22, by + 14), tag, font=tf, fill="#FFFFFF")

        dur = _fmt_duration(video.duration)
        if dur:
            df = self.fonts.get(18, bold=True)
            dw = text_width(dur, df) + 22
            draw.rounded_rectangle(
                (bx + cover_w - dw - 12, by + cover_h - 40, bx + cover_w - 12, by + cover_h - 10),
                radius=7,
                fill="#303338",
            )
            draw.text(
                (bx + cover_w - dw + 1, by + cover_h - 38),
                dur,
                font=df,
                fill="#FFFFFF",
            )

        ty = by + cover_h + 14
        for line in title_lines:
            draw.text((x + 16, ty), line, font=title_f, fill=TEXT_MAIN)
            ty += 32
        if desc_lines:
            ty += 4
            for line in desc_lines:
                draw.text((x + 16, ty), line, font=desc_f, fill=TEXT_SUB)
                ty += 28
        if stats_line or video.bvid:
            ty += 4
            sf = self.fonts.get(18)
            draw.text((x + 16, ty), stats_line, font=sf, fill=TEXT_MUTED)
            if video.bvid:
                bvf = self.fonts.get(18)
                bw = text_width(video.bvid, bvf)
                draw.text(
                    (x + width - bw - 18, ty), video.bvid, font=bvf, fill=BLUE
                )

        return y + panel_h + 12

    def _draw_attachment(
        self,
        canvas: Image.Image,
        draw: ImageDraw.ImageDraw,
        att: Any,
        x: int,
        y: int,
        width: int,
        loaded: dict[str, Image.Image],
    ) -> int:
        y += 8
        pad = 16
        has_cover = bool(att.cover and loaded.get(att.cover))
        thumb = 120 if has_cover else 0
        text_w = width - pad * 2 - (thumb + 16 if has_cover else 0)
        title_f = self.fonts.get(21, bold=True)
        body_f = self.fonts.get(18)
        t_lines = wrap_plain_lines(att.title, title_f, text_w, 2) if att.title else []
        l_lines: list[str] = []
        for ln in att.lines:
            l_lines.extend(wrap_plain_lines(ln, body_f, text_w, 2))
        inner_h = 20
        if att.eyebrow:
            inner_h += 26
        if t_lines:
            inner_h += len(t_lines) * 30 + 4
        if l_lines:
            inner_h += len(l_lines) * 26
        inner_h = max(inner_h, (thumb + pad * 2) if has_cover else inner_h)
        panel_h = inner_h + 10

        draw.rounded_rectangle((x, y, x + width, y + panel_h), radius=14, fill=PANEL_BG)
        ty = y + pad
        if att.eyebrow:
            draw.text((x + pad, ty), att.eyebrow, font=self.fonts.get(16, bold=True), fill=PINK)
            ty += 26
        for line in t_lines:
            draw.text((x + pad, ty), line, font=title_f, fill=TEXT_MAIN)
            ty += 30
        ty += 2
        for line in l_lines:
            draw.text((x + pad, ty), line, font=body_f, fill=TEXT_SUB)
            ty += 26
        if has_cover:
            cx = x + width - pad - thumb
            cy = y + (panel_h - thumb) // 2
            _rounded_paste(canvas, loaded[att.cover], (cx, cy, cx + thumb, cy + thumb), 10)
        return y + panel_h + 12

    def _draw_notice(
        self,
        draw: ImageDraw.ImageDraw,
        notice: str,
        x: int,
        y: int,
        width: int,
    ) -> int:
        y += 8
        f = self.fonts.get(20)
        lines = wrap_plain_lines(notice, f, width - 36, 4)
        lh = 32
        h = len(lines) * lh + 24
        draw.rounded_rectangle((x, y, x + width, y + h), radius=12, fill="#FFF2F5")
        ty = y + 12
        for line in lines:
            draw.text((x + 18, ty), line, font=f, fill=PINK)
            ty += lh
        return y + h + 12

    def _draw_repost(
        self,
        canvas: Image.Image,
        draw: ImageDraw.ImageDraw,
        repost: DynamicCard,
        x: int,
        y: int,
        width: int,
        loaded: dict[str, Image.Image],
        depth: int,
    ) -> int:
        y += 10
        pad = 20
        inner_w = width - pad * 2
        tile = Image.new("RGBA", (inner_w + pad * 2, 7000), PANEL_BG)
        tdraw = ImageDraw.Draw(tile)
        iy = pad
        ix = pad

        iy = self._draw_author_header(
            tile, tdraw, repost, ix, iy, inner_w, loaded, avatar_size=50
        )
        if repost.title and not repost.body_text.strip().startswith(repost.title):
            iy = self._draw_title(tdraw, repost.title, ix, iy, inner_w, size=24)
        if repost.segments:
            iy = self._draw_rich_text(
                tile,
                tdraw,
                repost.segments,
                ix,
                iy,
                inner_w,
                loaded,
                font_size=22,
                max_lines=min(10, self.max_text_lines),
            )
        if repost.notice:
            iy = self._draw_notice(tdraw, repost.notice, ix, iy, inner_w)
        if repost.images:
            iy = self._draw_gallery(
                tile, tdraw, repost.images, ix, iy, inner_w, loaded
            )
        if repost.video:
            iy = self._draw_video(tile, tdraw, repost.video, ix, iy, inner_w, loaded)
        if repost.attachment:
            iy = self._draw_attachment(
                tile, tdraw, repost.attachment, ix, iy, inner_w, loaded
            )
        if repost.repost and depth < 1:
            iy = self._draw_repost(
                tile, tdraw, repost.repost, ix, iy, inner_w, loaded, depth + 1
            )

        final_h = min(6980, max(pad * 2, int(iy + pad - 16)))
        tile_cropped = tile.crop((0, 0, width, final_h))
        mask = Image.new("L", (width, final_h), 0)
        ImageDraw.Draw(mask).rounded_rectangle(
            (0, 0, width - 1, final_h - 1), radius=16, fill=255
        )
        canvas.paste(tile_cropped, (x, y), mask)
        return y + final_h + 14

    def _render_sync(
        self, card: DynamicCard, raw_map: dict[str, bytes]
    ) -> bytes:
        loaded = _open_images(raw_map)
        width = self.width
        margin = 20
        pad = 28
        cw = width - (margin + pad) * 2

        canvas = Image.new("RGBA", (width, 12000), CANVAS_BG)
        draw = ImageDraw.Draw(canvas)
        draw.rounded_rectangle(
            (margin, margin + 3, width - margin, 11980), radius=24, fill="#E3E6EC"
        )
        draw.rounded_rectangle(
            (margin, margin, width - margin, 11977), radius=24, fill="#FFFFFF"
        )

        x = margin + pad
        y = margin + pad + 4

        y = self._draw_author_header(
            canvas, draw, card, x, y, cw, loaded, avatar_size=64
        )
        draw.line((x, y, x + cw, y), fill=DIVIDER, width=2)
        y += 20

        if card.title and not card.body_text.strip().startswith(card.title):
            y = self._draw_title(draw, card.title, x, y, cw, size=28)
            y += 4

        if card.segments:
            y = self._draw_rich_text(
                canvas, draw, card.segments, x, y, cw, loaded, font_size=24
            )
            y += 4

        if card.notice:
            y = self._draw_notice(draw, card.notice, x, y, cw)

        if card.images:
            y = self._draw_gallery(canvas, draw, card.images, x, y, cw, loaded)

        if card.video:
            y = self._draw_video(canvas, draw, card.video, x, y, cw, loaded)

        if card.attachment:
            y = self._draw_attachment(
                canvas, draw, card.attachment, x, y, cw, loaded
            )

        if card.repost:
            y = self._draw_repost(
                canvas, draw, card.repost, x, y, cw, loaded, depth=0
            )
        elif card.type == "DYNAMIC_TYPE_FORWARD" and not card.notice:
            y = self._draw_notice(draw, "原动态已删除或不可见", x, y, cw)

        # 底部统计与链接
        y += 8
        if card.stats:
            draw.line((x, y, x + cw, y), fill=DIVIDER, width=2)
            y += 18
            sf = self.fonts.get(20)
            s0, s1, s2 = card.stats
            draw.text((x, y), f"转发 {s0}", font=sf, fill=TEXT_MUTED)
            draw.text((x + int(cw * 0.32), y), f"评论 {s1}", font=sf, fill=TEXT_MUTED)
            draw.text((x + int(cw * 0.64), y), f"点赞 {s2}", font=sf, fill=TEXT_MUTED)
            y += 44

        lf = self.fonts.get(18)
        draw.text((x, y), f"原动态：{card.url}", font=lf, fill=BLUE)
        # y 是链接文字顶部，文字本身高约 24px，再加约 28px 底部内边距
        final_card_bottom = min(11940, int(y + 54))
        final_h = final_card_bottom + margin

        # 用与卡片一致的圆角矩形掩码把内容贴回完整背景，保留下方干净圆角与灰色外边距
        base = Image.new("RGBA", (width, final_h), CANVAS_BG)
        bdraw = ImageDraw.Draw(base)
        bdraw.rounded_rectangle(
            (margin, margin + 3, width - margin, final_card_bottom + 3),
            radius=24,
            fill="#E3E6EC",
        )
        crop = canvas.crop((0, 0, width, final_h))
        mask = Image.new("L", (width, final_h), 0)
        md = ImageDraw.Draw(mask)
        md.rounded_rectangle(
            (margin, margin, width - margin, final_card_bottom), radius=24, fill=255
        )
        base.paste(crop, (0, 0), mask)

        out_img = Image.new("RGB", (width, final_h), CANVAS_BG)
        out_img.paste(base.convert("RGB"), (0, 0))

        buf = io.BytesIO()
        out_img.save(buf, format="PNG", compress_level=6)
        return buf.getvalue()
