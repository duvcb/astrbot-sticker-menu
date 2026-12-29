"""Storage for the sticker menu plugin.

All state lives under AstrBot's ``data/plugin_data/astrbot_plugin_sticker_menu``
directory so that it survives plugin updates.  The class is deliberately free
of AstrBot imports so it can be unit-tested on its own.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

ALLOWED_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
ZONE_USE = "use"
ZONE_DRAFT = "draft"
ZONES = (ZONE_USE, ZONE_DRAFT)
MAX_USE_ITEMS = 24
MAX_DRAFT_ITEMS = 200
ZONE_LIMITS = {ZONE_USE: MAX_USE_ITEMS, ZONE_DRAFT: MAX_DRAFT_ITEMS}

# Stored captions are short overviews.  The vision model is asked for <= 12
# characters; manual edits are limited to this hard ceiling so that the menu
# stays a menu and never a paragraph.
HARD_CAPTION_LIMIT = 24
DEFAULT_CAPTION_LIMIT = 12


def _now() -> float:
    return time.time()


class StickerStore:
    """Keeps the sticker library, its zones and caption state."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir)
        self.img_dir = self.data_dir / "images"
        self.thumb_dir = self.data_dir / "thumbs"
        self.index_path = self.data_dir / "index.json"
        self._lock = asyncio.Lock()
        self._items: list[dict[str, Any]] = []
        self._next_id: int = 1
        self._ensure_dirs()
        self._load()

    # ------------------------------------------------------------------ disk
    def _ensure_dirs(self) -> None:
        self.img_dir.mkdir(parents=True, exist_ok=True)
        self.thumb_dir.mkdir(parents=True, exist_ok=True)

    def _load(self) -> None:
        if not self.index_path.exists():
            self._items = []
            self._next_id = 1
            return
        try:
            raw = json.loads(self.index_path.read_text(encoding="utf-8-sig"))
        except Exception:
            # Corrupt index: keep the file aside instead of silently losing it.
            bad = self.index_path.with_suffix(".bad-%d.json" % int(_now()))
            try:
                self.index_path.replace(bad)
            except OSError:
                pass
            self._items = []
            self._next_id = 1
            return
        if isinstance(raw, dict):
            items = raw.get("items") or []
            next_id = int(raw.get("next_id") or 1)
        else:
            # Very old/simple format: a bare list of items.
            items, next_id = raw, 1
        clean: list[dict[str, Any]] = []
        for it in items:
            if not isinstance(it, dict) or not it.get("stored_name"):
                continue
            it = self._normalise_item(it)
            clean.append(it)
            try:
                next_id = max(next_id, int(it["id"]) + 1)
            except (KeyError, TypeError, ValueError):
                pass
        self._items = clean
        self._next_id = max(1, next_id)

    @staticmethod
    def _normalise_item(it: dict[str, Any]) -> dict[str, Any]:
        out = dict(it)
        out["id"] = int(out.get("id") or 0)
        out["stored_name"] = str(out.get("stored_name") or "")
        out["caption"] = str(out.get("caption") or "")
        out["caption_status"] = str(out.get("caption_status") or "pending")
        out["caption_source"] = str(out.get("caption_source") or "")
        out["caption_error"] = str(out.get("caption_error") or "")
        out["caption_locked"] = bool(out.get("caption_locked", False))
        out["zone"] = out.get("zone") if out.get("zone") in ZONES else ZONE_DRAFT
        out["source"] = str(out.get("source") or "upload")
        out["source_info"] = out.get("source_info") or {}
        out["enabled"] = bool(out.get("enabled", True))
        out["created_at"] = float(out.get("created_at") or _now())
        out["updated_at"] = float(out.get("updated_at") or out["created_at"])
        return out

    def _flush(self) -> None:
        self._ensure_dirs()
        payload = {"version": 1, "next_id": self._next_id, "items": self._items}
        tmp = self.index_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8"
        )
        os.replace(tmp, self.index_path)

    # --------------------------------------------------------------- helpers
    def _find(self, item_id: int) -> dict[str, Any] | None:
        for it in self._items:
            if int(it["id"]) == int(item_id):
                return it
        return None

    @staticmethod
    def _sha256(raw: bytes) -> str:
        return hashlib.sha256(raw).hexdigest()

    @staticmethod
    def _sniff_ext(raw: bytes) -> str | None:
        """Confirm the bytes are a supported image and return the real ext."""
        try:
            with Image.open(io.BytesIO(raw)) as im:
                fmt = (im.format or "").upper()
                im.verify()
        except (UnidentifiedImageError, OSError, ValueError):
            return None
        return {
            "JPEG": ".jpg",
            "PNG": ".png",
            "GIF": ".gif",
            "WEBP": ".webp",
        }.get(fmt)

    def _make_thumb(self, raw: bytes, stem: str) -> str:
        """Write a small JPEG preview; returns the thumb file name or ''."""
        try:
            with Image.open(io.BytesIO(raw)) as im:
                im.seek(0)
                frame = im.convert("RGBA")
                bg = Image.new("RGB", frame.size, (244, 244, 246))
                bg.paste(frame, mask=frame.getchannel("A"))
                bg.thumbnail((320, 320), Image.Resampling.LANCZOS)
                thumb = self.thumb_dir / f"{stem}.jpg"
                bg.save(thumb, "JPEG", quality=82, optimize=True)
                return thumb.name
        except Exception:
            return ""

    def path_for(self, item: dict[str, Any]) -> Path:
        return self.img_dir / str(item["stored_name"])

    def thumb_for(self, item: dict[str, Any]) -> Path | None:
        name = str(item.get("thumb_name") or "")
        if name:
            p = self.thumb_dir / name
            if p.is_file():
                return p
        return None

    # --------------------------------------------------------------- reading
    def all_items(self) -> list[dict[str, Any]]:
        return list(self._items)

    def get(self, item_id: int) -> dict[str, Any] | None:
        it = self._find(item_id)
        return dict(it) if it else None

    def by_zone(self, zone: str) -> list[dict[str, Any]]:
        return [dict(it) for it in self._items if it["zone"] == zone]

    def use_items(self) -> list[dict[str, Any]]:
        """Items that are actually offered to the model, in menu order."""
        return [
            dict(it)
            for it in self._items
            if it["zone"] == ZONE_USE and it.get("enabled", True)
        ]

    def stats(self) -> dict[str, int]:
        use = sum(1 for it in self._items if it["zone"] == ZONE_USE)
        draft = sum(1 for it in self._items if it["zone"] == ZONE_DRAFT)
        pending = sum(1 for it in self._items if it["caption_status"] == "pending")
        failed = sum(1 for it in self._items if it["caption_status"] == "failed")
        return {
            "total": len(self._items),
            "use": use,
            "draft": draft,
            "pending": pending,
            "failed": failed,
        }

    def zone_count(self, zone: str) -> int:
        return sum(1 for it in self._items if it["zone"] == zone)

    # --------------------------------------------------------------- writing
    async def add_image(
        self,
        raw: bytes,
        filename: str = "",
        *,
        source: str = "upload",
        source_info: dict[str, Any] | None = None,
        caption: str | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        """Add an image to the draft zone.

        Returns ``(item, "added" | "duplicate" | reason)``; on failure item is
        None and the second value is a human-readable reason.
        """
        if not raw:
            return None, "empty_file"
        if len(raw) > 32 * 1024 * 1024:
            return None, "file_too_large"
        ext = self._sniff_ext(raw)
        if not ext:
            return None, "not_a_supported_image"
        digest = self._sha256(raw)
        async with self._lock:
            for it in self._items:
                if it.get("sha256") == digest:
                    return dict(it), "duplicate"
            if self.zone_count(ZONE_DRAFT) >= MAX_DRAFT_ITEMS:
                return None, "draft_full"
            item_id = self._next_id
            self._next_id += 1
            stem = uuid.uuid4().hex
            stored_name = stem + ext
            (self.img_dir / stored_name).write_bytes(raw)
            thumb_name = self._make_thumb(raw, stem)
            width = height = 0
            try:
                with Image.open(io.BytesIO(raw)) as im:
                    width, height = im.size
            except Exception:
                pass
            now = _now()
            item = {
                "id": item_id,
                "stored_name": stored_name,
                "thumb_name": thumb_name,
                "sha256": digest,
                "size": len(raw),
                "width": width,
                "height": height,
                "ext": ext,
                "name": Path(str(filename or stored_name)).stem[:40],
                "caption": str(caption or "").strip()[:HARD_CAPTION_LIMIT],
                "caption_status": "manual"
                if str(caption or "").strip()
                else "pending",
                "caption_source": "manual" if str(caption or "").strip() else "",
                "caption_error": "",
                "caption_locked": bool(str(caption or "").strip()),
                "zone": ZONE_DRAFT,
                "enabled": True,
                "source": source,
                "source_info": dict(source_info or {}),
                "created_at": now,
                "updated_at": now,
            }
            self._items.append(item)
            self._flush()
            return dict(item), "added"

    async def remove(self, item_id: int) -> bool:
        async with self._lock:
            it = self._find(item_id)
            if not it:
                return False
            self._items.remove(it)
            for p in (self.path_for(it), self.thumb_for(it)):
                try:
                    if p is not None:
                        p.unlink(missing_ok=True)
                except OSError:
                    pass
            self._flush()
            return True

    async def move(
        self, item_id: int, zone: str
    ) -> tuple[dict[str, Any] | None, str]:
        """Move an item between zones, enforcing the target zone's capacity.

        Returns ``(item, "moved" | "unchanged" | "not_found" | "invalid_zone"
        | "use_full" | "draft_full")``.
        """
        if zone not in ZONES:
            return None, "invalid_zone"
        async with self._lock:
            it = self._find(item_id)
            if not it:
                return None, "not_found"
            if it["zone"] == zone:
                return dict(it), "unchanged"
            if self.zone_count(zone) >= ZONE_LIMITS[zone]:
                return None, "use_full" if zone == ZONE_USE else "draft_full"
            it["zone"] = zone
            it["updated_at"] = _now()
            self._flush()
            return dict(it), "moved"

    async def set_enabled(self, item_id: int, enabled: bool) -> dict[str, Any] | None:
        async with self._lock:
            it = self._find(item_id)
            if not it:
                return None
            it["enabled"] = bool(enabled)
            it["updated_at"] = _now()
            self._flush()
            return dict(it)

    async def reorder(self, zone: str, ids: list[int]) -> bool:
        if zone not in ZONES:
            return False
        async with self._lock:
            wanted = [int(i) for i in ids]
            zone_items = [it for it in self._items if it["zone"] == zone]
            zone_ids = {int(it["id"]) for it in zone_items}
            if set(wanted) != zone_ids or len(wanted) != len(zone_ids):
                return False
            pos = {pid: idx for idx, pid in enumerate(wanted)}
            ordered = sorted(zone_items, key=lambda it: pos[int(it["id"])])
            zone_items_set = {id(it) for it in zone_items}
            it_iter = iter(ordered)
            merged: list[dict[str, Any]] = []
            for it in self._items:
                if id(it) in zone_items_set:
                    merged.append(next(it_iter))
                else:
                    merged.append(it)
            self._items = merged
            self._flush()
            return True

    async def set_caption_manual(self, item_id: int, caption: str) -> dict[str, Any] | None:
        caption = re.sub(r"\s+", " ", str(caption or "")).strip()
        if len(caption) > HARD_CAPTION_LIMIT:
            caption = caption[:HARD_CAPTION_LIMIT]
        async with self._lock:
            it = self._find(item_id)
            if not it:
                return None
            it["caption"] = caption
            # An emptied caption is not a manual lock: let the model fill it in.
            it["caption_locked"] = bool(caption)
            it["caption_source"] = "manual" if caption else ""
            it["caption_status"] = "manual" if caption else "pending"
            it["caption_error"] = ""
            it["updated_at"] = _now()
            self._flush()
            return dict(it)

    async def unlock_caption(self, item_id: int) -> dict[str, Any] | None:
        """Allow the vision model to write this item's caption again."""
        async with self._lock:
            it = self._find(item_id)
            if not it:
                return None
            it["caption_locked"] = False
            it["updated_at"] = _now()
            self._flush()
            return dict(it)

    async def request_recaption(self, item_id: int) -> dict[str, Any] | None:
        """Mark as pending so the worker picks it up again (drops manual lock)."""
        async with self._lock:
            it = self._find(item_id)
            if not it:
                return None
            it["caption_locked"] = False
            it["caption_source"] = ""
            it["caption_status"] = "pending"
            it["caption_error"] = ""
            it["updated_at"] = _now()
            self._flush()
            return dict(it)

    async def set_caption_auto(self, item_id: int, caption: str) -> dict[str, Any] | None:
        """Store a vision-model caption unless the item was edited by hand."""
        caption = re.sub(r"\s+", " ", str(caption or "")).strip()
        async with self._lock:
            it = self._find(item_id)
            if not it:
                return None
            if it.get("caption_locked"):
                return dict(it)
            it["caption"] = caption[:HARD_CAPTION_LIMIT]
            it["caption_source"] = "auto"
            it["caption_status"] = "done"
            it["caption_error"] = ""
            it["updated_at"] = _now()
            self._flush()
            return dict(it)

    async def set_caption_failed(self, item_id: int, error: str) -> dict[str, Any] | None:
        async with self._lock:
            it = self._find(item_id)
            if not it:
                return None
            if it.get("caption_locked"):
                return dict(it)
            it["caption_status"] = "failed"
            it["caption_error"] = str(error or "")[:300]
            it["updated_at"] = _now()
            self._flush()
            return dict(it)

    def pending_ids(self) -> list[int]:
        return [
            int(it["id"])
            for it in self._items
            if it["caption_status"] == "pending" and not it.get("caption_locked")
        ]

    def public(self, it: dict[str, Any]) -> dict[str, Any]:
        """JSON-serialisable view for the dashboard API."""
        return {
            "id": it["id"],
            "name": it.get("name", ""),
            "caption": it.get("caption", ""),
            "caption_status": it.get("caption_status", ""),
            "caption_source": it.get("caption_source", ""),
            "caption_error": it.get("caption_error", ""),
            "caption_locked": bool(it.get("caption_locked")),
            "zone": it.get("zone", ZONE_DRAFT),
            "enabled": bool(it.get("enabled", True)),
            "source": it.get("source", "upload"),
            "created_at": it.get("created_at", 0),
            "width": it.get("width", 0),
            "height": it.get("height", 0),
            "size": it.get("size", 0),
            "has_thumb": bool(self.thumb_for(it)),
        }
