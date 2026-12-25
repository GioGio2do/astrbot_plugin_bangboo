"""Offline Pillow collar-tucked big-head renderer and catalog gallery generator."""
import io
import math
from pathlib import Path
import threading
from typing import Dict, Optional, Tuple

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from .catalog import ASSETS_DIR, BangbooCatalog, BangbooEntry
from .settings import RenderParams, hex_to_rgb

MAX_SOURCE_PIXELS = 25_000_000  # Decompression-bomb guard

_FONT_CANDIDATES = (
    ASSETS_DIR / "NotoSansSC-Bold.otf",
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
    Path("/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc"),
    Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"),
    Path(r"C:\Windows\Fonts\msyhbd.ttc"),
    Path(r"C:\Windows\Fonts\msyh.ttc"),
)

_CACHE_LOCK = threading.Lock()
_SPRITE_CACHE: Dict[int, Image.Image] = {}
_COLLAR_CACHE: Dict[int, Image.Image] = {}
_GALLERY_CACHE: Dict[str, bytes] = {}
_FONT_PATH_CACHE: Optional[Path] = None


class RenderError(RuntimeError):
    """Raised when the source avatar or Bangboo assets cannot be rendered."""


def clear_asset_cache() -> None:
    """Clear cached sprites, collar masks, and catalog galleries on plugin unload."""
    with _CACHE_LOCK:
        _SPRITE_CACHE.clear()
        _COLLAR_CACHE.clear()
        _GALLERY_CACHE.clear()


def _resolve_font_path() -> Optional[Path]:
    global _FONT_PATH_CACHE
    if _FONT_PATH_CACHE is not None and _FONT_PATH_CACHE.is_file():
        return _FONT_PATH_CACHE
    for candidate in _FONT_CANDIDATES:
        if candidate.is_file():
            _FONT_PATH_CACHE = candidate
            return candidate
    return None


def _load_font(size: int) -> ImageFont.ImageFont:
    font_path = _resolve_font_path()
    if font_path is not None:
        try:
            return ImageFont.truetype(str(font_path), size)
        except OSError:
            pass
    return ImageFont.load_default()


def _load_bangboo_sprite(entry: BangbooEntry) -> Image.Image:
    with _CACHE_LOCK:
        cached = _SPRITE_CACHE.get(entry.index)
        if cached is not None:
            return cached.copy()

    if not entry.sprite_path.is_file():
        raise RenderError(f"邦布「{entry.name_zh}」离线素材缺失，请重新安装插件。")

    try:
        with Image.open(entry.sprite_path) as sp_raw:
            sprite = sp_raw.convert("RGBA")
    except Exception as exc:
        raise RenderError(f"读取邦布「{entry.name_zh}」素材失败：{exc}") from exc

    with _CACHE_LOCK:
        if len(_SPRITE_CACHE) >= 64:
            _SPRITE_CACHE.clear()
        _SPRITE_CACHE[entry.index] = sprite

    return sprite.copy()


def _get_collar_fg_layer(entry: BangbooEntry, sprite: Image.Image) -> Image.Image:
    """Build and cache the foreground collar/scarf/jaw/bag-rim layer for a Bangboo."""
    with _CACHE_LOCK:
        cached = _COLLAR_CACHE.get(entry.index)
        if cached is not None:
            return cached

    w, h = sprite.size
    hl = entry.head
    half_span = max(1.0, hl.diam * 0.55)
    half_f = max(1.0, hl.feather / 2.0)

    collar_region = Image.new("L", (w, h), 0)
    mp = collar_region.load()
    for x in range(w):
        dx = (x - hl.cx) / half_span
        dx2 = min(2.2, dx * dx)
        cy_col = hl.collar_y - hl.collar_curve * dx2
        y_start = max(0, int(math.floor(cy_col - half_f)))
        y_solid = min(h, int(math.ceil(cy_col + half_f)))
        for y in range(y_start, y_solid):
            t = (y - (cy_col - half_f)) / (2.0 * half_f)
            mp[x, y] = max(0, min(255, int(round(255 * t))))
        for y in range(y_solid, h):
            mp[x, y] = 255

    fg_layer = sprite.copy()
    fg_layer.putalpha(ImageChops.multiply(sprite.getchannel("A"), collar_region))

    with _CACHE_LOCK:
        if len(_COLLAR_CACHE) >= 64:
            _COLLAR_CACHE.clear()
        _COLLAR_CACHE[entry.index] = fg_layer

    return fg_layer


def _decode_source_avatar(source_bytes: bytes, *, flip: bool = False) -> Image.Image:
    if not source_bytes:
        raise RenderError("输入图片数据为空。")
    try:
        with Image.open(io.BytesIO(source_bytes)) as img:
            w, h = img.size
            if w <= 0 or h <= 0 or w * h > MAX_SOURCE_PIXELS:
                raise RenderError("输入图片尺寸异常或过大（上限 2500 万像素）。")
            if getattr(img, "is_animated", False):
                img.seek(0)
            img = ImageOps.exif_transpose(img)
            rgba = img.convert("RGBA")
    except RenderError:
        raise
    except Exception as exc:
        raise RenderError(f"无法解析源头像图片：{exc}") from exc

    rw, rh = rgba.size
    if rw != rh:
        side = min(rw, rh)
        left = (rw - side) // 2
        top = (rh - side) // 3 if rh > rw else (rh - side) // 2
        rgba = rgba.crop((left, top, left + side, top + side))

    if flip:
        rgba = ImageOps.mirror(rgba)

    return rgba


def _make_circle_badge(
    avatar: Image.Image,
    diameter: int,
    *,
    border_px: int = 4,
    tint: Optional[Tuple[int, int, int, int]] = None,
) -> Image.Image:
    """Create a crisp comic-outlined circular big-head badge with soft drop shadow."""
    pad = 22
    size = diameter + pad * 2
    cx = cy = size // 2
    r = diameter // 2

    canvas = Image.new("RGBA", (size, size), (0, 0, 0, 0))

    if border_px > 0:
        sh = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        ImageDraw.Draw(sh).ellipse(
            [cx - r - border_px, cy - r - border_px + 6, cx + r + border_px, cy + r + border_px + 6],
            fill=(0, 0, 0, 100),
        )
        sh = sh.filter(ImageFilter.GaussianBlur(7))
        canvas = Image.alpha_composite(canvas, sh)

        ImageDraw.Draw(canvas).ellipse(
            [cx - r - border_px, cy - r - border_px, cx + r + border_px, cy + r + border_px],
            fill=(22, 24, 30, 255),
        )

    av_s = avatar.resize((diameter, diameter), Image.Resampling.LANCZOS)
    cmask = Image.new("L", (diameter, diameter), 0)
    ImageDraw.Draw(cmask).ellipse([0, 0, diameter - 1, diameter - 1], fill=255)
    cmask = cmask.filter(ImageFilter.GaussianBlur(0.8))

    av_layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    av_layer.paste(av_s, (cx - r, cy - r), cmask)
    canvas = Image.alpha_composite(canvas, av_layer)

    if tint is not None:
        tr, tg, tb, ta = tint
        t_layer = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        t_fill = Image.new("RGBA", (diameter, diameter), (tr, tg, tb, ta))
        t_layer.paste(t_fill, (cx - r, cy - r), cmask)
        canvas = Image.alpha_composite(canvas, t_layer)

    return canvas


def _draw_bottom_caption(canvas: Image.Image, text: str) -> Image.Image:
    """Draw bold comic-style white text with thick black outline near the lower body."""
    caption = text.strip()
    if not caption:
        return canvas

    out = canvas.copy()
    w, h = out.size
    draw = ImageDraw.Draw(out)

    n = len(caption)
    if n <= 1:
        target_size = int(w * 0.21)
    elif n == 2:
        target_size = int(w * 0.165)
    elif n <= 4:
        target_size = int(w * 0.13)
    else:
        target_size = int(w * 0.105)

    max_text_w = int(w * 0.88)
    font_size = max(24, target_size)
    font = _load_font(font_size)
    stroke_w = max(4, round(font_size * 0.11))

    while font_size > 22:
        bb = draw.textbbox((0, 0), caption, font=font, stroke_width=stroke_w)
        if (bb[2] - bb[0]) <= max_text_w:
            break
        font_size -= 3
        font = _load_font(font_size)
        stroke_w = max(3, round(font_size * 0.11))

    bb = draw.textbbox((0, 0), caption, font=font, stroke_width=stroke_w)
    tw = bb[2] - bb[0]
    th = bb[3] - bb[1]
    tx = (w - tw) // 2 - bb[0]
    ty = h - th - int(h * 0.055) - bb[1]

    shadow_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow_layer)
    sd.text(
        (tx, ty + max(3, stroke_w // 2)),
        caption,
        font=font,
        fill=(0, 0, 0, 140),
        stroke_width=stroke_w + 1,
        stroke_fill=(0, 0, 0, 140),
    )
    shadow_layer = shadow_layer.filter(ImageFilter.GaussianBlur(3))
    out = Image.alpha_composite(out, shadow_layer)

    draw_final = ImageDraw.Draw(out)
    draw_final.text(
        (tx, ty),
        caption,
        font=font,
        fill=(255, 255, 255, 255),
        stroke_width=stroke_w,
        stroke_fill=(20, 22, 28, 255),
    )
    return out


def render_bangboo_image(
    source_bytes: bytes,
    entry: BangbooEntry,
    params: RenderParams,
) -> bytes:
    """Composite source avatar in Style C (领口半嵌大头风) and encode PNG bytes."""
    avatar = _decode_source_avatar(source_bytes, flip=params.flip)
    sprite = _load_bangboo_sprite(entry)
    w, h = sprite.size
    hl = entry.head

    diam = max(64, int(round(hl.diam * params.avatar_scale)))
    cx = hl.cx + params.offset_x
    cy = hl.cy + params.offset_y
    border_px = hl.border_px if params.outline else 0

    badge = _make_circle_badge(avatar, diam, border_px=border_px, tint=hl.tint)
    bw, bh = badge.size

    # Use slightly padded workspace so oversized scaled heads never clip at sprite bounds
    pad_xy = 80
    work = Image.new("RGBA", (w + pad_xy * 2, h + pad_xy * 2), (0, 0, 0, 0))
    work.alpha_composite(sprite, (pad_xy, pad_xy))
    work.alpha_composite(badge, (pad_xy + cx - bw // 2, pad_xy + cy - bh // 2))

    # Restore Bangboo foreground collar/scarf/neck-pillow/shark-jaw/paper-bag rim over chin
    if params.collar_tuck:
        fg_layer = _get_collar_fg_layer(entry, sprite)
        work.alpha_composite(fg_layer, (pad_xy, pad_xy))

    target_res = int(params.resolution)
    if params.background_mode == "transparent":
        canvas = Image.new("RGBA", (target_res, target_res), (0, 0, 0, 0))
    else:
        bg_rgb = hex_to_rgb(params.background_color)
        canvas = Image.new("RGBA", (target_res, target_res), (*bg_rgb, 255))

    content_box = work.getbbox()
    trimmed = work.crop(content_box) if content_box else work

    margin = max(12, int(target_res * 0.05))
    avail = target_res - margin * 2
    fit_scale = min(avail / max(1, trimmed.width), avail / max(1, trimmed.height))
    nw = max(1, int(round(trimmed.width * fit_scale)))
    nh = max(1, int(round(trimmed.height * fit_scale)))
    fitted = trimmed.resize((nw, nh), Image.Resampling.LANCZOS)

    px = (target_res - nw) // 2
    py = (target_res - nh) // 2
    canvas.alpha_composite(fitted, (px, py))

    if params.bottom_text:
        canvas = _draw_bottom_caption(canvas, params.bottom_text)

    out_buf = io.BytesIO()
    if params.background_mode == "transparent":
        canvas.save(out_buf, format="PNG", optimize=True)
    else:
        canvas.convert("RGB").save(out_buf, format="PNG", optimize=True)
    return out_buf.getvalue()


def render_catalog_sheet(catalog: BangbooCatalog, category: str = "all") -> bytes:
    """Render and cache a crisp labeled visual gallery PNG for /邦布列表."""
    key = (category or "all").strip().casefold() or "all"
    with _CACHE_LOCK:
        cached = _GALLERY_CACHE.get(key)
        if cached is not None:
            return cached

    entries = catalog.filter_category(key)
    if not entries:
        entries = list(catalog.all_entries())
        key = "all"

    if key in {"s", "s级", "五星", "金"}:
        title = f"绝区零 S 级邦布图鉴（共 {len(entries)} 只）"
        subtitle = "用法：@群友 /邦布生成 <邦布名或编号>   例：@群友 /邦布生成 梦游布"
        cols = 5
        accent = (245, 158, 11, 255)
    elif key in {"a", "a级", "四星", "紫"}:
        title = f"绝区零 A 级邦布图鉴（共 {len(entries)} 只）"
        subtitle = "用法：@群友 /邦布生成 <邦布名或编号>   例：@群友 /邦布生成 纸袋布"
        cols = 5
        accent = (168, 85, 247, 255)
    elif key in {"剧情", "经典", "npc", "特殊", "非战斗", "special"}:
        title = f"经典剧情 / 非战斗邦布（共 {len(entries)} 只）"
        subtitle = "用法：@群友 /邦布生成 伊埃斯   或   @群友 /邦布生成 原型邦布"
        cols = 3
        accent = (20, 184, 166, 255)
    else:
        title = f"绝区零全邦布图鉴（共 {len(entries)} 只）"
        subtitle = "发送 @群友 /邦布生成 <邦布名或编号> 即可变身 | 支持 /邦布列表 S / A / 剧情 分区查看"
        cols = 8
        accent = (245, 158, 11, 255)

    card_w = 186 if cols >= 8 else 242
    card_h = 226 if cols >= 8 else 290
    stage_h = 162 if cols >= 8 else 212
    gap_x = 12 if cols >= 8 else 16
    gap_y = 12 if cols >= 8 else 16
    pad_x, pad_top, pad_bot = 24, 92, 24

    rows = math.ceil(len(entries) / cols)
    W = pad_x * 2 + cols * card_w + (cols - 1) * gap_x
    H = pad_top + rows * card_h + (rows - 1) * gap_y + pad_bot

    canvas = Image.new("RGBA", (W, H), (22, 24, 30, 255))
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([0, 0, W, 6], fill=accent)

    f_header = _load_font(30 if cols >= 8 else 28)
    f_sub = _load_font(16)
    f_name = _load_font(18 if cols >= 8 else 20)
    f_tag = _load_font(12 if cols >= 8 else 13)
    f_num = _load_font(12 if cols >= 8 else 13)

    draw.text((pad_x, 18), title, font=f_header, fill=(248, 250, 252, 255))
    draw.text((pad_x, 58), subtitle, font=f_sub, fill=(156, 163, 175, 255))

    for i, entry in enumerate(entries):
        r, c = divmod(i, cols)
        x0 = pad_x + c * (card_w + gap_x)
        y0 = pad_top + r * (card_h + gap_y)
        x1 = x0 + card_w
        y1 = y0 + card_h

        draw.rounded_rectangle(
            [x0, y0, x1, y1],
            radius=14,
            fill=(34, 38, 48, 255),
            outline=(58, 64, 80, 255),
            width=2,
        )

        sx0, sy0, sx1, sy1 = x0 + 8, y0 + 8, x1 - 8, y0 + 8 + stage_h
        draw.rounded_rectangle([sx0, sy0, sx1, sy1], radius=10, fill=(228, 232, 240, 255))

        try:
            with Image.open(entry.sprite_path) as sp_raw:
                spr = sp_raw.convert("RGBA")
        except Exception:
            spr = Image.new("RGBA", (64, 64), (0, 0, 0, 0))

        sb = spr.getbbox()
        if sb:
            spr = spr.crop(sb)
        max_w = (sx1 - sx0) - 16
        max_h = (sy1 - sy0) - 14
        sc = min(max_w / max(1, spr.width), max_h / max(1, spr.height))
        nw, nh = max(1, int(round(spr.width * sc))), max(1, int(round(spr.height * sc)))
        spr_s = spr.resize((nw, nh), Image.Resampling.LANCZOS)
        canvas.alpha_composite(spr_s, (sx0 + ((sx1 - sx0) - nw) // 2, sy1 - nh - 6))

        idx_lbl = f"#{entry.index:02d}"
        draw.rounded_rectangle([sx0 + 5, sy0 + 5, sx0 + 40, sy0 + 24], radius=5, fill=(24, 27, 35, 220))
        draw.text((sx0 + 9, sy0 + 6), idx_lbl, font=f_num, fill=(226, 232, 240, 255))

        if entry.rank == "S":
            b_bg, b_fg = (245, 158, 11, 255), (20, 20, 24, 255)
        elif entry.rank == "A":
            b_bg, b_fg = (168, 85, 247, 255), (255, 255, 255, 255)
        else:
            b_bg, b_fg = (20, 184, 166, 255), (15, 23, 42, 255)
        rk_w = 26 if len(entry.rank) == 1 else 38
        draw.rounded_rectangle([sx1 - rk_w - 5, sy0 + 5, sx1 - 5, sy0 + 24], radius=5, fill=b_bg)
        bb_r = draw.textbbox((0, 0), entry.rank, font=f_num)
        draw.text(
            (sx1 - 5 - rk_w + (rk_w - (bb_r[2] - bb_r[0])) // 2, sy0 + 6),
            entry.rank,
            font=f_num,
            fill=b_fg,
        )

        bb_n = draw.textbbox((0, 0), entry.name_zh, font=f_name)
        draw.text(
            (x0 + (card_w - (bb_n[2] - bb_n[0])) // 2, sy1 + 6),
            entry.name_zh,
            font=f_name,
            fill=(248, 250, 252, 255),
        )

        sub_lbl = entry.tag or entry.name_en
        if sub_lbl:
            bb_t = draw.textbbox((0, 0), sub_lbl, font=f_tag)
            draw.text(
                (x0 + (card_w - (bb_t[2] - bb_t[0])) // 2, sy1 + (31 if cols >= 8 else 36)),
                sub_lbl,
                font=f_tag,
                fill=(148, 163, 184, 255),
            )

    buf = io.BytesIO()
    canvas.convert("RGB").save(buf, format="PNG", optimize=True)
    data = buf.getvalue()
    with _CACHE_LOCK:
        _GALLERY_CACHE[key] = data
    return data
