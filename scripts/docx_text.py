"""Read paragraph text from a DOCX without requiring Microsoft Word."""
from __future__ import annotations

import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def read_docx_text(path: Path) -> str:
    """Return non-empty Word paragraphs in document order; reject malformed files."""
    with zipfile.ZipFile(path) as archive:
        xml = archive.read("word/document.xml")
    document = ET.fromstring(xml)
    paragraphs: list[str] = []
    for paragraph in document.iter(f"{{{W_NS}}}p"):
        text = "".join(node.text or "" for node in paragraph.iter(f"{{{W_NS}}}t"))
        if text:
            paragraphs.append(text)
    return "\n".join(paragraphs)
