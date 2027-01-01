import hashlib
import json
import logging
import re
import shutil
import subprocess
import time
import unicodedata
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from .catalog import AGENT, Document, Fetcher, canonical_url

PLATFORMS = {
    "playstation-portable": "Q170325", "playstation-2": "Q10680",
    "gameboy-advance": "Q188642", "nintendo-ds": "Q170323",
    "nintendo-3ds": "Q203597", "super-nintendo": "Q183259",
    "gameboy": "Q186437", "gameboy-color": "Q203992", "nintendo": "Q172742",
    "nintendo-gamecube": "Q182172", "nintendo-64": "Q184839", "nintendo-wii": "Q8079",
    "sega-genesis": "Q10676", "playstation-1": "Q10677",
}


class DetailFetcher(Fetcher):
    @staticmethod
    def allowed_url(url):
        return (canonical_url(url, url) is not None and
                re.fullmatch(r"/roms/[a-z0-9-]+/(?!download$|page$)[a-z0-9-]+/?",
                             urlsplit(url).path) is not None)


def parse_details(html):
    fields = {}
    for node in Document(html).root.walk():
        if node.has_class("view-emulator-detail"):
            name = next((n.text().rstrip(":").strip().casefold() for n in node.walk()
                         if n.has_class("view-emulator-detail-name")), None)
            value = next((n.text() for n in node.walk()
                          if n.has_class("view-emulator-detail-value")), None)
            if name and value:
                fields[name] = value
    if not any(name in fields for name in ("file name", "size", "region", "category", "genre")):
        raise ValueError("No factual game detail fields found; page access or markup may have changed.")
    filename = fields.get("file name")
    extension = Path(filename).suffix.lower().lstrip(".") if filename else None
    file_format = fields.get("format") or fields.get("file format") or extension or None
    if file_format in ("zip", "7z", "rar", "gz"):
        file_format += " (archive; contained ROM format unknown)"
    return {
        "region": fields.get("region"),
        "language": fields.get("language") or fields.get("languages"),
        "genre": fields.get("genre") or fields.get("category"),
        "file_name": filename, "file_size": fields.get("size"), "file_format": file_format,
    }


def lookup_title(title):
    # Strip only known trailing ROM region/version markers, not game subtitles.
    marker = (r"EU|USA?|Europe|Japan|JPN|World|E|U|J|En|Fr|De|Es|It|"
              r"V?\d+(?:\.\d+)*|Rev\s*\d+")
    return re.sub(
        rf"(?:\s*\((?:{marker})(?:\s*,\s*(?:{marker}))*\))+$", "",
        title, flags=re.IGNORECASE).strip()


def normalized(title):
    return "".join(c for c in unicodedata.normalize("NFKD", title).casefold()
                   if c.isalnum())


def claim_values(entity, prop):
    return [claim["mainsnak"]["datavalue"]["value"]
            for claim in entity.get("claims", {}).get(prop, [])
            if claim.get("rank") != "deprecated" and
            "datavalue" in claim.get("mainsnak", {})]


def plain_text(value):
    return Document(str(value)).root.text()


class Wikimedia:
    def __init__(self, directory, stop_event=None):
        self.directory = Path(directory)
        self.curl = shutil.which("curl.exe") or shutil.which("curl")
        if not self.curl:
            raise OSError("curl is required for verified HTTPS Wikimedia requests")
        self.last_request = 0.0
        self.cache = {}
        self.stop_event = stop_event

    def _wait(self, seconds):
        if self.stop_event is not None:
            if self.stop_event.wait(seconds):
                raise InterruptedError("Enrichment stopped")
        else:
            time.sleep(seconds)

    def _read(self, url):
        parts = urlsplit(url)
        if (parts.scheme != "https" or parts.netloc not in (
                "www.wikidata.org", "commons.wikimedia.org",
                "upload.wikimedia.org", "thumb.wikimedia.org")):
            raise ValueError(f"Refusing non-Wikimedia artwork request: {url}")
        self._wait(max(0, 1.0 - (time.monotonic() - self.last_request)))
        self.last_request = time.monotonic()
        # Native curl uses the Windows trust store; certificate verification stays enabled.
        response = subprocess.run([
            self.curl, "--fail", "--silent", "--show-error", "--max-time", "30",
            "--max-filesize", str(5 * 1024 * 1024), "--proto", "=https",
            "--user-agent", AGENT + " (local personal catalog; MediaWiki API)",
            "--url", url,
        ], capture_output=True, timeout=35)
        if response.returncode:
            raise OSError(f"Wikimedia request failed: {response.stderr.decode('utf-8', errors='replace').strip()}")
        if len(response.stdout) > 5 * 1024 * 1024:
            raise ValueError("Wikimedia response exceeded 5 MiB")
        return response.stdout

    def api(self, host, **params):
        url = f"https://{host}/w/api.php?" + urlencode({"format": "json", "maxlag": 5, **params})
        for attempt in range(3):
            data = json.loads(self._read(url))
            error = data.get("error")
            if not error:
                return data
            if (error.get("code") not in ("maxlag", "cirrussearch-too-busy-error", "ratelimited") or
                    attempt == 2):
                raise ValueError(f"Wikimedia API error: {error.get('info', error)}")
            delay = 10 * (2 ** attempt)
            logging.warning("Wikimedia temporarily busy: %s; retry %d/3 in %d seconds.",
                            error.get("info", error), attempt + 2, delay)
            self._wait(delay)
        raise RuntimeError("Wikimedia retry loop ended unexpectedly")

    def find(self, title, console):
        title = lookup_title(title)
        key = (normalized(title), console)
        if key not in self.cache:
            self.cache[key] = self._find(title, console)
        return dict(self.cache[key])

    def _find(self, title, console):
        platform = PLATFORMS.get(console)
        if not platform:
            return {"status": "unsupported_platform",
                    "reason": "No verified Wikidata platform mapping for this console."}
        search = self.api("www.wikidata.org", action="wbsearchentities",
                          search=title, language="en", limit=20)
        alternate = re.sub(r"\s+-\s+", ": ", title)
        if not search.get("search") and alternate != title:
            search = self.api("www.wikidata.org", action="wbsearchentities",
                              search=alternate, language="en", limit=20)
        ids = [item["id"] for item in search.get("search", [])]
        if not ids:
            return {"status": "no_match", "reason": "No Wikidata title match."}
        entities = self.api("www.wikidata.org", action="wbgetentities",
                            ids="|".join(ids), props="labels|aliases|claims", languages="en|mul")["entities"]
        matches = []
        for entity in entities.values():
            labels = [label["value"] for label in entity.get("labels", {}).values()]
            labels += [alias["value"] for aliases in entity.get("aliases", {}).values() for alias in aliases]
            platforms = {v["id"] for v in claim_values(entity, "P400") if isinstance(v, dict)}
            types = {v["id"] for v in claim_values(entity, "P31") if isinstance(v, dict)}
            if (any(normalized(label) == normalized(title) for label in labels) and
                    platform in platforms and "Q7889" in types):
                matches.append(entity)
        if len(matches) != 1:
            return {"status": "ambiguous" if matches else "no_match",
                    "reason": "Could not establish a unique exact title and console match."}
        entity = matches[0]
        files = [(name, "image") for name in claim_values(entity, "P18")]
        files += [(name, "logo") for name in claim_values(entity, "P154")]
        if not files:
            return {"status": "no_image", "wikidata_id": entity["id"],
                    "reason": "Matched game has no Commons image or logo."}
        for filename, kind in files[:3]:
            artwork = self.image(filename)
            if artwork:
                return {**artwork, "status": "cached", "kind": kind, "wikidata_id": entity["id"]}
        return {"status": "no_reusable_image", "wikidata_id": entity["id"],
                "reason": "No supported thumbnail with an explicit accepted Commons license."}

    def image(self, filename):
        data = self.api("commons.wikimedia.org", action="query", prop="imageinfo",
                        titles="File:" + filename, iiprop="url|size|mime|extmetadata",
                        iiurlwidth=320, iiurlheight=320)
        pages = data.get("query", {}).get("pages", {})
        for page in pages.values():
            for info in page.get("imageinfo", []):
                metadata = info.get("extmetadata", {})
                license_url = metadata.get("LicenseUrl", {}).get("value", "")
                license_name = plain_text(metadata.get("LicenseShortName", {}).get("value", ""))
                permitted = re.fullmatch(
                    r"https?://creativecommons\.org/(?:licenses/(?:by|by-sa)/(?:[1-4]\.0|2\.5)|"
                    r"publicdomain/(?:zero|mark)/1\.0)/?", license_url)
                public_domain = (license_name.casefold() == "public domain" and
                                 metadata.get("Copyrighted", {}).get("value", "").casefold() == "false")
                if not permitted and not public_domain:
                    continue
                source_page = info.get("descriptionurl", "")
                source_parts = urlsplit(source_page)
                if (source_parts.scheme != "https" or source_parts.netloc != "commons.wikimedia.org" or
                        not source_parts.path.startswith("/wiki/File:")):
                    raise ValueError("Artwork attribution source is not a Commons file page.")
                url = info.get("thumburl")
                if not url and info.get("width", 10000) <= 320 and info.get("height", 10000) <= 320:
                    url = info.get("url")
                if not url or info.get("thumbwidth", 0) > 320 or info.get("thumbheight", 0) > 320:
                    continue
                image_parts = urlsplit(url)
                if (image_parts.scheme != "https" or image_parts.netloc not in (
                        "upload.wikimedia.org", "thumb.wikimedia.org") or
                        not image_parts.path.startswith("/wikipedia/commons/")):
                    raise ValueError("Artwork URL is not a Commons image download.")
                content = self._read(url)
                if content.startswith(b"\x89PNG\r\n\x1a\n"):
                    extension = "png"
                elif content.startswith(b"\xff\xd8\xff"):
                    extension = "jpg"
                elif content[:4] == b"RIFF" and content[8:12] == b"WEBP":
                    extension = "webp"
                else:
                    raise ValueError("Artwork response is not a supported PNG, JPEG or WebP image.")
                name = hashlib.sha256(content).hexdigest() + "." + extension
                self.directory.mkdir(parents=True, exist_ok=True)
                target = self.directory / name
                if not target.exists():
                    partial = target.with_suffix(target.suffix + ".part")
                    try:
                        partial.write_bytes(content)
                        partial.replace(target)
                    finally:
                        if partial.exists():
                            partial.unlink()
                return {
                    "local_file": name, "local_url": "/artwork/" + name, "source_url": url,
                    "source_page": source_page, "license": license_name,
                    "license_url": license_url if permitted else source_page,
                    "artist": plain_text(metadata.get("Artist", {}).get("value", "")),
                    "attribution": plain_text(metadata.get("Attribution", {}).get("value", "")),
                    "restrictions": plain_text(metadata.get("Restrictions", {}).get("value", "")),
                }
        return None


def enrich_game(db, db_path, url, stop_event=None, fetcher=None, provider=None, refresh_artwork=False):
    record = db.execute("""SELECT r.*,e.metadata_at,e.artwork_at,e.artwork_status FROM roms r
        LEFT JOIN enrichments e ON e.rom_url=r.url WHERE r.url=?""", (url,)).fetchone()
    if record is None:
        raise ValueError("Game is no longer in the catalog")
    with db:
        db.execute("INSERT OR IGNORE INTO enrichments(rom_url) VALUES (?)", (url,))
    if record["metadata_at"] is None and record["source_id"] == "romspedia":
        metadata = parse_details((fetcher or DetailFetcher()).get(url))
        with db:
            db.execute("UPDATE enrichments SET metadata=?,metadata_at=? WHERE rom_url=?",
                       (json.dumps(metadata), datetime.now(timezone.utc).isoformat(), url))
    if stop_event and stop_event.is_set():
        raise InterruptedError("Enrichment stopped")
    if (record["artwork_at"] is None or record["artwork_status"] == "unsupported_source" or
            refresh_artwork and record["artwork_status"] != "cached"):
        provider = provider or Wikimedia(Path(db_path).resolve().parent / "artwork", stop_event)
        try:
            artwork = provider.find(record["title"], record["console"])
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            with db:
                db.execute("""UPDATE enrichments SET artwork_status='failed',artwork=?,artwork_at=NULL
                    WHERE rom_url=?""", (json.dumps({"reason": str(error)}), url))
            raise
        with db:
            db.execute("UPDATE enrichments SET artwork_status=?,artwork=?,artwork_at=? WHERE rom_url=?",
                       (artwork["status"], json.dumps(artwork), datetime.now(timezone.utc).isoformat(), url))
    row = db.execute("SELECT * FROM enrichments WHERE rom_url=?", (url,)).fetchone()
    return {"metadata": json.loads(row["metadata"]), "artwork": json.loads(row["artwork"]),
            "artwork_status": row["artwork_status"]}


def enrich(db, db_path, max_games=20, stop_event=None, refresh=False):
    fetcher, provider = None, None
    if refresh:
        with db:
            db.execute("""UPDATE enrichments SET metadata_at=NULL,artwork_at=NULL
                WHERE rom_url IN (SELECT url FROM roms WHERE source_id='romspedia')""")
    count = 0
    while (not max_games or count < max_games) and not (stop_event and stop_event.is_set()):
        record = db.execute("""SELECT r.url,r.title,r.console,e.metadata_at FROM roms r
            LEFT JOIN enrichments e ON e.rom_url=r.url
            WHERE r.source_id='romspedia' AND (e.metadata_at IS NULL OR e.artwork_at IS NULL)
            ORDER BY r.rowid LIMIT 1""").fetchone()
        if record is None:
            break
        print(f"Enriching {record['title']} ({record['console']})", flush=True)
        if fetcher is None:
            fetcher = DetailFetcher()
        if provider is None:
            provider = Wikimedia(Path(db_path).resolve().parent / "artwork", stop_event)
        try:
            result = enrich_game(db, db_path, record["url"], stop_event, fetcher, provider)
        except InterruptedError:
            if stop_event is not None and stop_event.is_set():
                break
            raise
        count += 1
        print(f"  Metadata saved; artwork: {result['artwork_status']}", flush=True)
    print(f"Enrichment checkpoints saved for {count} games this run.", flush=True)
