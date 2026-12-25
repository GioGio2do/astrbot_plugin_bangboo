"""Async aiohttp avatar and image fetcher with LRU + TTL memory cache."""
import asyncio
import base64
from collections import OrderedDict
import io
import json
from pathlib import Path
from time import monotonic
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote

import aiohttp
from PIL import Image as PILImage, ImageOps
from astrbot.api import logger

MAX_IMAGE_BYTES = 8 * 1024 * 1024
USER_AGENT = "AstrBot-Bangboo-Plugin/1.0"
_TERMINAL_OP_FAILURE_STATES = frozenset(
    {"failed", "cancelled", "expired", "rejected", "interrupted", "needs_review"}
)
_ACTIVE_OP_STATES = frozenset({"queued", "running", "starting", "pending", ""})


def is_valid_qq(qq: str) -> bool:
    text = (qq or "").strip()
    return 5 <= len(text) <= 13 and text.isascii() and text.isdecimal() and text[0] != "0"


def looks_like_image(data: bytes) -> bool:
    if len(data) < 12:
        return False
    if data.startswith(b"\xff\xd8\xff"):  # JPEG
        return True
    if data.startswith(b"\x89PNG\r\n\x1a\n"):  # PNG
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):  # GIF
        return True
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":  # WEBP
        return True
    if data.startswith(b"BM"):  # BMP
        return True
    return False


def normalize_avatar_png(data: bytes, max_edge: int = 256) -> Optional[bytes]:
    """Validate and resize an avatar image into a compact PNG for KV storage."""
    if not data or not looks_like_image(data):
        return None
    try:
        with PILImage.open(io.BytesIO(data)) as img:
            if getattr(img, "is_animated", False):
                img.seek(0)
            img = ImageOps.exif_transpose(img).convert("RGBA")
            img.thumbnail((max_edge, max_edge), PILImage.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="PNG", optimize=True)
            return out.getvalue()
    except Exception as exc:
        logger.warning(f"[邦布生成] 规范化绑定头像失败：{exc}")
        return None


def _strip_file_scheme(raw: str) -> str:
    text = raw.strip()
    if text.startswith("file:///"):
        rest = text[8:]
        # Windows drive path e.g. file:///C:/foo or POSIX /tmp/foo
        if len(rest) >= 2 and rest[1] == ":":
            return rest
        return "/" + rest
    if text.startswith("file://"):
        return text[7:]
    return text


def _read_local_file_sync(path_str: str) -> Optional[bytes]:
    try:
        path = Path(path_str)
        if not path.is_file():
            return None
        if path.stat().st_size > MAX_IMAGE_BYTES:
            return None
        data = path.read_bytes()
        return data if looks_like_image(data) else None
    except OSError:
        return None


def _is_group_room_id(room_id: str) -> bool:
    text = (room_id or "").strip()
    return bool(text) and text.endswith(("@chatroom", "@im.chatroom"))


def _normalize_match_name(value: str) -> str:
    return " ".join((value or "").split()).casefold()


def _extract_native_error_code(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    for key in ("error", "result"):
        sub = payload.get(key)
        if isinstance(sub, dict) and isinstance(sub.get("code"), str) and sub["code"].strip():
            return sub["code"].strip()
        if isinstance(sub, str) and sub.strip():
            return sub.strip()
    for key in ("code", "reason", "errorCode"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


async def _read_json_bounded(resp: aiohttp.ClientResponse, max_bytes: int = 262144) -> Optional[dict]:
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(16384):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None
    if not buf:
        return None
    try:
        parsed = json.loads(buf.decode("utf-8", errors="replace"))
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        return None


async def _read_image_bounded(
    resp: aiohttp.ClientResponse, max_bytes: int = MAX_IMAGE_BYTES
) -> Optional[bytes]:
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(65536):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            return None
    data = bytes(buf)
    return data if looks_like_image(data) else None


def _wechat_native_http_context(
    event: Any,
) -> Optional[Tuple[Any, str, str, str, aiohttp.ClientSession]]:
    """Return (client, api_url, prefix, account_id, aiohttp_session) if WeChat Native is active."""
    adapter = getattr(event, "adapter", None)
    client = getattr(adapter, "client", None)
    if client is None or getattr(client, "closed", False):
        return None
    session = getattr(client, "_session", None)
    if session is None or getattr(session, "closed", False):
        return None
    api_url = str(getattr(client, "api_url", "") or "").strip().rstrip("/")
    account_id = str(getattr(client, "account_id", "") or "").strip()
    prefix = str(getattr(client, "prefix", "") or "").strip()
    if not prefix and account_id:
        prefix = f"/accounts/{quote(account_id, safe='')}"
    if not api_url or not prefix:
        return None
    return client, api_url, prefix, account_id, session


class AvatarFetcher:
    """Fetches QQ/WeChat avatars and message images asynchronously with caching."""

    def __init__(
        self,
        *,
        ttl_minutes: int = 30,
        max_entries: int = 128,
        timeout_seconds: int = 8,
    ) -> None:
        self._ttl_seconds = max(0, int(ttl_minutes)) * 60.0
        self._max_entries = max(0, int(max_entries))
        self._timeout_seconds = max(3, int(timeout_seconds))
        self._session: Optional[aiohttp.ClientSession] = None
        self._closed = False
        self._cache: "OrderedDict[str, Tuple[float, bytes]]" = OrderedDict()
        self._refresh_locks: Dict[str, asyncio.Lock] = {}

    def _get_session(self) -> Optional[aiohttp.ClientSession]:
        if self._closed:
            return None
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                connector=aiohttp.TCPConnector(limit=12, limit_per_host=8),
                trust_env=True,
                headers={"User-Agent": USER_AGENT},
            )
        return self._session

    def _get_refresh_lock(self, key: str) -> asyncio.Lock:
        lock = self._refresh_locks.get(key)
        if lock is None:
            if len(self._refresh_locks) > 512:
                self._refresh_locks = {
                    k: v for k, v in self._refresh_locks.items() if v.locked()
                }
            lock = asyncio.Lock()
            self._refresh_locks[key] = lock
        return lock

    def _cache_get(self, key: str) -> Optional[bytes]:
        if self._ttl_seconds <= 0 or self._max_entries <= 0:
            return None
        item = self._cache.get(key)
        if item is None:
            return None
        expires_at, data = item
        if monotonic() >= expires_at:
            self._cache.pop(key, None)
            return None
        self._cache.move_to_end(key)
        return data

    def _cache_put(self, key: str, data: bytes) -> None:
        if self._ttl_seconds <= 0 or self._max_entries <= 0 or not data:
            return
        self._cache[key] = (monotonic() + self._ttl_seconds, data)
        self._cache.move_to_end(key)
        while len(self._cache) > self._max_entries:
            self._cache.popitem(last=False)

    async def fetch_url(self, url: str) -> Optional[bytes]:
        url = (url or "").strip()
        if not (url.startswith("http://") or url.startswith("https://")):
            return None
        session = self._get_session()
        if session is None:
            return None
        timeout = aiohttp.ClientTimeout(
            total=float(self._timeout_seconds),
            sock_connect=min(4.0, float(self._timeout_seconds)),
        )
        try:
            async with session.get(url, timeout=timeout, allow_redirects=True) as resp:
                if resp.status != 200:
                    logger.warning(f"[邦布生成] 拉取图片返回状态码 {resp.status}")
                    return None
                data = await _read_image_bounded(resp, MAX_IMAGE_BYTES)
                if data is None:
                    logger.warning("[邦布生成] 拉取到的内容不是有效图片格式或超过 8 MiB 上限。")
                    return None
                return data
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            logger.warning(f"[邦布生成] 拉取远程图片失败：{exc}")
            return None

    async def fetch_qq_avatar(self, qq: str, *, force_refresh: bool = False) -> Optional[bytes]:
        qq = (qq or "").strip()
        if not is_valid_qq(qq):
            return None
        cache_key = f"qq:{qq}"
        if not force_refresh:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached

        urls = (
            f"https://q1.qlogo.cn/g?b=qq&nk={qq}&s=640",
            f"https://q2.qlogo.cn/headimg_dl?dst_uin={qq}&spec=640",
        )
        for url in urls:
            data = await self.fetch_url(url)
            if data is not None:
                self._cache_put(cache_key, data)
                return data
        return None

    async def fetch_wechat_self_avatar(
        self, event: Any, self_id: str, *, force_refresh: bool = False
    ) -> Optional[bytes]:
        """Fetch the bot's own WeChat avatar via WeChat Native's client API if available."""
        cache_key = f"wx_self:{self_id or 'default'}"
        if not force_refresh:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached

        adapter = getattr(event, "adapter", None)
        client = getattr(adapter, "client", None)
        if force_refresh:
            own_profile = getattr(client, "own_profile", None)
            if callable(own_profile):
                try:
                    await asyncio.wait_for(
                        own_profile(refresh=True),
                        timeout=float(self._timeout_seconds),
                    )
                except Exception:
                    pass
        profile_image = getattr(client, "profile_image", None)
        if callable(profile_image):
            try:
                data = await asyncio.wait_for(
                    profile_image("avatar"),
                    timeout=float(self._timeout_seconds),
                )
                if isinstance(data, (bytes, bytearray)):
                    raw = bytes(data)
                    if looks_like_image(raw):
                        self._cache_put(cache_key, raw)
                        return raw
            except Exception as exc:
                logger.warning(f"[邦布生成] 拉取 WeChat Native 机器人头像失败：{exc}")

        if self_id:
            data, _ = await self.fetch_wechat_contact_avatar(
                event, self_id, force_refresh=force_refresh
            )
            if data is not None:
                self._cache_put(cache_key, data)
                return data
        return None

    async def _native_get_cached_avatar(
        self,
        session: aiohttp.ClientSession,
        api_url: str,
        prefix: str,
        target_id: str,
    ) -> Tuple[Optional[bytes], str]:
        url = f"{api_url}{prefix}/avatars/{quote(target_id, safe='')}"
        timeout = aiohttp.ClientTimeout(total=float(self._timeout_seconds))
        try:
            async with session.get(url, allow_redirects=False, timeout=timeout) as resp:
                if resp.status == 200:
                    data = await _read_image_bounded(resp, MAX_IMAGE_BYTES)
                    if data is not None:
                        return data, ""
                    return None, "invalid_image"
                payload = await _read_json_bounded(resp)
                code = _extract_native_error_code(payload)
                if resp.status in (401, 403) or code in ("unauthorized", "forbidden", "insufficient_scope"):
                    return None, "insufficient_scope"
                if resp.status == 404:
                    return None, code or "media_not_cached"
                return None, code or f"http_{resp.status}"
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
            return None, "timeout"

    async def _native_start_avatar_refresh(
        self,
        session: aiohttp.ClientSession,
        api_url: str,
        prefix: str,
        target_id: str,
        room_id: str,
    ) -> Tuple[Optional[dict], int, str]:
        url = f"{api_url}{prefix}/avatars/{quote(target_id, safe='')}/refresh"
        timeout = aiohttp.ClientTimeout(total=float(self._timeout_seconds))
        attempts: List[Optional[dict]] = (
            [{"roomId": room_id.strip()}, None] if _is_group_room_id(room_id) else [None]
        )

        last_status = 0
        last_code = "refresh_failed"
        for idx, body in enumerate(attempts):
            kwargs: Dict[str, Any] = {"allow_redirects": False, "timeout": timeout}
            if body is not None:
                kwargs["json"] = body
            try:
                async with session.post(url, **kwargs) as resp:
                    last_status = resp.status
                    payload = await _read_json_bounded(resp)
                    if resp.status in (200, 202) and isinstance(payload, dict):
                        return payload, resp.status, ""
                    code = _extract_native_error_code(payload)
                    last_code = code or f"http_{resp.status}"
                    if resp.status in (401, 403) or code in (
                        "unauthorized",
                        "forbidden",
                        "insufficient_scope",
                    ):
                        return None, resp.status, "insufficient_scope"
                    # Older agent-wechat builds might reject roomId on non-OpenIM requests; retry bare.
                    if (
                        resp.status == 400
                        and body is not None
                        and idx + 1 < len(attempts)
                    ):
                        continue
                    return None, resp.status, last_code
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                return None, 0, "timeout"
        return None, last_status, last_code

    async def _native_poll_operation(
        self,
        session: aiohttp.ClientSession,
        api_url: str,
        prefix: str,
        operation: dict,
        poll_interval: float,
        deadline: float,
    ) -> Tuple[bool, str]:
        op_id = str(operation.get("id") or "").strip()
        state = str(operation.get("state") or "").strip()
        if state == "succeeded":
            return True, ""
        if state in _TERMINAL_OP_FAILURE_STATES:
            return False, _extract_native_error_code(operation) or f"refresh_{state}"
        if not op_id:
            return False, "invalid_operation"

        encoded_op = quote(op_id, safe="")
        op_paths = [
            f"{api_url}{prefix}/account-operations/{encoded_op}",
            f"{api_url}{prefix}/operations/{encoded_op}",
        ]
        path_idx = 0

        while monotonic() < deadline:
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            await asyncio.sleep(min(poll_interval, remaining))
            req_timeout = aiohttp.ClientTimeout(
                total=max(1.0, min(float(self._timeout_seconds), max(1.0, deadline - monotonic())))
            )
            try:
                async with session.get(
                    op_paths[path_idx], allow_redirects=False, timeout=req_timeout
                ) as resp:
                    if resp.status == 404 and path_idx == 0:
                        path_idx = 1
                        continue
                    payload = await _read_json_bounded(resp)
                    if resp.status in (401, 403):
                        return False, "insufficient_scope"
                    if resp.status != 200 or not isinstance(payload, dict):
                        code = _extract_native_error_code(payload)
                        return False, code or f"poll_http_{resp.status}"
                    state = str(payload.get("state") or "").strip()
                    if state == "succeeded":
                        return True, ""
                    if state in _TERMINAL_OP_FAILURE_STATES:
                        return False, _extract_native_error_code(payload) or f"refresh_{state}"
                    if state not in _ACTIVE_OP_STATES:
                        return False, _extract_native_error_code(payload) or f"refresh_{state}"
            except (aiohttp.ClientError, asyncio.TimeoutError, OSError):
                return False, "timeout"
        return False, "timeout"

    async def fetch_wechat_contact_avatar(
        self,
        event: Any,
        target_id: str,
        *,
        room_id: str = "",
        force_refresh: bool = False,
    ) -> Tuple[Optional[bytes], str]:
        """Fetch any WeChat contact or group member avatar via WeChat Native daemon API.

        Flow aligned with agent-wechat v4.10.0+:
        1. GET /v1/accounts/{account}/avatars/{id} (scope: media) -> fast local cache read
        2. On 404 (media_not_cached) or force_refresh:
           POST /v1/accounts/{account}/avatars/{id}/refresh (scope: media + read, optional roomId)
        3. Poll GET /v1/accounts/{account}/account-operations/{op_id} (fallback /operations/{op_id})
        4. Re-read GET /v1/accounts/{account}/avatars/{id}
        """
        target_id = (target_id or "").strip()
        if not target_id:
            return None, "invalid_target"

        ctx = _wechat_native_http_context(event)
        if ctx is None:
            return None, "client_unavailable"
        client, api_url, prefix, account_id, session = ctx

        cache_key = f"wx_avatar:{account_id or 'default'}:{target_id}"
        if not force_refresh:
            cached = self._cache_get(cache_key)
            if cached is not None:
                return cached, ""

            data, err = await self._native_get_cached_avatar(session, api_url, prefix, target_id)
            if data is not None:
                self._cache_put(cache_key, data)
                return data, ""
            if err in ("insufficient_scope", "timeout"):
                logger.warning(f"[邦布生成] 读取 WeChat Native 头像缓存失败：{err}")
                return None, err

        lock = self._get_refresh_lock(cache_key)
        async with lock:
            if not force_refresh:
                cached = self._cache_get(cache_key)
                if cached is not None:
                    return cached, ""
                data, err = await self._native_get_cached_avatar(session, api_url, prefix, target_id)
                if data is not None:
                    self._cache_put(cache_key, data)
                    return data, ""

            raw_poll = getattr(client, "poll_interval", 0.25)
            try:
                poll_interval = max(0.1, min(1.0, float(raw_poll)))
            except (TypeError, ValueError):
                poll_interval = 0.25
            refresh_budget = max(float(self._timeout_seconds), 15.0)
            deadline = monotonic() + refresh_budget

            op, status, err = await self._native_start_avatar_refresh(
                session, api_url, prefix, target_id, room_id
            )
            if op is None and (status == 409 or err == "operation_in_progress"):
                # Another refresh for this account/avatar is already in progress; wait briefly.
                for _ in range(8):
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        break
                    await asyncio.sleep(min(0.4, remaining))
                    data, get_err = await self._native_get_cached_avatar(
                        session, api_url, prefix, target_id
                    )
                    if data is not None:
                        self._cache_put(cache_key, data)
                        return data, ""
                    if get_err == "insufficient_scope":
                        return None, get_err
                    op, status, err = await self._native_start_avatar_refresh(
                        session, api_url, prefix, target_id, room_id
                    )
                    if op is not None or (status != 409 and err != "operation_in_progress"):
                        break

            if op is not None:
                ok, poll_err = await self._native_poll_operation(
                    session, api_url, prefix, op, poll_interval, deadline
                )
                if ok:
                    data, get_err = await self._native_get_cached_avatar(
                        session, api_url, prefix, target_id
                    )
                    if data is not None:
                        self._cache_put(cache_key, data)
                        return data, ""
                    err = get_err or "media_not_cached"
                else:
                    err = poll_err

            if force_refresh:
                # If a forced refresh failed transiently, fall back to the cached daemon copy.
                fallback, _ = await self._native_get_cached_avatar(
                    session, api_url, prefix, target_id
                )
                if fallback is not None:
                    self._cache_put(cache_key, fallback)
                    return fallback, ""

            logger.warning(f"[邦布生成] 拉取 WeChat Native 联系人头像失败（code={err}）")
            return None, err or "avatar_unavailable"

    async def resolve_wechat_display_name(
        self, event: Any, target_id: str, room_id: str = ""
    ) -> str:
        """Best-effort display name lookup for a WeChat Native user."""
        target_id = (target_id or "").strip()
        if not target_id:
            return ""
        adapter = getattr(event, "adapter", None)
        client = getattr(adapter, "client", None)
        if client is None or getattr(client, "closed", False):
            return ""

        try:
            if _is_group_room_id(room_id):
                group_member_fn = getattr(client, "group_member", None)
                if callable(group_member_fn):
                    lookup = await asyncio.wait_for(
                        group_member_fn(room_id, target_id), timeout=1.5
                    )
                    if isinstance(lookup, dict) and lookup.get("state") == "present":
                        row = lookup.get("member")
                        if isinstance(row, dict):
                            for field in ("roomDisplayName", "displayName", "mentionName", "nickname"):
                                val = row.get(field)
                                if isinstance(val, str) and val.strip():
                                    return " ".join(val.split())[:64]
            contact_fn = getattr(client, "contact", None)
            if callable(contact_fn):
                row = await asyncio.wait_for(contact_fn(target_id), timeout=1.5)
                if isinstance(row, dict) and row.get("deleted") is not True:
                    for field in ("nickname", "displayName"):
                        val = row.get(field)
                        if isinstance(val, str) and val.strip():
                            return " ".join(val.split())[:64]
        except Exception:
            return ""
        return ""

    async def resolve_wechat_member_by_name(
        self, event: Any, room_id: str, candidate_name: str
    ) -> Tuple[str, str, str]:
        """Fallback lookup for manually typed @name in a WeChat group.

        Returns (user_id, display_name, error_code).
        """
        name = (candidate_name or "").strip().lstrip("@")
        if not name or not _is_group_room_id(room_id):
            return "", "", ""
        adapter = getattr(event, "adapter", None)
        client = getattr(adapter, "client", None)
        group_members_fn = getattr(client, "group_members", None)
        if client is None or getattr(client, "closed", False) or not callable(group_members_fn):
            return "", "", ""

        try:
            page = await asyncio.wait_for(
                group_members_fn(room_id, limit=20, search=name), timeout=3.0
            )
        except Exception:
            return "", "", ""

        items = page.get("items") if isinstance(page, dict) else None
        if not isinstance(items, list) or not items:
            return "", "", ""

        def _member_label(item: dict) -> str:
            for field in ("roomDisplayName", "displayName", "mentionName", "nickname", "username"):
                val = item.get(field)
                if isinstance(val, str) and val.strip():
                    return " ".join(val.split())[:64]
            return ""

        norm_target = _normalize_match_name(name)
        exact_matches: List[Tuple[str, str]] = []
        all_candidates: List[Tuple[str, str]] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            uid = str(item.get("username") or "").strip()
            if not uid:
                continue
            label = _member_label(item) or f"群友{uid[-4:]}"
            all_candidates.append((uid, label))
            for field in ("roomDisplayName", "displayName", "mentionName", "nickname", "alias", "username"):
                val = item.get(field)
                if isinstance(val, str) and _normalize_match_name(val) == norm_target:
                    exact_matches.append((uid, label))
                    break

        if len(exact_matches) == 1:
            return exact_matches[0][0], exact_matches[0][1], ""
        if len(exact_matches) > 1:
            return "", "", "ambiguous_name"
        if len(all_candidates) == 1:
            return all_candidates[0][0], all_candidates[0][1], ""
        if len(all_candidates) > 1:
            return "", "", "ambiguous_name"
        return "", "", ""

    async def extract_component_image(self, comp: Any) -> Optional[bytes]:
        """Extract raw image bytes from an AstrBot Image message component."""
        if comp is None:
            return None

        raw_bytes = getattr(comp, "raw_bytes", None)
        if isinstance(raw_bytes, (bytes, bytearray)):
            raw = bytes(raw_bytes)
            if looks_like_image(raw):
                return raw

        # 1. Prefer AstrBot's built-in async converter if available
        converter = getattr(comp, "convert_to_base64", None)
        if callable(converter):
            try:
                res = converter()
                b64_str = await res if asyncio.iscoroutine(res) else res
                if isinstance(b64_str, str) and b64_str.strip():
                    raw_b64 = b64_str.strip()
                    if raw_b64.startswith("base64://"):
                        raw_b64 = raw_b64[9:]
                    decoded = base64.b64decode(raw_b64, validate=False)
                    if looks_like_image(decoded):
                        return decoded
            except Exception as exc:
                logger.info(f"[邦布生成] convert_to_base64 回退至 url/file 提取：{exc}")

        # 2. Check url, file, and path fields
        for attr in ("url", "file", "path"):
            val = getattr(comp, attr, None)
            if not isinstance(val, str) or not val.strip():
                continue
            text = val.strip()
            if text.startswith("base64://"):
                try:
                    decoded = base64.b64decode(text[9:], validate=False)
                    if looks_like_image(decoded):
                        return decoded
                except Exception:
                    continue
            elif text.startswith(("http://", "https://")):
                data = await self.fetch_url(text)
                if data is not None:
                    return data
            else:
                local_path = _strip_file_scheme(text)
                data = await asyncio.to_thread(_read_local_file_sync, local_path)
                if data is not None:
                    return data

        return None

    async def close(self) -> None:
        self._closed = True
        self._cache.clear()
        self._refresh_locks.clear()
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None
