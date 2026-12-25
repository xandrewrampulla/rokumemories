#!/usr/bin/env python3

import asyncio
import random
import zipfile
import tempfile
import shutil
import hashlib
from bisect import bisect_left
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode

import aiofiles
from aiohttp import web

PICTURE_DIR = Path("/pics")
ALLOWED_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".gif",
    ".bmp",
    ".webp",
    ".tif",
    ".tiff",
}


class PictureLibrary:

    def __init__(self, picture_dir: Path):
        self.picture_dir = picture_dir
        self.lock = asyncio.Lock()
        self.shuffle = []
        self.filenames = []
        # Keep browser cache URLs distinct across server restarts as well.
        self.version = random.randrange(1 << 32)
        # Index of the last returned photo; -1 means none has been shown yet.
        self.index = -1

    async def load(self):
        async with self.lock:
            await self._reload()


    async def _reload(self):
        def scan():
            self.picture_dir.mkdir(parents=True, exist_ok=True)
            return sorted(
                str(f.relative_to(self.picture_dir))
                for f in self.picture_dir.rglob("*")
                if (f.is_file()
                    and f.suffix.lower() in ALLOWED_EXTENSIONS
                    and not f.name.startswith("._"))
            )

        self.filenames = await asyncio.to_thread(scan)
        # The catalog and shuffled slideshow share filename strings, not images.
        self.shuffle = self.filenames.copy()

        random.shuffle(self.shuffle)

        self.index = -1
        self.version += 1

    async def page(self, offset, limit, version=None):
        async with self.lock:
            if version is not None and version != self.version:
                raise web.HTTPConflict(text="The photo library changed. Refresh the listing.")
            return {
                "total": len(self.filenames),
                "offset": offset,
                "version": self.version,
                "items": [
                    {
                        "filename": filename,
                        "thumbnail_url": "/api/photos/thumbnail?" + urlencode({
                            "filename": filename, "v": self.version,
                        }),
                    }
                    for filename in self.filenames[offset:offset + limit]
                ],
            }

    async def next(self):
        async with self.lock:
            if not self.shuffle:
                return None

            self.index = (self.index + 1) % len(self.shuffle)
            return self.shuffle[self.index]

    async def previous(self):
        async with self.lock:
            if not self.shuffle:
                return None

            if self.index == -1:
                self.index = len(self.shuffle) - 1
            else:
                self.index = (self.index - 1) % len(self.shuffle)
            return self.shuffle[self.index]

    async def delete(self, filename):
        async with self.lock:

            path = picture_path(self.picture_dir, filename)

            if not path.is_file():
                return False

            try:
                await asyncio.to_thread(path.unlink)
            except FileNotFoundError:
                return False

            # Deletion must not rescan a potentially enormous directory or
            # reshuffle the slideshow. Keep the last-returned cursor consistent.
            position = bisect_left(self.filenames, filename)
            if position < len(self.filenames) and self.filenames[position] == filename:
                del self.filenames[position]
            if filename in self.shuffle:
                position = self.shuffle.index(filename)
                del self.shuffle[position]
                if position <= self.index:
                    self.index -= 1
            self.version += 1
            return True

    async def add_image(self, src: Path):
        dst = self.picture_dir / src.name
        shutil.move(src, dst)

    async def rescan(self):
        async with self.lock:
            await self._reload()


LIBRARY_KEY = web.AppKey("library", PictureLibrary)
THUMBNAIL_LIMIT_KEY = web.AppKey("thumbnail_limit", asyncio.Semaphore)


def picture_path(picture_dir, filename):
    """Resolve a relative photo name without permitting access outside /pics."""
    name = Path(filename)
    if not filename or "\x00" in filename or name.is_absolute() or ".." in name.parts:
        raise web.HTTPBadRequest(text="Invalid photo filename")
    path = picture_dir / name
    if not path.resolve().is_relative_to(picture_dir.resolve()):
        raise web.HTTPForbidden(text="Photo is outside the library")
    return path

###########################################################################
# Helper for loading rotating, scaling the picture
###########################################################################

from io import BytesIO

from PIL import Image
from PIL import ImageOps

DISPLAY_WIDTH = 1920
DISPLAY_HEIGHT = 1080


async def send_picture(filename, picture_dir=PICTURE_DIR):

    path = picture_path(picture_dir, filename)

    if not path.exists():
        raise web.HTTPNotFound()

    #
    # Load image
    #
    image = Image.open(path)

    #
    # Rotate according to EXIF
    #
    image = ImageOps.exif_transpose(image)

    #
    # Convert to RGB
    #
    if image.mode != "RGB":
        image = image.convert("RGB")

    #
    # Scale while preserving aspect ratio.
    #
    image.thumbnail(
        (DISPLAY_WIDTH, DISPLAY_HEIGHT),
        Image.Resampling.LANCZOS
    )

    #
    # Create black background
    #
    canvas = Image.new(
        "RGB",
        (DISPLAY_WIDTH, DISPLAY_HEIGHT),
        (0, 0, 0)
    )

    #
    # Center image
    #
    x = (DISPLAY_WIDTH - image.width) // 2
    y = (DISPLAY_HEIGHT - image.height) // 2

    canvas.paste(image, (x, y))

    #
    # Encode to JPEG
    #
    output = BytesIO()

    canvas.save(
        output,
        format="JPEG",
        quality=90
    )

    return web.Response(
        body=output.getvalue(),
        content_type="image/jpeg"
    )


@lru_cache(maxsize=256)
def thumbnail_bytes(path, modified_ns, size):
    # Modification time and size invalidate overwritten photos. Bound the cache
    # and decode in worker threads, leaving the HTTP event loop responsive.
    with Image.open(path) as source:
        source.draft("RGB", (320, 180))
        image = ImageOps.exif_transpose(source)
        image.thumbnail((320, 180), Image.Resampling.LANCZOS)
        if image.mode != "RGB":
            image = image.convert("RGB")
        output = BytesIO()
        image.save(output, format="JPEG", quality=75)
        return output.getvalue()


async def list_photos(request):
    try:
        offset = int(request.query.get("offset", "0"))
        limit = int(request.query.get("limit", "100"))
        version = request.query.get("version")
        version = int(version) if version is not None else None
    except ValueError:
        raise web.HTTPBadRequest(text="Invalid pagination parameters")
    if offset < 0 or not 1 <= limit <= 200:
        raise web.HTTPBadRequest(text="Offset must be nonnegative; limit must be 1–200")
    page = await request.app[LIBRARY_KEY].page(offset, limit, version)
    return web.json_response(page, headers={"Cache-Control": "no-store"})


async def get_thumbnail(request):
    path = picture_path(request.app[LIBRARY_KEY].picture_dir,
                        request.query.get("filename", ""))
    try:
        stat = await asyncio.to_thread(path.stat)
        etag = '"' + hashlib.sha256(
            f"{path}:{stat.st_mtime_ns}:{stat.st_size}".encode()
        ).hexdigest() + '"'
        headers = {"ETag": etag, "Cache-Control": "private, max-age=3600"}
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers=headers)
        async with request.app[THUMBNAIL_LIMIT_KEY]:
            body = await asyncio.to_thread(
                thumbnail_bytes, str(path), stat.st_mtime_ns, stat.st_size
            )
    except FileNotFoundError:
        raise web.HTTPNotFound()
    except (OSError, ValueError):
        raise web.HTTPUnsupportedMediaType(text="Unable to create thumbnail")
    return web.Response(body=body, content_type="image/jpeg", headers=headers)


async def delete_managed_photo(request):
    deleted = await request.app[LIBRARY_KEY].delete(request.query.get("filename", ""))
    if not deleted:
        raise web.HTTPNotFound()
    return web.Response(status=204)


###########################################################################
# GET /pictures/<filename>
###########################################################################

async def get_picture(request):
    filename = request.match_info["filename"]
    return await send_picture(filename, request.app[LIBRARY_KEY].picture_dir)

###########################################################################
# GET /pictures/next
###########################################################################

async def next_picture(request):
    library = request.app[LIBRARY_KEY]
    filename = await library.next()
    if filename is None:
        raise web.HTTPNotFound()
    return await send_picture(filename, library.picture_dir)


###########################################################################
# GET /pictures/back
###########################################################################

async def previous_picture(request):
    library = request.app[LIBRARY_KEY]
    filename = await library.previous()
    if filename is None:
        raise web.HTTPNotFound()
    return await send_picture(filename, library.picture_dir)


###########################################################################
# PUT /pictures/
###########################################################################

async def upload(request):
    library = request.app[LIBRARY_KEY]
    picture_dir = library.picture_dir
    reader = await request.multipart()

    field = await reader.next()

    if field is None:
        raise web.HTTPBadRequest(text="No uploaded file")

    filename = Path(field.filename).name

    with tempfile.TemporaryDirectory() as td:

        temp = Path(td) / filename

        async with aiofiles.open(temp, "wb") as f:
            while True:
                chunk = await field.read_chunk()

                if not chunk:
                    break

                await f.write(chunk)

        if temp.suffix.lower() == ".zip":

            with zipfile.ZipFile(temp) as z:

                for member in z.infolist():

                    if member.is_dir():
                        continue

                    suffix = Path(member.filename).suffix.lower()

                    if suffix not in ALLOWED_EXTENSIONS:
                        continue

                    dest = picture_dir / Path(member.filename).name

                    with z.open(member) as src, open(dest, "wb") as dst:
                        shutil.copyfileobj(src, dst)

        else:

            if temp.suffix.lower() not in ALLOWED_EXTENSIONS:
                raise web.HTTPBadRequest(text="Unsupported image type")

            shutil.move(temp, picture_dir / filename)

    await library.rescan()

    return web.json_response({
        "count": len(library.shuffle)
    })


###########################################################################
# DELETE /pictures/<filename>
###########################################################################

async def delete_picture(request):

    filename = request.match_info["filename"]

    deleted = await request.app[LIBRARY_KEY].delete(filename)

    if not deleted:
        raise web.HTTPNotFound()

    return web.Response(status=204)


###########################################################################

async def root(request):
    return web.HTTPFound("/static/index.html")

async def startup(app):
    await app[LIBRARY_KEY].load()


def create_app(picture_dir=PICTURE_DIR):
    app = web.Application()
    app[LIBRARY_KEY] = PictureLibrary(Path(picture_dir))
    app[THUMBNAIL_LIMIT_KEY] = asyncio.Semaphore(4)
    app.on_startup.append(startup)
    app.router.add_get("/", root)
    app.router.add_static("/static/", Path(__file__).parent / "static")
    app.router.add_get("/api/photos", list_photos)
    app.router.add_get("/api/photos/thumbnail", get_thumbnail)
    app.router.add_delete("/api/photos", delete_managed_photo)
    app.router.add_get("/pictures/next", next_picture)
    app.router.add_get("/pictures/back", previous_picture)
    app.router.add_get("/pictures/{filename}", get_picture)
    app.router.add_put("/pictures/", upload)
    app.router.add_delete("/pictures/{filename}", delete_picture)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=8080)


