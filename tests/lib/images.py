from io import BytesIO

from PIL import Image


def encode(image: Image.Image, fmt: str = "PNG", **params: object) -> bytes:
    out = BytesIO()
    image.save(out, format=fmt, **params)
    return out.getvalue()


def png(shade: int = 0, size: tuple[int, int] = (2, 2)) -> bytes:
    """A small PNG; different shades give different bytes."""
    return encode(Image.new("RGB", size, (shade, shade, shade)))


def jpeg(shade: int = 0) -> bytes:
    return encode(Image.new("RGB", (2, 2), (shade, shade, shade)), "JPEG")
