"""Command argument parser for /邦布生成 supporting Bangboo names, captions, and visual options."""
from dataclasses import dataclass, replace
import re
from typing import Dict, List, Optional, Tuple

from .settings import (
    MAX_AVATAR_SCALE,
    MAX_CAPTION_LEN,
    MAX_OFFSET,
    MAX_RESOLUTION,
    MIN_AVATAR_SCALE,
    MIN_OFFSET,
    MIN_RESOLUTION,
    RenderParams,
    normalize_hex_color,
)

_QQ_RE = re.compile(r"^[1-9][0-9]{4,12}$")
_KV_RE = re.compile(r"^([^\s=:：]+)\s*[=:：]\s*(.+)$")
_HEX_RE = re.compile(r"^#?[0-9A-Fa-f]{6}$")
# Match quoted bottom text like "恩" or “嗯呢哒” (intentionally excludes 「」 used by 「帕姆」/「墨丘利」)
_QUOTED_CAPTION_RE = re.compile(r'"([^"\r\n]{1,32})"|“([^”\r\n]{1,32})”')

HELP_TOKENS = frozenset({"help", "-h", "--help", "帮助", "说明", "用法", "?", "？"})
LIST_TOKENS = frozenset({"list", "ls", "列表", "图鉴", "大全", "全部邦布", "目录"})

NAMED_COLORS: Dict[str, str] = {
    "白": "#FFFFFF",
    "白色": "#FFFFFF",
    "white": "#FFFFFF",
    "米": "#F7F4EC",
    "米白": "#F7F4EC",
    "米色": "#F7F4EC",
    "灰": "#ECEFF4",
    "浅灰": "#ECEFF4",
    "gray": "#ECEFF4",
    "黑": "#1C1F26",
    "黑色": "#1C1F26",
    "black": "#1C1F26",
    "粉": "#FFE8F0",
    "粉色": "#FFE8F0",
    "pink": "#FFE8F0",
    "蓝": "#E0F0FF",
    "蓝色": "#E0F0FF",
    "blue": "#E0F0FF",
}

_BOOL_TRUE = frozenset({"1", "true", "yes", "y", "on", "是", "开", "开启"})
_BOOL_FALSE = frozenset({"0", "false", "no", "n", "off", "否", "关", "关闭"})


@dataclass(frozen=True)
class ParsedBangbooArgs:
    """Parsed Bangboo query, render overrides, explicit QQ, and control flags."""

    params: RenderParams
    bangboo_query: str = ""
    explicit_qq: str = ""
    force_refresh: bool = False
    show_help: bool = False
    show_list: bool = False
    error: str = ""


def _parse_strict_bool(raw: str) -> Optional[bool]:
    key = raw.strip().casefold()
    if key in _BOOL_TRUE:
        return True
    if key in _BOOL_FALSE:
        return False
    return None


def _clean_caption(raw: str) -> Tuple[str, str]:
    text = " ".join((raw or "").strip().split())
    if not text:
        return "", ""
    if len(text) > MAX_CAPTION_LEN:
        return "", f"底部文案最多支持 {MAX_CAPTION_LEN} 个字（当前 {len(text)} 字）。"
    return text, ""


def _apply_kv(
    params: RenderParams,
    bangboo_query: str,
    key: str,
    value: str,
) -> Tuple[RenderParams, str, str]:
    k = key.strip().casefold()
    v = value.strip()

    if k in {"邦布", "角色", "本体", "型号", "bangboo", "name"}:
        if not v:
            return params, bangboo_query, f"参数 `{key}` 不能为空。"
        return params, v, ""

    if k in {"文案", "字", "文字", "配字", "字幕", "标题", "text", "caption"}:
        cleaned, err = _clean_caption(v)
        if err:
            return params, bangboo_query, err
        return replace(params, bottom_text=cleaned), bangboo_query, ""

    if k in {"缩放", "比例", "scale", "avatar_scale"}:
        try:
            num = float(v)
        except ValueError:
            return params, bangboo_query, f"参数 `{key}` 需要填写 {MIN_AVATAR_SCALE}~{MAX_AVATAR_SCALE} 之间的数字。"
        if not (MIN_AVATAR_SCALE <= num <= MAX_AVATAR_SCALE):
            return (
                params,
                bangboo_query,
                f"缩放比例 `{v}` 超出范围，支持 {MIN_AVATAR_SCALE}~{MAX_AVATAR_SCALE}（默认 1.0）。",
            )
        return replace(params, avatar_scale=num), bangboo_query, ""

    if k in {"偏移x", "x偏移", "ox", "x", "offset_x"}:
        try:
            num = int(round(float(v)))
        except ValueError:
            return params, bangboo_query, f"参数 `{key}` 需要填写 {MIN_OFFSET}~{MAX_OFFSET} 的整数。"
        if not (MIN_OFFSET <= num <= MAX_OFFSET):
            return params, bangboo_query, f"水平偏移 `{num}` 超出范围，支持 {MIN_OFFSET}~{MAX_OFFSET}。"
        return replace(params, offset_x=num), bangboo_query, ""

    if k in {"偏移y", "y偏移", "oy", "y", "offset_y"}:
        try:
            num = int(round(float(v)))
        except ValueError:
            return params, bangboo_query, f"参数 `{key}` 需要填写 {MIN_OFFSET}~{MAX_OFFSET} 的整数。"
        if not (MIN_OFFSET <= num <= MAX_OFFSET):
            return params, bangboo_query, f"垂直偏移 `{num}` 超出范围，支持 {MIN_OFFSET}~{MAX_OFFSET}。"
        return replace(params, offset_y=num), bangboo_query, ""

    if k in {"尺寸", "大小", "分辨率", "size", "resolution", "res"}:
        try:
            num = int(round(float(v.rstrip("pxPX"))))
        except ValueError:
            return params, bangboo_query, f"参数 `{key}` 需要填写 {MIN_RESOLUTION}~{MAX_RESOLUTION} 的整数像素。"
        if not (MIN_RESOLUTION <= num <= MAX_RESOLUTION):
            return (
                params,
                bangboo_query,
                f"输出尺寸 `{num}` 超出范围，支持 {MIN_RESOLUTION}~{MAX_RESOLUTION} 像素。",
            )
        return replace(params, resolution=num), bangboo_query, ""

    if k in {"翻转", "镜像", "flip"}:
        flag = _parse_strict_bool(v)
        if flag is None:
            return params, bangboo_query, f"参数 `{key}` 需要填写 是/否 或 true/false。"
        return replace(params, flip=flag), bangboo_query, ""

    if k in {"领口", "半嵌", "遮挡", "collar", "collar_tuck"}:
        flag = _parse_strict_bool(v)
        if flag is None:
            return params, bangboo_query, f"参数 `{key}` 需要填写 是/否 或 true/false。"
        return replace(params, collar_tuck=flag), bangboo_query, ""

    if k in {"描边", "边框", "outline"}:
        flag = _parse_strict_bool(v)
        if flag is None:
            return params, bangboo_query, f"参数 `{key}` 需要填写 是/否 或 true/false。"
        return replace(params, outline=flag), bangboo_query, ""

    if k in {"背景", "底色", "bg", "background", "color"}:
        low = v.casefold()
        if low in {"透明", "透明底", "transparent", "none", "clear"}:
            return replace(params, background_mode="transparent"), bangboo_query, ""
        if low in NAMED_COLORS:
            return (
                replace(params, background_mode="solid", background_color=NAMED_COLORS[low]),
                bangboo_query,
                "",
            )
        if _HEX_RE.match(v):
            return (
                replace(
                    params,
                    background_mode="solid",
                    background_color=normalize_hex_color(v),
                ),
                bangboo_query,
                "",
            )
        return (
            params,
            bangboo_query,
            f"背景 `{v}` 无效，支持 透明 / 白 / 黑 / 粉 / 蓝 / 米 / 灰 或 #RRGGBB 色号。",
        )

    return params, bangboo_query, f"未知参数 `{key}={value}`。"


def parse_bangboo_args(raw_text: str, defaults: RenderParams) -> ParsedBangbooArgs:
    """Parse raw command arguments after removing the command word and @mentions."""
    text = (raw_text or "").strip()
    if not text:
        return ParsedBangbooArgs(params=defaults)

    params = defaults
    explicit_bangboo = ""
    explicit_qq = ""
    force_refresh = False

    # 1. Extract quoted caption shorthand first so spaces inside quotes stay intact
    quoted_match = _QUOTED_CAPTION_RE.search(text)
    if quoted_match:
        cap_raw = quoted_match.group(1) if quoted_match.group(1) is not None else quoted_match.group(2)
        cleaned_cap, cap_err = _clean_caption(cap_raw or "")
        if cap_err:
            return ParsedBangbooArgs(params=defaults, error=cap_err)
        params = replace(params, bottom_text=cleaned_cap)
        text = (text[: quoted_match.start()] + " " + text[quoted_match.end() :]).strip()

    tokens = text.split()
    if len(tokens) == 1:
        low_single = tokens[0].casefold()
        if low_single in HELP_TOKENS:
            return ParsedBangbooArgs(params=defaults, show_help=True)
        if low_single in LIST_TOKENS:
            return ParsedBangbooArgs(params=defaults, show_list=True)

    bangboo_tokens: List[str] = []

    for token in tokens:
        low = token.casefold()

        if low in HELP_TOKENS:
            return ParsedBangbooArgs(params=defaults, show_help=True)
        if low in LIST_TOKENS:
            return ParsedBangbooArgs(params=defaults, show_list=True)

        # Explicit QQ number (5-13 digits; 1-2 digits fall through as Bangboo index)
        if not explicit_qq and _QQ_RE.match(token):
            explicit_qq = token
            continue

        # Key=Value options
        kv = _KV_RE.match(token)
        if kv:
            params, explicit_bangboo, err = _apply_kv(
                params, explicit_bangboo, kv.group(1), kv.group(2)
            )
            if err:
                return ParsedBangbooArgs(params=defaults, error=err)
            continue

        # Single-word visual shortcuts
        if low in {"刷新", "刷新头像", "更新头像", "重拉头像", "refresh"}:
            force_refresh = True
            continue
        if low in {"翻转", "镜像", "水平翻转", "flip"}:
            params = replace(params, flip=True)
            continue
        if low in {"正放", "不翻转", "取消翻转", "noflip"}:
            params = replace(params, flip=False)
            continue
        if low in {"透明", "透明底", "transparent"}:
            params = replace(params, background_mode="transparent")
            continue
        if low in {"白底", "纯白"}:
            params = replace(params, background_mode="solid", background_color="#FFFFFF")
            continue
        if low in {"米底", "米白底"}:
            params = replace(params, background_mode="solid", background_color="#F7F4EC")
            continue
        if low in {"灰底", "浅灰底"}:
            params = replace(params, background_mode="solid", background_color="#ECEFF4")
            continue
        if low in {"黑底", "暗底"}:
            params = replace(params, background_mode="solid", background_color="#1C1F26")
            continue
        if low in {"粉底"}:
            params = replace(params, background_mode="solid", background_color="#FFE8F0")
            continue
        if low in {"蓝底"}:
            params = replace(params, background_mode="solid", background_color="#E0F0FF")
            continue
        if low in {"无描边", "关描边", "nooutline"}:
            params = replace(params, outline=False)
            continue
        if low in {"描边", "黑边"}:
            params = replace(params, outline=True)
            continue
        if low in {"不遮挡", "无遮挡", "纯大头"}:
            params = replace(params, collar_tuck=False)
            continue
        if low in {"半嵌", "领口", "遮挡"}:
            params = replace(params, collar_tuck=True)
            continue

        # Everything else forms the Bangboo name query (supports multi-word English names like "Agent Gulliver")
        bangboo_tokens.append(token)

    query = explicit_bangboo or " ".join(bangboo_tokens).strip()
    return ParsedBangbooArgs(
        params=params,
        bangboo_query=query,
        explicit_qq=explicit_qq,
        force_refresh=force_refresh,
    )
