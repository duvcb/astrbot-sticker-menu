"""Generate short captions for stickers with a configurable vision model.

The model defaults to AstrBot's main chat model; the plugin config can point
``caption_provider_id`` at another vision-capable provider instead.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import io
import re
from pathlib import Path
from typing import Any, Callable

from PIL import Image

CAPTION_PROMPT = (
    "请用一句简体中文描述这张表情包：它表达的情绪或用途，加上最醒目的画面特征。"
    "不超过12个字，不要标点符号，不要引号，不要说“这是一张”。"
    "只输出这句话本身，不要解释。"
)


def clean_caption(text: str, limit: int = 12) -> str:
    """Normalise the model's answer to a short single-line caption."""
    s = str(text or "").strip()
    # Strip wrapping quotes / brackets / markdown the model sometimes adds.
    s = re.sub(r"^[`\"'“”‘’「」『』《》（）()\[\]【】]+", "", s)
    s = re.sub(r"[`\"'“”‘’「」『』《》（）()\[\]【】]+$", "", s)
    s = s.splitlines()[0] if s else ""
    s = re.sub(r"\s+", "", s)
    s = s.strip("。.!！?？,，;；:：—- ")
    if len(s) > limit:
        s = s[:limit]
    return s


def _encode_image_for_model(path: Path, max_side: int = 768) -> str:
    """Return a data URL for the model.  Large images are downscaled and
    converted to RGB JPEG to keep the vision request cheap and broadly
    compatible (animated GIFs use their first frame)."""
    raw = path.read_bytes()
    with Image.open(io.BytesIO(raw)) as im:
        im.seek(0)
        try:
            frame = im.convert("RGBA")
        except Exception:
            frame = im.convert("RGB")
        if max_side and max(frame.size) > max_side:
            frame.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        bg = Image.new("RGB", frame.size, (244, 244, 246))
        bg.paste(frame, mask=frame.getchannel("A"))
        buf = io.BytesIO()
        bg.save(buf, "JPEG", quality=82, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


class CaptionService:
    """Single worker queue: one pending item is captioned at a time."""

    def __init__(
        self,
        store,
        get_provider: Callable[[], Any],
        *,
        max_chars: int = 12,
        max_side: int = 768,
        concurrency: int = 1,
        on_change: Callable[[], None] | None = None,
    ) -> None:
        self.store = store
        self.get_provider = get_provider
        self.max_chars = max(1, int(max_chars or 12))
        self.max_side = max(0, int(max_side or 0))
        self.on_change = on_change
        self._event = asyncio.Event()
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._current: dict[str, Any] = {}
        self._concurrency = max(1, int(concurrency or 1))

    # ----------------------------------------------------------- lifecycle
    @property
    def concurrency(self) -> int:
        return self._concurrency

    def wake(self) -> None:
        self._event.set()

    async def start(self) -> None:
        if self._task is None or self._task.done():
            self._stopping = False
            self._task = asyncio.create_task(self._worker(), name="sticker_menu_caption_worker")

    async def stop(self) -> None:
        self._stopping = True
        self._event.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None

    # ------------------------------------------------------------- worker
    async def _worker(self) -> None:
        while not self._stopping:
            ids = self.store.pending_ids()
            if not ids:
                self._event.clear()
                try:
                    await self._event.wait()
                except asyncio.CancelledError:
                    return
                continue
            item_id = ids[0]
            item = self.store.get(item_id)
            if not item:
                continue
            path = self.store.path_for(item)
            if not path.is_file():
                await self.store.set_caption_failed(item_id, "图片文件丢失")
                self._fire_change()
                continue
            self._current = {"id": item_id, "since": asyncio.get_running_loop().time()}
            try:
                caption = await self._caption_one(path)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - must never kill the worker
                await self.store.set_caption_failed(item_id, f"{type(exc).__name__}: {exc}")
            else:
                cleaned = clean_caption(caption, self.max_chars)
                if not cleaned:
                    await self.store.set_caption_failed(item_id, "模型没有返回有效概要")
                else:
                    await self.store.set_caption_auto(item_id, cleaned)
            finally:
                self._current = {}
                self._fire_change()
                # Yield so manual edits / uploads are processed between items.
                await asyncio.sleep(0)

    def _fire_change(self) -> None:
        if self.on_change:
            try:
                self.on_change()
            except Exception:
                pass

    async def _caption_one(self, path: Path) -> str:
        provider = self.get_provider()
        if inspect.isawaitable(provider):
            provider = await provider
        if provider is None:
            raise RuntimeError("识别模型不可用（没有已启用的对话模型）")
        data_url = await asyncio.to_thread(_encode_image_for_model, path, self.max_side)
        resp = await provider.text_chat(prompt=CAPTION_PROMPT, image_urls=[data_url])
        text = str(getattr(resp, "completion_text", "") or "").strip()
        return text

    async def caption_now(self, item_id: int) -> str | None:
        """Synchronous caption for one item (used by the manual '再识别' flow
        when the queue is busy is not needed; kept for tests/diagnostics)."""
        item = self.store.get(item_id)
        if not item:
            return None
        path = self.store.path_for(item)
        if not path.is_file():
            return None
        try:
            out = clean_caption(await self._caption_one(path), self.max_chars)
        except Exception as exc:  # noqa: BLE001
            await self.store.set_caption_failed(item_id, f"{type(exc).__name__}: {exc}")
            return None
        if out:
            await self.store.set_caption_auto(item_id, out)
        return out

    def status(self) -> dict[str, Any]:
        return {"running": bool(self._task and not self._task.done()), "current": dict(self._current)}
