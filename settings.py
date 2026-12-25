"""Configuration models and validation for astrbot_plugin_bangboo."""
from dataclasses import dataclass, field
import re
from typing import Any, Mapping, Tuple

_HEX_COLOR_RE = re.compile(r"^#?([0-9A-Fa-f]{6})$")

DEFAULT_RESOLUTION = 512
DEFAULT_AVATAR_SCALE = 1.0
DEFAULT_BANGBOO = "随机"

MIN_RESOLUTION = 256
MAX_RESOLUTION = 1024
MIN_AVATAR_SCALE = 0.6
MAX_AVATAR_SCALE = 1.6
MIN_OFFSET = -60
MAX_OFFSET = 60
MAX_CAPTION_LEN = 16


def clamp_int(value: Any, default: int, low: int, high: int) -> int:
    try:
        if isinstance(value, bool):
            return default
        num = int(round(float(value)))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, num))


def clamp_float(value: Any, default: float, low: float, high: float) -> float:
    try:
        if isinstance(value, bool):
            return default
        num = float(value)
    except (TypeError, ValueError):
        return default
    if num != num:  # NaN guard
        return default
    return max(low, min(high, num))


def parse_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        text = value.strip().casefold()
        if text in {"1", "true", "yes", "y", "on", "是", "开", "开启"}:
            return True
        if text in {"0", "false", "no", "n", "off", "否", "关", "关闭"}:
            return False
    return default


def normalize_hex_color(value: Any, default: str = "#FFFFFF") -> str:
    if not isinstance(value, str):
        return default
    match = _HEX_COLOR_RE.match(value.strip())
    if not match:
        return default
    return f"#{match.group(1).upper()}"


def hex_to_rgb(color: str) -> Tuple[int, int, int]:
    norm = normalize_hex_color(color, "#FFFFFF")
    return (int(norm[1:3], 16), int(norm[3:5], 16), int(norm[5:7], 16))


@dataclass(frozen=True)
class RenderParams:
    """Configurable parameters for Bangboo collar-tucked big-head rendering."""

    resolution: int = DEFAULT_RESOLUTION
    avatar_scale: float = DEFAULT_AVATAR_SCALE
    offset_x: int = 0
    offset_y: int = 0
    flip: bool = False
    collar_tuck: bool = True
    outline: bool = True
    background_mode: str = "solid"
    background_color: str = "#FFFFFF"
    bottom_text: str = ""

    @classmethod
    def from_mapping(cls, raw: Any) -> "RenderParams":
        data = raw if isinstance(raw, Mapping) else {}
        bg_mode = str(data.get("background_mode", "solid") or "solid").strip().casefold()
        if bg_mode not in {"transparent", "solid"}:
            bg_mode = "solid"
        return cls(
            resolution=clamp_int(
                data.get("resolution"), DEFAULT_RESOLUTION, MIN_RESOLUTION, MAX_RESOLUTION
            ),
            avatar_scale=clamp_float(
                data.get("avatar_scale"),
                DEFAULT_AVATAR_SCALE,
                MIN_AVATAR_SCALE,
                MAX_AVATAR_SCALE,
            ),
            offset_x=clamp_int(data.get("offset_x"), 0, MIN_OFFSET, MAX_OFFSET),
            offset_y=clamp_int(data.get("offset_y"), 0, MIN_OFFSET, MAX_OFFSET),
            flip=parse_bool(data.get("flip"), False),
            collar_tuck=parse_bool(data.get("collar_tuck"), True),
            outline=parse_bool(data.get("outline"), True),
            background_mode=bg_mode,
            background_color=normalize_hex_color(data.get("background_color"), "#FFFFFF"),
            bottom_text="",
        )


@dataclass(frozen=True)
class PluginSettings:
    """Top-level plugin configuration loaded from AstrBot WebUI."""

    enabled: bool = True
    default_bangboo: str = DEFAULT_BANGBOO
    render: RenderParams = field(default_factory=RenderParams)
    show_caption: bool = False
    caption_template: str = "{target} 变成了 {bangboo}！嗯呢~"
    cooldown_seconds: int = 3
    avatar_cache_ttl_minutes: int = 30
    avatar_cache_max_entries: int = 128
    request_timeout_seconds: int = 8
    recent_image_ttl_seconds: int = 180

    @classmethod
    def from_config(cls, config: Any) -> "PluginSettings":
        data = config if isinstance(config, Mapping) else {}
        general = data.get("general") if isinstance(data.get("general"), Mapping) else data
        render_raw = data.get("render") if isinstance(data.get("render"), Mapping) else data
        reply_raw = data.get("reply") if isinstance(data.get("reply"), Mapping) else data
        cache_raw = data.get("cache") if isinstance(data.get("cache"), Mapping) else data

        default_bb = str(general.get("default_bangboo", DEFAULT_BANGBOO) or "").strip()
        if not default_bb:
            default_bb = DEFAULT_BANGBOO

        tpl = str(
            reply_raw.get("caption_template", "{target} 变成了 {bangboo}！嗯呢~") or ""
        ).strip()
        if not tpl:
            tpl = "{target} 变成了 {bangboo}！嗯呢~"

        return cls(
            enabled=parse_bool(general.get("enabled"), True),
            default_bangboo=default_bb,
            render=RenderParams.from_mapping(render_raw),
            show_caption=parse_bool(reply_raw.get("show_caption"), False),
            caption_template=tpl,
            cooldown_seconds=clamp_int(general.get("cooldown_seconds"), 3, 0, 300),
            avatar_cache_ttl_minutes=clamp_int(
                cache_raw.get("avatar_cache_ttl_minutes"), 30, 0, 1440
            ),
            avatar_cache_max_entries=clamp_int(
                cache_raw.get("avatar_cache_max_entries"), 128, 0, 512
            ),
            request_timeout_seconds=clamp_int(
                cache_raw.get("request_timeout_seconds"), 8, 3, 30
            ),
            recent_image_ttl_seconds=clamp_int(
                cache_raw.get("recent_image_ttl_seconds"), 180, 0, 600
            ),
        )
