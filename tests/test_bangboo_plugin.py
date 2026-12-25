import asyncio
import base64
import importlib.util
import io
import json
import logging
import re
import sys
import types
import unittest
from pathlib import Path
from urllib.parse import unquote

from PIL import Image as PILImage

try:
    import aiohttp  # type: ignore
    from aiohttp import web as aiohttp_web  # type: ignore

    HAS_AIOHTTP = True
except ModuleNotFoundError:
    HAS_AIOHTTP = False
    aiohttp = None
    aiohttp_web = None

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "plugins" / "astrbot_plugin_bangboo").is_dir():
    PLUGINS_DIR = ROOT / "plugins"
    if str(PLUGINS_DIR) not in sys.path:
        sys.path.insert(0, str(PLUGINS_DIR))
else:
    if "astrbot_plugin_bangboo" not in sys.modules:
        _spec = importlib.util.spec_from_file_location(
            "astrbot_plugin_bangboo",
            ROOT / "__init__.py",
            submodule_search_locations=[str(ROOT)],
        )
        assert _spec is not None and _spec.loader is not None
        _pkg = importlib.util.module_from_spec(_spec)
        sys.modules["astrbot_plugin_bangboo"] = _pkg
        _spec.loader.exec_module(_pkg)


def _make_sample_png(color=(220, 80, 90, 255), size=(160, 160)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_sample_jpeg(color=(70, 140, 230), size=(240, 160)) -> bytes:
    buf = io.BytesIO()
    PILImage.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


def _make_sample_gif(size=(128, 128)) -> bytes:
    f1 = PILImage.new("RGBA", size, (255, 100, 100, 255))
    f2 = PILImage.new("RGBA", size, (100, 100, 255, 255))
    buf = io.BytesIO()
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=80, loop=0)
    return buf.getvalue()


# --- Lightweight stubs for isolated offline unit tests ---


class _FakeStreamContent:
    def __init__(self, body: bytes):
        self._body = body

    async def iter_chunked(self, size: int):
        for i in range(0, len(self._body), size):
            yield self._body[i : i + size]


class _FakeResponse:
    def __init__(self, status: int, body: bytes):
        self.status = status
        self.content = _FakeStreamContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeClientSession:
    def __init__(self, router=None, **_kwargs):
        self._router = router
        self.closed = False

    def get(self, url: str, **_kwargs):
        if self._router is None:
            return _FakeResponse(404, b'{"code":"not_found"}')
        status, body = self._router("GET", url, None)
        return _FakeResponse(status, body)

    def post(self, url: str, json=None, **_kwargs):
        if self._router is None:
            return _FakeResponse(404, b'{"code":"not_found"}')
        status, body = self._router("POST", url, json)
        return _FakeResponse(status, body)

    async def close(self):
        self.closed = True


def _install_aiohttp_stub_if_missing():
    if HAS_AIOHTTP or "aiohttp" in sys.modules:
        return
    mod = types.ModuleType("aiohttp")

    class ClientError(Exception):
        pass

    class ClientTimeout:
        def __init__(self, total=None, sock_connect=None):
            self.total = total
            self.sock_connect = sock_connect

    class TCPConnector:
        def __init__(self, **_kwargs):
            pass

    mod.ClientError = ClientError
    mod.ClientTimeout = ClientTimeout
    mod.ClientSession = _FakeClientSession
    mod.ClientResponse = _FakeResponse
    mod.TCPConnector = TCPConnector
    sys.modules["aiohttp"] = mod


class DummyPlain:
    def __init__(self, text: str):
        self.text = text


class DummyAt:
    def __init__(self, qq: str, name: str = ""):
        self.qq = qq
        self.name = name


class DummyReply:
    def __init__(self, sender_id: str = "", sender_nickname: str = "", chain=None):
        self.sender_id = sender_id
        self.sender_nickname = sender_nickname
        self.chain = list(chain or [])


class DummyImage:
    def __init__(self, file: str = "", url: str = "", raw_bytes: bytes | None = None):
        self.file = file
        self.url = url
        self.path = ""
        self.raw_bytes = raw_bytes

    @classmethod
    def fromBytes(cls, data: bytes):
        b64 = base64.b64encode(data).decode("ascii")
        return cls(file=f"base64://{b64}", raw_bytes=data)


class DummyMessageChain:
    def __init__(self, chain=None):
        self.chain = list(chain or [])


class DummyFilter:
    class EventMessageType:
        ALL = "ALL"

    @staticmethod
    def command(*_args, **_kwargs):
        return lambda fn: fn

    @staticmethod
    def regex(*_args, **_kwargs):
        return lambda fn: fn

    @staticmethod
    def event_message_type(*_args, **_kwargs):
        return lambda fn: fn


class DummyStar:
    def __init__(self, context=None):
        self.context = context


def _install_astrbot_stubs():
    if "astrbot.api.star" in sys.modules:
        return
    astrbot_mod = types.ModuleType("astrbot")
    api_mod = types.ModuleType("astrbot.api")
    api_mod.AstrBotConfig = dict
    api_mod.logger = logging.getLogger("test_bangboo")

    event_mod = types.ModuleType("astrbot.api.event")
    event_mod.AstrMessageEvent = object
    event_mod.MessageChain = DummyMessageChain
    event_mod.filter = DummyFilter

    mc_mod = types.ModuleType("astrbot.api.message_components")
    mc_mod.Image = DummyImage
    mc_mod.Plain = DummyPlain

    star_mod = types.ModuleType("astrbot.api.star")
    star_mod.Context = object
    star_mod.Star = DummyStar

    sys.modules["astrbot"] = astrbot_mod
    sys.modules["astrbot.api"] = api_mod
    sys.modules["astrbot.api.event"] = event_mod
    sys.modules["astrbot.api.message_components"] = mc_mod
    sys.modules["astrbot.api.star"] = star_mod


_install_aiohttp_stub_if_missing()
_install_astrbot_stubs()

from astrbot_plugin_bangboo.arg_parser import parse_bangboo_args  # noqa: E402
from astrbot_plugin_bangboo.bangboo_render import (  # noqa: E402
    RenderError,
    clear_asset_cache,
    render_bangboo_image,
    render_catalog_sheet,
)
from astrbot_plugin_bangboo.catalog import get_catalog  # noqa: E402
from astrbot_plugin_bangboo.main import (  # noqa: E402
    BangbooPlugin,
    _MENTION_PREFIX_CMD_PATTERN,
    command_body,
)
from astrbot_plugin_bangboo.settings import PluginSettings, RenderParams  # noqa: E402


class DummyEvent:
    def __init__(
        self,
        message_str: str,
        *,
        sender_id: str = "wxid_sender",
        sender_name: str = "测试用户",
        self_id: str = "wxid_bot",
        platform: str = "wechat_native",
        group_id: str = "12345678900@chatroom",
        chain=None,
        raw_message=None,
        adapter=None,
        is_admin: bool = False,
        is_at_or_wake_command: bool = True,
    ):
        self._message_str = message_str
        self._sender_id = sender_id
        self._sender_name = sender_name
        self._self_id = self_id
        self._platform = platform
        self._group_id = group_id
        self._is_admin = is_admin
        self.is_at_or_wake_command = is_at_or_wake_command
        self.adapter = adapter
        self.unified_msg_origin = f"{platform}:GroupMessage:{group_id}"
        self.message_obj = types.SimpleNamespace(
            message=list(chain or [DummyPlain(message_str)]),
            raw_message=raw_message,
            group=types.SimpleNamespace(group_id=group_id),
            session_id=group_id,
        )
        self._extra = {}
        self.sent_chains = []
        self.stopped = False

    def get_message_str(self) -> str:
        return self._message_str

    def get_sender_id(self) -> str:
        return self._sender_id

    def get_sender_name(self) -> str:
        return self._sender_name

    def get_self_id(self) -> str:
        return self._self_id

    def get_group_id(self) -> str:
        return self._group_id

    def get_platform_name(self) -> str:
        return self._platform

    def is_admin(self) -> bool:
        return self._is_admin

    def get_extra(self, key: str, default=None):
        return self._extra.get(key, default)

    def set_extra(self, key: str, value):
        self._extra[key] = value

    def plain_result(self, text: str):
        return {"type": "plain", "text": text}

    def chain_result(self, comps):
        return {"type": "chain", "components": list(comps)}

    async def send(self, chain):
        self.sent_chains.append(chain)

    def stop_event(self):
        self.stopped = True


class TestBangbooCatalog(unittest.TestCase):
    def setUp(self):
        self.catalog = get_catalog()

    def test_catalog_count_and_assets_exist(self):
        entries = self.catalog.all_entries()
        self.assertEqual(len(entries), 46)
        self.assertEqual(len(self.catalog.filter_category("S")), 22)
        self.assertEqual(len(self.catalog.filter_category("A")), 21)
        self.assertEqual(len(self.catalog.filter_category("剧情")), 3)

        for entry in entries:
            self.assertTrue(entry.sprite_path.is_file(), f"Missing sprite: {entry.sprite_path}")
            self.assertGreater(entry.head.diam, 100)
            self.assertGreater(entry.head.collar_y, entry.head.cy)

    def test_exact_alias_index_and_english_lookup(self):
        cases = [
            ("梦游布", "梦游布"),
            ("纸袋布", "纸袋布"),
            ("纸袋", "纸袋布"),
            ("「帕姆」", "「帕姆」"),
            ("帕姆", "「帕姆」"),
            ("墨丘利", "「墨丘利」"),
            ("鲨鱼布", "鲨牙布"),
            ("管家", "巴特勒"),
            ("社畜布", "加班布"),
            ("01号", "伊埃斯"),
            ("伊埃斯", "伊埃斯"),
            ("素体", "原型邦布"),
            ("#01", "梦游布"),
            ("44", "伊埃斯"),
            ("Agent Gulliver", "格列佛探员"),
            ("red moccus", "赤红莫库斯"),
            ("Miss Esme", "艾丝弥小姐"),
            ("Base Bangboo", "原型邦布"),
        ]
        for query, expected_zh in cases:
            entry, suggestions = self.catalog.resolve(query)
            self.assertIsNotNone(entry, f"Failed to resolve {query!r}; suggestions={suggestions}")
            self.assertEqual(entry.name_zh, expected_zh)

    def test_random_search_and_fuzzy_suggestions(self):
        self.assertTrue(self.catalog.is_random_keyword("随机"))
        self.assertTrue(self.catalog.is_random_keyword("盲盒"))
        self.assertIsNotNone(self.catalog.pick_random())

        paper_hits = self.catalog.search("纸")
        hit_names = {e.name_zh for e in paper_hits}
        self.assertIn("纸袋布", hit_names)
        self.assertIn("纸壳布", hit_names)

        entry, suggestions = self.catalog.resolve("企鹅侠")
        self.assertIsNone(entry)
        self.assertTrue(any(e.name_zh == "企鹅布" for e in suggestions))


class TestBangbooArgParser(unittest.TestCase):
    def setUp(self):
        self.defaults = RenderParams()

    def test_basic_name_and_options(self):
        parsed = parse_bangboo_args(
            "梦游布 透明 翻转 无描边 不遮挡 缩放=1.2 偏移x=6 偏移y=-4 尺寸=640", self.defaults
        )
        self.assertEqual(parsed.error, "")
        self.assertEqual(parsed.bangboo_query, "梦游布")
        self.assertEqual(parsed.params.background_mode, "transparent")
        self.assertTrue(parsed.params.flip)
        self.assertFalse(parsed.params.outline)
        self.assertFalse(parsed.params.collar_tuck)
        self.assertAlmostEqual(parsed.params.avatar_scale, 1.2)
        self.assertEqual(parsed.params.offset_x, 6)
        self.assertEqual(parsed.params.offset_y, -4)
        self.assertEqual(parsed.params.resolution, 640)

    def test_multiword_english_and_captions(self):
        p1 = parse_bangboo_args("Agent Gulliver 文案=恩", self.defaults)
        self.assertEqual(p1.error, "")
        self.assertEqual(p1.bangboo_query, "Agent Gulliver")
        self.assertEqual(p1.params.bottom_text, "恩")

        p2 = parse_bangboo_args('梦游布 "嗯呢哒！"', self.defaults)
        self.assertEqual(p2.error, "")
        self.assertEqual(p2.bangboo_query, "梦游布")
        self.assertEqual(p2.params.bottom_text, "嗯呢哒！")

        # 「帕姆」 must remain a Bangboo name, not a quoted caption!
        p3 = parse_bangboo_args("「帕姆」", self.defaults)
        self.assertEqual(p3.error, "")
        self.assertEqual(p3.bangboo_query, "「帕姆」")
        self.assertEqual(p3.params.bottom_text, "")

    def test_qq_vs_index_and_errors(self):
        p_qq = parse_bangboo_args("10001 纸袋布 刷新", self.defaults)
        self.assertEqual(p_qq.explicit_qq, "10001")
        self.assertEqual(p_qq.bangboo_query, "纸袋布")
        self.assertTrue(p_qq.force_refresh)

        p_idx = parse_bangboo_args("44", self.defaults)
        self.assertEqual(p_idx.explicit_qq, "")
        self.assertEqual(p_idx.bangboo_query, "44")

        p_err = parse_bangboo_args("梦游布 缩放=9.9", self.defaults)
        self.assertNotEqual(p_err.error, "")

        p_long = parse_bangboo_args("梦游布 文案=这是一段超过十六个字的超长测试文案内容", self.defaults)
        self.assertNotEqual(p_long.error, "")

        self.assertTrue(parse_bangboo_args("帮助", self.defaults).show_help)
        self.assertTrue(parse_bangboo_args("图鉴", self.defaults).show_list)


class TestBangbooRenderer(unittest.TestCase):
    def tearDown(self):
        clear_asset_cache()

    def test_render_all_46_bangboos_and_modes(self):
        catalog = get_catalog()
        avatar_png = _make_sample_png((250, 120, 200, 255), size=(200, 200))
        params_solid = RenderParams(resolution=512, background_mode="solid", background_color="#FFFFFF")

        for entry in catalog.all_entries():
            out_bytes = render_bangboo_image(avatar_png, entry, params_solid)
            with PILImage.open(io.BytesIO(out_bytes)) as img:
                self.assertEqual(img.format, "PNG")
                self.assertEqual(img.size, (512, 512), f"Bad size on #{entry.index} {entry.name_zh}")
                self.assertEqual(img.mode, "RGB")

        dream = catalog.get_by_index(1)
        assert dream is not None
        out_trans = render_bangboo_image(
            _make_sample_jpeg(),
            dream,
            RenderParams(
                resolution=384,
                background_mode="transparent",
                bottom_text="恩",
                flip=True,
                avatar_scale=1.15,
            ),
        )
        with PILImage.open(io.BytesIO(out_trans)) as img:
            self.assertEqual(img.format, "PNG")
            self.assertEqual(img.size, (384, 384))
            self.assertEqual(img.mode, "RGBA")
            self.assertEqual(img.getpixel((0, 0))[3], 0)

        out_gif = render_bangboo_image(_make_sample_gif(), dream, params_solid)
        with PILImage.open(io.BytesIO(out_gif)) as img:
            self.assertEqual(img.size, (512, 512))

    def test_render_invalid_image_raises(self):
        dream = get_catalog().get_by_index(1)
        assert dream is not None
        with self.assertRaises(RenderError):
            render_bangboo_image(b"not-an-image", dream, RenderParams())

    def test_render_catalog_sheets(self):
        catalog = get_catalog()
        for cat in ("all", "S", "A", "剧情"):
            png = render_catalog_sheet(catalog, cat)
            with PILImage.open(io.BytesIO(png)) as img:
                self.assertEqual(img.format, "PNG")
                self.assertGreater(img.width, 400)
                self.assertGreater(img.height, 250)


class TestBangbooPluginEndToEnd(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.avatar_bytes = _make_sample_png((100, 210, 140, 255), size=(180, 180))
        self.refreshed_users = set()
        self.runner = None

        if HAS_AIOHTTP:
            async def handle_get_avatar(request):
                uid = request.match_info["uid"]
                if uid == "wxid_cached" or uid in self.refreshed_users:
                    return aiohttp_web.Response(body=self.avatar_bytes, content_type="image/png")
                return aiohttp_web.json_response({"code": "media_not_cached"}, status=404)

            async def handle_refresh_avatar(request):
                uid = request.match_info["uid"]
                self.refreshed_users.add(uid)
                return aiohttp_web.json_response({"id": f"op-{uid}", "state": "running"}, status=202)

            async def handle_poll_op(request):
                op_id = request.match_info["op_id"]
                return aiohttp_web.json_response({"id": op_id, "state": "succeeded"}, status=200)

            app = aiohttp_web.Application()
            app.router.add_get("/v1/accounts/acc1/avatars/{uid}", handle_get_avatar)
            app.router.add_post("/v1/accounts/acc1/avatars/{uid}/refresh", handle_refresh_avatar)
            app.router.add_get("/v1/accounts/acc1/account-operations/{op_id}", handle_poll_op)

            self.runner = aiohttp_web.AppRunner(app)
            await self.runner.setup()
            self.site = aiohttp_web.TCPSite(self.runner, "127.0.0.1", 0)
            await self.site.start()
            port = self.site._server.sockets[0].getsockname()[1]
            api_url = f"http://127.0.0.1:{port}"
            self.client_session = aiohttp.ClientSession()
        else:
            api_url = "http://127.0.0.1:6174"

            def router(method: str, url: str, _json_body):
                m_ref = re.search(r"/v1/accounts/acc1/avatars/([^/]+)/refresh$", url)
                if method == "POST" and m_ref:
                    uid = unquote(m_ref.group(1))
                    self.refreshed_users.add(uid)
                    return 202, json.dumps({"id": f"op-{uid}", "state": "running"}).encode("utf-8")
                m_op = re.search(r"/v1/accounts/acc1/account-operations/([^/]+)$", url)
                if method == "GET" and m_op:
                    op_id = unquote(m_op.group(1))
                    return 200, json.dumps({"id": op_id, "state": "succeeded"}).encode("utf-8")
                m_get = re.search(r"/v1/accounts/acc1/avatars/([^/]+)$", url)
                if method == "GET" and m_get:
                    uid = unquote(m_get.group(1))
                    if uid == "wxid_cached" or uid in self.refreshed_users:
                        return 200, self.avatar_bytes
                    return 404, b'{"code":"media_not_cached"}'
                return 404, b'{"code":"not_found"}'

            self.client_session = _FakeClientSession(router=router)

        async def fake_group_members(_room_id, limit=20, search=""):
            if "张三" in search:
                return {"items": [{"username": "wxid_zhangsan", "roomDisplayName": "张三"}]}
            return {"items": []}

        self.wx_client = types.SimpleNamespace(
            closed=False,
            _session=self.client_session,
            api_url=api_url,
            account_id="acc1",
            prefix="/v1/accounts/acc1",
            poll_interval=0.05,
            group_members=fake_group_members,
        )
        self.wx_adapter = types.SimpleNamespace(
            native_config={},
            client=self.wx_client,
        )

    async def asyncTearDown(self):
        await self.client_session.close()
        if self.runner is not None:
            await self.runner.cleanup()
        clear_asset_cache()

    async def test_mention_prefix_regex_and_wechat_generate(self):
        plugin = BangbooPlugin(context=None, config={"general": {"cooldown_seconds": 10}})
        try:
            text = "@张三\u2005/邦布生成 梦游布 文案=恩"
            self.assertIsNotNone(re.match(_MENTION_PREFIX_CMD_PATTERN, text))
            self.assertIsNotNone(re.match(_MENTION_PREFIX_CMD_PATTERN, "/邦布生成@张三 鲨牙布"))
            self.assertIsNone(re.match(_MENTION_PREFIX_CMD_PATTERN, "/邦布列表"))
            self.assertIsNone(re.match(_MENTION_PREFIX_CMD_PATTERN, "/邦布帮助"))
            self.assertEqual(command_body(DummyEvent(text)), "梦游布 文案=恩")

            ev = DummyEvent(
                text,
                adapter=self.wx_adapter,
                raw_message={
                    "threadId": "12345678900@chatroom",
                    "body": text,
                    "mentions": {"state": "known", "userIds": ["wxid_zhangsan"], "self": False},
                },
            )
            results = [r async for r in plugin.cmd_bangboo_wechat_mention(ev)]
            self.assertEqual(results, [])
            self.assertTrue(ev.stopped)
            self.assertEqual(len(ev.sent_chains), 1)
            img_comp = ev.sent_chains[0].chain[0]
            with PILImage.open(io.BytesIO(img_comp.raw_bytes)) as img:
                self.assertEqual(img.format, "PNG")
                self.assertEqual(img.size, (512, 512))

            # Dedup check: calling cmd_bangboo_generate on the same event must be a no-op
            dup = [r async for r in plugin.cmd_bangboo_generate(ev)]
            self.assertEqual(dup, [])
            self.assertEqual(len(ev.sent_chains), 1)

            # Cooldown triggers on second request from same sender
            ev2 = DummyEvent(
                "@张三\u2005/邦布生成 纸袋布",
                adapter=self.wx_adapter,
                raw_message={
                    "threadId": "12345678900@chatroom",
                    "body": "@张三\u2005/邦布生成 纸袋布",
                    "mentions": {"state": "known", "userIds": ["wxid_zhangsan"], "self": False},
                },
            )
            res2 = [r async for r in plugin.cmd_bangboo_wechat_mention(ev2)]
            self.assertEqual(len(res2), 1)
            self.assertIn("秒后再试", res2[0]["text"])
        finally:
            await plugin.terminate()

    async def test_unknown_bangboo_no_cooldown_and_manual_at_fallback(self):
        plugin = BangbooPlugin(context=None, config={"general": {"cooldown_seconds": 30}})
        try:
            ev_bad = DummyEvent(
                "@张三 /邦布生成 企鹅侠",
                adapter=self.wx_adapter,
                raw_message={
                    "threadId": "12345678900@chatroom",
                    "body": "@张三 /邦布生成 企鹅侠",
                    "mentions": {"state": "unknown", "userIds": [], "self": False},
                },
            )
            res_bad = [r async for r in plugin.cmd_bangboo_wechat_mention(ev_bad)]
            self.assertEqual(len(res_bad), 1)
            self.assertIn("企鹅布", res_bad[0]["text"])

            # Must NOT have triggered cooldown — immediate valid request succeeds via manual @张三 lookup!
            ev_ok = DummyEvent(
                "@张三 /邦布生成 纸袋布",
                adapter=self.wx_adapter,
                raw_message={
                    "threadId": "12345678900@chatroom",
                    "body": "@张三 /邦布生成 纸袋布",
                    "mentions": {"state": "unknown", "userIds": [], "self": False},
                },
            )
            res_ok = [r async for r in plugin.cmd_bangboo_wechat_mention(ev_ok)]
            self.assertEqual(res_ok, [])
            self.assertEqual(len(ev_ok.sent_chains), 1)
        finally:
            await plugin.terminate()

    async def test_catalog_list_help_and_avatar_binding(self):
        plugin = BangbooPlugin(
            context=None,
            config={
                "general": {"cooldown_seconds": 0, "default_bangboo": "伊埃斯"},
                "reply": {"show_caption": True},
            },
        )
        try:
            ev_help = DummyEvent("/邦布帮助", platform="aiocqhttp")
            res_help = [r async for r in plugin.cmd_bangboo_help(ev_help)]
            self.assertIn("收录 46 只邦布", res_help[0]["text"])

            ev_list = DummyEvent("/邦布列表 S", adapter=self.wx_adapter)
            res_list = [r async for r in plugin.cmd_bangboo_list(ev_list)]
            self.assertEqual(res_list, [])
            self.assertEqual(len(ev_list.sent_chains), 1)

            ev_search = DummyEvent("/邦布列表 纸", adapter=self.wx_adapter)
            res_search = [r async for r in plugin.cmd_bangboo_list(ev_search)]
            self.assertIn("纸袋布", res_search[0]["text"])
            self.assertIn("纸壳布", res_search[0]["text"])

            ev_img = DummyEvent(
                "",
                sender_id="wxid_alice",
                platform="aiocqhttp",
                chain=[DummyImage(raw_bytes=self.avatar_bytes)],
            )
            await plugin.cache_recent_image(ev_img)

            ev_bind = DummyEvent("/邦布绑定头像", sender_id="wxid_alice", platform="aiocqhttp")
            res_bind = [r async for r in plugin.cmd_bind_avatar(ev_bind)]
            self.assertIn("已保存", res_bind[0]["text"])

            ev_gen = DummyEvent("/邦布生成", sender_id="wxid_alice", sender_name="爱丽丝", platform="aiocqhttp")
            res_gen = [r async for r in plugin.cmd_bangboo_generate(ev_gen)]
            self.assertEqual(res_gen[0]["type"], "chain")
            self.assertIn("伊埃斯", res_gen[0]["components"][0].text)

            ev_unbind = DummyEvent("/邦布解绑头像", sender_id="wxid_alice", platform="aiocqhttp")
            res_unbind = [r async for r in plugin.cmd_unbind_avatar(ev_unbind)]
            self.assertIn("已解绑", res_unbind[0]["text"])
        finally:
            await plugin.terminate()


if __name__ == "__main__":
    unittest.main()
