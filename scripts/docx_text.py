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


def write_episode_docx(path: Path, people: list[str], scenes: list[str], plot: str) -> None:
    """Write an editable Word document, with no Office or third-party runtime."""
    from xml.sax.saxutils import escape
    paragraphs = []
    for title, lines in [('出场人物', people), ('场景描述', scenes), ('本集完整剧情', [plot])]:
        for i, text in enumerate([title, *lines]):
            style = '<w:b/><w:color w:val="165960"/><w:sz w:val="30"/>' if i == 0 else '<w:color w:val="202C37"/><w:sz w:val="23"/>'
            paragraphs.append('<w:p><w:pPr>' + ('<w:keepNext/>' if i == 0 else '') +
                              f'<w:spacing w:before="{200 if i == 0 else 0}" w:after="90" w:line="360" w:lineRule="auto"/>'
                              '</w:pPr><w:r><w:rPr><w:rFonts w:ascii="Calibri" w:eastAsia="Microsoft YaHei"/>'
                              f'{style}</w:rPr><w:t>{escape(text)}</w:t></w:r></w:p>')
    with zipfile.ZipFile(path, 'x', compression=zipfile.ZIP_DEFLATED) as doc:
        doc.writestr('[Content_Types].xml', '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                     '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                     '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>')
        doc.writestr('_rels/.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                     '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/></Relationships>')
        doc.writestr('word/document.xml', f'<w:document xmlns:w="{W_NS}"><w:body>' + ''.join(paragraphs) +
                     '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/><w:pgMar w:top="1100" w:bottom="1100" w:left="1250" w:right="1250"/></w:sectPr></w:body></w:document>')
