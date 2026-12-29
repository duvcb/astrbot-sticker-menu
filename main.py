"""AstrBot plugin: 表情包菜单 (sticker menu).

The sticker menu (use zone only) is appended to ``req.system_prompt`` at the
very end of the request-hook chain.  The use zone changes only when a human
publishes or withdraws stickers in the panel, so the appended block is stable
for days and does not invalidate the provider's prompt cache.  The model may
call ``send_sticker(id)`` at most once per turn to have the plugin deliver that
sticker via the *current* message event (so QQ and Douyin both route
correctly).  New images land in a draft zone and are captioned by the
configured vision model (defaults to the main chat model); only items a human
moves to the use zone are ever shown to the bot.

Panel: WebUI -> 扩展功能 -> 表情包菜单.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, filter
from astrbot.api.message_components import Image
from astrbot.api.star import Context, Star
from astrbot.api.web import PluginUploadFile, error_response, json_response, request

from .storage import (
    ALLOWED_EXT,
    DEFAULT_CAPTION_LIMIT,
    HARD_CAPTION_LIMIT,
    MAX_DRAFT_ITEMS,
    MAX_USE_ITEMS,
    ZONE_DRAFT,
    ZONE_USE,
    StickerStore,
)
from .vision import CaptionService

PLUGIN_NAME = "astrbot_plugin_sticker_menu"
PLUGIN_ROOT = Path(__file__).resolve().parent
API_PREFIX = f"/{PLUGIN_NAME}"

_MENU_HEAD = "[表情包菜单]"
_MENU_RULE = (
    "下面这些表情包你可以自己决定要不要发。想配图就调用 send_sticker(编号)，"
    "一轮最多一张；编号必须来自下面的清单；觉得不合适就不发，只正常说话即可。"
)
# End marker lets the hook stay idempotent even if another plugin also
# appended something to system_prompt before us.
_MENU_END = "[表情菜单结束]"


def _cfg_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("0", "false", "no", "off", "关", "关闭")


def _cfg_int(value: Any, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


class StickerMenu(Star):
    def __init__(self, context: Context, config: dict | None = None) -> None:
        super().__init__(context)
        self.config: dict = dict(config or {})
        data_dir = Path(self._resolve_data_dir())
        self.store = StickerStore(data_dir)
        self.caption_service = CaptionService(
            self.store,
            self._caption_provider,
            max_chars=self._caption_limit(),
            max_side=768,
            concurrency=1,
            on_change=lambda: None,
        )
        self._register_web_apis()

    # ------------------------------------------------------------- wiring
    def _resolve_data_dir(self) -> Path:
        """AstrBot's plugin data root: data/plugin_data/<plugin_name>."""
        try:
            from astrbot.api.util import get_astrbot_plugin_data_path

            return Path(get_astrbot_plugin_data_path()) / PLUGIN_NAME
        except Exception as exc:  # noqa: BLE001
            logger.warning("[sticker_menu] 取插件数据目录失败，退回本地目录: %s", exc)
            return PLUGIN_ROOT.parent / "plugin_data" / PLUGIN_NAME

    async def initialize(self) -> None:
        await super().initialize()
        await self.caption_service.start()
        self.caption_service.wake()
        logger.info(
            "[sticker_menu] 已加载：使用区 %d 张 / 备选区 %d 张",
            self.store.stats()["use"],
            self.store.stats()["draft"],
        )

    async def terminate(self) -> None:
        await self.caption_service.stop()
        await super().terminate()

    # ------------------------------------------------------------ helpers
    def _enabled(self) -> bool:
        return _cfg_bool(self.config.get("enabled"), True)

    def _allow_steal(self) -> bool:
        return _cfg_bool(self.config.get("allow_steal"), True)

    def _one_per_turn(self) -> bool:
        return _cfg_bool(self.config.get("max_one_per_turn"), True)

    def _caption_limit(self) -> int:
        v = _cfg_int(self.config.get("caption_max_chars"), DEFAULT_CAPTION_LIMIT)
        return max(1, min(HARD_CAPTION_LIMIT, v))

    def _caption_provider_id(self) -> str:
        return str(self.config.get("caption_provider_id") or "").strip()

    def _main_provider(self):
        """The main chat model (same provider the conversation itself uses)."""
        try:
            prov = self.context.get_using_provider(umo=None)
            if prov is not None:
                return prov
        except Exception as exc:  # noqa: BLE001
            logger.debug("[sticker_menu] 取主模型失败: %s", exc)
        try:
            provs = self.context.get_all_providers() or []
            if provs:
                return provs[0]
        except Exception:
            pass
        return None

    async def _caption_provider(self):
        """Vision model for captions: configured provider, else the main model."""
        provider_id = self._caption_provider_id()
        if provider_id:
            try:
                prov = await self.context.provider_manager.get_provider_by_id(
                    provider_id
                )
                if prov is not None:
                    return prov
                logger.warning(
                    "[sticker_menu] 配置的识别模型 %s 不存在或未启用，回退主模型",
                    provider_id,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "[sticker_menu] 取配置的识别模型 %s 失败，回退主模型: %s",
                    provider_id,
                    exc,
                )
        return self._main_provider()

    def _menu_text(self) -> str:
        items = [it for it in self.store.use_items() if it.get("caption")]
        if not items:
            return ""
        lines = [f"{_MENU_HEAD} {_MENU_RULE}"]
        for it in items:
            lines.append(f"{it['id']}. {it['caption']}")
        lines.append(_MENU_END)
        return "\n".join(lines)

    # ------------------------------------------------------ request hooks
    @filter.on_llm_request(priority=-90000)
    async def inject_sticker_menu(self, event: AstrMessageEvent, req) -> None:
        """Append the use-zone sticker menu to the system prompt.

        The menu is built only from the use zone, which a human edits in the
        panel; it is therefore stable across turns and cache-friendly.  A
        start and an end marker make the append idempotent and keep the block
        recognisable inside the system prompt.
        """
        if not self._enabled():
            return
        try:
            text = self._menu_text()
            if not text:
                return
            current = str(getattr(req, "system_prompt", "") or "")
            # Idempotent: never append the same menu twice in one request.
            if _MENU_HEAD in current:
                return
            req.system_prompt = f"{current}\n\n{text}" if current.strip() else text
            event.set_extra("_sticker_menu_injected", True)
        except Exception as exc:  # noqa: BLE001 - a menu failure must not break chat
            logger.warning("[sticker_menu] 注入菜单失败: %s", exc)

    # ---------------------------------------------------------- LLM tools
    @filter.llm_tool(name="send_sticker")
    async def send_sticker(self, event: AstrMessageEvent, sticker_id: int):
        """发送清单里指定编号的表情包。仅当你想配一张表情时调用；一轮最多一张，不合适就不调用。

        Args:
            sticker_id(number): 表情包编号，必须来自本轮 [表情包菜单] 清单里的数字。
        """
        if not self._enabled():
            return "表情包功能当前已关闭。"
        try:
            item_id = int(sticker_id)
        except (TypeError, ValueError):
            return "编号无效：请传清单里的数字编号。"
        if self._one_per_turn() and event.get_extra("_sticker_menu_sent_id"):
            return "本轮已经发过一张表情包了，不要再发；正常用文字回复即可。"
        # Only items in the use zone (and enabled, with a caption) are eligible.
        item = self.store.get(item_id)
        if not item or item.get("zone") != ZONE_USE or not item.get("enabled", True):
            return "没有这个编号可用：请只使用清单里的编号；不要凭记忆编造。"
        if not item.get("caption"):
            return "这个编号还没有概要，不能发送。"
        path = self.store.path_for(item)
        if not path.is_file():
            return "这张表情包的文件丢失了，换一张或只用文字回复。"
        try:
            from astrbot.api.event import MessageChain

            chain = MessageChain([Image.fromFileSystem(str(path))])
            sent = await self._deliver(event, chain)
        except Exception as exc:  # noqa: BLE001
            logger.warning("[sticker_menu] 发送失败 id=%s: %s", item_id, exc)
            return f"发送失败：{type(exc).__name__}。可以只用文字回复。"
        if not sent:
            return "发送失败：平台没有接受这张图片。请只用文字回复。"
        event.set_extra("_sticker_menu_sent_id", item_id)
        logger.info("[sticker_menu] 已发送表情 #%s (%s)", item_id, item.get("caption"))
        return f"表情包 #{item_id}「{item.get('caption')}」已发送。不要重复调用，继续用文字回应即可。"

    async def _deliver(self, event: AstrMessageEvent, chain: Any) -> bool:
        """Deliver through the current event so the originating platform is used
        (avoids the identity-unified session id routing to QQ for a Douyin event)."""
        try:
            res = await event.send(chain)
            # DouyinMessageEvent.send returns None on success; QQ returns None too.
            if res is False:
                return False
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("[sticker_menu] event.send 失败，尝试平台实例路由: %s", exc)
            try:
                platform = str(event.get_platform_name() or "")
                inst = next(
                    (x for x in self.context.platform_manager.get_insts() if x.meta().name == platform),
                    None,
                )
                if inst is not None:
                    await inst.send_by_session(event.unified_msg_origin, chain)
                    return True
            except Exception as exc2:  # noqa: BLE001
                logger.warning("[sticker_menu] 平台实例路由也失败: %s", exc2)
            return False

    @filter.llm_tool(name="store_sticker")
    async def store_sticker(self, event: AstrMessageEvent, image_index: int = 0):
        """把当前消息里别人发的表情包存进备选区（草稿）。你可以自己判断哪张有意思就存，不用等用户开口；存进去只是草稿，不会立刻进入你的菜单，也不会被发出去。

        Args:
            image_index(number): 同一轮有多张图时选第几张，0=最新一张（默认）。
        """
        if not self._enabled() or not self._allow_steal():
            return "存表情包功能当前已关闭。"
        try:
            idx = int(image_index)
        except (TypeError, ValueError):
            idx = 0
        image_comps: list[Any] = []
        try:
            from astrbot.api.message_components import Reply

            def collect(components: Any) -> None:
                for comp in components or []:
                    if isinstance(comp, Image):
                        image_comps.append(comp)
                    elif isinstance(comp, Reply):
                        # A user may quote an earlier picture and ask to keep it.
                        collect(getattr(comp, "chain", None) or [])

            collect(event.get_messages())
        except Exception:
            image_comps = []
        if not image_comps:
            return "本轮消息里没有图片可存。"
        if idx < 0 or idx >= len(image_comps):
            return f"图片序号超出范围：本轮共有 {len(image_comps)} 张图，有效序号 0~{len(image_comps) - 1}。"
        comp = image_comps[-1 - idx]
        try:
            raw = await self._read_image_bytes(comp)
        except Exception as exc:  # noqa: BLE001
            return f"读取图片失败：{type(exc).__name__}: {exc}"
        if not raw:
            return "读取图片失败：没有得到图片数据。"
        item, status = await self.store.add_image(
            raw,
            filename="",
            source="steal",
            source_info={
                "platform": str(event.get_platform_name() or ""),
                "sender": str(event.get_sender_id() or ""),
                "session": str(event.unified_msg_origin or ""),
            },
        )
        if item is None:
            if status == "draft_full":
                return "备选区已满（最多 200 张），这张先不存；等用户清理备选区后再存。"
            return f"存图失败：{status}"
        if status == "duplicate":
            return f"这张图已经在库里了（备选区 #{item['id']}），没有重复保存。"
        self.caption_service.wake()
        logger.info("[sticker_menu] 存图进备选区 #%s source=steal", item["id"])
        return f"已存进备选区（草稿 #{item['id']}）。它不会立刻出现在菜单里，等用户在面板里把它放进使用区才会给机器人用。"

    async def _read_image_bytes(self, comp: Image) -> bytes:
        # Prefer already-resolved local bytes; fall back to AstrBot's resolver.
        try:
            b64 = await comp.convert_to_base64()
            if b64:
                import base64

                return base64.b64decode(b64)
        except Exception:
            pass
        try:
            p = await comp.convert_to_file_path()
            return Path(p).read_bytes()
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(str(exc)) from exc

    # ----------------------------------------------------------- panel API
    def _register_web_apis(self) -> None:
        routes = [
            ("/state", self.api_state, ["GET"]),
            ("/item", self.api_item, ["GET"]),
            ("/item/caption", self.api_caption, ["POST"]),
            ("/item/zone", self.api_zone, ["POST"]),
            ("/item/enabled", self.api_enabled, ["POST"]),
            ("/item/recaption", self.api_recaption, ["POST"]),
            ("/item/delete", self.api_delete, ["POST"]),
            ("/reorder", self.api_reorder, ["POST"]),
            ("/upload", self.api_upload, ["POST"]),
            ("/image", self.api_image, ["GET"]),
            ("/thumb", self.api_thumb, ["GET"]),
            ("/wake", self.api_wake, ["POST"]),
        ]
        for path, handler, methods in routes:
            try:
                self.context.register_web_api(API_PREFIX + path, handler, methods, " sticker menu")
            except Exception as exc:  # noqa: BLE001
                logger.warning("[sticker_menu] 注册面板接口 %s 失败: %s", path, exc)

    def _item_json(self, it: dict[str, Any]) -> dict[str, Any]:
        return self.store.public(it)

    async def api_state(self):
        items = [self._item_json(it) for it in self.store.all_items()]
        return json_response(
            {
                "stats": self.store.stats(),
                "limits": {"use": MAX_USE_ITEMS, "draft": MAX_DRAFT_ITEMS},
                "items": items,
                "menu_preview": self._menu_text(),
                "caption_limit": self._caption_limit(),
                "steal_enabled": self._allow_steal(),
                "enabled": self._enabled(),
                "worker": self.caption_service.status(),
            }
        )

    async def api_item(self):
        item_id = request.query.get("id", 0, type=int)
        it = self.store.get(item_id)
        if not it:
            return error_response("没有这张表情包", status_code=404)
        return json_response(self._item_json(it))

    async def api_caption(self):
        payload = await request.json(default={}) or {}
        item_id = int(payload.get("id") or 0)
        caption = str(payload.get("caption") or "")
        it = await self.store.set_caption_manual(item_id, caption)
        if not it:
            return error_response("没有这张表情包", status_code=404)
        return json_response({"ok": True, "item": self._item_json(it), "stats": self.store.stats()})

    async def api_zone(self):
        payload = await request.json(default={}) or {}
        item_id = int(payload.get("id") or 0)
        zone = str(payload.get("zone") or "")
        if zone not in (ZONE_USE, ZONE_DRAFT):
            return error_response("zone 只能是 use 或 draft", status_code=400)
        it, status = await self.store.move(item_id, zone)
        if status == "not_found":
            return error_response("没有这张表情包", status_code=404)
        if status == "use_full":
            return error_response(
                f"使用区已满（最多 {MAX_USE_ITEMS} 张），请先下架一张再上架。",
                status_code=409,
            )
        if status == "draft_full":
            return error_response(
                f"备选区已满（最多 {MAX_DRAFT_ITEMS} 张），请先清理备选区再撤回。",
                status_code=409,
            )
        if not it:
            return error_response("移动失败", status_code=400)
        return json_response({"ok": True, "item": self._item_json(it), "stats": self.store.stats()})

    async def api_enabled(self):
        payload = await request.json(default={}) or {}
        item_id = int(payload.get("id") or 0)
        it = await self.store.set_enabled(item_id, bool(payload.get("enabled", True)))
        if not it:
            return error_response("没有这张表情包", status_code=404)
        return json_response({"ok": True, "item": self._item_json(it), "stats": self.store.stats()})

    async def api_recaption(self):
        payload = await request.json(default={}) or {}
        item_id = int(payload.get("id") or 0)
        it = await self.store.request_recaption(item_id)
        if not it:
            return error_response("没有这张表情包", status_code=404)
        self.caption_service.wake()
        return json_response({"ok": True, "item": self._item_json(it), "stats": self.store.stats()})

    async def api_delete(self):
        payload = await request.json(default={}) or {}
        item_id = int(payload.get("id") or 0)
        ok = await self.store.remove(item_id)
        if not ok:
            return error_response("没有这张表情包", status_code=404)
        return json_response({"ok": True, "stats": self.store.stats()})

    async def api_reorder(self):
        payload = await request.json(default={}) or {}
        zone = str(payload.get("zone") or "")
        ids = payload.get("ids") or []
        ok = await self.store.reorder(zone, [int(i) for i in ids])
        if not ok:
            return error_response("排序列表与当前分区不一致，请刷新重试", status_code=409)
        return json_response({"ok": True, "stats": self.store.stats()})

    async def api_wake(self):
        self.caption_service.wake()
        return json_response({"ok": True})

    async def api_upload(self):
        files = await request.files()
        upload = files.get("file")
        if not isinstance(upload, PluginUploadFile):
            return error_response("没有收到文件（字段名应为 file）", status_code=400)
        ext = Path(str(upload.filename or "")).suffix.lower()
        if ext and ext not in ALLOWED_EXT:
            return error_response("只支持 jpg / png / gif / webp 图片", status_code=400)
        try:
            raw = await upload.read()
        except Exception as exc:  # noqa: BLE001
            return error_response(f"读取上传文件失败：{exc}", status_code=400)
        item, status = await self.store.add_image(
            raw, filename=str(upload.filename or ""), source="upload"
        )
        if item is None:
            if status == "draft_full":
                return error_response(
                    f"备选区已满（最多 {MAX_DRAFT_ITEMS} 张），请先清理后再上传。",
                    status_code=409,
                )
            return error_response("不是有效的图片文件", status_code=400)
        if status == "duplicate":
            return json_response({"ok": True, "duplicate": True, "item": self._item_json(item), "stats": self.store.stats()})
        self.caption_service.wake()
        return json_response({"ok": True, "duplicate": False, "item": self._item_json(item), "stats": self.store.stats()})

    async def api_image(self):
        item_id = request.query.get("id", 0, type=int)
        it = self.store.get(item_id)
        if not it:
            return error_response("没有这张表情包", status_code=404)
        p = self.store.path_for(it)
        if not p.is_file():
            return error_response("图片文件丢失", status_code=404)
        import base64

        ext = (it.get("ext") or p.suffix or ".png").lower()
        mime = {
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
            ".gif": "image/gif",
            ".webp": "image/webp",
        }.get(ext, "image/png")
        try:
            raw = p.read_bytes()
        except OSError as exc:  # noqa: BLE001
            return error_response(f"读取图片失败：{exc}", status_code=500)
        return json_response(
            {"data_url": f"data:{mime};base64," + base64.b64encode(raw).decode("ascii")}
        )

    async def api_thumb(self):
        item_id = request.query.get("id", 0, type=int)
        it = self.store.get(item_id)
        if not it:
            return error_response("没有这张表情包", status_code=404)
        p = self.store.thumb_for(it)
        if p is None or not p.is_file():
            # Fall back to the original when no preview was generated.
            return await self.api_image()
        import base64

        try:
            raw = p.read_bytes()
        except OSError as exc:  # noqa: BLE001
            return error_response(f"读取缩略图失败：{exc}", status_code=500)
        return json_response(
            {"data_url": "data:image/jpeg;base64," + base64.b64encode(raw).decode("ascii")}
        )
