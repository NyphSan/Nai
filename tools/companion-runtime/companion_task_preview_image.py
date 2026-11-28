"""Produce a bounded visual derivative from an already verified drawing."""

from io import BytesIO
import sys

from PIL import Image, ImageOps

MAX_SOURCE = 25 * 1024 * 1024
MAX_PREVIEW = 3 * 1024 * 1024
MAX_PIXELS = 16_000_000


def make_preview(raw: bytes) -> bytes:
    if not 0 < len(raw) <= MAX_SOURCE:
        raise ValueError("image_size_invalid")
    try:
        with Image.open(BytesIO(raw)) as source:
            if source.format not in {"PNG", "JPEG"} or source.width * source.height > MAX_PIXELS:
                raise ValueError("image_invalid")
            source.load()
            image = ImageOps.exif_transpose(source).convert("RGBA")
    except Image.DecompressionBombError as error:
        raise ValueError("image_invalid") from error
    image.thumbnail((1600, 1600))
    # A preview preserves source composition and retains transparent regions
    # where possible. If PNG encoding exceeds transport capacity, use JPEG.
    output = BytesIO()
    image.save(output, "PNG")
    if output.tell() <= MAX_PREVIEW:
        return output.getvalue()
    background = Image.new("RGB", image.size, "white")
    background.paste(image, mask=image.getchannel("A"))
    output = BytesIO()
    background.save(output, "JPEG", quality=84)
    if output.tell() > MAX_PREVIEW:
        raise ValueError("preview_bytes_limit")
    return output.getvalue()


if __name__ == "__main__":
    try:
        sys.stdout.buffer.write(make_preview(sys.stdin.buffer.read(MAX_SOURCE + 1)))
    except (OSError, ValueError, Image.DecompressionBombError):
        raise SystemExit(1)
