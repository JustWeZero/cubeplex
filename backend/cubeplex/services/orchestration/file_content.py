"""Bounded formats for managed file reads and delivery."""

from io import BytesIO
from zipfile import ZipFile

from PIL import Image

LIMIT = 1024 * 1024
OFFICE = {
    "application/vnd.openxmlformats-officedocument." + suffix: path
    for suffix, path in (
        ("wordprocessingml.document", "word/document.xml"),
        ("spreadsheetml.sheet", "xl/workbook.xml"),
        ("presentationml.presentation", "ppt/presentation.xml"),
    )
}
TEXT = {"text/plain", "text/markdown", "text/csv"}


def validate(data: bytes, mime: str) -> None:
    if not 0 < len(data) <= LIMIT:
        raise ValueError
    if mime in TEXT:
        if "\x00" in data.decode() or data.startswith((b"%PDF-", b"PK\x03\x04")):
            raise ValueError
    elif mime in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
        with Image.open(BytesIO(data)) as image:
            if image.get_format_mimetype() != mime or image.width * image.height > 25_000_000:
                raise ValueError
            image.verify()
    elif mime == "application/pdf":
        if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
            raise ValueError
    elif mime in OFFICE:
        with ZipFile(BytesIO(data)) as archive:
            archive.getinfo("[Content_Types].xml")
            archive.getinfo(OFFICE[mime])
            if any(entry.lower().endswith("vbaproject.bin") for entry in archive.namelist()):
                raise ValueError
    else:
        raise ValueError
