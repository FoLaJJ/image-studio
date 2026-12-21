"""Create and reuse bounded WebP previews beside their original images."""
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock

from PIL import Image, ImageOps

THUMBNAIL_SUFFIX = '.preview-v1.webp'
THUMBNAIL_EDGE = 480
_locks = tuple(Lock() for _ in range(16))


def thumbnail(source):
    target = source.with_name(source.name + THUMBNAIL_SUFFIX)
    if target.is_file():
        return target
    with _locks[hash(source) % len(_locks)]:
        if target.is_file():
            return target
        with Image.open(source) as image:
            reduced = ImageOps.exif_transpose(image)
            reduced.thumbnail((THUMBNAIL_EDGE, THUMBNAIL_EDGE), Image.Resampling.LANCZOS)
            preview = reduced.convert('RGBA' if 'A' in reduced.getbands() or 'transparency' in reduced.info else 'RGB')
            staged = None
            try:
                with NamedTemporaryFile(dir=source.parent, suffix='.preview-tmp', delete=False) as file:
                    staged = Path(file.name)
                    preview.save(file, format='WEBP', quality=75, method=3)
                staged.replace(target)
            finally:
                if staged is not None:
                    staged.unlink(missing_ok=True)
        return target
