import io
import json
from pathlib import Path

from PIL import Image

import card_renderer
from card_renderer import DynamicCardRenderer
from dynamic_parser import DynamicCard, ImageItem, parse_dynamic

FIXTURE = Path(__file__).parent / "fixtures" / "dynamics.json"


class FakeImageClient:
    async def download_image(self, url: str) -> bytes:
        # 按 URL 生成确定颜色的假图片，离线测试图片解码/裁剪/九宫格
        h = sum(ord(c) for c in url) % 200
        im = Image.new("RGB", (600, 400), (h, (h * 2) % 255, 150))
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=85)
        return buf.getvalue()


def check_png(data: bytes, width: int) -> Image.Image:
    assert len(data) > 1000
    im = Image.open(io.BytesIO(data))
    assert im.format == "PNG"
    assert im.width == width
    assert im.height >= 250
    return im


async def test_render_real_types():
    if not DynamicCardRenderer(client=FakeImageClient()).fonts.available:
        import pytest

        pytest.skip("本机无系统 CJK 字体")
    items = json.loads(FIXTURE.read_text(encoding="utf-8"))["items"]
    renderer = DynamicCardRenderer(client=FakeImageClient(), width=800)
    for it in items:
        card = parse_dynamic(it)
        data = await renderer.render(card)
        check_png(data, 800)


async def test_render_nine_grid_and_long_text():
    if not DynamicCardRenderer(client=FakeImageClient()).fonts.available:
        import pytest

        pytest.skip("本机无系统 CJK 字体")
    imgs = [
        {"url": f"https://i0.hdslb.com/bfs/dynamic/test_{i}.jpg", "width": 800, "height": 600}
        for i in range(12)
    ]
    raw = {
        "id_str": "999999",
        "type": "DYNAMIC_TYPE_DRAW",
        "modules": {
            "module_author": {
                "name": "九宫格测试UP",
                "mid": 123,
                "pub_ts": 1797341095,
                "vip": {"type": 2, "label": {"text_color": "#EE4444"}},
            },
            "module_dynamic": {
                "desc": {
                    "rich_text_nodes": [
                        {"text": "这是一段九宫格测试正文\n", "type": "RICH_TEXT_NODE_TYPE_TEXT"},
                        {"text": "@朋友", "type": "RICH_TEXT_NODE_TYPE_AT"},
                        {"text": "#日常#", "type": "RICH_TEXT_NODE_TYPE_TOPIC"},
                    ]
                },
                "major": {"draw": {"items": imgs}},
            },
            "module_stat": {
                "forward": {"count": 12},
                "comment": {"count": 345},
                "like": {"count": 12345},
            },
        },
    }
    card = parse_dynamic(raw)
    assert len(card.images) == 12
    renderer = DynamicCardRenderer(client=FakeImageClient(), width=800)
    check_png(await renderer.render(card), 800)

    # 无头像 / 无图 / 超长正文降级
    card2 = DynamicCard(
        id_str="1000",
        type="DYNAMIC_TYPE_WORD",
        author_name="测试",
        segments=[],
        notice="充电专属动态 · 开通充电后可查看",
    )
    check_png(await renderer.render(card2), 800)


async def test_font_auto_download_when_system_has_no_cjk(monkeypatch, tmp_path):
    """模拟 Docker 无任何 CJK 系统字体：自动下载缓存 Noto Sans SC 后正常出图。"""
    # 强制所有系统路径探测为空
    monkeypatch.setattr(card_renderer, "_FONT_CANDIDATES_REGULAR", [])
    monkeypatch.setattr(card_renderer, "_FONT_CANDIDATES_BOLD", [])
    monkeypatch.setattr(card_renderer, "_scan_linux_fonts", lambda: [])
    monkeypatch.setattr(card_renderer, "_astrbot_data_fonts", lambda: ([], []))

    calls = {"download": 0}

    async def fake_download(fonts_dir: Path) -> bool:
        calls["download"] += 1
        fonts_dir.mkdir(parents=True, exist_ok=True)
        (fonts_dir / "SourceHanSansSC-Regular.otf").write_bytes(
            b"fake-source-han-sans-font-bytes"
        )
        return True

    monkeypatch.setattr(card_renderer, "_download_cjk_fonts", fake_download)
    monkeypatch.setattr(
        card_renderer,
        "_font_has_cjk",
        lambda p: Path(p).is_file() and Path(p).stat().st_size > 0,
    )
    monkeypatch.setattr(
        DynamicCardRenderer,
        "_render_sync",
        lambda self, card, raw_map: _tiny_png(),
    )

    renderer = DynamicCardRenderer(
        client=FakeImageClient(), width=800, data_dir=tmp_path / "pdata"
    )
    assert not renderer.fonts.available
    card = parse_dynamic(
        {
            "id_str": "7788",
            "type": "DYNAMIC_TYPE_WORD",
            "modules": {
                "module_author": {"name": "BA校委会", "mid": 1, "pub_ts": 1798200000},
                "module_dynamic": {"desc": {"text": "中文渲染测试文字 12345"}},
            },
        }
    )
    check_png(await renderer.render(card), 800)
    assert calls["download"] == 1
    # 第二次渲染命中本地缓存，不再重复下载
    check_png(await renderer.render(card), 800)
    assert calls["download"] == 1


def _tiny_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (800, 300), (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


async def test_emergency_image_fallback_when_main_layout_raises():
    if not DynamicCardRenderer(client=FakeImageClient()).fonts.available:
        import pytest

        pytest.skip("本机无系统 CJK 字体")
    card = parse_dynamic(
        {
            "id_str": "990011",
            "type": "DYNAMIC_TYPE_WORD",
            "modules": {
                "module_author": {"name": "测试UP", "mid": 1, "pub_ts": 1798200000},
                "module_dynamic": {"desc": {"text": "应急卡片测试文字"}},
            },
        }
    )
    renderer = DynamicCardRenderer(client=FakeImageClient(), width=800)

    def boom(*_args, **_kwargs):
        raise RuntimeError("主版式测试异常")

    import unittest.mock as mock

    with mock.patch.object(DynamicCardRenderer, "_render_sync", boom):
        data = await renderer.render(card)
    im = Image.open(io.BytesIO(data))
    assert im.format == "PNG" and im.width == 800 and im.height > 150


async def test_raqm_newline_never_reaches_getlength():
    """模拟 RAQM 引擎：getlength 遇到换行即抛异常，卡片仍须正常渲染。"""
    import unittest.mock as mock

    card = parse_dynamic(
        {
            "id_str": "991122",
            "type": "DYNAMIC_TYPE_DRAW",
            "modules": {
                "module_author": {"name": "BA校委会", "mid": 1, "pub_ts": 1798200000},
                "module_dynamic": {
                    "desc": {
                        "rich_text_nodes": [
                            {"text": "第一行", "type": "RICH_TEXT_NODE_TYPE_TEXT"},
                            {"text": "\r\n第二行\n\n第三行", "type": "RICH_TEXT_NODE_TYPE_TEXT"},
                        ]
                    }
                },
            },
        }
    )
    renderer = DynamicCardRenderer(client=FakeImageClient(), width=800)
    renderer.fonts.get(24)  # 先建立字体
    orig_getlength = type(renderer.fonts.get(24)).getlength

    def strict_getlength(self, text, *args, **kwargs):
        if "\n" in text or "\r" in text:
            raise RuntimeError("raqm_layout() failed.")
        return orig_getlength(self, text, *args, **kwargs)

    with mock.patch("PIL.ImageFont.FreeTypeFont.getlength", strict_getlength):
        data = await renderer.render(card)
    im = Image.open(io.BytesIO(data))
    assert im.format == "PNG" and im.width == 800 and im.height > 250
