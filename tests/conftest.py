import io
import zipfile
from pathlib import Path

import pytest
from PIL import Image

LOREM = (
    "Frodo walked along the road towards the Shire. The sun was low and the hobbits "
    "were tired after a long day of walking through the green hills and quiet woods."
)

CONTAINER = """<?xml version="1.0"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles><rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/></rootfiles>
</container>"""


def make_epub(path: Path, docs: list[str], title="The Test Book", css="", drm=False, image=True) -> Path:
    """docs: XHTML bodies in reading order."""
    items = "".join(
        f'<item id="d{i}" href="text/ch {i}.xhtml" media-type="application/xhtml+xml"/>' for i in range(len(docs))
    )
    spine = "".join(f'<itemref idref="d{i}"/>' for i in range(len(docs)))
    opf = f"""<?xml version="1.0"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/"><dc:title>{title}</dc:title></metadata>
  <manifest>{items}
    <item id="img" href="img/pic.png" media-type="image/png"/>
    <item id="css" href="style.css" media-type="text/css"/>
  </manifest>
  <spine>{spine}</spine>
</package>"""
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("mimetype", "application/epub+zip")
        z.writestr("META-INF/container.xml", CONTAINER)
        if drm:
            z.writestr(
                "META-INF/encryption.xml",
                '<encryption><EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/></encryption>',
            )
        z.writestr("OEBPS/content.opf", opf)
        for i, body in enumerate(docs):
            z.writestr(
                f"OEBPS/text/ch {i}.xhtml",
                f'<html xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title></head><body>{body}</body></html>',
            )
        if image:
            buf = io.BytesIO()
            Image.new("RGB", (400, 200), (10, 120, 200)).save(buf, "PNG")
            z.writestr("OEBPS/img/pic.png", buf.getvalue())
        z.writestr("OEBPS/style.css", css)
    return path


BOOK_DOCS = [
    f'<h1>Chapter One</h1><p>{LOREM}</p><pre>print("hello")</pre><img src="../img/pic.png"/>',
    f"<p>{LOREM}</p><p>Another paragraph about Frodo.</p>",
    f"<h1>Chapter Two</h1><p>{LOREM}</p>",
]


@pytest.fixture
def book_epub(tmp_path: Path) -> Path:
    return make_epub(tmp_path / "book.epub", BOOK_DOCS)


def segments_of(path: Path, max_chars=1500):
    from epub_translator.ingestion import EpubBook
    from epub_translator.translation.domain import segment_blocks

    with EpubBook(path) as book:
        return list(segment_blocks(book.blocks(), max_chars))
