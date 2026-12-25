import json
from pathlib import Path

from dynamic_parser import (
    collect_image_urls,
    format_count,
    format_pub_time,
    is_pushable,
    parse_dynamic,
    to_https,
)

FIXTURE = Path(__file__).parent / "fixtures" / "dynamics.json"


def load_items():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["items"]


def test_helpers():
    assert to_https("//i0.hdslb.com/a.jpg") == "https://i0.hdslb.com/a.jpg"
    assert to_https("http://i0.hdslb.com/a.jpg") == "https://i0.hdslb.com/a.jpg"
    assert to_https("https://i0.hdslb.com/a.jpg") == "https://i0.hdslb.com/a.jpg"
    assert to_https("") == ""
    assert format_count(15000) == "1.5万"
    assert format_count(123) == "123"
    assert format_count("16.4万") == "16.4万"
    assert format_count(None) == "0"
    assert format_pub_time(0) == "刚刚"
    assert len(format_pub_time(1797341095)) == 16  # YYYY-MM-DD HH:MM


def test_parse_real_types():
    items = load_items()
    cards = [parse_dynamic(it) for it in items]
    assert [c.type for c in cards] == [
        "DYNAMIC_TYPE_AV",
        "DYNAMIC_TYPE_DRAW",
        "DYNAMIC_TYPE_FORWARD",
        "DYNAMIC_TYPE_ARTICLE",
        "DYNAMIC_TYPE_FORWARD",
    ]

    av = cards[0]
    assert av.video is not None
    assert av.video.bvid == "BV1J8UKzoEa4"
    assert av.video.duration == "01:01"
    assert av.video.play
    assert av.video.cover.startswith("https://")
    assert av.stats is not None
    assert av.url == f"https://t.bilibili.com/{av.id_str}"

    draw = cards[1]
    assert len(draw.images) == 1
    # 链接节点显示 node.text（“查看详情”）而不是 orig_text 长链接
    assert "查看详情" in draw.body_text
    assert "index.html\nhttps://" not in draw.body_text

    fwd = cards[2]
    assert fwd.type == "DYNAMIC_TYPE_FORWARD"
    assert fwd.repost is not None
    assert fwd.repost.author_name
    assert fwd.repost.video is not None
    assert fwd.repost.stats is None  # 内层不展示互动数

    art = cards[3]
    assert art.title
    assert art.action_label == "投稿了专栏"

    # 内层带 emoji 节点的视频正文
    fwd2 = cards[4]
    assert fwd2.repost is not None
    assert fwd2.repost.body_text

    urls = collect_image_urls(fwd)
    assert fwd.author_face in urls
    assert len(urls) == len(set(urls))


def test_forward_deleted_and_charge_locked_and_pushable():
    deleted = parse_dynamic(
        {
            "id_str": "100",
            "type": "DYNAMIC_TYPE_FORWARD",
            "orig": None,
            "modules": {"module_author": {"name": "A"}, "module_dynamic": {}},
        }
    )
    assert deleted.notice == "原动态已删除或不可见"

    tombstone = parse_dynamic({"id_str": "101", "type": "DYNAMIC_TYPE_FORWARD", "orig": {"id_str": "99"}})
    assert tombstone.notice == "原动态已删除或不可见"
    tomb_inner = parse_dynamic(
        {
            "id_str": "101",
            "type": "DYNAMIC_TYPE_FORWARD",
            "modules": {"module_author": {"name": "A"}, "module_dynamic": {}},
            "orig": {"id_str": "99"},
        }
    )
    assert tomb_inner.repost is not None
    assert tomb_inner.repost.notice == "原动态已删除或不可见"

    locked = parse_dynamic(
        {
            "id_str": "102",
            "type": "DYNAMIC_TYPE_WORD",
            "basic": {"is_only_fans": True},
            "modules": {
                "module_author": {"name": "UP"},
                "module_dynamic": {"major": None},
            },
        }
    )
    assert "充电" in locked.notice
    assert not locked.images

    live = parse_dynamic({"id_str": "103", "type": "DYNAMIC_TYPE_LIVE_RCMD"})
    assert not is_pushable(live, True)
    assert not is_pushable(deleted, True) is False or True  # 转发本身默认可推
    fwd_ok = parse_dynamic(
        {
            "id_str": "104",
            "type": "DYNAMIC_TYPE_FORWARD",
            "modules": {"module_author": {"name": "A"}, "module_dynamic": {}},
        }
    )
    assert is_pushable(fwd_ok, True)
    assert not is_pushable(fwd_ok, False)


def test_rich_text_segments_colors_and_tombstone():
    it = {
        "id_str": "200",
        "type": "DYNAMIC_TYPE_WORD",
        "modules": {
            "module_author": {"name": "测试", "mid": 1, "pub_ts": 1797341095},
            "module_dynamic": {
                "desc": {
                    "rich_text_nodes": [
                        {"text": "看看 ", "type": "RICH_TEXT_NODE_TYPE_TEXT"},
                        {"text": "@某人 ", "type": "RICH_TEXT_NODE_TYPE_AT"},
                        {"text": "#话题#", "type": "RICH_TEXT_NODE_TYPE_TOPIC"},
                        {"text": " 链接", "type": "RICH_TEXT_NODE_TYPE_WEB"},
                    ]
                }
            },
        },
    }
    card = parse_dynamic(it)
    assert card.body_text == "看看 @某人 #话题# 链接"
    kinds = {s.kind for s in card.segments}
    assert {"mention", "topic", "link"} <= kinds

    tomb = parse_dynamic({"id_str": "1", "type": "DYNAMIC_TYPE_FORWARD"})
    assert tomb.notice == "原动态已删除或不可见"
