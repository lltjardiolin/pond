"""Small attachment samples generated in the tests (no binaries are committed): good files of each kind and the
known-bad corpus of Review Focus 1 (zip bomb, recursive entities, deep nesting, truncated PDF, macros)."""
import io
import struct
import zipfile
import zlib


def pdf(pages: list[str] | None = None) -> bytes:
    """A valid PDF with one text line per page (Helvetica), correct xref offsets."""
    pages = pages if pages is not None else ["Hello from a PDF"]
    n = len(pages)
    objs: list[bytes] = []
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    objs.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objs.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    font = 3 + 2 * n
    for i, text in enumerate(pages):
        content = f"BT /F1 12 Tf 72 712 Td ({text}) Tj ET".encode()
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {4 + 2 * i} 0 R "
                    f"/Resources << /Font << /F1 {font} 0 R >> >> >>".encode())
        objs.append(b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(out.tell())
        out.write(f"{i} 0 obj\n".encode() + body + b"\nendobj\n")
    xref = out.tell()
    out.write(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(b"trailer\n<< /Size " + str(len(objs) + 1).encode() + b" /Root 1 0 R >>\n")
    out.write(f"startxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


CT_DOCX = ('<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
           'content-types"><Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-'
           'officedocument.wordprocessingml.document.main+xml"/></Types>')
CT_DOCM = CT_DOCX.replace("application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
                          "application/vnd.ms-word.document.macroEnabled.main+xml")
CT_XLSX = ('<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/'
           'content-types"><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-'
           'officedocument.spreadsheetml.sheet.main+xml"/></Types>')
W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
S = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'


def zip_of(members: dict[str, bytes | str], *, compression=zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression) as zf:
        for name, data in members.items():
            zf.writestr(name, data.encode() if isinstance(data, str) else data)
    return buf.getvalue()


def document_xml(paragraphs: list[str]) -> str:
    body = "".join(f"<w:p><w:r><w:t>{p}</w:t></w:r></w:p>" for p in paragraphs)
    return f'<?xml version="1.0" encoding="UTF-8"?><w:document {W}><w:body>{body}</w:body></w:document>'


def docx(paragraphs: list[str] | None = None, *, extra: dict | None = None, document: str | None = None,
         content_types: str = CT_DOCX, header: str | None = None, compression=zipfile.ZIP_DEFLATED) -> bytes:
    members = {"[Content_Types].xml": content_types,
               "word/document.xml": document if document is not None else document_xml(paragraphs or ["Hello DOCX"])}
    if header is not None:
        members["word/header1.xml"] = (f'<?xml version="1.0" encoding="UTF-8"?><w:hdr {W}><w:p><w:r><w:t>{header}'
                                       f'</w:t></w:r></w:p></w:hdr>')
    members.update(extra or {})
    return zip_of(members, compression=compression)


def macro_docx() -> bytes:
    return docx(["Enable content please"], extra={"word/vbaProject.bin": b"\xd0\xcf\x11\xe0macro"},
                content_types=CT_DOCM)


def embedded_docx() -> bytes:
    return docx(["See the object"], extra={"word/embeddings/oleObject1.bin": b"\xd0\xcf\x11\xe0ole"})


def entity_docx() -> bytes:
    """Billion laughs in word/document.xml."""
    lol = ('<?xml version="1.0"?><!DOCTYPE lolz [<!ENTITY lol "lol">'
           + "".join(f'<!ENTITY lol{i} "{("&lol" + (str(i - 1) if i > 1 else "") + ";") * 10}">' for i in range(1, 10))
           + f']><w:document {W}><w:body><w:p><w:r><w:t>&lol9;</w:t></w:r></w:p></w:body></w:document>')
    return docx(document=lol)


def deep_docx(depth: int = 100_000) -> bytes:
    inner = "<a>" * depth + "</a>" * depth
    # stored, not deflated: the nesting itself is under test, not the compression ratio
    return docx(document=f'<?xml version="1.0"?><w:document {W}><w:body>{inner}</w:body></w:document>',
                compression=zipfile.ZIP_STORED)


def zip_bomb_docx() -> bytes:
    """A 40 MB run of zeros compressed to a few KB (ratio far over 100)."""
    return docx(["small"], extra={"word/media/zeros.xml": b"\0" * (40 * 1024 * 1024)})


def lying_zip() -> bytes:
    """word/document.xml claims 10 bytes in both headers but inflates to about 5 MB (a lying size): the bounded
    read stops after 11 bytes and the archive is refused as damaged, never inflated."""
    big = "<w:p/>" * (5 * 1024 * 1024 // 6)
    data = bytearray(docx(document=f'<?xml version="1.0"?><w:document {W}><w:body>{big}</w:body></w:document>'))
    name = b"word/document.xml"
    # (signature, offset of the file-name length, offset of the file name, offset of the uncompressed size)
    for sig, len_off, name_off, size_off in ((b"PK\x03\x04", 26, 30, 22), (b"PK\x01\x02", 28, 46, 24)):
        pos = 0
        while (pos := data.find(sig, pos)) != -1:
            fn_len = struct.unpack("<H", bytes(data[pos + len_off:pos + len_off + 2]))[0]
            if bytes(data[pos + name_off:pos + name_off + fn_len]) == name:
                data[pos + size_off:pos + size_off + 4] = struct.pack("<I", 10)
            pos += 4
    return bytes(data)


def traversal_zip() -> bytes:
    return docx(["x"], extra={"../../etc/evil.xml": "<x/>"})


def xlsx(sheets: list[list[list]] | None = None, *, formula: bool = False) -> bytes:
    """Sheets of rows; strings go to sharedStrings, numbers inline. `formula`: one cell with a formula whose cached
    value is 42 (the formula text must never appear)."""
    sheets = sheets if sheets is not None else [[["Name", "Amount"], ["Rent", 1200]]]
    strings: list[str] = []
    members: dict[str, str] = {"[Content_Types].xml": CT_XLSX,
                               "xl/workbook.xml": f'<?xml version="1.0"?><workbook {S}><sheets/></workbook>'}
    for si, rows in enumerate(sheets, 1):
        xml_rows = []
        for ri, row in enumerate(rows, 1):
            cells = []
            for ci, value in enumerate(row):
                ref = f"{chr(65 + ci)}{ri}"
                if isinstance(value, str):
                    strings.append(value)
                    cells.append(f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>')
                else:
                    cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            if formula and si == 1 and ri == 1:
                cells.append(f'<c r="{chr(65 + len(row))}1"><f>SECRETFORMULA(A1)</f><v>42</v></c>')
            xml_rows.append(f'<row r="{ri}">{"".join(cells)}</row>')
        members[f"xl/worksheets/sheet{si}.xml"] = (f'<?xml version="1.0"?><worksheet {S}><sheetData>'
                                                    f'{"".join(xml_rows)}</sheetData></worksheet>')
    sst = "".join(f"<si><t>{s}</t></si>" for s in strings)
    members["xl/sharedStrings.xml"] = f'<?xml version="1.0"?><sst {S}>{sst}</sst>'
    return zip_of(members)


def png(width: int = 1920, height: int = 1080) -> bytes:
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    chunk = lambda t, d: struct.pack(">I", len(d)) + t + d + struct.pack(">I", zlib.crc32(t + d))  # noqa: E731
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(b"\0" * 4)) + chunk(b"IEND", b"")


def jpg(width: int = 640, height: int = 480) -> bytes:
    app0 = b"\xff\xe0" + struct.pack(">H", 16) + b"JFIF\0\x01\x01\0\0\x01\0\x01\0\0"
    sof = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    return b"\xff\xd8" + app0 + sof + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00" + b"\x00" * 16 + b"\xff\xd9"


def encrypted_pdf(user_password: str, text: str = "Encrypted text") -> bytes:
    """A real encrypted PDF (AES-128) written by pypdf; an empty user password = owner-password only."""
    from pypdf import PdfReader, PdfWriter
    writer = PdfWriter(clone_from=PdfReader(io.BytesIO(pdf([text]))))
    writer.encrypt(user_password=user_password, owner_password="owner-secret", algorithm="AES-128")
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def repetitive_docx(paragraphs: int = 2000) -> bytes:
    """A small legitimate document whose XML repeats one sentence: far over 100:1, but only a few KB."""
    return docx(["The quick brown fox jumps over the lazy dog."] * paragraphs)


def many_small_bombs() -> bytes:
    """Members each under 1 MiB but together tens of MB of zeros: the archive-total ratio refuses it."""
    return docx(["x"], extra={f"word/media/z{i}.xml": b"\0" * (900 * 1024) for i in range(50)})
