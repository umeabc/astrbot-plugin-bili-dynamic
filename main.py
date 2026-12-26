"""AstrBot 插件：B 站 UP 主动态定时轮询，渲染成图片固定推送到群聊/私聊。"""

from __future__ import annotations

import asyncio
import json
import os
import random
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star

try:
    from astrbot.api.star import StarTools
except ImportError:  # pragma: no cover
    StarTools = None  # type: ignore[assignment]

try:  # 作为包被 AstrBot 加载
    from .bili_client import BiliDynamicClient, extract_uid
    from .card_renderer import DynamicCardRenderer
    from .dynamic_parser import DynamicCard, is_pushable, parse_dynamic
except ImportError:  # 直接脚本加载 / 本地调试
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from bili_client import BiliDynamicClient, extract_uid  # type: ignore[no-redef]
    from card_renderer import DynamicCardRenderer  # type: ignore[no-redef]
    from dynamic_parser import (  # type: ignore[no-redef]
        DynamicCard,
        is_pushable,
        parse_dynamic,
    )

PLUGIN_NAME = "astrbot_plugin_bili_dynamic"
MAX_SEEN_PER_UID = 500
MAX_PAGES_PER_ROUND = 3

HELP_TEXT = """B站动态固定推送 — 指令说明
/bili_dynamic status            查看订阅 UID、推送目标与运行状态
/bili_dynamic bind              把当前群/私聊设为固定推送目标（管理员）
/bili_dynamic unbind            取消当前会话的固定推送（管理员）
/bili_dynamic test [UID]        立即拉取最新一条动态渲染成图发到当前会话（管理员）
/bili_dynamic check             立即执行一轮订阅检查（按去重规则，管理员）
/bili_dynamic help              显示本说明

提示：订阅 UID 列表在 AstrBot WebUI 插件配置 `uids` 中填写。首次轮询只建立基线（默认不补推历史动态），之后的新动态会自动渲染成卡片推送。"""


def _as_int(value: Any, default: int, minimum: int, maximum: int) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        n = default
    return max(minimum, min(maximum, n))


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        t = value.strip().lower()
        if t in {"1", "true", "yes", "on"}:
            return True
        if t in {"0", "false", "no", "off"}:
            return False
    return default


def _stop_event(event: Any) -> None:
    with suppress(Exception):
        event.stop_event()


def _event_umo(event: Any) -> str:
    umo = getattr(event, "unified_msg_origin", "") or ""
    if umo:
        return str(umo)
    return str(getattr(event, "session", "") or "")


def _valid_umo(umo: str) -> bool:
    parts = str(umo or "").split(":", 2)
    return len(parts) == 3 and all(parts)


class BiliDynamicPlugin(Star):
    def __init__(self, context: Context, config: Any = None) -> None:
        super().__init__(context)
        self.context = context
        self.config = config if config is not None else {}

        self._data_dir = self._resolve_data_dir()
        self._state_path = self._data_dir / "state.json"
        self._state: dict[str, Any] = self._load_state()

        self._client: BiliDynamicClient | None = None
        self._renderer: DynamicCardRenderer | None = None
        self._renderer_key: tuple[Any, ...] | None = None

        self._poll_task: asyncio.Task[None] | None = None
        self._font_warm_task: asyncio.Task[None] | None = None
        self._wake: asyncio.Event | None = None
        self._poll_lock: asyncio.Lock | None = None
        self._closed = False
        self._risk_multiplier = 1.0
        self._last_round_summary = "尚未执行轮询"
        self._last_round_ts = 0.0
        self._last_render_error = ""
        self._warned_bad_targets: set[str] = set()

    # ------------------------------------------------------------------
    # 基础工具与持久化
    # ------------------------------------------------------------------

    @staticmethod
    def _resolve_data_dir() -> Path:
        if StarTools is not None:
            try:
                d = Path(StarTools.get_data_dir(PLUGIN_NAME))
                d.mkdir(parents=True, exist_ok=True)
                return d
            except Exception:
                pass
        d = Path(__file__).resolve().parent / "data"
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _cfg(self, key: str, default: Any = None) -> Any:
        cfg = self.config
        if cfg is None:
            return default
        try:
            val = cfg.get(key, default)
        except Exception:
            val = getattr(cfg, key, default)
        return default if val is None else val

    def _load_state(self) -> dict[str, Any]:
        default = {"bound_targets": [], "uids": {}}
        try:
            if self._state_path.is_file():
                data = json.loads(self._state_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    default["bound_targets"] = [
                        str(x) for x in (data.get("bound_targets") or [])
                    ]
                    uids = data.get("uids")
                    if isinstance(uids, dict):
                        default["uids"] = uids
        except Exception as exc:
            logger.warning(f"[bili_dynamic] 读取状态文件失败，使用初始状态：{exc}")
        return default

    def _save_state(self) -> None:
        try:
            self._data_dir.mkdir(parents=True, exist_ok=True)
            tmp = self._state_path.with_suffix(".json.tmp")
            tmp.write_text(
                json.dumps(self._state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(tmp, self._state_path)
        except Exception as exc:
            logger.warning(f"[bili_dynamic] 保存状态文件失败：{exc}")

    def _uids(self) -> list[str]:
        raw = self._cfg("uids", [])
        if isinstance(raw, str):
            raw = [s for s in raw.replace(",", " ").split() if s]
        if not isinstance(raw, (list, tuple, set)):
            return []
        out: list[str] = []
        for item in raw:
            uid = extract_uid(item)
            if uid and uid not in out:
                out.append(uid)
        return out

    def _poll_interval(self) -> int:
        return _as_int(self._cfg("poll_interval_seconds", 120), 120, 30, 3600)

    def _include_forward(self) -> bool:
        return _as_bool(self._cfg("include_forward", True), True)

    def _max_push_per_round(self) -> int:
        return _as_int(self._cfg("max_push_per_round", 5), 5, 1, 30)

    def _admin_only(self) -> bool:
        return _as_bool(self._cfg("admin_only", True), True)

    def _append_link_text(self) -> bool:
        return _as_bool(self._cfg("append_link_text", True), True)

    def _effective_targets(self) -> list[str]:
        targets: list[str] = []
        cfg_targets = self._cfg("push_targets", []) or []
        if isinstance(cfg_targets, str):
            cfg_targets = [s for s in cfg_targets.split() if s]
        bound = self._state.get("bound_targets") or []
        for item in list(cfg_targets) + list(bound):
            s = str(item or "").strip()
            if not s or s in targets:
                continue
            if not _valid_umo(s):
                if s not in self._warned_bad_targets:
                    self._warned_bad_targets.add(s)
                    logger.warning(
                        f"[bili_dynamic] 推送目标格式不正确已跳过：{s}（应形如 aiocqhttp:GroupMessage:群号，推荐用 /bili_dynamic bind 自动绑定）"
                    )
                continue
            targets.append(s)
        return targets

    def _is_admin(self, event: AstrMessageEvent) -> bool:
        if not self._admin_only():
            return True
        try:
            return bool(event.is_admin())
        except Exception:
            return False

    async def _get_client(self) -> BiliDynamicClient:
        cookie = str(self._cfg("cookie", "") or "").strip()
        if self._client is not None and self._client.cookie != cookie:
            old, self._client = self._client, None
            with suppress(Exception):
                await old.close()
        if self._client is None:
            self._client = BiliDynamicClient(cookie=cookie, timeout=20.0, log=logger)
        return self._client

    def _get_renderer(self) -> DynamicCardRenderer:
        width = _as_int(self._cfg("card_width", 800), 800, 640, 1080)
        lines = _as_int(self._cfg("max_text_lines", 14), 14, 4, 40)
        font_path = str(self._cfg("font_path", "") or "").strip()
        key = (width, lines, font_path)
        if self._renderer is None or self._renderer_key != key:
            self._renderer = DynamicCardRenderer(
                client=self._client,
                width=width,
                max_text_lines=lines,
                font_path=font_path,
                data_dir=self._data_dir,
            )
            self._renderer_key = key
        return self._renderer

    # ------------------------------------------------------------------
    # 生命周期与轮询循环
    # ------------------------------------------------------------------

    async def initialize(self) -> None:
        self._closed = False
        self._wake = asyncio.Event()
        self._poll_lock = asyncio.Lock()
        await self._get_client()
        self._get_renderer()
        if self._poll_task is None or self._poll_task.done():
            self._poll_task = asyncio.create_task(
                self._poll_loop(), name=f"{PLUGIN_NAME}_poll"
            )
        if self._font_warm_task is None or self._font_warm_task.done():
            self._font_warm_task = asyncio.create_task(
                self._warmup_font(), name=f"{PLUGIN_NAME}_font_warmup"
            )
        logger.info(
            f"[bili_dynamic] 插件已启动，订阅 UID：{self._uids() or '（未配置）'}，"
            f"当前推送目标数：{len(self._effective_targets())}"
        )

    async def terminate(self) -> None:
        self._closed = True
        if self._wake is not None:
            self._wake.set()
        task = self._poll_task
        self._poll_task = None
        if task and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task
        ftask = self._font_warm_task
        self._font_warm_task = None
        if ftask and not ftask.done():
            ftask.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await ftask
        if self._client is not None:
            await self._client.close()
            self._client = None

    async def _warmup_font(self) -> None:
        try:
            if self._renderer is None:
                self._get_renderer()
            assert self._renderer is not None
            ok = await self._renderer.ensure_font()
            if ok:
                logger.info(
                    f"[bili_dynamic] 中文字体就绪：{self._renderer.font_description}"
                )
            else:
                logger.error(
                    "[bili_dynamic] 未找到中文字体且自动下载失败，请在 font_path 配置中文字体路径。"
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.error(f"[bili_dynamic] 字体初始化异常：{exc}")

    async def _sleep_interruptible(self, seconds: float) -> None:
        if self._wake is None or self._closed:
            return
        self._wake.clear()
        try:
            await asyncio.wait_for(self._wake.wait(), timeout=max(0.1, seconds))
        except asyncio.TimeoutError:
            pass

    async def _poll_loop(self) -> None:
        # 给 AstrBot 平台适配器留一点连接时间再开始首轮
        await self._sleep_interruptible(5.0)
        while not self._closed:
            interval = self._poll_interval()
            round_ok = True
            try:
                round_ok = await self._run_round()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(f"[bili_dynamic] 轮询出现异常：{exc}")

            if round_ok:
                self._risk_multiplier = 1.0
            else:
                self._risk_multiplier = min(6.0, self._risk_multiplier * 2.0)
                logger.warning(
                    f"[bili_dynamic] 本轮存在拉取失败/风控，自动退避倍率调整为 {self._risk_multiplier:.1f}x"
                )

            sleep_s = interval * self._risk_multiplier
            sleep_s = min(1800.0, sleep_s * random.uniform(0.92, 1.08))
            await self._sleep_interruptible(sleep_s)

    # ------------------------------------------------------------------
    # 拉取、去重与推送
    # ------------------------------------------------------------------

    async def _fetch_recent_cards(self, uid: str) -> list[DynamicCard]:
        client = await self._get_client()
        first = await client.fetch_user_dynamics(uid)
        raw_items: list[dict[str, Any]] = [
            it for it in (first.get("items") or []) if isinstance(it, dict)
        ]

        # 若本页最老的一条还没见过且接口提示还有更早分页，尝试多翻最多 2 页补齐
        st = (self._state.get("uids") or {}).get(uid) or {}
        initialized = bool(st.get("initialized"))
        seen = set(st.get("seen_ids") or [])

        data = first
        for _ in range(MAX_PAGES_PER_ROUND - 1):
            if not raw_items or not data.get("has_more"):
                break
            if not initialized or not seen:
                break
            oldest_id = str(raw_items[-1].get("id_str") or "")
            if oldest_id and oldest_id in seen:
                break
            next_offset = str(data.get("offset") or "")
            if not next_offset:
                break
            try:
                data = await client.fetch_user_dynamics(uid, offset=next_offset)
            except Exception as exc:
                logger.warning(f"[bili_dynamic] UID {uid} 翻页拉取失败，使用已拉取部分：{exc}")
                break
            page_items = [
                it for it in (data.get("items") or []) if isinstance(it, dict)
            ]
            if not page_items:
                break
            raw_items.extend(page_items)

        cards: list[DynamicCard] = []
        seen_dedup: set[str] = set()
        for item in raw_items:
            if item.get("visible") is False:
                continue
            cid = str(item.get("id_str") or "")
            if not cid or cid in seen_dedup:
                continue
            seen_dedup.add(cid)
            try:
                cards.append(parse_dynamic(item))
            except Exception as exc:
                logger.warning(f"[bili_dynamic] 解析动态 {cid} 失败：{exc}")
        cards.sort(key=lambda c: (c.pub_ts, int(c.id_str) if c.id_str.isdigit() else 0))
        return cards

    async def _run_round(self) -> bool:
        assert self._poll_lock is not None
        async with self._poll_lock:
            await self._get_client()
            self._get_renderer()
            uids = self._uids()
            targets = self._effective_targets()
            now = time.time()

            if not uids:
                self._last_round_ts = now
                self._last_round_summary = "未在配置 `uids` 中填写任何订阅 UID。"
                logger.info(f"[bili_dynamic] {self._last_round_summary}")
                return True

            total_pushed = 0
            errors: list[str] = []
            notes: list[str] = []
            all_ok = True

            for index, uid in enumerate(uids):
                if self._closed:
                    break
                if index > 0:
                    await asyncio.sleep(random.uniform(1.5, 3.5))
                uid_st = self._state.setdefault("uids", {}).setdefault(
                    uid,
                    {"initialized": False, "seen_ids": []},
                )
                try:
                    cards = await self._fetch_recent_cards(uid)
                    if not cards:
                        raise RuntimeError("未获取到动态列表，跳过基线更新")
                    if cards and cards[0].author_name:
                        uid_st["author_name"] = cards[-1].author_name

                    seen_list = list(uid_st.get("seen_ids") or [])
                    seen_set = set(seen_list)
                    all_fetched_ids = [c.id_str for c in cards if c.id_str]

                    if not uid_st.get("initialized"):
                        uid_st["initialized"] = True
                        uid_st["seen_ids"] = self._trim_seen(
                            seen_list + all_fetched_ids
                        )
                        uid_st["last_poll_ts"] = now
                        uid_st.pop("last_error", None)

                        if self._cfg("push_existing_on_start", False):
                            candidates = [
                                c
                                for c in cards
                                if is_pushable(c, self._include_forward())
                            ]
                            limit = self._max_push_per_round()
                            to_push = candidates[-limit:] if limit else []
                        else:
                            to_push = []
                        self._save_state()

                        msg = f"UID {uid} 首次基线已建立（当前页 {len(cards)} 条，补推 {len(to_push)} 条）"
                        notes.append(msg)
                        logger.info(f"[bili_dynamic] {msg}")
                    else:
                        fresh = [
                            c
                            for c in cards
                            if c.id_str and c.id_str not in seen_set
                        ]
                        pushable = [
                            c
                            for c in fresh
                            if is_pushable(c, self._include_forward())
                        ]
                        limit = self._max_push_per_round()
                        to_push = pushable[-limit:]
                        skipped = len(pushable) - len(to_push)
                        if skipped > 0:
                            logger.info(
                                f"[bili_dynamic] UID {uid} 有 {skipped} 条超出单轮上限的旧动态仅标记已读"
                            )
                        # 本轮拉到的全部 ID（含被过滤的转发/开播）都标记已读
                        uid_st["seen_ids"] = self._trim_seen(
                            seen_list + all_fetched_ids
                        )
                        uid_st["last_poll_ts"] = now
                        uid_st.pop("last_error", None)

                    pushed_for_uid = 0
                    for card in to_push:
                        if self._closed:
                            break
                        ok_cnt = await self._push_card(card, targets)
                        if ok_cnt > 0:
                            pushed_for_uid += 1
                            total_pushed += 1
                            uid_st["last_push_ts"] = time.time()
                            uid_st["push_count"] = int(
                                uid_st.get("push_count") or 0
                            ) + 1
                        await asyncio.sleep(2.0)
                    self._save_state()
                    if to_push and pushed_for_uid:
                        notes.append(
                            f"UID {uid}（{uid_st.get('author_name') or ''}）推送 {pushed_for_uid} 条"
                        )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    all_ok = False
                    err_text = str(exc) or type(exc).__name__
                    uid_st["last_error"] = err_text
                    uid_st["last_poll_ts"] = now
                    self._save_state()
                    errors.append(f"UID {uid} 失败：{err_text}")
                    logger.warning(f"[bili_dynamic] 轮询 UID {uid} 失败：{err_text}")

            self._last_round_ts = now
            summary = (
                f"本轮检查 {len(uids)} 个 UID，推送 {total_pushed} 条。"
                + (" " + "；".join(notes[:5]) if notes else "")
                + (" 异常：" + "；".join(errors[:3]) if errors else "")
            )
            if not targets and total_pushed == 0 and not notes:
                summary += "（注意：当前没有配置推送目标）"
            self._last_round_summary = summary
            logger.info(f"[bili_dynamic] {summary}")
            return all_ok

    @staticmethod
    def _trim_seen(ids: list[str]) -> list[str]:
        uniq = list(dict.fromkeys(x for x in ids if x))
        return uniq[-MAX_SEEN_PER_UID:]

    def _build_message_chain(
        self, card: DynamicCard, png_bytes: bytes, use_local_file: bool = False
    ) -> list[Any]:
        if use_local_file:
            path = self._save_render_file(png_bytes, card.id_str)
            img_comp = Image.fromFileSystem(str(path))
        else:
            img_comp = Image.fromBytes(png_bytes)
        chain: list[Any] = [img_comp]
        if self._append_link_text():
            chain.append(
                Plain(f"🔗 {card.author_name} 的动态：{card.url}")
            )
        return chain

    def _save_render_file(self, png_bytes: bytes, dynamic_id: str) -> Path:
        d = self._data_dir / "rendered"
        d.mkdir(parents=True, exist_ok=True)
        safe_id = "".join(ch for ch in str(dynamic_id) if ch.isalnum()) or "card"
        p = d / f"{safe_id}_{int(time.time() * 1000)}.png"
        p.write_bytes(png_bytes)
        try:
            files = sorted(
                d.glob("*.png"), key=lambda x: x.stat().st_mtime, reverse=True
            )
            for old in files[40:]:
                with suppress(OSError):
                    old.unlink()
        except OSError:
            pass
        return p

    def _is_qq_official_target(self, umo: str) -> bool:
        platform_id = str(umo or "").split(":", 1)[0]
        pm = getattr(self.context, "platform_manager", None)
        insts: list[Any] = []
        if pm is not None:
            insts = list(getattr(pm, "platform_insts", None) or [])
            if not insts:
                getter = getattr(pm, "get_insts", None)
                if callable(getter):
                    with suppress(Exception):
                        insts = list(getter())
        for p in insts:
            try:
                meta = p.meta()
                if str(meta.id) == platform_id:
                    return str(getattr(meta, "name", "") or "").startswith("qq_official")
            except Exception:
                continue
        return platform_id.startswith("qq_official")

    async def _render_card_bytes(self, card: DynamicCard) -> bytes:
        client = await self._get_client()
        renderer = self._get_renderer()
        renderer.client = client
        try:
            data = await renderer.render(card)
            self._last_render_error = ""
            return data
        except Exception as exc:
            self._last_render_error = f"{type(exc).__name__}: {exc}"
            logger.exception(
                f"[bili_dynamic] 卡片渲染失败（动态 {card.id_str}）：{exc}"
            )
            raise

    async def _push_card(self, card: DynamicCard, targets: list[str]) -> int:
        if not targets:
            logger.warning(
                f"[bili_dynamic] 动态 {card.id_str} 已就绪但没有可用推送目标，"
                "请在目标会话发送 /bili_dynamic bind 或在 push_targets 配置"
            )
            return 0

        png_bytes: bytes | None = None
        render_err = ""
        for attempt in range(2):
            try:
                png_bytes = await self._render_card_bytes(card)
                break
            except Exception as exc:
                render_err = str(exc) or type(exc).__name__
                if attempt == 0:
                    self._renderer = None
                    self._renderer_key = None
        if png_bytes is None:
            logger.error(
                f"[bili_dynamic] 动态 {card.id_str} 两次渲染图片均失败，附错误原因补发文字：{render_err}"
            )

        success = 0
        for t_index, umo in enumerate(targets):
            if t_index > 0:
                await asyncio.sleep(1.5)
            try:
                if png_bytes is not None:
                    use_local = self._is_qq_official_target(umo)
                    chain = MessageChain(
                        self._build_message_chain(card, png_bytes, use_local)
                    )
                    ok = await self.context.send_message(umo, chain)
                else:
                    short_err = render_err.replace("\n", " ")[:120]
                    text = (
                        f"⚠️ 动态卡片渲染失败（{short_err}），临时补发文字：\n"
                        f"{card.author_name}：{card.plain_summary(200)}\n{card.url}"
                    )
                    ok = await self.context.send_message(
                        umo, MessageChain([Plain(text)])
                    )
                if ok is False:
                    logger.warning(
                        f"[bili_dynamic] 主动推送未找到匹配平台，目标：{umo}"
                    )
                else:
                    success += 1
            except Exception as exc:
                logger.error(
                    f"[bili_dynamic] 推送到 {umo} 失败（动态 {card.id_str}）：{exc}"
                )
        return success

    # ------------------------------------------------------------------
    # 聊天指令
    # ------------------------------------------------------------------

    @filter.command("bili_dynamic")
    async def bili_dynamic(self, event: AstrMessageEvent):
        """B站动态固定推送：/bili_dynamic bind|unbind|status|test [UID]|check"""
        _stop_event(event)
        raw = str(event.get_message_str() or event.message_str or "").strip()
        parts = raw.split(maxsplit=1)
        rest = ""
        if parts and parts[0].lstrip("/!！／").lower() in (
            "bili_dynamic",
            "bili-dynamic",
        ):
            rest = parts[1] if len(parts) > 1 else ""
        else:
            rest = raw

        sub_parts = rest.split(maxsplit=1)
        sub = sub_parts[0].lower() if sub_parts and sub_parts[0] else "status"
        sub_arg = sub_parts[1].strip() if len(sub_parts) > 1 else ""

        if sub in ("help", "?"):
            yield event.plain_result(HELP_TEXT)
            return

        if sub in ("bind", "unbind"):
            if not self._is_admin(event):
                yield event.plain_result("此指令仅管理员可用。")
                return
            umo = _event_umo(event)
            bound: list[str] = self._state.setdefault("bound_targets", [])
            if sub == "bind":
                if not _valid_umo(umo):
                    yield event.plain_result(
                        f"无法识别当前会话标识（{umo}），请改用配置 push_targets。"
                    )
                    return
                if umo not in bound:
                    bound.append(umo)
                    self._save_state()
                targets = self._effective_targets()
                yield event.plain_result(
                    f"✅ 已把当前会话加入 B 站动态固定推送目标。\n"
                    f"会话标识：{umo}\n"
                    f"当前生效推送目标共 {len(targets)} 个；订阅 UID：{self._uids() or '尚未配置（请到插件配置填写 uids）'}。"
                )
            else:
                removed = umo in bound
                bound[:] = [x for x in bound if x != umo]
                self._save_state()
                still_cfg = umo in [str(x).strip() for x in (self._cfg("push_targets", []) or [])]
                msg = (
                    "✅ 已从固定推送目标中移除当前会话。"
                    if removed
                    else "当前会话不在指令绑定的推送目标中。"
                )
                if still_cfg:
                    msg += "\n注意：该会话仍存在于插件配置 push_targets 中，如需彻底移除请到 WebUI 删除。"
                yield event.plain_result(msg)
            return

        if sub in ("test",):
            if not self._is_admin(event):
                yield event.plain_result("此指令仅管理员可用。")
                return
            uid = extract_uid(sub_arg)
            if not uid:
                uids = self._uids()
                uid = uids[0] if uids else ""
            if not uid:
                yield event.plain_result(
                    "未指定测试 UID，且配置中还没有 uids。\n用法：/bili_dynamic test <UID>（例如 /bili_dynamic test 2）"
                )
                return
            yield event.plain_result(
                f"⏳ 正在拉取 UID {uid} 的最新动态并渲染成图片…"
            )
            try:
                client = await self._get_client()
                data = await client.fetch_user_dynamics(uid)
                raw_items = [
                    it
                    for it in (data.get("items") or [])
                    if isinstance(it, dict) and it.get("visible") is not False
                ]
                cards = [
                    parse_dynamic(it)
                    for it in raw_items
                    if str(it.get("type") or "") != "DYNAMIC_TYPE_NONE"
                ]
                cards = [
                    c
                    for c in cards
                    if is_pushable(c, self._include_forward())
                ]
                cards.sort(
                    key=lambda c: (c.pub_ts, int(c.id_str) if c.id_str.isdigit() else 0),
                    reverse=True,
                )
                if not cards:
                    yield event.plain_result(
                        f"UID {uid} 暂时没有可展示的动态（或被风控拦截），可稍后重试。"
                    )
                    return
                card = cards[0]
                png = await self._render_card_bytes(card)
                pmeta = getattr(event, "platform_meta", None)
                pname = str(
                    getattr(pmeta, "name", "") or getattr(pmeta, "type", "") or ""
                )
                use_local = pname.startswith("qq_official") or self._is_qq_official_target(
                    _event_umo(event)
                )
                yield event.chain_result(
                    self._build_message_chain(card, png, use_local)
                )
            except Exception as exc:
                logger.exception(f"[bili_dynamic] 测试推送 UID {uid} 失败：{exc}")
                yield event.plain_result(
                    f"测试拉取/渲染失败：{type(exc).__name__}: {exc}\n若是字体缺失可配置 font_path，或在日志搜索“卡片渲染失败”查看完整堆栈。"
                )
            return

        if sub == "check":
            if not self._is_admin(event):
                yield event.plain_result("此指令仅管理员可用。")
                return
            if self._poll_lock is None:
                yield event.plain_result("插件后台任务尚未初始化，请稍等几秒再试。")
                return
            if self._poll_lock.locked():
                yield event.plain_result("上一轮轮询正在进行中，请稍候再试。")
                return
            yield event.plain_result("⏳ 正在执行一轮订阅动态检查…")
            try:
                await self._run_round()
                yield event.plain_result(self._last_round_summary)
            except Exception as exc:
                logger.exception(f"[bili_dynamic] 手动检查失败：{exc}")
                yield event.plain_result(f"本轮检查执行失败：{exc}")
            return

        # status / list / 其它未识别子命令：返回状态
        uids = self._uids()
        uids_state = self._state.get("uids") or {}
        uid_lines: list[str] = []
        if uids:
            for u in uids[:20]:
                st = uids_state.get(u) or {}
                name = st.get("author_name") or ""
                label = f"{u}（{name}）" if name else u
                flag = "已建基线" if st.get("initialized") else "待初始化"
                if st.get("last_error"):
                    flag = f"上次异常：{str(st['last_error'])[:40]}"
                uid_lines.append(f"  - {label} [{flag}]")
        else:
            uid_lines.append("  （未配置，请在 WebUI 插件配置 uids 中填写）")

        targets = self._effective_targets()
        target_lines = [f"  - {t}" for t in targets[:10]] or ["  （无，请在目标会话发送 /bili_dynamic bind）"]
        last_ts = (
            time.strftime("%H:%M:%S", time.localtime(self._last_round_ts))
            if self._last_round_ts
            else "未执行"
        )
        status_text = (
            "📺 B站动态固定推送状态\n"
            f"轮询间隔：{self._poll_interval()} 秒（风控退避倍率 {self._risk_multiplier:.1f}x）\n"
            + (f"字体：{self._renderer.font_description}\n" if self._renderer else "")
            + (f"上次渲染错误：{self._last_render_error}\n" if self._last_render_error else "")
            +
            f"订阅 UP 数：{len(uids)}\n" + "\n".join(uid_lines) + "\n"
            f"推送目标数：{len(targets)}\n" + "\n".join(target_lines) + "\n"
            f"上次轮询：{last_ts}\n{self._last_round_summary}\n\n"
            + HELP_TEXT
        )
        yield event.plain_result(status_text)
