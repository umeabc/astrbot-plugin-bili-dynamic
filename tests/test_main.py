import asyncio
import io
import sys
import types
from pathlib import Path

import pytest
from PIL import Image as PILImage

from dynamic_parser import parse_dynamic

PLUGIN_DIR = Path(__file__).resolve().parent.parent


class _Filter:
    @staticmethod
    def command(name, **kwargs):
        def deco(fn):
            return fn

        return deco


class _Image:
    @staticmethod
    def fromBytes(b):
        return ("image", b)

    @staticmethod
    def fromFileSystem(p):
        return ("file_image", p)


class _Plain:
    def __init__(self, text):
        self.text = text


class _MessageChain:
    def __init__(self, chain):
        self.chain = list(chain)


class _Star:
    def __init__(self, context, config=None):
        self.context = context


class _StarTools:
    data_dir: Path

    @classmethod
    def get_data_dir(cls, _name=None):
        return cls.data_dir


def _install_fake_astrbot(tmp_path: Path):
    _StarTools.data_dir = tmp_path / "plugin_data"
    astrbot = types.ModuleType("astrbot")
    api = types.ModuleType("astrbot.api")
    import logging

    api.logger = logging.getLogger("test_bili_dynamic")
    event = types.ModuleType("astrbot.api.event")
    event.AstrMessageEvent = object
    event.filter = _Filter()
    event.MessageChain = _MessageChain
    comps = types.ModuleType("astrbot.api.message_components")
    comps.Image = _Image
    comps.Plain = _Plain
    star = types.ModuleType("astrbot.api.star")
    star.Context = object
    star.Star = _Star
    star.StarTools = _StarTools
    sys.modules.update(
        {
            "astrbot": astrbot,
            "astrbot.api": api,
            "astrbot.api.event": event,
            "astrbot.api.message_components": comps,
            "astrbot.api.star": star,
        }
    )


class FakeEvent:
    def __init__(self, text, umo="aiocqhttp:GroupMessage:12345", admin=True):
        self.message_str = text
        self.unified_msg_origin = umo
        self.admin = admin
        self.stopped = False
        self.results = []

    def get_message_str(self):
        return self.message_str

    def is_admin(self):
        return self.admin

    def stop_event(self):
        self.stopped = True

    def plain_result(self, text):
        return ("plain", text)

    def chain_result(self, chain):
        return ("chain", chain)


class FakeContext:
    def __init__(self):
        self.sent = []
        self.platform_manager = None

    async def send_message(self, umo, chain):
        self.sent.append((umo, chain))
        return True


class FakeBiliClient:
    cookie = ""

    def __init__(self, feed):
        self.feed = feed

    async def close(self):
        pass

    async def fetch_user_dynamics(self, uid, offset=""):
        val = self.feed.get(str(uid), [])
        if isinstance(val, Exception):
            raise val
        return {"items": val, "has_more": False, "offset": ""}

    async def download_image(self, url):
        im = PILImage.new("RGB", (200, 200), (200, 100, 150))
        buf = io.BytesIO()
        im.save(buf, format="JPEG")
        return buf.getvalue()


def make_item(did: str, ts: int, dtype: str = "DYNAMIC_TYPE_WORD", text: str = "新动态"):
    return {
        "id_str": str(did),
        "type": dtype,
        "modules": {
            "module_author": {"name": "测试UP", "mid": 1001, "pub_ts": ts, "face": ""},
            "module_dynamic": {"desc": {"text": text}},
        },
    }


@pytest.fixture
def env(tmp_path, monkeypatch):
    import logging

    _install_fake_astrbot(tmp_path)

    async def no_sleep(_):
        return None

    monkeypatch.setattr(asyncio, "sleep", no_sleep)
    sys.modules.pop("main", None)
    import main as main_mod

    main_mod.logger = logging.getLogger("test_bili_dynamic")
    cfg = {
        "uids": ["1001"],
        "push_targets": ["aiocqhttp:GroupMessage:888"],
        "poll_interval_seconds": 120,
        "cookie": "",
        "append_link_text": True,
    }
    ctx = FakeContext()
    plugin = main_mod.BiliDynamicPlugin(ctx, cfg)
    plugin._client = FakeBiliClient({"1001": [make_item(10, 1000)]})
    plugin._poll_lock = asyncio.Lock()
    return plugin, ctx


async def test_baseline_dedup_and_push(env):
    plugin, ctx = env

    # 第一轮：只建立基线，不推送历史
    assert await plugin._run_round() is True
    assert len(ctx.sent) == 0
    st = plugin._state["uids"]["1001"]
    assert st["initialized"] is True
    assert "10" in st["seen_ids"]

    # 第二轮：无新动态不推
    await plugin._run_round()
    assert len(ctx.sent) == 0

    # 新增一条：按固定目标推送一次
    plugin._client.feed["1001"] = [
        make_item(11, 2000, text="第二条动态"),
        make_item(10, 1000),
    ]
    await plugin._run_round()
    assert len(ctx.sent) == 1
    assert ctx.sent[0][0] == "aiocqhttp:GroupMessage:888"
    assert ctx.sent[0][1].chain[0][0] == "image"

    # 再次轮询不重复推送
    await plugin._run_round()
    assert len(ctx.sent) == 1


async def test_live_and_forward_filter_and_error_baseline(env):
    plugin, ctx = env

    # 新 UP 遇到风控异常时不标记初始化，恢复后首轮只建基线
    plugin.config["uids"] = ["1001", "1002"]
    plugin._client.feed["1002"] = RuntimeError("risk -352")
    assert await plugin._run_round() is False
    assert plugin._state["uids"]["1002"].get("initialized") is False

    plugin._client.feed["1002"] = [
        make_item(21, 1000),
        make_item(20, 900, dtype="DYNAMIC_TYPE_FORWARD", text="转发"),
    ]
    assert await plugin._run_round() is True
    assert len(ctx.sent) == 0

    # 只发开播伪动态和转发（关闭转发推送），都不推
    plugin.config["include_forward"] = False
    plugin._client.feed["1002"] = [
        make_item(24, 1300, dtype="DYNAMIC_TYPE_LIVE_RCMD"),
        make_item(23, 1200, dtype="DYNAMIC_TYPE_FORWARD", text="转发2"),
        make_item(21, 1000),
    ]
    await plugin._run_round()
    assert len(ctx.sent) == 0

    # 新文字动态正常推送
    plugin._client.feed["1002"] = [
        make_item(25, 1400, text="日常动态"),
        make_item(24, 1300, dtype="DYNAMIC_TYPE_LIVE_RCMD"),
    ]
    await plugin._run_round()
    assert len(ctx.sent) == 1
    assert ctx.sent[0][0] == "aiocqhttp:GroupMessage:888"


async def collect_gen(gen):
    return [item async for item in gen]


async def test_bind_unbind_permissions_and_status(env):
    plugin, ctx = env

    # 非管理员不能 bind
    ev_member = FakeEvent("/bili_dynamic bind", admin=False)
    out = await collect_gen(plugin.bili_dynamic(ev_member))
    assert "仅管理员" in out[0][1]
    assert plugin._state["bound_targets"] == []

    # 管理员绑定当前会话
    ev_admin = FakeEvent("/bili_dynamic bind", admin=True)
    out = await collect_gen(plugin.bili_dynamic(ev_admin))
    assert "已把当前会话" in out[0][1]
    assert "aiocqhttp:GroupMessage:12345" in plugin._effective_targets()

    # 新实例加载持久化 state，绑定仍在
    plugin._save_state()

    out = await collect_gen(
        plugin.bili_dynamic(FakeEvent("/bili_dynamic status", admin=False))
    )
    assert "B站动态固定推送状态" in out[0][1]

    out = await collect_gen(
        plugin.bili_dynamic(FakeEvent("/bili_dynamic unbind", admin=True))
    )
    assert "移除" in out[0][1]
    assert "aiocqhttp:GroupMessage:12345" not in plugin._effective_targets()


async def test_render_failure_reports_reason_and_qq_official_local_path(env):
    plugin, ctx = env
    card = parse_dynamic(
        {
            "id_str": "555",
            "type": "DYNAMIC_TYPE_WORD",
            "modules": {
                "module_author": {"name": "BA校委会", "mid": 1, "pub_ts": 1798200000},
                "module_dynamic": {"desc": {"text": "测试正文"}},
            },
        }
    )

    class BadRenderer:
        font_description = "bad"

        async def render(self, c):
            raise RuntimeError("字体测试异常")

    plugin._renderer = BadRenderer()
    # 直接固定 renderer key，防止重建时覆盖 BadRenderer
    orig_get_renderer = plugin._get_renderer

    def fake_get_renderer():
        if plugin._renderer is None:
            plugin._renderer = BadRenderer()
        return plugin._renderer

    plugin._get_renderer = fake_get_renderer  # type: ignore[assignment]
    ok = await plugin._push_card(card, ["aiocqhttp:GroupMessage:888"])
    plugin._get_renderer = orig_get_renderer  # type: ignore[assignment]
    assert ok == 1
    text_sent = ctx.sent[-1][1].chain[0].text
    assert text_sent.startswith("⚠️ 动态卡片渲染失败")
    assert "字体测试异常" in text_sent
    assert plugin._last_render_error

    # 模拟 qq_official 自定义 platform id（如 default_1905790299）→ 走本地文件路径
    class Meta:
        id = "default_1905790299"
        name = "qq_official"

    class Inst:
        def meta(self):
            return Meta()

    class PM:
        platform_insts = [Inst()]

    ctx.platform_manager = PM()
    assert plugin._is_qq_official_target("default_1905790299:GroupMessage:abc") is True
    assert plugin._is_qq_official_target("aiocqhttp:GroupMessage:888") is False

    chain = plugin._build_message_chain(card, b"pngbytes", use_local_file=True)
    assert chain[0][0] == "file_image"
    assert Path(chain[0][1]).is_file()
    assert Path(chain[0][1]).read_bytes() == b"pngbytes"
