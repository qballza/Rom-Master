import json
import hashlib
import logging
import os
import re
import tempfile
import time
import zipfile
from http.client import HTTPException
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPCookieProcessor, Request, build_opener
from urllib.error import HTTPError

from .catalog import AGENT, BASE, Document
from .library import EXTENSIONS, SYSTEMS, file_hashes, read_gamelist, validate_root

MAX_BYTES = 16 * 1024 ** 3
HOSTS = {"www.romspedia.com", "downloads.romspedia.com"}


def remote_url(value, kind="romspedia"):
    parts = urlsplit(value)
    host_allowed = (parts.hostname in HOSTS if kind == "romspedia" else
                    bool(parts.hostname and (parts.hostname == "archive.org" or
                                             parts.hostname.endswith(".archive.org"))))
    if (kind not in ("romspedia", "archive") or parts.scheme != "https" or not host_allowed or
            parts.username is not None or parts.password is not None or
            parts.port not in (None, 443) or parts.fragment or
            any(ord(c) < 32 for c in value)):
        raise ValueError(f"Download URLs must use the selected {kind} source's HTTPS hosts without credentials")
    return urlunsplit((parts.scheme, parts.netloc, quote(parts.path, safe="/%"),
                       parts.query, ""))


class DownloadRedirects(HTTPRedirectHandler):
    def __init__(self, kind="romspedia"):
        self.kind = kind

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return super().redirect_request(req, fp, code, msg, headers, remote_url(newurl, self.kind))


class DownloadClient:
    def __init__(self, stop_event, progress, kind="romspedia"):
        self.stop_event = stop_event
        self.progress = progress
        self.kind = kind
        self.opener = build_opener(DownloadRedirects(kind), HTTPCookieProcessor())
        self.last_request = 0

    def wait(self, seconds):
        if self.stop_event.wait(seconds):
            raise InterruptedError("Download stopped")

    def open(self, url, referer=None):
        self.wait(max(0, 3 - (time.monotonic() - self.last_request)))
        headers = {"User-Agent": AGENT, "Accept-Encoding": "identity"}
        if referer:
            headers["Referer"] = remote_url(referer, self.kind)
        self.last_request = time.monotonic()
        try:
            return self.opener.open(Request(remote_url(url, self.kind), headers=headers), timeout=30)
        except HTTPError as error:
            if self.kind == "archive" and error.code in (401, 403):
                error.close()
                raise ValueError("Archive.org requires authenticated access for this file/index. "
                                 "Browser Google login does not authenticate the background downloader; "
                                 "use an accessible source or download in your authenticated browser and rescan.") from error
            raise

    def html(self, url, referer=None):
        with self.open(url, referer) as response:
            if response.headers.get_content_type() != "text/html":
                raise ValueError("Expected a download/listing page, not an unexpected response")
            data = response.read(5 * 1024 * 1024 + 1)
            if len(data) > 5 * 1024 * 1024:
                raise ValueError("Download page exceeds the 5 MiB limit")
            return data.decode("utf-8")

    def resolve(self, rom_url, source=None):
        if self.kind == "archive":
            if source is not None and source != rom_url:
                raise ValueError("Archive downloads must use this source entry, not an alternate source")
            direct = remote_url(rom_url, "archive")
            if not urlsplit(direct).path.startswith("/download/"):
                raise ValueError("Expected an Archive.org download entry")
            return direct, direct
        if source is None:
            nodes = Document(self.html(rom_url)).root.walk()
            links = {node.attrs.get("href", "") for node in nodes if node.tag == "a"
                     and "fast" in node.text().casefold() and "download" in node.text().casefold()}
            expected = urlsplit(rom_url).path + "/download?speed=fast"
            links = {link for link in links if link in (expected, BASE + expected)}
            if len(links) != 1:
                raise ValueError("Could not identify this game's fast download button; site markup may have changed")
            source = BASE + expected
        source = remote_url(source)
        parts = urlsplit(source)
        if parts.hostname == "downloads.romspedia.com":
            return source, source
        if parts.path != urlsplit(rom_url).path + "/download":
            raise ValueError("Saved source must be this game's download page or a direct Romspedia file")
        direct, seconds = parse_countdown(self.html(source, rom_url))
        self.progress(phase="waiting", wait_seconds=seconds)
        self.wait(seconds)
        return direct, source


def parse_countdown(html):
    nodes = list(Document(html).root.walk())
    counters = [node.text() for node in nodes if node.attrs.get("id") == "odbrojuvaj"]
    timers = re.findall(r"\bvar\s+timeLeft\s*=\s*(\d+)\s*;", html)
    if (len(counters) != 1 or not counters[0].isdigit() or len(timers) != 1 or
            int(counters[0]) != int(timers[0]) or not 0 <= int(timers[0]) <= 600):
        raise ValueError("Missing or unsupported download countdown; no access controls will be bypassed")
    links = {node.attrs.get("href", "") for node in nodes if node.tag == "a"
             and urlsplit(node.attrs.get("href", "")).hostname == "downloads.romspedia.com"}
    if len(links) != 1:
        raise ValueError("Missing or ambiguous download file link")
    # The site's interval redirects on the tick after timeLeft reaches zero.
    return remote_url(links.pop()), int(timers[0]) + 1


def filename_for(url, kind="romspedia"):
    parts = urlsplit(remote_url(url, kind))
    if kind == "archive":
        if not parts.path.startswith("/download/"):
            raise ValueError("Expected an Archive.org download entry")
        member = unquote(parts.path.rsplit("/", 1)[-1])
        if any(part == ".." for part in member.split("/")) or member.startswith("/") or "\\" in member:
            raise ValueError("Unsafe archive member filename")
        name = member.rsplit("/", 1)[-1]
    elif parts.hostname != "downloads.romspedia.com" or not parts.path.startswith("/roms/"):
        raise ValueError("Expected a file on the Romspedia download host")
    else:
        name = unquote(parts.path.rsplit("/", 1)[-1])
    if (not name or len(name) > 180 or re.search(r'[<>:"/\\|?*\x00-\x1f]', name) or
            name.endswith((".", " ")) or Path(name).suffix.casefold() not in EXTENSIONS or
            name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL",
                                        *(f"COM{i}" for i in range(1, 10)),
                                        *(f"LPT{i}" for i in range(1, 10))}):
        raise ValueError("Source returned an unsupported or unsafe filename")
    return name


def validate_file(path, suffix, stop_event):
    if path.stat().st_size == 0:
        raise ValueError("Downloaded file is empty")
    with path.open("rb") as stream:
        start = stream.read(256).lstrip().lower()
    if start.startswith((b"<!doctype html", b"<html", b"<?xml", b"{\"error")):
        raise ValueError("The source returned an error/access page instead of a ROM file")
    if suffix.casefold() == ".zip":
        with zipfile.ZipFile(path) as archive:
            members = archive.infolist()
            if len(members) > 10000 or sum(m.file_size for m in members) > MAX_BYTES:
                raise ValueError("ZIP contents exceed validation limits")
            for member in members:
                with archive.open(member) as stream:
                    while stream.read(1024 * 1024):
                        if stop_event.is_set():
                            raise InterruptedError("Download validation stopped")


def index_file(db, root, path, rom, stop_event):
    info = path.stat()
    crc, sha = file_hashes(path, stop_event)
    after = path.stat()
    if (info.st_size, info.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise OSError("Downloaded file changed during hashing; retry indexing")
    relative = path.relative_to(root)
    system = relative.parts[0]
    metadata = read_gamelist(root / system).get(Path(*relative.parts[1:]).as_posix().casefold(), {})
    now = datetime.now(timezone.utc).isoformat()
    with db:
        db.execute("INSERT OR IGNORE INTO library_roots(path,status) VALUES (?,'partial')", (str(root),))
        db.execute("""INSERT INTO library_files
            (root,relative_path,system,console,title,size,mtime_ns,crc32,sha1,rom_url,
             match_status,manual_match,present,last_seen,gamelist_metadata,origin_source)
            VALUES (?,?,?,?,?,?,?,?,?,?,'manual',1,1,?,?,?)
            ON CONFLICT(root,relative_path) DO UPDATE SET
            size=excluded.size,mtime_ns=excluded.mtime_ns,crc32=excluded.crc32,sha1=excluded.sha1,
            rom_url=excluded.rom_url,match_status='manual',manual_match=1,present=1,
            last_seen=excluded.last_seen,gamelist_metadata=excluded.gamelist_metadata,
            origin_source=excluded.origin_source""",
            (str(root), str(relative), system, rom["console"], rom["title"], info.st_size,
             info.st_mtime_ns, crc, sha, rom["url"], now, json.dumps(metadata), rom["source_id"]))


def outcome(db, url, status, **values):
    now = datetime.now(timezone.utc).isoformat()
    with db:
        db.execute("""INSERT INTO downloads(rom_url,status,updated_at) VALUES (?,?,?)
            ON CONFLICT(rom_url) DO UPDATE SET status=excluded.status,error=NULL,
            updated_at=excluded.updated_at""", (url, status, now))
        for key, value in values.items():
            if key not in {"source_url", "local_path", "bytes_received", "error"}:
                raise ValueError("Invalid download outcome field")
            db.execute(f"UPDATE downloads SET {key}=? WHERE rom_url=?", (value, url))


def download_batch(db, urls, folder, stop_event, progress, metadata_path=None):
    progress(total_files=len(urls))
    root = validate_root(folder)
    if not root.is_dir():
        raise FileNotFoundError(f"Destination ROM folder is unavailable: {root}")
    clients = {}
    total_bytes = 0
    metadata_warnings = 0
    for number, url in enumerate(urls):
        if stop_event.is_set():
            raise InterruptedError("Download batch stopped")
        rom = db.execute("SELECT * FROM roms WHERE url=?", (url,)).fetchone()
        if rom is None:
            raise ValueError("Game is no longer in the catalog")
        source_record = db.execute("SELECT * FROM catalog_sources WHERE id=?", (rom["source_id"],)).fetchone()
        if source_record is None:
            raise ValueError("Game's catalog source is unavailable")
        if rom["source_id"] not in clients:
            clients[rom["source_id"]] = DownloadClient(stop_event, progress, kind=source_record["kind"])
        client = clients[rom["source_id"]]
        previous_download = db.execute("SELECT * FROM downloads WHERE rom_url=?", (url,)).fetchone()
        outcome(db, url, "running", bytes_received=0, local_path=None)
        progress(current_title=rom["title"], files_processed=number, phase="resolving",
                 file_bytes=0, expected_bytes=None, wait_seconds=0, source_name=source_record["name"])
        temporary = None
        try:
            existing = db.execute("SELECT * FROM library_files WHERE rom_url=? AND present=1", (url,))
            for record in existing:
                path = Path(record["root"]) / record["relative_path"]
                if path.is_file():
                    outcome(db, url, "skipped", local_path=str(path))
                    break
            else:
                system = next((key for key, value in SYSTEMS.items() if value == rom["console"]), rom["console"])
                if not re.fullmatch(r"[a-z0-9-]+", system):
                    raise ValueError("Unsupported destination console name")
                directory = root / system
                directory.mkdir(exist_ok=True)
                if directory.is_symlink() or directory.is_junction():
                    raise ValueError("Destination console directory must not be a link or junction")
                saved = db.execute("SELECT source_url FROM download_sources WHERE rom_url=?", (url,)).fetchone()
                direct, source = client.resolve(url, saved["source_url"] if saved else None)
                path = directory / filename_for(direct, source_record["kind"])
                if path.exists():
                    indexed = db.execute("SELECT origin_source FROM library_files WHERE root=? AND relative_path=?",
                                         (str(root), str(path.relative_to(root)))).fetchone()
                    known_other_origin = indexed is not None and indexed["origin_source"] != rom["source_id"]
                    unknown_archive_origin = (indexed is None and source_record["kind"] == "archive" and
                                              not (previous_download and previous_download["local_path"] == str(path)))
                    if known_other_origin or unknown_archive_origin:
                        tag = hashlib.sha256(rom["source_id"].encode()).hexdigest()[:8]
                        path = path.with_name(f"{path.stem[:150]} [{tag}]{path.suffix}")
                        if path.exists():
                            other = db.execute("""SELECT origin_source FROM library_files
                                WHERE root=? AND relative_path=?""",
                                (str(root), str(path.relative_to(root)))).fetchone()
                            retry_path = previous_download and previous_download["local_path"] == str(path)
                            if not (other and other["origin_source"] == rom["source_id"]) and not retry_path:
                                raise FileExistsError("Source-specific destination already exists with unknown/different origin")
                outcome(db, url, "running", source_url=source, local_path=str(path))
                if path.is_symlink():
                    raise ValueError("Destination file must not be a symbolic link")
                if not path.exists():
                    descriptor, name = tempfile.mkstemp(prefix=".rom-catalog-", suffix=".part", dir=directory)
                    temporary = Path(name)
                    received = 0
                    progress(phase="downloading", wait_seconds=0)
                    with os.fdopen(descriptor, "wb") as output, client.open(direct, source) as response:
                        if response.headers.get_content_type() in ("text/html", "application/json", "text/plain"):
                            raise ValueError("Download host returned a page instead of a ROM file")
                        expected = response.headers.get("Content-Length")
                        expected = int(expected) if expected is not None else None
                        if expected is not None and not 0 < expected <= MAX_BYTES:
                            raise ValueError("Download size exceeds the 16 GiB limit or is empty")
                        while chunk := response.read(1024 * 1024):
                            if stop_event.is_set():
                                raise InterruptedError("Download stopped")
                            received += len(chunk)
                            if received > MAX_BYTES:
                                raise ValueError("Download exceeds the 16 GiB limit")
                            output.write(chunk)
                            progress(bytes_read=total_bytes + received, file_bytes=received,
                                     expected_bytes=expected)
                        if expected is not None and received != expected:
                            raise ValueError("Incomplete download: received size does not match Content-Length")
                    progress(phase="validating")
                    validate_file(temporary, path.suffix, stop_event)
                    if stop_event.is_set():
                        raise InterruptedError("Download stopped")
                    if os.name == "nt":
                        os.rename(temporary, path)
                    else:
                        os.link(temporary, path)
                        temporary.unlink()
                    temporary = None
                    total_bytes += received
                    status = "completed"
                else:
                    validate_file(path, path.suffix, stop_event)
                    status = "skipped"
                progress(phase="indexing")
                index_file(db, root, path, rom, stop_event)
                outcome(db, url, status, bytes_received=path.stat().st_size)
                with db:
                    db.execute("""INSERT OR IGNORE INTO download_sources VALUES (?,?,?)""",
                               (url, source, "User confirmed authorization in download controls"))
        except (OSError, ValueError, zipfile.BadZipFile, RuntimeError, HTTPException) as error:
            outcome(db, url, "stopped" if isinstance(error, InterruptedError) else "failed", error=str(error))
            logging.exception("Download failed for %s", rom["title"])
            raise
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        if metadata_path is not None:
            from .metadata import stage_game
            warning = stage_game(db, metadata_path, url, path, stop_event, progress)
            metadata_warnings += bool(warning)
        progress(files_processed=number + 1, bytes_read=total_bytes, phase="completed",
                 metadata_warnings=metadata_warnings)
