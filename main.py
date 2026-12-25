"""AstrBot entertainment plugin: /邦布生成 ZZZ Bangboo face-embed generator (WeChat Native compatible)."""
import asyncio
import base64
from collections import OrderedDict
import re
from time import monotonic
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star

from .arg_parser import parse_bangboo_args
from .avatar_fetcher import (
    AvatarFetcher,
    is_valid_qq,
    looks_like_image,
    normalize_avatar_png,
)
from .bangboo_render import (
    RenderError,
    clear_asset_cache,
    render_bangboo_image,
    render_catalog_sheet,
)
from .catalog import BangbooCatalog, BangbooEntry, get_catalog
from .settings import PluginSettings

PLUGIN_ID = "astrbot_plugin_bangboo"
PLUGIN_DISPLAY_NAME = "邦布头像生成器"
PLUGIN_VERSION = "v1.0.0"

# Longest words first so "邦布生成" never partially matches "邦布".
_CMD_WORDS = ("邦布生成", "邦布头像", "变邦布", "bangboo", "邦布")
_LIST_CMD_WORDS = ("邦布列表", "邦布图鉴", "邦布大全", "bangboo列表")
_HELP_CMD_WORDS = ("邦布帮助", "邦布生成帮助", "bangboo帮助")
_BIND_CMD_WORDS = (
    "邦布绑定头像",
    "绑定邦布头像",
    "bangboo绑定",
    "邦布解绑头像",
    "解绑邦布头像",
    "bangboo解绑",
)

_ALL_MENTION_LABELS = frozenset({"all", "所有人", "全体成员"})
_CQ_AT_RE = re.compile(r"\[CQ:at,[^\]]+\]")
_WX_REAL_MENTION_RE = re.compile(r"@[^\u2005\r\n]+\u2005")
_WX_REAL_MENTION_CAPTURE_RE = re.compile(r"@([^\u2005\r\n]+)\u2005")
_WX_PLAIN_MENTION_RE = re.compile(r"@[^\u2005\s\r\n]+")
_WX_PLAIN_MENTION_CAPTURE_RE = re.compile(r"@([^\u2005\s\r\n]+)")
_LEADING_MENTION_SLASH_RE = re.compile(
    r"^(?:@[^\u2005\r\n]+\u2005[ \t]*|@[^\s\r\n]+[ \t]+)+(?=/)"
)
_CMD_HEAD_RE = re.compile(
    r"^/?\s*(?:邦布生成|邦布头像|变邦布|bangboo|邦布)(?:(?=$)|(?=\s)|(?=@))",
    re.IGNORECASE,
)
_LIST_HEAD_RE = re.compile(
    r"^/?\s*(?:邦布列表|邦布图鉴|邦布大全|bangboo列表)(?:(?=$)|(?=\s)|(?=@))",
    re.IGNORECASE,
)
_BIND_HEAD_RE = re.compile(
    r"^/?\s*(?:邦布绑定头像|绑定邦布头像|bangboo绑定|邦布解绑头像|解绑邦布头像|bangboo解绑)(?:(?=$)|(?=\s)|(?=@))",
    re.IGNORECASE,
)
# Matches WeChat forms that AstrBot's CommandFilter cannot match on its own:
# 1. Leading @mention(s) + explicit /command (e.g. "@张三\u2005/邦布生成 梦游布")
# 2. Explicit /command when wake_prefix didn't strip "/" (e.g. "@机器人 /邦布生成 @张三 纸袋布")
# 3. Glued command+@mention with no space (e.g. "/邦布生成@张三 鲨牙布")
_MENTION_PREFIX_CMD_PATTERN = (
    r"(?i)^(?:"
    r"(?:@[^\u2005\r\n]+\u2005[ \t]*|@[^\s\r\n]+[ \t]+)+/\s*(?:邦布生成|邦布头像|变邦布|bangboo|邦布)(?:$|[\s@])"
    r"|/\s*(?:邦布生成|邦布头像|变邦布|bangboo|邦布)(?:$|[\s@])"
    r"|(?:邦布生成|邦布头像|变邦布|bangboo|邦布)@"
    r")"
)
_RECENT_IMAGE_MAX_ENTRIES = 24
_AVATAR_KV_KEY = "bangboo_user_avatars"
_HANDLED_EXTRA_KEY = "astrbot_plugin_bangboo.handled"


def _raw_message_dict(event: AstrMessageEvent) -> Optional[dict]:
    raw_msg = getattr(getattr(event, "message_obj", None), "raw_message", None)
    return raw_msg if isinstance(raw_msg, dict) else None


def _raw_message_body(event: AstrMessageEvent) -> str:
    raw_msg = _raw_message_dict(event)
    if raw_msg is not None and isinstance(raw_msg.get("body"), str):
        return raw_msg["body"]
    return str(event.get_message_str() or "")


def _extract_room_id(event: AstrMessageEvent) -> str:
    raw_msg = _raw_message_dict(event)
    if raw_msg is not None:
        tid = raw_msg.get("threadId")
        if isinstance(tid, str) and tid.strip().endswith(("@chatroom", "@im.chatroom")):
            return tid.strip()
    get_group = getattr(event, "get_group_id", None)
    if callable(get_group):
        try:
            gid = str(get_group() or "").strip()
            if gid.endswith(("@chatroom", "@im.chatroom")):
                return gid
        except Exception:
            pass
    grp = getattr(getattr(event, "message_obj", None), "group", None)
    gid = str(getattr(grp, "group_id", "") or "").strip()
    return gid if gid.endswith(("@chatroom", "@im.chatroom")) else ""


def command_body(event: AstrMessageEvent, *, mode: str = "gen") -> str:
    """Return raw command argument text after optional leading @mentions and command word."""
    raw = (event.get_message_str() or "").strip()
    if not raw:
        return ""
    text = _LEADING_MENTION_SLASH_RE.sub("", raw).lstrip()
    if mode == "bind":
        head_re = _BIND_HEAD_RE
    elif mode == "list":
        head_re = _LIST_HEAD_RE
    else:
        head_re = _CMD_HEAD_RE
    matched = head_re.match(text)
    if matched:
        return text[matched.end() :].strip()
    parts = text.split(maxsplit=1)
    return parts[1].strip() if len(parts) == 2 else ""


def _get_message_chain(event: AstrMessageEvent) -> List[Any]:
    msg_obj = getattr(event, "message_obj", None)
    chain = getattr(msg_obj, "message", None)
    return chain if isinstance(chain, list) else []


def _is_image_component(comp: Any) -> bool:
    name = type(comp).__name__
    if name == "Image":
        return True
    return hasattr(comp, "url") and hasattr(comp, "file") and not hasattr(comp, "qq")


def _is_at_component(comp: Any) -> bool:
    name = type(comp).__name__
    return name == "At" or hasattr(comp, "qq")


def _is_reply_component(comp: Any) -> bool:
    name = type(comp).__name__
    return name == "Reply" or (hasattr(comp, "sender_id") and hasattr(comp, "chain"))


def _is_plain_component(comp: Any) -> bool:
    return type(comp).__name__ == "Plain" or (
        hasattr(comp, "text") and not _is_at_component(comp) and not _is_reply_component(comp)
    )


def _strip_at_tokens(body: str, target_id: str, target_name: str) -> str:
    text = body.strip()
    text = _CQ_AT_RE.sub(" ", text)
    # Strip U+2005-terminated WeChat mentions FIRST so nicknames with spaces leave no residue.
    text = _WX_REAL_MENTION_RE.sub(" ", text)
    if target_name:
        text = re.sub(rf"@\s*{re.escape(target_name)}", " ", text)
    if target_id:
        text = re.sub(rf"@\s*{re.escape(target_id)}\b", " ", text)
    text = _WX_PLAIN_MENTION_RE.sub(" ", text)
    return " ".join(text.split())


def _contains_command_word(text: str) -> bool:
    low = (text or "").casefold()
    return any(word in low for word in _CMD_WORDS)


def _find_cmd_word_pos(body: str) -> int:
    low = (body or "").casefold()
    best = -1
    for word in _CMD_WORDS:
        pos = low.find(word)
        if pos >= 0 and (best < 0 or pos < best):
            best = pos
    return best


def _looks_like_bangboo_command(text: str) -> bool:
    cleaned = _LEADING_MENTION_SLASH_RE.sub("", (text or "").strip()).lstrip()
    if _CMD_HEAD_RE.match(cleaned) or _LIST_HEAD_RE.match(cleaned) or _BIND_HEAD_RE.match(cleaned):
        return True
    stripped = cleaned.lstrip("/").casefold()
    if not stripped:
        return False
    first = stripped.split(maxsplit=1)[0]
    all_words = _CMD_WORDS + _LIST_CMD_WORDS + _HELP_CMD_WORDS + _BIND_CMD_WORDS
    return any(first.startswith(w) for w in all_words)


def _session_key(event: AstrMessageEvent) -> str:
    umo = getattr(event, "unified_msg_origin", None)
    if isinstance(umo, str) and umo.strip():
        return umo.strip()
    msg_obj = getattr(event, "message_obj", None)
    sid = getattr(msg_obj, "session_id", None)
    if isinstance(sid, str) and sid.strip():
        return sid.strip()
    return "global"


def _is_wechat_native_event(event: AstrMessageEvent) -> bool:
    get_platform = getattr(event, "get_platform_name", None)
    if callable(get_platform):
        try:
            if str(get_platform() or "") == "wechat_native":
                return True
        except Exception:
            pass
    meta = getattr(event, "platform_meta", None)
    if str(getattr(meta, "name", "") or "") == "wechat_native":
        return True
    if type(event).__name__ == "WeChatNativeEvent":
        return True
    adapter = getattr(event, "adapter", None)
    return adapter is not None and hasattr(adapter, "native_config")


def _is_admin(event: AstrMessageEvent) -> bool:
    fn = getattr(event, "is_admin", None)
    if callable(fn):
        try:
            return bool(fn())
        except Exception:
            return False
    return False


def _format_help_text(settings: PluginSettings, catalog_size: int) -> str:
    r = settings.render
    bg_str = "透明底" if r.background_mode == "transparent" else f"纯色({r.background_color})"
    cd_str = f"{settings.cooldown_seconds} 秒" if settings.cooldown_seconds > 0 else "无冷却"
    recent_str = (
        f"{settings.recent_image_ttl_seconds} 秒"
        if settings.recent_image_ttl_seconds > 0
        else "已关闭"
    )
    return (
        f"🐰 {PLUGIN_DISPLAY_NAME}（{PLUGIN_VERSION} · 收录 {catalog_size} 只邦布）\n"
        "【核心指令】\n"
        "• @群友 /邦布生成 [邦布名] [可选参数...]\n"
        "• 也兼容 /邦布生成 @群友 <邦布名>、/邦布生成 <邦布名> @群友、/邦布生成@群友 <邦布名>\n"
        "• 快捷别名：/邦布、/变邦布、/邦布头像、/bangboo\n"
        "• 查看图鉴：/邦布列表（可加 S / A / 剧情 分区看大图，或加关键词搜索，如 /邦布列表 纸）\n"
        "• 自定义头像：/邦布绑定头像 [QQ号 或 先发图/引用图]、/邦布解绑头像\n"
        "\n"
        "【微信推荐用法】\n"
        "1. 群里发 @某群友 /邦布生成 梦游布  或  @某群友 /邦布生成 纸袋布\n"
        "2. 支持中文名、英文名、常用别名（如 鲨鱼布/管家/社畜布/帕姆/01号）、编号（#01~#46）和「随机」\n"
        "3. 引用群友消息回复 /邦布生成 鲨牙布 可直接取对方头像或引用图片\n"
        f"4. 先发图，{recent_str}内发 /邦布生成 伊埃斯 可用刚发的图；不指定目标时默认用自己头像\n"
        "\n"
        "【常用装饰与微调参数（可选）】\n"
        "• 底部漫画大字：文案=恩 / 字=嗯呢哒 / \"恩\"（类似「恩」「娜」「妲」粗黑描边白字）\n"
        "• 背景切换：白底 / 透明 / 黑底 / 粉底 / 蓝底 / 米底 / 灰底 / 背景=#F4F6FA\n"
        "• 朝向与微调：翻转 / 正放 / 刷新（强拉最新微信头像）| 无描边 / 不遮挡 | 缩放=0.6~1.6 | 偏移x=-60~60 | 偏移y=-60~60 | 尺寸=256~1024\n"
        "示例：@某群友 /邦布生成 梦游布 文案=恩 透明\n"
        "\n"
        f"【当前默认配置】默认邦布：{settings.default_bangboo} | 分辨率 {r.resolution}px | "
        f"背景 {bg_str} | 冷却 {cd_str}"
    )


class BangbooPlugin(Star):
    """AstrBot plugin that embeds avatars into 46 official ZZZ Bangboos."""

    def __init__(self, context: Context, config: Optional[AstrBotConfig] = None):
        super().__init__(context)
        self.settings = PluginSettings.from_config(config)
        self.catalog: BangbooCatalog = get_catalog()
        self.fetcher = AvatarFetcher(
            ttl_minutes=self.settings.avatar_cache_ttl_minutes,
            max_entries=self.settings.avatar_cache_max_entries,
            timeout_seconds=self.settings.request_timeout_seconds,
        )
        self._cooldowns: Dict[str, float] = {}
        self._recent_images: "OrderedDict[Tuple[str, str], Tuple[float, bytes]]" = OrderedDict()
        self._fallback_kv: Dict[str, Any] = {}

    async def _kv_get(self, key: str, default: Any) -> Any:
        getter = getattr(self, "get_kv_data", None)
        if callable(getter):
            try:
                return await getter(key, default)
            except Exception as exc:
                logger.warning(f"[邦布生成] 读取插件 KV 失败：{exc}")
                return default
        return self._fallback_kv.get(key, default)

    async def _kv_put(self, key: str, value: Any) -> None:
        setter = getattr(self, "put_kv_data", None)
        if callable(setter):
            try:
                await setter(key, value)
                return
            except Exception as exc:
                logger.warning(f"[邦布生成] 写入插件 KV 失败：{exc}")
                return
        self._fallback_kv[key] = value

    def _put_recent_image(self, session: str, sender_id: str, data: bytes) -> None:
        ttl = self.settings.recent_image_ttl_seconds
        if ttl <= 0 or not data:
            return
        expires = monotonic() + ttl
        for key in ((session, sender_id), (session, "")):
            self._recent_images[key] = (expires, data)
            self._recent_images.move_to_end(key)
        while len(self._recent_images) > _RECENT_IMAGE_MAX_ENTRIES:
            self._recent_images.popitem(last=False)

    def _get_recent_image(self, event: AstrMessageEvent, sender_id: str) -> Optional[bytes]:
        ttl = self.settings.recent_image_ttl_seconds
        if ttl <= 0:
            return None
        session = _session_key(event)
        now = monotonic()
        for key in ((session, sender_id), (session, "")):
            entry = self._recent_images.get(key)
            if entry is None:
                continue
            expires, data = entry
            if now >= expires:
                self._recent_images.pop(key, None)
                continue
            self._recent_images.move_to_end(key)
            return data
        return None

    def _cooldown_remaining(self, user_key: str) -> int:
        seconds = self.settings.cooldown_seconds
        if seconds <= 0:
            return 0
        now = monotonic()
        until = self._cooldowns.get(user_key, 0.0)
        if until > now:
            return max(1, int(until - now + 0.99))
        return 0

    def _record_cooldown(self, user_key: str) -> None:
        seconds = self.settings.cooldown_seconds
        if seconds <= 0:
            return
        now = monotonic()
        if len(self._cooldowns) > 512:
            self._cooldowns = {k: v for k, v in self._cooldowns.items() if v > now}
        self._cooldowns[user_key] = now + seconds

    @staticmethod
    def _extract_at_target(event: AstrMessageEvent) -> Tuple[str, str]:
        """Extract @target (user_id, display_name). Supports QQ At and WeChat Native mentions."""
        self_id = str(
            (event.get_self_id() if callable(getattr(event, "get_self_id", None)) else "")
            or ""
        ).strip()
        chain = _get_message_chain(event)

        non_bot_target: Tuple[str, str] = ("", "")
        post_cmd_bot_target: Tuple[str, str] = ("", "")
        seen_cmd = False

        for comp in chain:
            if _is_plain_component(comp):
                if _contains_command_word(str(getattr(comp, "text", "") or "")):
                    seen_cmd = True
                continue
            if _is_at_component(comp):
                qq = str(getattr(comp, "qq", "") or "").strip()
                if not qq or qq.casefold() == "all":
                    continue
                name = str(getattr(comp, "name", "") or "").strip().lstrip("@")
                if qq != self_id:
                    if not non_bot_target[0]:
                        non_bot_target = (qq, name)
                elif seen_cmd and not post_cmd_bot_target[0]:
                    post_cmd_bot_target = (qq, name or "机器人")

        if non_bot_target[0]:
            return non_bot_target

        raw_msg = _raw_message_dict(event)
        if raw_msg is not None:
            mentions = raw_msg.get("mentions")
            body = raw_msg.get("body") if isinstance(raw_msg.get("body"), str) else ""
            real_labels = [
                lbl.strip()
                for lbl in _WX_REAL_MENTION_CAPTURE_RE.findall(body)
                if lbl.strip() and lbl.strip().casefold() not in _ALL_MENTION_LABELS
            ]
            if isinstance(mentions, dict):
                user_ids = mentions.get("userIds")
                if isinstance(user_ids, list):
                    clean_ids = [str(uid or "").strip() for uid in user_ids if str(uid or "").strip()]
                    for idx, uid_str in enumerate(clean_ids):
                        if uid_str != self_id:
                            label = ""
                            if len(real_labels) == len(clean_ids):
                                label = real_labels[idx]
                            elif len(real_labels) == 1 and mentions.get("self") is not True:
                                label = real_labels[0]
                            return uid_str, label
                if mentions.get("self") is True and self_id and not post_cmd_bot_target[0]:
                    cmd_pos = _find_cmd_word_pos(body)
                    if cmd_pos >= 0:
                        tail = body[cmd_pos:]
                        if "@" in tail:
                            tail_labels = [
                                lbl.strip()
                                for lbl in _WX_REAL_MENTION_CAPTURE_RE.findall(tail)
                                if lbl.strip() and lbl.strip().casefold() not in _ALL_MENTION_LABELS
                            ]
                            post_cmd_bot_target = (
                                self_id,
                                tail_labels[0] if tail_labels else "机器人",
                            )

        if post_cmd_bot_target[0]:
            return post_cmd_bot_target
        return "", ""

    @staticmethod
    def _extract_manual_at_candidates(event: AstrMessageEvent) -> List[str]:
        raw_msg = _raw_message_dict(event)
        body = _raw_message_body(event)
        if not body or "@" not in body:
            return []

        mentions = raw_msg.get("mentions") if isinstance(raw_msg, dict) else None
        mentions_known = isinstance(mentions, dict) and mentions.get("state") == "known"
        candidates: List[str] = []

        if not mentions_known:
            for lbl in _WX_REAL_MENTION_CAPTURE_RE.findall(body):
                cleaned = lbl.strip()
                if cleaned and cleaned.casefold() not in _ALL_MENTION_LABELS:
                    candidates.append(cleaned)

        remainder = _WX_REAL_MENTION_RE.sub(" ", body)
        for lbl in _WX_PLAIN_MENTION_CAPTURE_RE.findall(remainder):
            cleaned = lbl.strip()
            if cleaned and cleaned.casefold() not in _ALL_MENTION_LABELS:
                candidates.append(cleaned)

        return list(dict.fromkeys(candidates))

    @staticmethod
    def _extract_images_and_reply(
        event: AstrMessageEvent,
    ) -> Tuple[Optional[Any], Optional[Any], str, str]:
        chain = _get_message_chain(event)
        attached_img = None
        reply_img = None
        reply_sender_id = ""
        reply_sender_name = ""

        for comp in chain:
            if attached_img is None and _is_image_component(comp):
                attached_img = comp
            elif _is_reply_component(comp):
                if not reply_sender_id:
                    sid = str(getattr(comp, "sender_id", "") or "").strip()
                    if sid:
                        reply_sender_id = sid
                        reply_sender_name = str(getattr(comp, "sender_nickname", "") or "").strip()
                if reply_img is None:
                    r_chain = getattr(comp, "chain", None)
                    if isinstance(r_chain, list):
                        for r_comp in r_chain:
                            if _is_image_component(r_comp):
                                reply_img = r_comp
                                break

        return attached_img, reply_img, reply_sender_id, reply_sender_name

    async def _get_bound_avatar_bytes(
        self, user_id: str, *, force_refresh: bool = False
    ) -> Optional[bytes]:
        if not user_id:
            return None
        mapping = await self._kv_get(_AVATAR_KV_KEY, {})
        if not isinstance(mapping, dict):
            return None
        entry = mapping.get(user_id)
        if not isinstance(entry, dict):
            return None
        kind = entry.get("type")
        if kind == "qq":
            qq = str(entry.get("qq", "")).strip()
            return (
                await self.fetcher.fetch_qq_avatar(qq, force_refresh=force_refresh)
                if qq
                else None
            )
        if kind == "image_b64":
            raw_b64 = entry.get("data")
            if isinstance(raw_b64, str) and raw_b64:
                try:
                    decoded = base64.b64decode(raw_b64, validate=False)
                    if looks_like_image(decoded):
                        return decoded
                except Exception:
                    return None
        return None

    async def _resolve_user_avatar(
        self,
        event: AstrMessageEvent,
        target_id: str,
        *,
        room_id: str = "",
        force_refresh: bool = False,
    ) -> Tuple[Optional[bytes], str]:
        target_id = (target_id or "").strip()
        if not target_id:
            return None, "invalid_target"

        bound = await self._get_bound_avatar_bytes(target_id, force_refresh=force_refresh)
        if bound is not None:
            return bound, ""

        self_id = str(
            (event.get_self_id() if callable(getattr(event, "get_self_id", None)) else "")
            or ""
        ).strip()
        if self_id and target_id == self_id:
            wx_self = await self.fetcher.fetch_wechat_self_avatar(
                event, self_id, force_refresh=force_refresh
            )
            if wx_self is not None:
                return wx_self, ""

        last_err = ""
        if _is_wechat_native_event(event):
            wx_avatar, last_err = await self.fetcher.fetch_wechat_contact_avatar(
                event, target_id, room_id=room_id, force_refresh=force_refresh
            )
            if wx_avatar is not None:
                return wx_avatar, ""

        if is_valid_qq(target_id):
            qq_avatar = await self.fetcher.fetch_qq_avatar(
                target_id, force_refresh=force_refresh
            )
            if qq_avatar is not None:
                return qq_avatar, ""

        return None, last_err

    def _resolve_bangboo(self, query: str) -> Tuple[Optional[BangbooEntry], str]:
        """Resolve user query or configured default Bangboo into a BangbooEntry."""
        effective = (query or "").strip() or self.settings.default_bangboo
        if self.catalog.is_random_keyword(effective):
            return self.catalog.pick_random(), ""

        entry, suggestions = self.catalog.resolve(effective)
        if entry is not None:
            return entry, ""

        # If configured default_bangboo itself was misconfigured and query was empty, fall back safely
        if not (query or "").strip():
            return self.catalog.pick_random(), ""

        if suggestions:
            names = "、".join(f"#{e.index:02d} {e.name_zh}" for e in suggestions)
            return (
                None,
                f"未精准匹配到邦布「{effective}」，你是想找：{names}？\n发送 /邦布列表 可查看全部 {len(self.catalog)} 只邦布图鉴。",
            )
        return (
            None,
            f"未找到名为「{effective}」的邦布。\n发送 /邦布列表 可查看全部 {len(self.catalog)} 只邦布图鉴，或发「随机」随机抽取。",
        )

    def _format_caption(self, sender_name: str, target_name: str, bangboo_name: str) -> str:
        tpl = self.settings.caption_template
        try:
            return tpl.format(sender=sender_name, target=target_name, bangboo=bangboo_name)
        except (KeyError, ValueError, IndexError):
            return f"{target_name} 变成了 {bangboo_name}！嗯呢~"

    @staticmethod
    def _wechat_avatar_failure_message(error_code: str) -> str:
        if error_code == "insufficient_scope":
            return (
                "拉取微信头像失败：WeChat Native 的 Bot Token 缺少 media 或 read 权限。"
                "请检查 token 权限，或使用 /邦布绑定头像、先发图/引用图片再发 /邦布生成。"
            )
        if error_code == "avatar_not_advertised":
            return (
                "未能从微信获取到对方头像（对方可能未设置头像或暂不支持拉取）。"
                "对方可先发 /邦布绑定头像 绑定图片或 QQ 号；你也可以先发一张图或引用图片回复 /邦布生成。"
            )
        if error_code == "ambiguous_name":
            return (
                "群里找到多位昵称相似的成员，无法确定要变身哪一位。"
                "请使用微信真实 @（从群成员列表选中对方）后再发 /邦布生成。"
            )
        return (
            "拉取对方微信头像失败，请稍后重试（可附带「刷新」参数重试）。"
            "对方也可先发 /邦布绑定头像 绑定图片或 QQ 号，或直接先发图/引用图片回复 /邦布生成。"
        )

    async def _send_pure_image(self, event: AstrMessageEvent, png_bytes: bytes):
        """Send an image cleanly on WeChat Native without Reply/At decoration."""
        img_comp = Image.fromBytes(png_bytes)
        if _is_wechat_native_event(event) and callable(getattr(event, "send", None)):
            await event.send(MessageChain([img_comp]))
            stop_fn = getattr(event, "stop_event", None)
            if callable(stop_fn):
                stop_fn()
            return None
        return event.chain_result([img_comp])

    @filter.event_message_type(filter.EventMessageType.ALL, priority=50)
    async def cache_recent_image(self, event: AstrMessageEvent) -> None:
        """Cache recent images per session/sender so WeChat users can send image then /邦布生成."""
        if not self.settings.enabled or self.settings.recent_image_ttl_seconds <= 0:
            return
        msg_str = (event.get_message_str() or "").strip()
        if _looks_like_bangboo_command(msg_str):
            return
        attached_img, reply_img, _, _ = self._extract_images_and_reply(event)
        img_comp = attached_img or reply_img
        if img_comp is None:
            return
        data = await self.fetcher.extract_component_image(img_comp)
        if data is None:
            return
        sender_id = str(
            (event.get_sender_id() if callable(getattr(event, "get_sender_id", None)) else "")
            or ""
        ).strip()
        self._put_recent_image(_session_key(event), sender_id, data)

    @filter.command("邦布帮助", alias={"邦布生成帮助", "bangboo帮助"})
    async def cmd_bangboo_help(self, event: AstrMessageEvent):
        """Show usage instructions, parameter shortcuts, and current default configuration."""
        yield event.plain_result(_format_help_text(self.settings, len(self.catalog)))

    async def _send_catalog_list(self, event: AstrMessageEvent, arg_text: str):
        arg = (arg_text or "").strip()
        # Category visual sheet (all / S / A / 剧情)
        if not arg or self.catalog.filter_category(arg):
            cat = arg or "all"
            try:
                gallery_png = await asyncio.to_thread(render_catalog_sheet, self.catalog, cat)
            except Exception as exc:
                logger.warning(f"[邦布生成] 渲染图鉴列表失败：{exc}")
                names = "、".join(e.name_zh for e in self.catalog.all_entries())
                yield event.plain_result(f"全部 {len(self.catalog)} 只邦布：{names}")
                return
            res = await self._send_pure_image(event, gallery_png)
            if res is not None:
                yield res
            return

        # Keyword search mode (e.g. /邦布列表 纸)
        hits = self.catalog.search(arg)
        if not hits:
            yield event.plain_result(
                f"未找到与「{arg}」相关的邦布。\n发送 /邦布列表 可查看全部 {len(self.catalog)} 只邦布图鉴，或发 /邦布列表 S / A / 剧情。"
            )
            return
        lines = [f"🔍 找到 {len(hits)} 只匹配「{arg}」的邦布："]
        for e in hits[:15]:
            alias_str = f"（别名：{'/'.join(e.aliases[:3])}）" if e.aliases else ""
            lines.append(f"• #{e.index:02d} [{e.rank}] {e.name_zh} / {e.name_en} · {e.tag}{alias_str}")
        lines.append("发送 @群友 /邦布生成 <邦布名或编号> 即可生成！")
        yield event.plain_result("\n".join(lines))

    @filter.command("邦布列表", alias={"邦布图鉴", "邦布大全", "bangboo列表"})
    async def cmd_bangboo_list(self, event: AstrMessageEvent):
        """Send visual catalog gallery of all 46 Bangboos or search by keyword."""
        body = command_body(event, mode="list")
        at_id, at_name = self._extract_at_target(event)
        cleaned = _strip_at_tokens(body, at_id, at_name)
        async for res in self._send_catalog_list(event, cleaned):
            yield res

    @filter.command("邦布绑定头像", alias={"绑定邦布头像", "bangboo绑定"})
    async def cmd_bind_avatar(self, event: AstrMessageEvent):
        """Bind a custom image or QQ avatar for the sender (or @target if admin)."""
        if not self.settings.enabled:
            yield event.plain_result("邦布头像生成功能当前已在插件配置中关闭。")
            return

        sender_id = str(
            (event.get_sender_id() if callable(getattr(event, "get_sender_id", None)) else "")
            or ""
        ).strip()
        if not sender_id:
            yield event.plain_result("无法识别当前发送者 ID，绑定失败。")
            return

        at_id, at_name = self._extract_at_target(event)
        attached_img, reply_img, reply_sender_id, _ = self._extract_images_and_reply(event)
        bind_uid = sender_id
        if at_id and at_id != sender_id and _is_admin(event):
            bind_uid = at_id
        elif (
            reply_sender_id
            and reply_sender_id != sender_id
            and reply_img is None
            and _is_admin(event)
        ):
            bind_uid = reply_sender_id

        body = _strip_at_tokens(command_body(event, mode="bind"), at_id, at_name)
        tokens = body.split()
        explicit_qq = next((t for t in tokens if is_valid_qq(t)), "")

        mapping = await self._kv_get(_AVATAR_KV_KEY, {})
        if not isinstance(mapping, dict):
            mapping = {}

        if explicit_qq:
            test_bytes = await self.fetcher.fetch_qq_avatar(explicit_qq)
            if not test_bytes:
                yield event.plain_result(f"未能拉取 QQ {explicit_qq} 的头像，请检查 QQ 号是否正确。")
                return
            mapping[bind_uid] = {"type": "qq", "qq": explicit_qq}
            await self._kv_put(_AVATAR_KV_KEY, mapping)
            target_label = "你的" if bind_uid == sender_id else f"用户 {bind_uid[-6:]} 的"
            yield event.plain_result(f"已将{target_label}邦布头像绑定为 QQ {explicit_qq}。")
            return

        img_bytes: Optional[bytes] = None
        if attached_img is not None:
            img_bytes = await self.fetcher.extract_component_image(attached_img)
        elif reply_img is not None:
            img_bytes = await self.fetcher.extract_component_image(reply_img)
        else:
            img_bytes = self._get_recent_image(event, sender_id)

        if not img_bytes:
            yield event.plain_result(
                "请先发一张图片再发 /邦布绑定头像，或引用图片回复 /邦布绑定头像，或直接输入 /邦布绑定头像 你的QQ号。"
            )
            return

        normalized = await asyncio.to_thread(normalize_avatar_png, img_bytes, 384)
        if not normalized:
            yield event.plain_result("图片格式无法解析，请换一张常见图片（JPG/PNG/GIF/WebP）再试。")
            return

        mapping[bind_uid] = {
            "type": "image_b64",
            "data": base64.b64encode(normalized).decode("ascii"),
        }
        await self._kv_put(_AVATAR_KV_KEY, mapping)
        target_label = "你的" if bind_uid == sender_id else f"用户 {bind_uid[-6:]} 的"
        yield event.plain_result(f"已保存{target_label}邦布头像！以后直接发 /邦布生成 就能使用。")

    @filter.command("邦布解绑头像", alias={"解绑邦布头像", "bangboo解绑"})
    async def cmd_unbind_avatar(self, event: AstrMessageEvent):
        """Remove a bound custom/QQ avatar."""
        sender_id = str(
            (event.get_sender_id() if callable(getattr(event, "get_sender_id", None)) else "")
            or ""
        ).strip()
        at_id, _ = self._extract_at_target(event)
        bind_uid = at_id if (at_id and at_id != sender_id and _is_admin(event)) else sender_id
        mapping = await self._kv_get(_AVATAR_KV_KEY, {})
        if not isinstance(mapping, dict) or bind_uid not in mapping:
            yield event.plain_result("当前没有已绑定的邦布头像。")
            return
        mapping.pop(bind_uid, None)
        await self._kv_put(_AVATAR_KV_KEY, mapping)
        yield event.plain_result("已解绑邦布头像。")

    async def _execute_generate(self, event: AstrMessageEvent):
        """Shared execution pipeline for /邦布生成 and WeChat @mention-prefixed triggers."""
        get_extra = getattr(event, "get_extra", None)
        set_extra = getattr(event, "set_extra", None)
        if callable(get_extra) and get_extra(_HANDLED_EXTRA_KEY):
            return
        if callable(set_extra):
            set_extra(_HANDLED_EXTRA_KEY, True)

        if not self.settings.enabled:
            yield event.plain_result("邦布头像生成功能当前已在插件配置中关闭。")
            return

        room_id = _extract_room_id(event)
        at_id, at_name = self._extract_at_target(event)
        manual_at_err = ""
        unresolved_manual_name = ""
        if not at_id and _is_wechat_native_event(event) and room_id:
            manual_candidates = self._extract_manual_at_candidates(event)
            for candidate in manual_candidates:
                uid, label, err = await self.fetcher.resolve_wechat_member_by_name(
                    event, room_id, candidate
                )
                if uid:
                    at_id, at_name = uid, label
                    break
                if err == "ambiguous_name":
                    manual_at_err = err
                    break
            if not at_id and not manual_at_err and manual_candidates:
                unresolved_manual_name = manual_candidates[0]

        raw_body = command_body(event, mode="gen")
        cleaned_body = _strip_at_tokens(raw_body, at_id, at_name)
        parsed = parse_bangboo_args(cleaned_body, self.settings.render)

        if parsed.show_help:
            yield event.plain_result(_format_help_text(self.settings, len(self.catalog)))
            return

        if parsed.show_list:
            async for res in self._send_catalog_list(event, "all"):
                yield res
            return

        if parsed.error:
            yield event.plain_result(
                f"参数有误：{parsed.error}\n发送 /邦布帮助 可查看全部可用参数。"
            )
            return

        if manual_at_err and not parsed.explicit_qq:
            yield event.plain_result(self._wechat_avatar_failure_message(manual_at_err))
            return

        entry, resolve_err = self._resolve_bangboo(parsed.bangboo_query)
        if entry is None:
            yield event.plain_result(resolve_err)
            return

        sender_id = str(
            (event.get_sender_id() if callable(getattr(event, "get_sender_id", None)) else "")
            or ""
        ).strip()
        sender_name = str(
            (event.get_sender_name() if callable(getattr(event, "get_sender_name", None)) else "")
            or ""
        ).strip() or "你"

        user_key = sender_id or _session_key(event)
        remain = self._cooldown_remaining(user_key)
        if remain > 0:
            yield event.plain_result(f"嗯呢！变身太快啦，请 {remain} 秒后再试吧~")
            return

        attached_img, reply_img, reply_sender_id, reply_sender_name = (
            self._extract_images_and_reply(event)
        )

        if (
            unresolved_manual_name
            and not at_id
            and not parsed.explicit_qq
            and attached_img is None
            and reply_img is None
            and not reply_sender_id
        ):
            yield event.plain_result(
                f"未能识别目标群友「@{unresolved_manual_name}」，"
                "请使用微信真实 @（从群成员列表点选对方）后再发 /邦布生成。"
            )
            return

        source_bytes: Optional[bytes] = None
        target_name = sender_name
        target_uid = ""
        source_desc = "头像"
        explicit_target_requested = False
        avatar_err = ""

        if attached_img is not None:
            source_desc = "附带图片"
            target_name = "这张图"
            source_bytes = await self.fetcher.extract_component_image(attached_img)
        elif reply_img is not None:
            source_desc = "引用图片"
            target_name = "这张图"
            source_bytes = await self.fetcher.extract_component_image(reply_img)
        elif at_id:
            explicit_target_requested = True
            target_uid = at_id
            target_name = at_name
            source_bytes, avatar_err = await self._resolve_user_avatar(
                event, at_id, room_id=room_id, force_refresh=parsed.force_refresh
            )
        elif parsed.explicit_qq:
            explicit_target_requested = True
            target_name = f"群友{parsed.explicit_qq[-4:]}"
            source_bytes = await self.fetcher.fetch_qq_avatar(
                parsed.explicit_qq, force_refresh=parsed.force_refresh
            )
        elif reply_sender_id:
            explicit_target_requested = True
            target_uid = reply_sender_id
            target_name = reply_sender_name
            source_bytes, avatar_err = await self._resolve_user_avatar(
                event,
                reply_sender_id,
                room_id=room_id,
                force_refresh=parsed.force_refresh,
            )
        else:
            recent_bytes = self._get_recent_image(event, sender_id)
            if recent_bytes is not None:
                source_desc = "最近图片"
                target_name = "这张图"
                source_bytes = recent_bytes
            elif sender_id:
                target_uid = sender_id
                target_name = sender_name
                source_bytes, avatar_err = await self._resolve_user_avatar(
                    event,
                    sender_id,
                    room_id=room_id,
                    force_refresh=parsed.force_refresh,
                )

        if not source_bytes:
            if _is_wechat_native_event(event) and (
                explicit_target_requested
                or (not attached_img and not reply_img and not is_valid_qq(sender_id))
            ):
                if explicit_target_requested and not is_valid_qq(
                    at_id or parsed.explicit_qq or reply_sender_id
                ):
                    yield event.plain_result(self._wechat_avatar_failure_message(avatar_err))
                elif not attached_img and not reply_img and not explicit_target_requested:
                    yield event.plain_result(
                        "未找到可用的图片，且自动拉取你的微信头像失败。你可以：\n"
                        "1. 在群里发 @某群友 /邦布生成 梦游布\n"
                        "2. 先发一张图，再发 /邦布生成 纸袋布\n"
                        "3. 引用任意图片/表情，回复 /邦布生成 鲨牙布\n"
                        "4. 发 /邦布绑定头像 绑定自定义头像或 QQ 号"
                    )
                else:
                    yield event.plain_result(
                        f"获取目标{source_desc}失败，请稍后重试或直接附带图片再试一次。"
                    )
            elif explicit_target_requested and not is_valid_qq(
                at_id or parsed.explicit_qq or reply_sender_id
            ):
                yield event.plain_result(
                    "未能获取对方头像。对方可先发 /邦布绑定头像 绑定图片或 QQ 号；"
                    "你也可以直接先发一张图再发 /邦布生成，或引用任意图片回复 /邦布生成。"
                )
            elif (
                not attached_img
                and not reply_img
                and not explicit_target_requested
                and not is_valid_qq(sender_id)
            ):
                yield event.plain_result(
                    "未找到可用的图片或头像。你可以：\n"
                    "1. 先发一张图，再发 /邦布生成 梦游布\n"
                    "2. 引用任意图片/表情，回复 /邦布生成 纸袋布\n"
                    "3. 发 /邦布绑定头像 绑定自己的头像或 QQ 号\n"
                    "4. 直接输入 QQ 号（例如 /邦布生成 10001 伊埃斯）"
                )
            else:
                yield event.plain_result(
                    f"获取目标{source_desc}失败，请稍后重试或直接附带图片再试一次。"
                )
            return

        try:
            png_bytes = await asyncio.to_thread(
                render_bangboo_image, source_bytes, entry, parsed.params
            )
        except RenderError as exc:
            logger.warning(f"[邦布生成] 渲染失败：{exc}")
            yield event.plain_result(f"生成邦布图片失败：{exc}")
            return
        except Exception as exc:
            logger.warning(f"[邦布生成] 渲染异常：{exc}")
            yield event.plain_result("生成邦布图片时发生未知异常，请稍后再试。")
            return

        self._record_cooldown(user_key)

        if not self.settings.show_caption:
            res = await self._send_pure_image(event, png_bytes)
            if res is not None:
                yield res
            return

        if not target_name and target_uid:
            if _is_wechat_native_event(event):
                target_name = await self.fetcher.resolve_wechat_display_name(
                    event, target_uid, room_id
                )
            if not target_name:
                target_name = f"群友{target_uid[-4:]}"

        img_comp = Image.fromBytes(png_bytes)
        caption = self._format_caption(sender_name, target_name, entry.name_zh)
        yield event.chain_result([Plain(caption), img_comp])

    @filter.command("邦布生成", alias={"邦布头像", "变邦布", "bangboo", "邦布"})
    async def cmd_bangboo_generate(self, event: AstrMessageEvent):
        """Generate a face-embedded Bangboo image for the @mentioned user, image, or sender."""
        async for result in self._execute_generate(event):
            yield result

    @filter.regex(_MENTION_PREFIX_CMD_PATTERN)
    async def cmd_bangboo_wechat_mention(self, event: AstrMessageEvent):
        """Handle WeChat '@someone /邦布生成 <name>' and '/邦布生成@someone <name>' forms."""
        text = (event.get_message_str() or "").strip()
        has_leading_mention_slash = bool(_LEADING_MENTION_SLASH_RE.match(text))
        is_woken = bool(getattr(event, "is_at_or_wake_command", False))
        if not has_leading_mention_slash and not is_woken:
            return
        async for result in self._execute_generate(event):
            yield result

    async def terminate(self):
        """Release aiohttp session, memory caches, and cooldown records."""
        await self.fetcher.close()
        self._cooldowns.clear()
        self._recent_images.clear()
        clear_asset_cache()
        logger.info(f"{PLUGIN_DISPLAY_NAME} 已卸载并清理缓存资源。")
