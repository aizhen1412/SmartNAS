"""In-memory image variants. Always check Core permissions before serving a hit."""
from collections import OrderedDict
from io import BytesIO
import re
import threading

from fastapi import HTTPException, Response
from PIL import Image, ImageOps

from .markdown_service import IMAGE_EXTENSIONS

_previews = OrderedDict()
_lock = threading.Lock()
_decoders = threading.BoundedSemaphore(3)
_cache_limit = 64 * 1024 * 1024
_private = {"Cache-Control": "private, no-store"}


def _resize(path, edge):
    with Image.open(path) as image:
        if edge > 720 and getattr(image, "is_animated", False):
            # Let the browser play the original instead of flattening the animation.
            return None
        image.draft("RGB", (edge, edge))
        image.thumbnail((edge, edge))
        frame = ImageOps.exif_transpose(image)
        output = BytesIO()
        if "A" in frame.getbands() or "transparency" in frame.info:
            frame.convert("RGBA").save(output, format="WEBP", quality=86, method=2, exact=True)
            return output.getvalue(), "image/webp"
        frame.convert("RGB").save(output, format="JPEG", quality=82 if edge == 720 else 86)
        return output.getvalue(), "image/jpeg"


def thumbnail(service, file_hash, token, edge=720):
    if not re.fullmatch(r'[0-9a-f]{64}', file_hash):
        raise HTTPException(400, "无效文件标识")
    if edge not in (720, 1440, 2048):
        raise HTTPException(400, "无效预览尺寸")
    _, suffix = service.fetch_metadata(file_hash, token)
    if suffix not in IMAGE_EXTENSIONS:
        raise HTTPException(415, "仅支持图片缩略图")
    key = (file_hash, edge)
    with _lock:
        cached = _previews.get(key)
        if cached:
            _previews.move_to_end(key)
    if not cached:
        with _decoders:
            path = service.download(file_hash, token, suffix)
            try:
                cached = _resize(path, edge)
            except (ValueError, OSError, Image.DecompressionBombError) as exc:
                raise HTTPException(422, "无法生成图片预览") from exc
            finally:
                path.unlink(missing_ok=True)
        if cached is None:
            return Response(status_code=204, headers=_private)
        with _lock:
            _previews[key] = cached
            _previews.move_to_end(key)
            while len(_previews) > 128 or sum(len(c[0]) for c in _previews.values()) > _cache_limit:
                _previews.popitem(last=False)
    return Response(cached[0], media_type=cached[1], headers=_private)
