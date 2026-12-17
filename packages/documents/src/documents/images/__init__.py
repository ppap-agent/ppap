"""Visible image pixels used by visual readers and stamp detection."""

from PIL import Image


def visible_rgb(image: Image.Image) -> Image.Image:
    """Flatten transparency onto document paper before dropping alpha or resizing."""
    if not image.has_transparency_data:
        return image.convert("RGB")
    layer = image.convert("RGBA")
    paper = Image.new("RGB", image.size, "white")
    paper.paste(layer, mask=layer.getchannel("A"))
    return paper
