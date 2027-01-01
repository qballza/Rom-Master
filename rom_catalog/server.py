import csv
import io
import json
import logging
import re
import sqlite3
import threading
import subprocess
import zipfile
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.error import HTTPError, URLError

from .catalog import connect, crawl
from .enrichment import enrich
from .library import attach_downloads, scan_library, validate_root
from .downloads import download_batch
from .sources import archive_definition, register_archive, import_archive_console
from .metadata import apply_staged, stage_game

STATIC = Path(__file__).resolve().parent / "static"
RECORDS_SQL = """SELECT roms.*, download_sources.source_url AS download_url,
    download_sources.permission_reference, enrichments.metadata,
    enrichments.metadata_at, enrichments.artwork_status, enrichments.artwork,
    catalog_sources.name AS source_name,catalog_sources.url AS source_url,
    catalog_sources.kind AS source_kind
    FROM roms LEFT JOIN download_sources ON download_sources.rom_url=roms.url
    LEFT JOIN enrichments ON enrichments.rom_url=roms.url
    JOIN catalog_sources ON catalog_sources.id=roms.source_id"""


def rows_as_records(rows):
    return [{**dict(row), "tags": json.loads(row["tags"]), "selected": bool(row["selected"]),
             "rights_status": "user_confirmed" if row["download_url"] else "unverified",
             "catalog_source": {"id": row["source_id"], "name": row["source_name"],
                                "url": row["source_url"], "kind": row["source_kind"]},
             "metadata": json.loads(row["metadata"]) if row["metadata"] else None,
             "artwork": {**json.loads(row["artwork"] or "{}"),
                         "status": row["artwork_status"] or "pending"}}
            for row in rows]


def validate_source(value):
    if not isinstance(value.get("url"), str):
        raise ValueError("Expected catalog URL string")
    if value.get("remove") is True:
        return
    source = value.get("download_url")
    reference = value.get("permission_reference")
    if not isinstance(source, str) or not 1 <= len(source) <= 2000:
        raise ValueError("Download source URL must contain 1-2000 characters")
    parts = urlsplit(source)
    if (parts.scheme != "https" or not parts.hostname or parts.username is not None or
            parts.password is not None or any(c.isspace() or ord(c) < 32 for c in source)):
        raise ValueError("Use an absolute HTTPS source URL without credentials or whitespace")
    if parts.port == 0:
        raise ValueError("Source URL port must be greater than zero")
    if not isinstance(reference, str) or not 1 <= len(reference.strip()) <= 1500:
        raise ValueError("Provide a license or permission reference (1-1500 characters)")
    if value.get("confirmed") is not True:
        raise ValueError("Confirm that you have permission to obtain the ROM from this source")


def csv_cell(value):
    text = str(value) if value is not None else ""
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


class CrawlJob:
    def __init__(self, db_path):
        self.db_path = db_path
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None
        self.state = {"status": "idle", "console": None, "error": None, "kind": "crawl"}

    def snapshot(self):
        with self.lock:
            return dict(self.state)

    def start(self, console, kind="crawl", hashes=True, download_options=None, source_options=None,
              metadata_options=None):
        with self.lock:
            if self.state["status"] in ("running", "stopping"):
                return False
            self.stop_event.clear()
            self.state = {"status": "running", "console": console, "error": None, "kind": kind,
                          "files_processed": 0, "bytes_read": 0,
                          "source_id": source_options["id"] if source_options else
                          download_options.get("source_id", "romspedia") if download_options else "romspedia"}
            self.thread = threading.Thread(target=self._run,
                                           args=(console, kind, hashes, download_options, source_options, metadata_options))
            self.thread.start()
            return True

    def _progress(self, **values):
        with self.lock:
            self.state.update(values)

    def _run(self, console, kind, hashes, download_options, source_options, metadata_options):
        db = None
        status, error_text = "failed", "Crawl ended unexpectedly; see server logs."
        try:
            db = connect(self.db_path)
            if kind == "source-register":
                register_archive(db, source_options, self.stop_event, self._progress)
            elif kind == "source-import":
                import_archive_console(db, source_options["id"], console, self.stop_event, self._progress)
            elif kind == "download":
                download_batch(db, download_options["urls"], download_options["folder"],
                               self.stop_event, self._progress, metadata_path=self.db_path)
            elif kind == "metadata":
                warnings = 0
                self._progress(total_files=len(metadata_options))
                for number, item in enumerate(metadata_options):
                    if self.stop_event.is_set():
                        raise InterruptedError("Metadata fetching stopped")
                    warning = stage_game(db, self.db_path, item["url"], item["path"],
                                         self.stop_event, self._progress, refresh_artwork=True)
                    warnings += bool(warning)
                    self._progress(files_processed=number + 1, metadata_warnings=warnings)
            elif kind == "metadata-apply":
                apply_staged(db, console, self.stop_event, self._progress)
            elif kind == "index":
                scan_library(db, console, hashes, self.stop_event, self._progress)
            elif kind == "enrich":
                enrich(db, self.db_path, max_games=0, stop_event=self.stop_event)
            else:
                crawl(db, max_pages=0, consoles=[console], stop_event=self.stop_event)
            status = "stopped" if self.stop_event.is_set() else "completed"
            error_text = None
        except InterruptedError as error:
            if self.stop_event.is_set():
                status, error_text = "stopped", None
            else:
                error_text = str(error)
                logging.exception("%s job interrupted unexpectedly", kind)
        except (HTTPError, URLError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired,
                zipfile.BadZipFile, RuntimeError, HTTPException) as error:
            error_text = str(error)
            logging.exception("%s job failed for %s", kind, console or "all games")
        finally:
            if db is not None:
                db.close()
            with self.lock:
                self.state.update(status=status, error=error_text)

    def stop(self):
        with self.lock:
            if self.state["status"] == "running":
                self.state["status"] = "stopping"
                self.stop_event.set()

    def close(self):
        self.stop()
        if self.thread is not None:
            self.thread.join()


def make_handler(db_path, jobs=None):
    jobs = jobs if jobs is not None else CrawlJob(db_path)

    class Handler(BaseHTTPRequestHandler):
        def trusted(self):
            host = f"127.0.0.1:{self.server.server_port}"
            return (self.headers.get("Host") == host and
                    self.headers.get("Origin") in (None, f"http://{host}"))

        def send(self, content, content_type="application/json; charset=utf-8", status=200, filename=None):
            body = content if isinstance(content, bytes) else content.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
            if filename:
                self.send_header("Content-Disposition", f'attachment; filename="{filename}"')
            self.end_headers()
            self.wfile.write(body)

        def error(self, message, status):
            self.log_error("%s", message)
            self.send(json.dumps({"error": message}), status=status)

        def do_GET(self):
            if not self.trusted():
                self.error("Use the displayed 127.0.0.1 URL; untrusted Host or Origin.", 403)
                return
            parsed = urlsplit(self.path)
            files = {"/": ("index.html", "text/html; charset=utf-8"),
                     "/app.js": ("app.js", "text/javascript; charset=utf-8"),
                     "/style.css": ("style.css", "text/css; charset=utf-8")}
            if parsed.path in files:
                name, mime = files[parsed.path]
                self.send((STATIC / name).read_bytes(), mime)
                return
            if parsed.path.startswith("/artwork/"):
                name = parsed.path.removeprefix("/artwork/")
                if not re.fullmatch(r"[a-f0-9]{64}\.(png|jpg|webp)", name):
                    self.error("Invalid artwork filename", 400)
                    return
                path = Path(db_path).resolve().parent / "artwork" / name
                if not path.is_file():
                    self.error("Artwork is not cached", 404)
                    return
                mime = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}[path.suffix[1:]]
                self.send(path.read_bytes(), mime)
                return
            if parsed.path not in ("/api/catalog", "/api/export", "/api/library"):
                self.error("Not found", 404)
                return
            db = connect(db_path)
            try:
                query = parse_qs(parsed.query)
                if parsed.path == "/api/library":
                    filters, values = ["present=1"], []
                    if query.get("console", [""])[0]:
                        filters.append("console=?")
                        values.append(query["console"][0])
                    if query.get("q", [""])[0]:
                        filters.append("instr(lower(relative_path),lower(?))>0")
                        values.append(query["q"][0])
                    where = " WHERE " + " AND ".join(filters)
                    files = [dict(row) for row in db.execute(
                        """SELECT library_files.*,COALESCE(catalog_sources.name,'Unknown') AS origin_name
                        FROM library_files LEFT JOIN catalog_sources ON catalog_sources.id=origin_source""" +
                        where + " ORDER BY system,relative_path LIMIT 200", values)]
                    self.send(json.dumps({
                        "files": files,
                        "total": db.execute("SELECT COUNT(*) FROM library_files" + where, values).fetchone()[0],
                    }))
                    return
                source_id = query.get("source", ["romspedia"])[0]
                all_sources = source_id == "all"
                source = ({"id": "all", "name": "All catalog sources", "url": None, "kind": "all"}
                          if all_sources else db.execute("SELECT * FROM catalog_sources WHERE id=?",
                                                         (source_id,)).fetchone())
                if source is None:
                    self.error("Unknown catalog source", 404)
                    return
                if parsed.path == "/api/export":
                    records = attach_downloads(db, rows_as_records(db.execute(
                        RECORDS_SQL + " WHERE selected=1" + ("" if all_sources else " AND source_id=?") +
                        " ORDER BY console,title,url", () if all_sources else (source_id,))))
                    if query.get("format", ["json"])[0] == "csv":
                        stream = io.StringIO(newline="")
                        writer = csv.writer(stream)
                        fields = ["title", "console", "url", "downloads", "rating", "tags",
                                  "last_seen", "rights_status", "download_url", "permission_reference",
                                  "region", "language", "genre", "file_name", "file_size", "file_format",
                                  "artwork_status", "artwork_source", "artwork_license", "artwork_artist",
                                  "artwork_attribution", "artwork_license_url", "artwork_local_file",
                                  "downloaded", "manual_downloaded", "local_paths", "local_crc32", "local_sha1"]
                        fields += ["catalog_source_name", "catalog_source_url", "local_origins"]
                        writer.writerow(fields)
                        for record in records:
                            record["tags"] = "; ".join(record["tags"])
                            record["catalog_source_name"] = record["catalog_source"]["name"]
                            record["catalog_source_url"] = record["catalog_source"]["url"]
                            record["local_origins"] = "; ".join(f["origin_name"] for f in record["local_files"])
                            record.update(record["metadata"] or {})
                            record.update({key: value for key, value in record["batocera_metadata"].items()
                                           if not record.get(key)})
                            record.update({
                                "local_paths": "; ".join(str(Path(f["root"]) / f["relative_path"])
                                                         for f in record["local_files"]),
                                "local_crc32": "; ".join(f["crc32"] or "" for f in record["local_files"]),
                                "local_sha1": "; ".join(f["sha1"] or "" for f in record["local_files"]),
                            })
                            record.update({
                                "artwork_source": record["artwork"].get("source_page"),
                                "artwork_license": record["artwork"].get("license"),
                                "artwork_artist": record["artwork"].get("artist"),
                                "artwork_attribution": record["artwork"].get("attribution"),
                                "artwork_license_url": record["artwork"].get("license_url"),
                                "artwork_local_file": record["artwork"].get("local_file"),
                            })
                            writer.writerow([csv_cell(record.get(field)) for field in fields])
                        self.send(stream.getvalue(), "text/csv; charset=utf-8", filename="selection.csv")
                    elif query.get("format", ["json"])[0] == "json":
                        self.send(json.dumps({
                            "schema_version": 4, "metadata_only": True,
                            "source": "all" if all_sources else source["url"],
                            "items": records
                        }, indent=2), filename="selection.json")
                    else:
                        self.error("Export format must be json or csv", 400)
                    return
                try:
                    page = int(query.get("page", ["1"])[0])
                    if not 1 <= page <= 1000000:
                        raise ValueError
                except ValueError:
                    self.error("Invalid page number", 400)
                    return
                filters, values = ([], []) if all_sources else (["source_id=?"], [source_id])
                search = query.get("q", [""])[0].strip()
                if search:
                    filters.append("(instr(lower(title),lower(?))>0 OR instr(lower(tags),lower(?))>0)")
                    values.extend([search, search])
                console = query.get("console", [""])[0]
                if console:
                    filters.append("console=?")
                    values.append(console)
                if query.get("selected", ["0"])[0] == "1":
                    filters.append("selected=1")
                if query.get("downloaded", ["0"])[0] == "1":
                    filters.append("""(EXISTS(SELECT 1 FROM download_tracking d WHERE d.rom_url=roms.url
                        AND d.manual_downloaded=1) OR EXISTS(SELECT 1 FROM library_files f
                        WHERE f.rom_url=roms.url AND f.present=1))""")
                where = " WHERE " + " AND ".join(filters) if filters else ""
                total = db.execute("SELECT COUNT(*) FROM roms" + where, values).fetchone()[0]
                order = {"popular": "roms.downloads DESC,title,url", "rating": "roms.rating DESC,title,url"
                         }.get(query.get("sort", ["title"])[0], "title,url")
                records = attach_downloads(db, rows_as_records(db.execute(RECORDS_SQL + where +
                    " ORDER BY " + order + " LIMIT 50 OFFSET ?", [*values, (page - 1) * 50])))
                if all_sources:
                    consoles = [dict(row) for row in db.execute("""WITH known AS (
                        SELECT c.slug,c.name,0 AS priority,
                            (SELECT COUNT(*) FROM pages p WHERE p.console=c.slug) AS discovered_pages,
                            (SELECT COUNT(completed_at) FROM pages p WHERE p.console=c.slug) AS completed_pages
                        FROM consoles c
                        UNION ALL SELECT console,name,1,1,CASE WHEN last_import IS NULL THEN 0 ELSE 1 END
                        FROM source_archives
                    ), systems AS (SELECT slug FROM known UNION SELECT console FROM roms)
                    SELECT s.slug,
                        COALESCE((SELECT name FROM known k WHERE k.slug=s.slug ORDER BY priority,name LIMIT 1),
                                 s.slug) AS name, NULL AS advertised_count,
                        COALESCE((SELECT SUM(discovered_pages) FROM known k WHERE k.slug=s.slug),0) AS discovered_pages,
                        COALESCE((SELECT SUM(completed_pages) FROM known k WHERE k.slug=s.slug),0) AS completed_pages,
                        (SELECT COUNT(*) FROM roms r WHERE r.console=s.slug) AS cataloged
                    FROM systems s ORDER BY name""")]
                elif source["kind"] == "romspedia":
                    consoles = [dict(r) for r in db.execute("""SELECT c.*,
                    (SELECT COUNT(*) FROM roms r WHERE r.console=c.slug AND r.source_id=?) AS cataloged,
                    (SELECT COUNT(*) FROM pages p WHERE p.console=c.slug) AS discovered_pages,
                    (SELECT COUNT(completed_at) FROM pages p WHERE p.console=c.slug) AS completed_pages
                    FROM consoles c ORDER BY name""", (source_id,))]
                else:
                    consoles = [dict(r) for r in db.execute("""SELECT a.console AS slug,a.name,
                        NULL AS advertised_count,1 AS discovered_pages,
                        CASE WHEN a.last_import IS NULL THEN 0 ELSE 1 END AS completed_pages,
                        (SELECT COUNT(*) FROM roms r WHERE r.source_id=a.source_id AND r.console=a.console) AS cataloged
                        FROM source_archives a WHERE a.source_id=? ORDER BY a.name""", (source_id,))]
                progress = {"discovered_pages": sum(c["discovered_pages"] for c in consoles),
                            "completed_pages": sum(c["completed_pages"] for c in consoles)}
                enrichment = dict(db.execute("""SELECT COUNT(metadata_at) AS metadata_count,
                    COUNT(artwork_at) AS completed_count,
                    COALESCE(SUM(CASE WHEN artwork_status='cached' THEN 1 ELSE 0 END),0) AS artwork_count
                    FROM enrichments e JOIN roms r ON r.url=e.rom_url""" +
                    ("" if all_sources else " WHERE r.source_id=?"),
                    () if all_sources else (source_id,)).fetchone())
                library = dict(db.execute("""SELECT COUNT(*) AS file_count,
                    COALESCE(SUM(CASE WHEN rom_url IS NOT NULL THEN 1 ELSE 0 END),0) AS matched_count,
                    COALESCE(SUM(CASE WHEN rom_url IS NULL THEN 1 ELSE 0 END),0) AS unmatched_count
                    FROM library_files WHERE present=1""").fetchone())
                library["missing_count"] = db.execute("SELECT COUNT(*) FROM library_files WHERE present=0").fetchone()[0]
                library["roots"] = [dict(r) for r in db.execute("SELECT * FROM library_roots ORDER BY path")]
                library["origins"] = [dict(r) for r in db.execute("""SELECT f.origin_source,
                    COALESCE(s.name,'Unknown') AS name,COUNT(*) AS files FROM library_files f
                    LEFT JOIN catalog_sources s ON s.id=f.origin_source WHERE f.present=1
                    GROUP BY f.origin_source,s.name ORDER BY name""")]
                sources = [dict(r) for r in db.execute("""SELECT s.*,
                    COALESCE(d.category,'roms') AS category,COALESCE(d.restricted,0) AS restricted,
                    (SELECT COUNT(*) FROM roms r WHERE r.source_id=s.id) AS cataloged,
                    (SELECT COUNT(*) FROM library_files f WHERE f.origin_source=s.id AND f.present=1) AS downloaded_files
                    FROM catalog_sources s LEFT JOIN source_details d ON d.source_id=s.id ORDER BY s.name""")]
                source = ({**source, "category": "roms", "restricted": 0,
                           "downloaded_files": sum(item["downloaded_files"] for item in sources)}
                          if all_sources else next(item for item in sources if item["id"] == source_id))
                assets = [dict(row) for row in db.execute(
                    "SELECT * FROM source_assets WHERE source_id=? ORDER BY filename LIMIT 200", (source_id,))]
                metadata_summary = dict(db.execute("""SELECT
                    COALESCE(SUM(status='staged'),0) AS staged,
                    COALESCE(SUM(status='applied'),0) AS applied,
                    COALESCE(SUM(status='failed'),0) AS failed
                    FROM accompaniments""").fetchone())
                self.send(json.dumps({
                    "items": records, "total": total, "page": page, "page_size": 50,
                    "consoles": consoles, "progress": progress,
                    "catalog_total": db.execute("SELECT COUNT(*) FROM roms" +
                        ("" if all_sources else " WHERE source_id=?"), () if all_sources else (source_id,)).fetchone()[0],
                    "selected_total": db.execute("SELECT COUNT(*) FROM roms WHERE selected=1" +
                        ("" if all_sources else " AND source_id=?"), () if all_sources else (source_id,)).fetchone()[0],
                    "source": source, "sources": sources, "system_assets": assets,
                    "system_asset_count": db.execute("SELECT COUNT(*) FROM source_assets WHERE source_id=?",
                                                     (source_id,)).fetchone()[0],
                    "metadata_summary": metadata_summary,
                    "crawl": jobs.snapshot(),
                    "enrichment": enrichment,
                    "library": library,
                }))
            except sqlite3.Error as error:
                self.error(f"Catalog database error: {error}", 500)
            finally:
                db.close()

        def do_POST(self):
            if not self.trusted():
                self.error("Untrusted Host or Origin", 403)
                return
            if self.path not in ("/api/selection", "/api/crawl", "/api/crawl/stop", "/api/source", "/api/enrich",
                                 "/api/metadata", "/api/metadata/apply",
                                 "/api/library/scan", "/api/downloaded", "/api/library/link", "/api/downloads",
                                 "/api/sources"):
                self.error("Not found", 404)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 4096 or self.headers.get_content_type() != "application/json":
                    raise ValueError("Expected JSON body of 1-4096 bytes")
                value = json.loads(self.rfile.read(length))
                if not isinstance(value, dict):
                    raise ValueError("Expected JSON object")
                if self.path == "/api/selection":
                    if value.get("clear") is True:
                        if not isinstance(value.get("source"), str):
                            raise ValueError("Expected catalog source identifier")
                    elif not isinstance(value.get("url"), str) or type(value.get("selected")) is not bool:
                        raise ValueError("Expected url string and selected boolean")
                if self.path == "/api/crawl" and not isinstance(value.get("console"), str):
                    raise ValueError("Expected console slug string")
                if self.path == "/api/source":
                    validate_source(value)
                if self.path == "/api/sources":
                    value = archive_definition(value.get("url"), value.get("name"))
                if self.path == "/api/library/scan":
                    value["folder"] = str(validate_root(value.get("folder")))
                    if type(value.get("hashes", True)) is not bool:
                        raise ValueError("hashes must be a boolean")
                if self.path == "/api/metadata" and (
                        not isinstance(value.get("urls"), list) or not value["urls"] or
                        len(value["urls"]) > 500 or not all(isinstance(url, str) for url in value["urls"])):
                    raise ValueError("Provide 1-500 catalog URLs for metadata fetching")
                if self.path == "/api/metadata/apply":
                    value["folder"] = str(validate_root(value.get("folder")))
                    if value.get("frontend_stopped") is not True:
                        raise ValueError("Stop the Batocera frontend before confirming a gamelist merge")
                if self.path == "/api/downloads":
                    value["folder"] = str(validate_root(value.get("folder")))
                    if value.get("confirmed") is not True:
                        raise ValueError("Download authorization must be user-confirmed")
                    if value.get("selected") is not True and (
                            not isinstance(value.get("urls"), list) or not value["urls"] or
                            not all(isinstance(url, str) for url in value["urls"])):
                        raise ValueError("Provide catalog URLs or selected=true")
                if self.path in ("/api/crawl", "/api/downloads") and not isinstance(
                        value.get("source", "romspedia"), str):
                    raise ValueError("Expected catalog source identifier")
                if self.path in ("/api/crawl", "/api/downloads") and value.get("source") == "all":
                    raise ValueError("Choose a single source for console fetching or download batches; "
                                     "individual game downloads retain their own source")
                if self.path == "/api/downloaded" and (
                        not isinstance(value.get("url"), str) or type(value.get("downloaded")) is not bool):
                    raise ValueError("Expected catalog URL and downloaded boolean")
                if self.path == "/api/library/link" and (
                        type(value.get("file_id")) is not int or value["file_id"] <= 0 or
                        "rom_url" not in value or value["rom_url"] is not None and
                        not isinstance(value["rom_url"], str)):
                    raise ValueError("Expected file_id integer and rom_url string or null")
            except (ValueError, UnicodeDecodeError) as error:
                self.error(str(error), 400)
                return
            if self.path == "/api/crawl/stop":
                jobs.stop()
                self.send(json.dumps(jobs.snapshot()))
                return
            db = connect(db_path)
            try:
                if self.path == "/api/metadata/apply":
                    if not jobs.start(value["folder"], kind="metadata-apply"):
                        self.error("A job is already running; wait or stop it before merging metadata.", 409)
                        return
                    self.send(json.dumps(jobs.snapshot()), status=202)
                    return
                if self.path == "/api/metadata":
                    items = []
                    for url in dict.fromkeys(value["urls"]):
                        file = db.execute("""SELECT root,relative_path FROM library_files
                            WHERE rom_url=? AND present=1 ORDER BY id LIMIT 1""", (url,)).fetchone()
                        if file is None:
                            self.error("Metadata fetching requires an indexed, present ROM", 400)
                            return
                        items.append({"url": url, "path": str(Path(file["root"]) / file["relative_path"])})
                    if not jobs.start(None, kind="metadata", metadata_options=items):
                        self.error("A job is already running; wait or stop it before fetching metadata.", 409)
                        return
                    self.send(json.dumps(jobs.snapshot()), status=202)
                    return
                if self.path == "/api/sources":
                    if not jobs.start(None, kind="source-register", source_options=value):
                        self.error("A job is already running; wait or stop it before adding a source.", 409)
                        return
                    self.send(json.dumps(jobs.snapshot()), status=202)
                    return
                if self.path == "/api/downloads":
                    source_id = value.get("source", "romspedia")
                    if db.execute("SELECT 1 FROM catalog_sources WHERE id=?", (source_id,)).fetchone() is None:
                        self.error("Unknown catalog source", 404)
                        return
                    urls = ([row["url"] for row in db.execute(
                        "SELECT url FROM roms WHERE selected=1 AND source_id=? ORDER BY console,title", (source_id,))]
                        if value.get("selected") is True else list(dict.fromkeys(value["urls"])))
                    if not urls:
                        self.error("Select at least one game to download", 400)
                        return
                    for url in urls:
                        rom = db.execute("SELECT source_id FROM roms WHERE url=?", (url,)).fetchone()
                        if rom is None:
                            self.error("ROM is not in the catalog", 404)
                            return
                        if rom["source_id"] != source_id:
                            self.error("Download game belongs to a different catalog source", 400)
                            return
                    if not jobs.start(None, kind="download",
                                      download_options={"urls": urls, "folder": value["folder"], "source_id": source_id}):
                        self.error("A fetch/index/download job is already running; stop it or wait.", 409)
                        return
                    self.send(json.dumps(jobs.snapshot()), status=202)
                    return
                if self.path == "/api/library/scan":
                    if not jobs.start(value["folder"], kind="index", hashes=value.get("hashes", True)):
                        self.error("A fetch/index job is already running; stop it or wait for completion.", 409)
                        return
                    self.send(json.dumps(jobs.snapshot()), status=202)
                    return
                if self.path == "/api/downloaded":
                    if db.execute("SELECT 1 FROM roms WHERE url=?", (value["url"],)).fetchone() is None:
                        self.error("ROM is not in the catalog", 404)
                        return
                    with db:
                        db.execute("""INSERT INTO download_tracking VALUES (?,?)
                            ON CONFLICT(rom_url) DO UPDATE SET manual_downloaded=excluded.manual_downloaded""",
                            (value["url"], int(value["downloaded"])))
                    self.send(json.dumps({"saved": True}))
                    return
                if self.path == "/api/library/link":
                    file = db.execute("SELECT * FROM library_files WHERE id=? AND present=1",
                                      (value["file_id"],)).fetchone()
                    if file is None:
                        self.error("Indexed file is not present in the latest scan", 404)
                        return
                    if value["rom_url"] is not None:
                        rom = db.execute("SELECT console FROM roms WHERE url=?", (value["rom_url"],)).fetchone()
                        if rom is None:
                            self.error("ROM is not in the catalog", 404)
                            return
                        if file["console"] and file["console"] != rom["console"]:
                            self.error("File and catalog game belong to different consoles", 400)
                            return
                    with db:
                        db.execute("UPDATE library_files SET rom_url=?,manual_match=1,match_status=? WHERE id=?",
                                   (value["rom_url"], "manual" if value["rom_url"] else "excluded", value["file_id"]))
                    self.send(json.dumps({"saved": True}))
                    return
                if self.path == "/api/enrich":
                    if not jobs.start(None, kind="enrich"):
                        self.error("A fetch job is already running; stop it or wait for completion.", 409)
                        return
                    self.send(json.dumps(jobs.snapshot()), status=202)
                    return
                if self.path == "/api/source":
                    if db.execute("SELECT 1 FROM roms WHERE url=?", (value["url"],)).fetchone() is None:
                        self.error("ROM is not in the catalog", 404)
                        return
                    with db:
                        if value.get("remove") is True:
                            db.execute("DELETE FROM download_sources WHERE rom_url=?", (value["url"],))
                        else:
                            db.execute("""INSERT INTO download_sources VALUES (?,?,?)
                                ON CONFLICT(rom_url) DO UPDATE SET source_url=excluded.source_url,
                                permission_reference=excluded.permission_reference""",
                                (value["url"], value["download_url"], value["permission_reference"].strip()))
                    self.send(json.dumps({"saved": True}))
                    return
                if self.path == "/api/crawl":
                    source_id = value.get("source", "romspedia")
                    source = db.execute("SELECT * FROM catalog_sources WHERE id=?", (source_id,)).fetchone()
                    if source is None:
                        self.error("Unknown catalog source", 404)
                        return
                    if source["kind"] == "archive":
                        if db.execute("SELECT 1 FROM source_archives WHERE source_id=? AND console=?",
                                      (source_id, value["console"])).fetchone() is None:
                            self.error("Console is not available from this source", 400)
                            return
                        if not jobs.start(value["console"], kind="source-import", source_options=dict(source)):
                            self.error("A job is already running; stop it or wait for completion.", 409)
                            return
                        self.send(json.dumps(jobs.snapshot()), status=202)
                        return
                    if db.execute("SELECT 1 FROM consoles WHERE slug=?", (value["console"],)).fetchone() is None:
                        self.error("Unknown console; discover consoles with the CLI first.", 400)
                        return
                    if not jobs.start(value["console"]):
                        self.error("A fetch job is already running; stop it or wait for completion.", 409)
                        return
                    self.send(json.dumps(jobs.snapshot()), status=202)
                    return
                if value.get("clear") is True:
                    every = value["source"] == "all"
                    with db:
                        db.execute("UPDATE roms SET selected=0 WHERE selected=1" +
                                   ("" if every else " AND source_id=?"), () if every else (value["source"],))
                    self.send(json.dumps({"saved": True}))
                    return
                with db:
                    changed = db.execute("UPDATE roms SET selected=? WHERE url=?",
                                         (int(value["selected"]), value["url"])).rowcount
                if not changed:
                    self.error("ROM is not in the catalog", 404)
                    return
                self.send(json.dumps({"saved": True}))
            except sqlite3.Error as error:
                self.error(f"Catalog update database error: {error}", 500)
            finally:
                db.close()
    return Handler


def serve(db_path, port):
    db = connect(db_path)
    try:
        with db:
            db.execute("""UPDATE downloads SET status='interrupted',
                error='Server stopped before completion; retry the download.'
                WHERE status='running'""")
            db.execute("""UPDATE accompaniments SET status='stopped',
                warning='Server stopped during metadata fetching; retry metadata.'
                WHERE status='running'""")
    finally:
        db.close()
    jobs = CrawlJob(db_path)
    try:
        with ThreadingHTTPServer(("127.0.0.1", port), make_handler(db_path, jobs)) as server:
            print(f"Rom-Master: http://127.0.0.1:{server.server_port} (Ctrl+C to stop)", flush=True)
            server.serve_forever()
    finally:
        jobs.close()
