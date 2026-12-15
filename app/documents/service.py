from threading import Lock
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from email.message import Message
from io import BytesIO
from pathlib import Path, PurePosixPath
import os
import re
import shutil
import stat
import subprocess
import tempfile
from urllib.parse import urlsplit
from zipfile import ZipFile

import pymupdf as fitz
import openpyxl
import rarfile
import xlrd
from bs4 import BeautifulSoup
from defusedxml.ElementTree import fromstring
from docx import Document

from app.core.models import utcnow
from app.core.network import MAX_DOCUMENT, SourceError
from app.database.store import digest
from app.sources.eis import EIS_HOSTS

MAX_UNPACKED = 64 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 160
MAX_PDF_PAGES = 100
MAX_OCR_PAGES = 18
MAX_EXTRACTED_CHARS = 600000
IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
SUPPORTED = IMAGE_SUFFIXES | {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".xml", ".html",
                             ".htm", ".txt", ".csv", ".zip", ".rar"}
EXTRACTION_VERSION = "doc-v5"


@dataclass
class Section:
    document: str
    location: str
    text: str
    table: list[list[str]] | None = None
    url: str | None = None


@dataclass
class Budget:
    n: int = 0
    size: int = 0
    ocr: int = 0

    def add(self, name, size):
        self.n += 1
        self.size += size
        path = PurePosixPath(name.replace(chr(92), "/"))
        if path.is_absolute() or ".." in path.parts or re.match(r"^[A-Za-z]:|^[/\\]", name):
            raise ValueError("Небезопасный путь во вложении архива")
        if self.n > MAX_ARCHIVE_MEMBERS or self.size > MAX_UNPACKED:
            raise ValueError("Превышен лимит распаковки архива")


def guess_name(original, mime, body):
    if Path(original).suffix.casefold() in SUPPORTED:
        return original
    mime = (mime or "").split(";")[0]
    suffix = {
        "application/pdf": ".pdf", "application/zip": ".zip", "application/x-rar-compressed": ".rar",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": ".xlsx",
        "application/msword": ".doc", "application/vnd.ms-excel": ".xls", "text/plain": ".txt",
        "application/xml": ".xml", "text/xml": ".xml", "image/png": ".png", "image/jpeg": ".jpg",
        "image/tiff": ".tif",
    }.get(mime)
    if body.startswith(b"%PDF"):
        suffix = ".pdf"
    if body.startswith(b"PK\x03\x04"):
        with ZipFile(BytesIO(body)) as archive:
            names = archive.namelist()
            suffix = ".docx" if "word/document.xml" in names else ".xlsx" if "xl/workbook.xml" in names else ".zip"
    if body.startswith(b"Rar!"):
        suffix = ".rar"
    return original + (suffix or "")


def ocr(body, budget, tessdata=None):
    if budget.ocr >= MAX_OCR_PAGES:
        raise ValueError("Число сканированных страниц превышает лимит OCR")
    budget.ocr += 1
    binary = shutil.which("tesseract")
    if not binary:
        raise ValueError("Tesseract недоступен")
    command = [binary, "stdin", "stdout", "-l", "rus"]
    if tessdata and (tessdata / "rus.traineddata").exists():
        command.extend(["--tessdata-dir", str(tessdata)])
    try:
        result = subprocess.run(command, input=body, capture_output=True, timeout=30, check=True)
    except (subprocess.SubprocessError, OSError):
        raise ValueError("OCR недоступен или не завершился. Проверьте языковой пакет rus.") from None
    return result.stdout.decode("utf-8", errors="replace")


def formatted_table(rows):
    return "\n".join(" | ".join(row) for row in rows)


def parse_html(body, name):
    soup = BeautifulSoup(body, "html.parser")
    for tag in soup(["script", "style", "noscript", "iframe", "object"]):
        tag.decompose()
    results = []
    for number, table in enumerate(soup.find_all("table"), 1):
        if table.parent is None:
            continue
        rows = [[entry.get_text(" ", strip=True) for entry in row.find_all(["td", "th"], recursive=False)]
                for row in table.find_all("tr") if row.find_parent("table") is table]
        if rows:
            results.append(Section(name, f"Таблица {number}", formatted_table(rows), rows))
        table.extract()
    results.append(Section(name, "Текст HTML", soup.get_text("\n", strip=True)))
    return results


def validate_office_archive(data, budget):
    with ZipFile(BytesIO(data)) as archive:
        for member in archive.infolist():
            budget.add(member.filename, member.file_size)
            if stat.S_ISLNK(member.external_attr >> 16):
                raise ValueError("Ссылки во вложениях запрещены")


def extract(data, name, budget=None, depth=0, tessdata=None):
    budget = budget or Budget()
    if depth > 3 or len(data) > MAX_DOCUMENT:
        raise ValueError("Превышен лимит вложенности или размера документа")
    suffix = Path(name).suffix.casefold()
    if suffix in {".docx", ".xlsx"}:
        validate_office_archive(data, budget)
    if suffix == ".pdf":
        sections = []
        with fitz.open(stream=data, filetype="pdf") as doc:
            if len(doc) > MAX_PDF_PAGES:
                raise ValueError("PDF превышает лимит страниц")
            for page in doc:
                label = f"Страница {page.number + 1}"
                native = page.get_text(sort=True)
                if not native.strip():
                    if page.rect.width * page.rect.height > 4_000_000:
                        raise ValueError("Превышена допустимая площадь страницы OCR")
                    raster = page.get_pixmap(matrix=fitz.Matrix(1.7, 1.7))
                    native = ocr(raster.tobytes("png"), budget, tessdata)
                sections.append(Section(name, label, native))
                for number, table in enumerate(page.find_tables().tables, 1):
                    rows = [[str(value or "") for value in row] for row in table.extract()]
                    sections.append(Section(name, f"{label}, таблица {number}", formatted_table(rows), rows))
        return sections
    if suffix == ".docx":
        doc = Document(BytesIO(data))
        result = [Section(name, "Текст DOCX", "\n".join(p.text for p in doc.paragraphs))]
        for index, table in enumerate(doc.tables, 1):
            rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            result.append(Section(name, f"Таблица {index}", formatted_table(rows), rows))
        return result
    if suffix in {".xlsx", ".xls"}:
        if suffix == ".xlsx":
            book = openpyxl.load_workbook(BytesIO(data), read_only=True, data_only=True, keep_links=False)
            try:
                sheets = []
                for sheet in book:
                    if (sheet.max_row or 0) > 4000 or (sheet.max_column or 0) > 100:
                        raise ValueError("Таблица превышает 4000 строк или 100 столбцов")
                    sheets.append((sheet.title, [[str(cell if cell is not None else "") for cell in row]
                                                for row in sheet.iter_rows(max_row=sheet.max_row, max_col=sheet.max_column, values_only=True)]))
            finally:
                book.close()
        else:
            book = xlrd.open_workbook(file_contents=data)
            sheets = []
            for sheet in book.sheets():
                if sheet.nrows > 4000 or sheet.ncols > 100:
                    raise ValueError("Таблица превышает 4000 строк или 100 столбцов")
                sheets.append((sheet.name, [[str(cell) for cell in sheet.row_values(i)] for i in range(sheet.nrows)]))
        return [Section(name, f"Лист {title}", formatted_table(rows), rows) for title, rows in sheets]
    if suffix == ".doc":
        antiword = shutil.which("antiword")
        textutil = shutil.which("textutil") if not antiword else None
        if not (antiword or textutil):
            raise ValueError("Для DOC требуется antiword или textutil")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "document.doc"
            path.write_bytes(data)
            command = (
                [antiword, str(path)] if antiword else
                [textutil, "-convert", "txt", "-stdout", "-encoding", "UTF-8", str(path)]
            )
            output = subprocess.run(command, capture_output=True, timeout=20, check=True)
        return [Section(name, "Текст DOC", output.stdout.decode("utf-8", errors="replace"))]
    if suffix == ".xml":
        root = fromstring(data)
        return [Section(name, "XML", "\n".join(f"{e.tag.split('}')[-1]}: {e.text.strip()}"
                                               for e in root.iter() if e.text and e.text.strip()))]
    if suffix in {".html", ".htm"}:
        return parse_html(data, name)
    if suffix in {".txt", ".csv"}:
        import csv
        for encoding in ("utf-8-sig", "cp1251"):
            try:
                decoded = data.decode(encoding)
                break
            except UnicodeDecodeError:
                decoded = data.decode("utf-8", errors="replace")
        rows = None
        if suffix == ".csv":
            try:
                dialect = csv.Sniffer().sniff(decoded[:2500], delimiters=";,\t")
                rows = list(csv.reader(decoded.splitlines(), dialect))
            except csv.Error:
                pass
        return [Section(name, "Текст", decoded, rows)]
    if suffix in IMAGE_SUFFIXES:
        return [Section(name, "Изображение, OCR", ocr(data, budget, tessdata))]
    if suffix in {".zip", ".rar"}:
        factory = ZipFile if suffix == ".zip" else rarfile.RarFile
        sections = []
        with factory(BytesIO(data)) as archive:
            files = archive.infolist()
            for member in files:
                budget.add(member.filename, member.file_size)
                is_link = stat.S_ISLNK(member.external_attr >> 16) if suffix == ".zip" else member.is_symlink() or bool(getattr(member, "file_redir", None))
                if is_link:
                    raise ValueError("Ссылки во вложениях запрещены")
            for member in files:
                if Path(member.filename).suffix.casefold() not in SUPPORTED or not member.file_size:
                    continue
                try:
                    with archive.open(member) as file:
                        body = file.read(MAX_DOCUMENT + 1)
                    sections.extend(extract(body, f"{name}/{member.filename}", budget, depth + 1, tessdata))
                except (rarfile.Error, OSError, RuntimeError) as exc:
                    raise ValueError(f"Вложение не прочитано: {type(exc).__name__}") from None
        if not sections:
            raise ValueError("В архиве отсутствуют поддерживаемые документы")
        return sections
    raise ValueError("Неподдерживаемый тип документа")


_extract_lock = Lock()


class Documents:
    def __init__(self, store, network, settings):
        self.store = store
        self.network = network
        self.settings = settings

    def get(self, notice):
        sections, errors = [], []
        pool = getattr(self, "pool", None)
        jobs = (pool.map(lambda ref: self._one(notice, ref), notice.documents) if pool
                else (self._one(notice, ref) for ref in notice.documents))
        for parts, failures in jobs:
            sections.extend(parts)
            errors.extend(failures)
        return sections, errors

    def _one(self, notice, ref):
        sections, errors = [], []
        key = str(ref.url or ref.blob)
        previous = self.store.document(notice.number, key)
        sha = previous["sha"] if previous else None
        try:
            if ref.blob:
                sha, name = ref.blob, ref.name
                blob = (self.store.blobs / sha).read_bytes()
                self.store.put_document(notice.number, key, sha, name, revision=ref.revision)
            else:
                sha, name, blob = self._fetch(notice, ref, key, previous)
            filename = guess_name(name, None, blob)
            suffix = Path(filename).suffix.casefold()
            cache_key = digest(f"{EXTRACTION_VERSION}|{sha}|{suffix}")
            with _extract_lock:
                cached = self.store.cache_get("document_text", cache_key)
                if cached is None:
                    parsed = extract(blob, "document" + suffix, tessdata=self.store.base / "tessdata")
                    if sum(len(item.text) for item in parsed) > MAX_EXTRACTED_CHARS:
                        raise ValueError("Текст файла превышает лимит для анализа")
                    cached = [asdict(item) for item in parsed]
                    self.store.cache_put("document_text", cache_key, cached, 24 * 365)
            for item in cached:
                document = filename + item["document"].removeprefix("document" + suffix)
                sections.append(Section(**{**item, "document": document, "url": str(ref.url) if ref.url else None}))
        except SourceError as exc:
            errors.append(f"{ref.name}: {exc}")
            if exc.paused:
                self.store.set_source("Документы ЕИС" if urlsplit(key).hostname in EIS_HOSTS else "Документы",
                                      "paused", str(exc))
            self.store.put_document(notice.number, key, sha, ref.name, revision=ref.revision, error=str(exc))
        except (ValueError, OSError, RuntimeError, subprocess.SubprocessError, SyntaxError) as exc:
            errors.append(f"{ref.name}: {str(exc)[:240]}")
            self.store.put_document(notice.number, key, sha, ref.name, revision=ref.revision, error=str(exc)[:240])
        except Exception as exc:
            errors.append(f"{ref.name}: {type(exc).__name__}")
            self.store.put_document(notice.number, key, sha, ref.name, revision=ref.revision, error=type(exc).__name__)
        return sections, errors

    def _fetch(self, notice, ref, key, previous):
        source_name = "Документы ЕИС" if urlsplit(key).hostname in EIS_HOSTS else "Документы"
        if self.store.paused(source_name):
            raise SourceError("Загрузка приостановлена до ручного возобновления", paused=True)
        available = previous and previous["sha"] and (self.store.blobs / previous["sha"]).exists()
        same = available and previous["revision"] == ref.revision
        if same and not previous["error"] and (
            ref.revision or (not previous["etag"] and not previous["modified"] and
                datetime.fromisoformat(previous["checked"]) > utcnow() - timedelta(hours=self.settings.document_cache_hours))
        ):
            return previous["sha"], previous["name"], (self.store.blobs / previous["sha"]).read_bytes()
        conditional = {}
        if same and previous["etag"]:
            conditional["If-None-Match"] = previous["etag"]
        if same and previous["modified"]:
            conditional["If-Modified-Since"] = previous["modified"]
        response = self.network.get(key, limit=MAX_DOCUMENT, headers=conditional, trusted_hosts=EIS_HOSTS)
        if response.status_code == 304 and available:
            self.store.put_document(notice.number, key, previous["sha"], previous["name"], previous["mime"],
                                    previous["etag"], previous["modified"], ref.revision)
            return previous["sha"], previous["name"], (self.store.blobs / previous["sha"]).read_bytes()
        self.store.count("downloads")
        mime = response.headers.get("content-type")
        meta = Message()
        meta["content-disposition"] = response.headers.get("content-disposition", "")
        incoming = meta.get_filename()
        name = guess_name(incoming or ref.name, mime, response.content)
        if mime and mime.startswith("text/html") and Path(name).suffix.casefold() not in {".html", ".htm"}:
            raise SourceError("Вместо скачивания документа получена страница HTML")
        sha = self.store.save_blob(response.content)
        self.store.put_document(notice.number, key, sha, name, mime,
                                response.headers.get("etag"), response.headers.get("last-modified"), ref.revision)
        return sha, name, response.content
