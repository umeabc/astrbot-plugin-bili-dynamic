import io
import json
from pathlib import Path

from PIL import Image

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
    items = json.loads(FIXTURE.read_text(encoding="utf-8"))["items"]
    renderer = DynamicCardRenderer(client=FakeImageClient(), width=800)
    for it in items:
        card = parse_dynamic(it)
        data = await renderer.render(card)
        check_png(data, 800)


async def test_render_nine_grid_and_long_text():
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
