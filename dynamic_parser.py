"""B 站原始动态 JSON → 卡片中间模型。

字段翻译规则参考 Akokk0/bilibili-notify（MIT License）中
``apps/server/src/bilibili/dynamic/post-from-dynamic.ts`` 的类型映射，
改写为纯 Python 数据结构，仅服务于动态卡片渲染。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

CN_TZ = timezone(timedelta(hours=8))

LINK_NODE_TYPES = {
    "RICH_TEXT_NODE_TYPE_BV",
    "RICH_TEXT_NODE_TYPE_AV",
    "RICH_TEXT_NODE_TYPE_LOTTERY",
    "RICH_TEXT_NODE_TYPE_WEB",
    "RICH_TEXT_NODE_TYPE_CV",
    "RICH_TEXT_NODE_TYPE_TAOBAO",
    "RICH_TEXT_NODE_TYPE_GOODS",
    "RICH_TEXT_NODE_TYPE_VOTE",
    "RICH_TEXT_NODE_TYPE_OGV_SEASON",
    "RICH_TEXT_NODE_TYPE_OGV_EP",
}

DEFAULT_VIP_COLOR = "#FB7299"
LINK_COLOR = "#5087EC"
TOPIC_COLOR = "#FB7299"


@dataclass(frozen=True)
class TextSegment:
    text: str
    kind: str = "text"  # text | mention | topic | link | emoji
    color: str = "#18191C"
    emoji_url: str = ""
    jump_url: str = ""


@dataclass(frozen=True)
class ImageItem:
    url: str
    width: int = 0
    height: int = 0
    is_gif: bool = False


@dataclass(frozen=True)
class VideoBlock:
    title: str = ""
    description: str = ""
    cover: str = ""
    duration: str = ""
    play: str = ""
    danmaku: str = ""
    bvid: str = ""
    jump_url: str = ""


@dataclass(frozen=True)
class AttachmentBlock:
    eyebrow: str = ""
    title: str = ""
    lines: tuple[str, ...] = ()
    cover: str = ""


@dataclass
class DynamicCard:
    id_str: str
    type: str
    author_name: str = ""
    author_face: str = ""
    mid: str = ""
    is_vip: bool = False
    vip_color: str = DEFAULT_VIP_COLOR
    pub_ts: int = 0
    action_label: str = "发布了动态"
    title: str = ""
    segments: list[TextSegment] = field(default_factory=list)
    images: list[ImageItem] = field(default_factory=list)
    video: VideoBlock | None = None
    attachment: AttachmentBlock | None = None
    repost: DynamicCard | None = None
    notice: str = ""
    stats: tuple[str, str, str] | None = None
    url: str = ""

    @property
    def body_text(self) -> str:
        return "".join(seg.text for seg in self.segments)

    def plain_summary(self, limit: int = 120) -> str:
        text = re.sub(r"\s+", " ", self.body_text).strip()
        if not text and self.title:
            text = self.title
        if not text and self.video:
            text = self.video.title
        if len(text) > limit:
            return text[: limit - 1] + "…"
        return text


def to_https(url: Any) -> str:
    s = str(url or "").strip()
    if not s:
        return ""
    if s.startswith("//"):
        return "https:" + s
    if s.startswith("http://"):
        return "https://" + s[len("http://") :]
    if s.startswith("https://"):
        return s
    return ""


def format_count(value: Any) -> str:
    if value is None:
        return "0"
    if isinstance(value, str):
        return value if value else "0"
    try:
        n = int(value)
    except (TypeError, ValueError):
        return str(value)
    if n >= 10000:
        return f"{n / 10000:.1f}".rstrip("0").rstrip(".") + "万"
    return str(n)


def format_pub_time(ts: int | float | str | None) -> str:
    try:
        seconds = int(float(ts or 0))
    except (TypeError, ValueError):
        seconds = 0
    if seconds <= 0:
        return "刚刚"
    dt = datetime.fromtimestamp(seconds, tz=CN_TZ)
    return dt.strftime("%Y-%m-%d %H:%M")


def is_gif_pic(pic: dict[str, Any], url: str) -> bool:
    if pic.get("live_url"):
        return True
    path = url.split("?", 1)[0].split("@", 1)[0]
    return path.lower().endswith(".gif")


def _parse_count_int(value: Any) -> int:
    try:
        if isinstance(value, str):
            v = value.strip()
            if v.endswith("万"):
                return int(float(v[:-1]) * 10000)
            return int(float(v))
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _pub_ts(raw: Any) -> int:
    try:
        v = int(float(raw))
        return max(0, v)
    except (TypeError, ValueError):
        return 0


def _segment_from_node(node: dict[str, Any]) -> TextSegment | None:
    text = str(node.get("text") or node.get("orig_text") or "").replace(
        "\r\n", "\n"
    ).replace("\r", "\n")
    if not text:
        return None
    ntype = str(node.get("type") or "")
    emoji = node.get("emoji") if isinstance(node.get("emoji"), dict) else None
    emoji_url = to_https(emoji.get("icon_url")) if emoji else ""
    jump_url = to_https(node.get("jump_url"))

    if emoji_url or ntype == "RICH_TEXT_NODE_TYPE_EMOJI":
        return TextSegment(text, kind="emoji", emoji_url=emoji_url)
    if ntype == "RICH_TEXT_NODE_TYPE_AT":
        return TextSegment(text, kind="mention", color=LINK_COLOR, jump_url=jump_url)
    if ntype == "RICH_TEXT_NODE_TYPE_TOPIC":
        return TextSegment(text, kind="topic", color=TOPIC_COLOR, jump_url=jump_url)
    if ntype in LINK_NODE_TYPES:
        return TextSegment(text, kind="link", color=LINK_COLOR, jump_url=jump_url)
    return TextSegment(text)


def _merge_segments(segments: list[TextSegment]) -> list[TextSegment]:
    merged: list[TextSegment] = []
    for seg in segments:
        if not seg.text:
            continue
        if merged:
            prev = merged[-1]
            if (
                prev.kind != seg.kind
                and prev.kind != "emoji"
                and seg.kind != "emoji"
                and prev.text[-1] not in (" ", "\n", "\t")
                and seg.text[0] not in (" ", "\n", "\t")
            ):
                merged.append(TextSegment(" "))
        if (
            merged
            and seg.kind == "text"
            and merged[-1].kind == "text"
            and merged[-1].color == seg.color
        ):
            merged[-1] = TextSegment(
                merged[-1].text + seg.text, color=seg.color
            )
        else:
            merged.append(seg)
    return merged


def _nodes_or_text(container: Any) -> list[TextSegment]:
    if not isinstance(container, dict):
        return []
    nodes = container.get("rich_text_nodes")
    if isinstance(nodes, list) and nodes:
        segs = [
            s
            for s in (
                _segment_from_node(n) for n in nodes if isinstance(n, dict)
            )
            if s is not None
        ]
        return _merge_segments(segs)
    text = container.get("text")
    if text:
        return [TextSegment(str(text).replace("\r\n", "\n").replace("\r", "\n"))]
    return []


def body_segments(mod: dict[str, Any]) -> list[TextSegment]:
    major = mod.get("major") or {}
    opus = major.get("opus") or {}
    desc_segs = _nodes_or_text(mod.get("desc"))
    summary_segs = _nodes_or_text(opus.get("summary"))

    if desc_segs and summary_segs:
        desc_text = "".join(s.text for s in desc_segs).strip()
        sum_text = "".join(s.text for s in summary_segs).strip()
        if desc_text and desc_text != sum_text:
            return _merge_segments(desc_segs + [TextSegment("\n")] + summary_segs)
    return desc_segs or summary_segs


def opus_images(mod: dict[str, Any]) -> list[ImageItem]:
    major = mod.get("major") or {}
    items: list[dict[str, Any]] = []
    draw = major.get("draw") or {}
    for d in draw.get("items") or []:
        if isinstance(d, dict) and (d.get("src") or d.get("url")):
            items.append({**d, "url": d.get("src") or d.get("url")})
    opus = major.get("opus") or {}
    for p in opus.get("pics") or []:
        if isinstance(p, dict) and p.get("url"):
            items.append(p)

    result: list[ImageItem] = []
    for p in items:
        url = to_https(p.get("url"))
        if not url:
            continue
        result.append(
            ImageItem(
                url=url,
                width=_parse_count_int(p.get("width")),
                height=_parse_count_int(p.get("height")),
                is_gif=is_gif_pic(p, url),
            )
        )
    return result


def _video_from_archive(archive: dict[str, Any]) -> VideoBlock:
    stat = archive.get("stat") or {}
    bvid = str(archive.get("bvid") or "")
    jump = str(archive.get("jump_url") or "").strip()
    if jump.startswith("//"):
        jump = "https:" + jump
    elif jump and not jump.startswith("http"):
        jump = "https://" + jump.lstrip("/")
    if not jump and bvid:
        jump = f"https://www.bilibili.com/video/{bvid}"
    return VideoBlock(
        title=str(archive.get("title") or ""),
        description=str(archive.get("desc") or ""),
        cover=to_https(archive.get("cover")),
        duration=str(archive.get("duration_text") or ""),
        play=str(stat.get("play") or ""),
        danmaku=str(stat.get("danmaku") or ""),
        bvid=bvid,
        jump_url=jump,
    )


def _video_from_block(
    data: dict[str, Any], *, duration_key: str = "duration_text"
) -> VideoBlock:
    stat = data.get("stat") or {}
    play = str(stat.get("play") or "")
    danmaku = str(stat.get("danmaku") or "")
    stats_line = f"{play}观看 {danmaku}弹幕" if play and danmaku else ""
    return VideoBlock(
        title=str(data.get("title") or ""),
        description=str(data.get("desc") or ""),
        cover=to_https(data.get("cover")),
        duration=str(data.get(duration_key) or ""),
        play=play,
        danmaku=danmaku,
        jump_url=to_https(data.get("jump_url")),
    )


def _attachment_from_additional(additional: Any) -> AttachmentBlock | None:
    if not isinstance(additional, dict):
        return None
    atype = additional.get("type")
    if atype == "ADDITIONAL_TYPE_RESERVE":
        r = additional.get("reserve") or {}
        lines = tuple(
            str(d["text"])
            for k in ("desc1", "desc2", "desc3")
            if isinstance((d := r.get(k)), dict) and d.get("text")
        )
        return AttachmentBlock(title=str(r.get("title") or ""), lines=lines)
    if atype == "ADDITIONAL_TYPE_COMMON":
        c = additional.get("common") or {}
        lines = tuple(
            str(c[k]) for k in ("desc1", "desc2") if c.get(k)
        )
        return AttachmentBlock(
            eyebrow=str(c.get("head_text") or ""),
            title=str(c.get("title") or ""),
            lines=lines,
            cover=to_https(c.get("cover")),
        )
    if atype == "ADDITIONAL_TYPE_UGC":
        u = additional.get("ugc") or {}
        if not u:
            return None
        return AttachmentBlock(
            title=str(u.get("title") or ""),
            lines=(str(u["desc_second"]),) if u.get("desc_second") else (),
            cover=to_https(u.get("cover")),
        )
    if atype == "ADDITIONAL_TYPE_GOODS":
        g = additional.get("goods") or {}
        items = [i for i in (g.get("items") or []) if isinstance(i, dict)]
        lines = tuple(
            f"{i.get('name') or ''}  ¥{i.get('price')}" for i in items[:4]
        )
        return AttachmentBlock(
            eyebrow=str(g.get("head_text") or "商品"),
            title=str(items[0].get("name") or "") if items else "",
            lines=lines,
            cover=to_https(items[0].get("cover")) if items else "",
        )
    return None


def _is_charge_locked(item: dict[str, Any], mod: dict[str, Any]) -> bool:
    basic = item.get("basic") or {}
    if not basic.get("is_only_fans"):
        return False
    if item.get("type") == "DYNAMIC_TYPE_FORWARD":
        orig = item.get("orig") if isinstance(item.get("orig"), dict) else {}
        orig_mods = orig.get("modules") or {}
        if orig_mods:
            return False
    return not mod.get("major") and not (
        isinstance(mod.get("desc"), dict) and mod["desc"].get("text")
    )


def parse_dynamic(item: dict[str, Any], is_repost: bool = False) -> DynamicCard:
    """把一条 B 站动态 JSON 翻译为卡片模型（缺字段时尽量宽容降级）。"""
    if not isinstance(item, dict):
        return DynamicCard(id_str="", type="UNKNOWN", notice="原动态已删除或不可见")

    modules = item.get("modules") or {}
    dtype = str(item.get("type") or "DYNAMIC_TYPE_NONE")
    did = str(item.get("id_str") or "")
    card = DynamicCard(
        id_str=did,
        type=dtype,
        url=f"https://t.bilibili.com/{did}" if did else "https://www.bilibili.com",
    )

    if not modules:
        card.notice = "原动态已删除或不可见"
        return card

    author = modules.get("module_author") or {}
    mod = modules.get("module_dynamic") or {}
    stat = modules.get("module_stat") or {}
    major = mod.get("major") or {}

    card.author_name = str(author.get("name") or "")
    card.author_face = to_https(author.get("face"))
    card.mid = str(author.get("mid") or "")
    vip = author.get("vip") or {}
    card.is_vip = bool(vip.get("type"))
    vcolor = vip.get("nickname_color")
    card.vip_color = (
        str(vcolor)
        if vcolor and str(vcolor).startswith("#") and str(vcolor).upper() != "#FFFFFF"
        else DEFAULT_VIP_COLOR
    )
    card.pub_ts = _pub_ts(author.get("pub_ts"))

    if not is_repost and stat:
        card.stats = (
            format_count((stat.get("forward") or {}).get("count")),
            format_count((stat.get("comment") or {}).get("count")),
            format_count((stat.get("like") or {}).get("count")),
        )

    if _is_charge_locked(item, mod):
        badge = author.get("icon_badge") or {}
        card.notice = str(badge.get("text") or "充电专属动态") + " · 开通充电后可查看"
        return card

    segs = body_segments(mod)
    opus_title = str((major.get("opus") or {}).get("title") or "")

    def notice(text: str) -> DynamicCard:
        card.notice = text
        card.segments = segs
        card.attachment = None
        return card

    if dtype in ("DYNAMIC_TYPE_WORD", "DYNAMIC_TYPE_DRAW"):
        card.action_label = "发布了图文" if dtype == "DYNAMIC_TYPE_DRAW" else "发布了动态"
        card.segments = segs
        body_plain = card.body_text.strip()
        if opus_title and not body_plain.startswith(opus_title):
            card.title = opus_title
        card.images = opus_images(mod)
        card.attachment = _attachment_from_additional(mod.get("additional"))
        return card

    if dtype == "DYNAMIC_TYPE_FORWARD":
        card.action_label = "转发了动态"
        card.segments = segs
        card.images = opus_images(mod)
        card.attachment = _attachment_from_additional(mod.get("additional"))
        if isinstance(item.get("orig"), dict):
            card.repost = parse_dynamic(item["orig"], is_repost=True)
        else:
            card.notice = "原动态已删除或不可见"
        return card

    if dtype == "DYNAMIC_TYPE_AV":
        card.action_label = "投稿了视频"
        archive = major.get("archive")
        if archive:
            if (archive.get("badge") or {}).get("text") != "投稿视频":
                card.action_label = "分享了视频"
            card.video = _video_from_archive(archive)
        card.segments = segs
        if not card.video and not segs:
            return notice(f"{card.author_name} 分享了一条视频动态")
        return card

    if dtype == "DYNAMIC_TYPE_ARTICLE":
        card.action_label = "投稿了专栏"
        card.title = opus_title
        card.segments = segs
        card.images = opus_images(mod)
        return card

    if dtype == "DYNAMIC_TYPE_PGC":
        card.action_label = "分享了剧集"
        pgc = major.get("pgc")
        card.segments = segs
        if pgc:
            card.video = _video_from_block(pgc)
            return card
        return notice(f"{card.author_name} 分享了一部剧集（内容暂无法展示）")

    if dtype == "DYNAMIC_TYPE_COURSES_SEASON":
        card.action_label = "分享了课程"
        courses = major.get("courses")
        card.segments = segs
        if courses:
            vb = _video_from_block(courses)
            sub = str(courses.get("desc") or "")
            card.video = VideoBlock(
                title=vb.title,
                description=sub,
                cover=vb.cover,
                jump_url=vb.jump_url,
            )
            return card
        return notice(f"{card.author_name} 分享了一门课程（内容暂无法展示）")

    if dtype == "DYNAMIC_TYPE_UGC_SEASON":
        card.action_label = "分享了合集"
        season = major.get("ugc_season")
        card.segments = segs
        if season:
            card.video = _video_from_block(season)
            return card
        return notice(f"{card.author_name} 分享了一个合集（内容暂无法展示）")

    if dtype == "DYNAMIC_TYPE_LIVE":
        card.action_label = "分享了直播间"
        live = (major.get("live") or {}) if isinstance(major.get("live"), dict) else {}
        card.segments = segs
        cover = to_https(live.get("cover"))
        title = str(live.get("title") or "")
        if cover or title:
            card.video = VideoBlock(
                title=title or "直播间",
                cover=cover,
                duration=str(live.get("online") or ""),
            )
            return card
        return notice(f"{card.author_name} 分享了直播间")

    if dtype == "DYNAMIC_TYPE_LIVE_RCMD":
        card.action_label = "开播提醒"
        return notice("直播开播提醒（本插件仅推送日常动态）")

    if dtype == "DYNAMIC_TYPE_NONE":
        card.action_label = "动态不可见"
        return notice("动态不可见或已删除")

    labels = {
        "DYNAMIC_TYPE_MUSIC": "分享了音乐",
        "DYNAMIC_TYPE_MEDIALIST": "分享了收藏夹",
        "DYNAMIC_TYPE_COMMON_SQUARE": "分享了一条动态",
    }
    card.action_label = labels.get(dtype, "发布了动态")
    card.segments = segs
    card.images = opus_images(mod)
    card.attachment = card.attachment or _attachment_from_additional(
        mod.get("additional")
    )
    if not card.segments and not card.images and not card.attachment:
        return notice(f"{card.author_name} 分享了一条动态（类型暂不支持完整展示）")
    return card


def is_pushable(card: DynamicCard, include_forward: bool = True) -> bool:
    """是否应作为新动态推送（过滤直播伪动态与删除态）。"""
    if card.type in ("DYNAMIC_TYPE_LIVE_RCMD", "DYNAMIC_TYPE_NONE"):
        return False
    if not include_forward and card.type == "DYNAMIC_TYPE_FORWARD":
        return False
    return True


def collect_image_urls(card: DynamicCard) -> list[str]:
    urls: list[str] = []
    if card.author_face:
        urls.append(card.author_face)
    for img in card.images:
        urls.append(img.url)
    if card.video and card.video.cover:
        urls.append(card.video.cover)
    if card.attachment and card.attachment.cover:
        urls.append(card.attachment.cover)
    for seg in card.segments:
        if seg.emoji_url:
            urls.append(seg.emoji_url)
    if card.repost:
        for u in collect_image_urls(card.repost):
            if u not in urls:
                urls.append(u)
    seen: set[str] = set()
    out: list[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            out.append(u)
    return out
