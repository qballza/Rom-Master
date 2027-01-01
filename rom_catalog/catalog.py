import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from urllib.robotparser import RobotFileParser

BASE = "https://www.romspedia.com"
AGENT = "RomCatalog/0.1"
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB = ROOT / "data" / "catalog.sqlite3"
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input",
        "link", "meta", "param", "source", "track", "wbr"}


def canonical_url(href, page_url):
    # The index uses "roms/console" relative to the host, not "/roms/".
    base = BASE + "/" if urlsplit(page_url).path.rstrip("/") == "/roms" else page_url
    url = urljoin(base, href)
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc != "www.romspedia.com":
        return None
    if parts.query or parts.fragment:
        return None
    path = parts.path.rstrip("/")
    if not re.fullmatch(r"/roms(?:/[a-z0-9-]+(?:/(?:[a-z0-9-]+|page/[1-9][0-9]*))?)?", path):
        return None
    if path.endswith("/page/1"):
        path = path[:-7]
    return BASE + path


class Node:
    def __init__(self, tag="", attrs=None):
        self.tag = tag
        self.attrs = dict(attrs or [])
        self.children = []

    def walk(self):
        yield self
        for child in self.children:
            if isinstance(child, Node):
                yield from child.walk()

    def has_class(self, name):
        return name in self.attrs.get("class", "").split()

    def text(self):
        return " ".join(" ".join(child.text() if isinstance(child, Node) else child
                                 for child in self.children).split())


class Document(HTMLParser):
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.root = Node()
        self.stack = [self.root]
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs)
        self.stack[-1].children.append(node)
        if tag not in VOID:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.handle_endtag(tag)

    def handle_endtag(self, tag):
        for index in range(len(self.stack) - 1, 0, -1):
            if self.stack[index].tag == tag:
                del self.stack[index:]
                break

    def handle_data(self, text):
        self.stack[-1].children.append(text)


def parse_consoles(html):
    consoles = {}
    for node in Document(html).root.walk():
        if node.tag != "a":
            continue
        title = next((n for n in node.walk() if n.has_class("emulator-title")), None)
        url = canonical_url(node.attrs.get("href", ""), BASE + "/roms")
        if title is None or url is None or not re.fullmatch(r"/roms/[a-z0-9-]+", urlsplit(url).path):
            continue
        counts = [n.text() for n in node.walk() if n.has_class("emulator-download")]
        count = int(counts[0].replace(",", "")) if counts and re.fullmatch(r"[\d,]+", counts[0]) else None
        slug = url.rsplit("/", 1)[1]
        consoles[slug] = {"slug": slug, "name": title.text().removesuffix(" ROMs"),
                          "url": url, "advertised_count": count}
    if not consoles:
        raise ValueError("No console cards found; site markup or access may have changed.")
    return list(consoles.values())


def parse_listing(html, page_url, console):
    root = Document(html).root
    records = {}
    for card in root.walk():
        if not card.has_class("single-rom"):
            continue
        nodes = list(card.walk())
        title = next((n.text() for n in nodes if n.has_class("roms-title")), "")
        urls = [canonical_url(n.attrs.get("href", ""), page_url)
                for n in nodes if n.tag == "a"]
        url = next((u for u in urls if u and re.fullmatch(
            rf"/roms/{re.escape(console)}/(?!page$)[a-z0-9-]+", urlsplit(u).path)), None)
        if not title or not url:
            raise ValueError(f"ROM card missing title or valid source URL on {page_url}")
        downloads = next((n.text().replace(",", "") for n in nodes if n.has_class("down-number")), "")
        rating = next((n.attrs.get("data-rating", "") for n in nodes if n.has_class("list-rom-rating")), "")
        records[url] = {
            "url": url, "console": console, "title": title,
            "downloads": int(downloads) if downloads else None,
            "rating": float(rating) if rating else None,
            "tags": sorted({n.text() for n in nodes if n.tag == "a" and n.attrs.get("rel") == "tag"}),
        }
    if not records:
        raise ValueError(f"No ROM cards found on {page_url}; not marking this page complete.")
    pages = set()
    for node in root.walk():
        if node.tag == "a" and node.has_class("page-link"):
            url = canonical_url(node.attrs.get("href", ""), page_url)
            if url and (url == BASE + "/roms/" + console or re.fullmatch(
                    rf"/roms/{re.escape(console)}/page/[1-9][0-9]*", urlsplit(url).path)):
                pages.add(url)
    return list(records.values()), sorted(pages)


def connect(path=DEFAULT_DB):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS consoles (
            slug TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL,
            advertised_count INTEGER
        );
        CREATE TABLE IF NOT EXISTS pages (
            url TEXT PRIMARY KEY, console TEXT NOT NULL, completed_at TEXT
        );
        CREATE TABLE IF NOT EXISTS roms (
            url TEXT PRIMARY KEY, console TEXT NOT NULL, title TEXT NOT NULL,
            downloads INTEGER, rating REAL, tags TEXT NOT NULL,
            first_seen TEXT NOT NULL, last_seen TEXT NOT NULL,
            selected INTEGER NOT NULL DEFAULT 0 CHECK(selected IN (0,1))
        );
        CREATE INDEX IF NOT EXISTS roms_console ON roms(console);
        CREATE TABLE IF NOT EXISTS download_sources (
            rom_url TEXT PRIMARY KEY REFERENCES roms(url),
            source_url TEXT NOT NULL, permission_reference TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS enrichments (
            rom_url TEXT PRIMARY KEY REFERENCES roms(url),
            metadata TEXT NOT NULL DEFAULT '{}', metadata_at TEXT,
            artwork_status TEXT NOT NULL DEFAULT 'pending',
            artwork TEXT NOT NULL DEFAULT '{}', artwork_at TEXT
        );
        CREATE TABLE IF NOT EXISTS library_roots (
            path TEXT PRIMARY KEY, last_scan TEXT, status TEXT NOT NULL, error TEXT
        );
        CREATE TABLE IF NOT EXISTS library_files (
            id INTEGER PRIMARY KEY, root TEXT NOT NULL REFERENCES library_roots(path),
            relative_path TEXT NOT NULL, system TEXT NOT NULL, console TEXT,
            title TEXT NOT NULL, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL,
            crc32 TEXT, sha1 TEXT, rom_url TEXT REFERENCES roms(url),
            match_status TEXT NOT NULL, manual_match INTEGER NOT NULL DEFAULT 0,
            present INTEGER NOT NULL DEFAULT 1, last_seen TEXT NOT NULL,
            gamelist_metadata TEXT NOT NULL DEFAULT '{}',
            UNIQUE(root,relative_path)
        );
        CREATE INDEX IF NOT EXISTS library_rom_url ON library_files(rom_url,present);
        CREATE TABLE IF NOT EXISTS download_tracking (
            rom_url TEXT PRIMARY KEY REFERENCES roms(url),
            manual_downloaded INTEGER NOT NULL CHECK(manual_downloaded IN (0,1))
        );
        CREATE TABLE IF NOT EXISTS downloads (
            rom_url TEXT PRIMARY KEY REFERENCES roms(url),
            status TEXT NOT NULL, source_url TEXT, local_path TEXT,
            bytes_received INTEGER NOT NULL DEFAULT 0, error TEXT, updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS catalog_sources (
            id TEXT PRIMARY KEY, name TEXT NOT NULL, url TEXT NOT NULL,
            kind TEXT NOT NULL, identifier TEXT
        );
        INSERT OR IGNORE INTO catalog_sources VALUES
            ('romspedia','Romspedia','https://www.romspedia.com/roms','romspedia',NULL);
        CREATE TABLE IF NOT EXISTS source_archives (
            source_id TEXT NOT NULL REFERENCES catalog_sources(id),
            console TEXT NOT NULL, name TEXT NOT NULL, filename TEXT NOT NULL,
            last_import TEXT, PRIMARY KEY(source_id,console)
        );
        CREATE TABLE IF NOT EXISTS source_details (
            source_id TEXT PRIMARY KEY REFERENCES catalog_sources(id),
            prefix TEXT NOT NULL, category TEXT NOT NULL, restricted INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS source_archive_parts (
            source_id TEXT NOT NULL REFERENCES catalog_sources(id), console TEXT NOT NULL,
            filename TEXT NOT NULL, PRIMARY KEY(source_id,console,filename)
        );
        CREATE TABLE IF NOT EXISTS source_assets (
            source_id TEXT NOT NULL REFERENCES catalog_sources(id), url TEXT NOT NULL,
            filename TEXT NOT NULL, size INTEGER NOT NULL, PRIMARY KEY(source_id,url)
        );
        CREATE TABLE IF NOT EXISTS accompaniments (
            rom_url TEXT PRIMARY KEY REFERENCES roms(url), local_path TEXT NOT NULL,
            status TEXT NOT NULL, warning TEXT, stage_path TEXT, updated_at TEXT NOT NULL
        );
    """)
    if "source_id" not in {row["name"] for row in db.execute("PRAGMA table_info(roms)")}:
        db.execute("ALTER TABLE roms ADD COLUMN source_id TEXT NOT NULL DEFAULT 'romspedia'")
    if "origin_source" not in {row["name"] for row in db.execute("PRAGMA table_info(library_files)")}:
        db.execute("ALTER TABLE library_files ADD COLUMN origin_source TEXT")
        db.execute("""UPDATE library_files SET origin_source='romspedia'
            WHERE EXISTS(SELECT 1 FROM downloads d WHERE d.rom_url=library_files.rom_url
            AND d.status='completed' AND d.local_path=library_files.root || ? || library_files.relative_path)""",
            (os.sep,))
    db.execute("CREATE INDEX IF NOT EXISTS roms_source ON roms(source_id,console)")
    db.commit()
    return db


def save_consoles(db, consoles):
    with db:
        for item in consoles:
            db.execute("""INSERT INTO consoles VALUES (:slug,:name,:url,:advertised_count)
                ON CONFLICT(slug) DO UPDATE SET name=excluded.name,
                url=excluded.url, advertised_count=excluded.advertised_count""", item)
            db.execute("INSERT OR IGNORE INTO pages(url,console) VALUES (?,?)",
                       (item["url"], item["slug"]))


def save_page(db, page_url, console, records, pages):
    now = datetime.now(timezone.utc).isoformat()
    with db:
        for record in records:
            db.execute("""INSERT INTO roms
                (url,console,title,downloads,rating,tags,first_seen,last_seen)
                VALUES (:url,:console,:title,:downloads,:rating,:tags,:now,:now)
                ON CONFLICT(url) DO UPDATE SET title=excluded.title,
                downloads=excluded.downloads,rating=excluded.rating,
                tags=excluded.tags,last_seen=excluded.last_seen""",
                       {**record, "tags": json.dumps(record["tags"]), "now": now})
        for url in pages:
            db.execute("INSERT OR IGNORE INTO pages(url,console) VALUES (?,?)", (url, console))
        db.execute("UPDATE pages SET completed_at=? WHERE url=?", (now, page_url))


class MetadataRedirects(HTTPRedirectHandler):
    def __init__(self, before_request, allowed_url=None):
        super().__init__()
        self.before_request = before_request
        self.allowed_url = allowed_url or is_listing_url

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not self.allowed_url(newurl) and newurl != BASE + "/robots.txt":
            raise ValueError(f"Refusing redirect outside metadata routes: {newurl}")
        self.before_request(newurl, robots=newurl == BASE + "/robots.txt")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def is_listing_url(url):
    return (canonical_url(url, url) is not None and
            re.fullmatch(r"/roms(?:/[a-z0-9-]+(?:/page/[1-9][0-9]*)?)?/?", urlsplit(url).path) is not None)


class Fetcher:
    allowed_url = staticmethod(is_listing_url)

    def __init__(self):
        self.last_request = 0.0
        self.delay = 3.0
        self.robots = RobotFileParser()
        self.opener = build_opener(MetadataRedirects(self._before_request, self.allowed_url))
        self.robots.parse(self._read(BASE + "/robots.txt", robots=True).splitlines())
        self.delay = max(self.delay, self.robots.crawl_delay(AGENT) or 0)
        rate = self.robots.request_rate(AGENT)
        if rate:
            self.delay = max(self.delay, rate.seconds / rate.requests)

    def _before_request(self, url, robots=False):
        if not robots and (not self.allowed_url(url) or not self.robots.can_fetch(AGENT, url)):
            raise ValueError(f"Crawl forbidden or invalid metadata URL: {url}")
        time.sleep(max(0, self.delay - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()

    def _read(self, url, robots=False):
        self._before_request(url, robots)
        with self.opener.open(Request(url, headers={"User-Agent": AGENT}), timeout=30) as response:
            if not robots and response.headers.get_content_type() != "text/html":
                raise ValueError(f"Expected HTML metadata, got {response.headers.get_content_type()}")
            content = response.read(5 * 1024 * 1024 + 1)
            if len(content) > 5 * 1024 * 1024:
                raise ValueError(f"Metadata response too large: {url}")
            return content.decode(response.headers.get_content_charset() or "utf-8")

    def get(self, url):
        return self._read(url)


def crawl(db, max_pages=20, consoles=None, refresh=False, stop_event=None):
    fetcher = Fetcher()
    save_consoles(db, parse_consoles(fetcher.get(BASE + "/roms")))
    known = {row["slug"] for row in db.execute("SELECT slug FROM consoles")}
    if consoles and set(consoles) - known:
        raise ValueError("Unknown consoles: " + ", ".join(sorted(set(consoles) - known)))
    condition = ""
    args = []
    if consoles:
        condition = " AND console IN (" + ",".join("?" for _ in consoles) + ")"
        args = list(consoles)
    if refresh:
        with db:
            db.execute("UPDATE pages SET completed_at=NULL WHERE 1=1" + condition, args)
    count = 0
    while (not max_pages or count < max_pages) and not (stop_event and stop_event.is_set()):
        page = db.execute("SELECT url,console FROM pages WHERE completed_at IS NULL" +
                          condition + " ORDER BY rowid LIMIT 1", args).fetchone()
        if page is None:
            break
        print(f"Crawling {page['url']}", flush=True)
        records, links = parse_listing(fetcher.get(page["url"]), page["url"], page["console"])
        save_page(db, page["url"], page["console"], records, links)
        count += 1
        print(f"  {len(records)} unique records on page; checkpoint saved.", flush=True)
    pending = db.execute("SELECT COUNT(*) FROM pages WHERE completed_at IS NULL" +
                         condition, args).fetchone()[0]
    print(f"Saved {count} pages this run. {pending} discovered pages pending (more may be discovered).")
