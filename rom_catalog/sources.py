import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import PurePosixPath
from urllib.parse import quote, unquote, urljoin, urlsplit

from .catalog import Document
from .downloads import DownloadClient
from .library import EXTENSIONS

ARCHIVE_CONSOLES = {
    "atari - 2600": ("atari-2600", "Atari 2600"),
    "arcade - mame 2003 plus": ("mame", "MAME 2003 Plus"),
    "nintendo - snes": ("super-nintendo", "SNES"),
    "nintendo - nes": ("nintendo", "NES"),
    "nintendo - n64": ("nintendo-64", "Nintendo 64"),
    "nintendo - ds": ("nintendo-ds", "Nintendo DS"),
    "nintendo - 3ds": ("nintendo-3ds", "Nintendo 3DS"),
    "nintendo - gamecube": ("nintendo-gamecube", "GameCube"),
    "game cube": ("nintendo-gamecube", "GameCube"),
    "nintendo - wii": ("nintendo-wii", "Wii"),
    "sony - playstation": ("playstation-1", "PlayStation"),
    "sony - playstation 2": ("playstation-2", "PlayStation 2"),
    "sony - playstation 3": ("playstation-3", "PlayStation 3"),
    "sony - playstation portable": ("playstation-portable", "PSP"),
    "sony - psp": ("playstation-portable", "PSP"),
    "psp": ("playstation-portable", "PSP"),
    "ps3": ("playstation-3", "PlayStation 3"),
    "sony - ps1": ("playstation-1", "PlayStation"),
    "nds": ("nintendo-ds", "Nintendo DS"),
    "nintendo - wii-u": ("nintendo-wii-u", "Wii U"),
    "sega - master system": ("sega-master-system", "Master System"),
    "sega - game gear": ("sega-game-gear", "Game Gear"),
    "sega - saturn": ("sega-saturn", "Saturn"),
    "sega - dreamcast": ("sega-dreamcast", "Dreamcast"),
    "sega - mega cd": ("sega-cd", "Mega CD"),
    "sega - sega cd": ("sega-cd", "Sega CD"),
    "sega - genesis": ("sega-genesis", "Genesis"),
    "nec - turbografx-16": ("pc-engine", "TurboGrafx-16"),
    "nec - turbografx cd": ("pc-engine-cd", "TurboGrafx CD"),
    "snk - neo geo": ("new-geo", "Neo Geo"),
    "snk - neo geo pocket": ("neo-geo-pocket", "Neo Geo Pocket"),
    "snk - neo geo pocket color": ("neo-geo-pocket-color", "Neo Geo Pocket Color"),
    "microsoft - xbox": ("xbox", "Xbox"),
    "microsoft - xbox 360": ("xbox-360", "Xbox 360"),
    "atari - 5200": ("atari-5200", "Atari 5200"),
    "atari - 7800": ("atari-7800", "Atari 7800"),
    "atari - jaguar": ("atari-jaguar", "Atari Jaguar"),
    "atari - lynx": ("atari-lynx", "Atari Lynx"),
    "atari - st": ("atari-st", "Atari ST"),
    "bandai - wonderswan": ("wonderswan", "WonderSwan"),
    "bandai-wonderswancolor": ("wonderswan-color", "WonderSwan Color"),
    "casio - loopy": ("casio-loopy", "Casio Loopy"),
    "casio - pv-1000": ("casio-pv-1000", "Casio PV-1000"),
    "coleco-colecovision": ("colecovision", "ColecoVision"),
    "commodore-64": ("commodore-64", "Commodore 64"),
    "commodore-64pp": ("commodore-64-preservation", "C64 Preservation"),
    "commodore-64tapes": ("commodore-64-tapes", "C64 Tapes"),
    "commodore-amiga": ("commodore-amiga", "Amiga"),
    "commodore-plus-4": ("commodore-plus-4", "Commodore Plus/4"),
    "commodore-vic-20": ("commodore-vic-20", "Commodore VIC-20"),
    "emerson-arcadia2001": ("arcadia-2001", "Arcadia 2001"),
    "entex-adventurevision": ("adventure-vision", "Adventure Vision"),
    "epoch-supercassettevision": ("super-cassette-vision", "Super Cassette Vision"),
    "fairchild-channelf": ("fairchild-channel-f", "Channel F"),
    "funtech-superacan": ("super-acan", "Super A'can"),
    "gamepark-gp32": ("gamepark-gp32", "GP32"),
    "gce-vectrex": ("gce-vectrex", "Vectrex"),
    "hartung-gamemaster": ("hartung-game-master", "Game Master"),
    "leapfrog-leapsterlearninggamesystem": ("leapster", "Leapster"),
    "magnavox-odyssey2": ("magnavox-odissey-2", "Odyssey 2"),
    "microsoft-msx": ("msx", "MSX"),
    "microsoft-msx2": ("msx-2", "MSX2"),
    "nec-pcengine-turbografx16": ("pc-engine", "PC Engine / TurboGrafx-16"),
    "nec-supergrafx": ("supergrafx", "SuperGrafx"),
    "nintendo-famicomdisksystem": ("famicom", "Famicom Disk System"),
    "nintendo-gameboy": ("gameboy", "Game Boy"),
    "nintendo-gameboyadvance": ("gameboy-advance", "Game Boy Advance"),
    "nintendo-gameboyadvancee-cards": ("gba-e-cards", "GBA e-Reader cards"),
    "nintendo-gameboycolor": ("gameboy-color", "Game Boy Color"),
    "nintendo-nintendoentertainmentsystem": ("nintendo", "NES"),
    "nintendo-pokemonmini": ("pokemon-mini", "Pokemon Mini"),
    "nintendo-satellaview": ("satellaview", "Satellaview"),
    "nintendo-sufamiturbo": ("sufami-turbo", "SuFami Turbo"),
    "nintendo-supernintendoentertainmentsystem": ("super-nintendo", "SNES"),
    "nintendo-virtualboy": ("nintendo-virtual-boy", "Virtual Boy"),
    "philips-videopac": ("philips-videopac", "Philips Videopac"),
    "rca-studioii": ("rca-studio-ii", "RCA Studio II"),
    "sega-32x": ("sega-32x", "32X"),
    "sega-megadrive-genesis": ("sega-genesis", "Mega Drive / Genesis"),
}

def console_for(name):
    name = re.split(r"[\[(]", name)[0].strip()
    key = re.sub(r"[^a-z0-9]", "", name.casefold())
    return next((value for stem, value in ARCHIVE_CONSOLES.items()
                 if re.sub(r"[^a-z0-9]", "", stem) == key), None)


def file_url(identifier, filename):
    return f"https://archive.org/download/{identifier}/{quote(filename, safe='/')}"


def archive_definition(url, name=None):
    if not isinstance(url, str):
        raise ValueError("Provide an Archive.org collection URL")
    parts = urlsplit(url)
    match = re.fullmatch(r"/(download|details)/([A-Za-z0-9][A-Za-z0-9_.-]{0,199})(/.*)?", parts.path)
    if (parts.scheme != "https" or parts.netloc != "archive.org" or parts.query or
            parts.fragment or match is None):
        raise ValueError("Use an Archive.org /download/<identifier>/<optional-folder>/ or /details/<identifier> URL")
    identifier = match[2]
    prefix = unquote(match[3] or "").strip("/")
    if (match[1] == "details" and prefix or "\\" in prefix or
            any(part in ("", ".", "..") for part in prefix.split("/") if prefix) or
            any(ord(c) < 32 for c in prefix) or ":" in prefix or
            (prefix and PurePosixPath(prefix).suffix)):
        raise ValueError("The source scope must be a safe directory, not a file or traversal path")
    prefix = prefix + "/" if prefix else ""
    name = name.strip() if isinstance(name, str) else identifier
    if not 1 <= len(name) <= 120:
        raise ValueError("Source name must contain 1-120 characters")
    identity = identifier + ("/" + prefix if prefix else "")
    return {"id": "archive-" + hashlib.sha256(identity.encode()).hexdigest()[:12],
            "name": name, "url": file_url(identifier, prefix).rstrip("/"),
            "kind": "archive", "identifier": identifier, "prefix": prefix}


def register_archive(db, definition, stop_event, progress):
    client = DownloadClient(stop_event, progress, kind="archive")
    with client.open(f"https://archive.org/metadata/{definition['identifier']}") as response:
        data = response.read(12 * 1024 * 1024 + 1)
        if len(data) > 12 * 1024 * 1024:
            raise ValueError("Archive metadata exceeds the 12 MiB limit")
    metadata = json.loads(data)
    if (not isinstance(metadata, dict) or not isinstance(metadata.get("metadata"), dict) or
            not isinstance(metadata.get("files"), list) or
            metadata["metadata"].get("identifier") != definition["identifier"]):
        raise ValueError("Archive.org did not return this collection's metadata")
    archives, direct, assets = {}, [], []
    prefix = definition.get("prefix", "")
    category = "system" if definition["identifier"] == "RetroarchSystemFiles" else "roms"
    restricted = str(metadata["metadata"].get("access-restricted-item", "")).casefold() == "true"
    for file in metadata.get("files", []):
        if not isinstance(file, dict) or not isinstance(file.get("name"), str):
            raise ValueError("Archive.org returned an invalid file record")
        filename = file["name"]
        path = PurePosixPath(filename)
        if (path.is_absolute() or ".." in path.parts or "\\" in filename or
                any(ord(c) < 32 for c in filename)):
            raise ValueError("Unsafe Archive.org filename")
        if not filename.startswith(prefix) or path.suffix.casefold() not in EXTENSIONS:
            continue
        restricted = restricted or str(file.get("private", "")).casefold() == "true"
        if category == "system":
            assets.append((definition["id"], file_url(definition["identifier"], filename),
                           filename, int(file.get("size", 0))))
            continue
        relative = PurePosixPath(filename[len(prefix):])
        if relative.name.startswith("_") or re.search(r"\b(?:docs|documentation|tools)\b", relative.stem, re.I):
            continue
        mapped = console_for(relative.stem) if path.suffix.casefold() == ".zip" else None
        if mapped is None and len(relative.parts) == 1 and path.suffix.casefold() == ".zip":
            mapped = ("archive-" + hashlib.sha256(filename.encode()).hexdigest()[:12], relative.stem)
        if mapped:
            console, name = mapped
            archives.setdefault(console, {"name": name, "parts": []})["parts"].append(filename)
        else:
            mapped = next((value for part in relative.parts[:-1] if (value := console_for(part))), None)
            if mapped:
                console, name = mapped
                archives.setdefault(console, {"name": name, "parts": []})
                direct.append({"url": file_url(definition["identifier"], filename),
                               "title": path.stem, "file_name": path.name,
                               "size": int(file["size"]), "console": console})
    if not archives and not assets:
        raise ValueError("No supported console collections, game files, or system assets found in this source scope")
    if stop_event.is_set():
        raise InterruptedError("Source indexing stopped")
    with db:
        db.execute("""INSERT INTO catalog_sources VALUES (:id,:name,:url,:kind,:identifier)
            ON CONFLICT(id) DO UPDATE SET name=excluded.name,url=excluded.url""", definition)
        db.execute("""INSERT INTO source_details VALUES (?,?,?,?)
            ON CONFLICT(source_id) DO UPDATE SET prefix=excluded.prefix,
            category=excluded.category,restricted=excluded.restricted""",
            (definition["id"], prefix, category, int(restricted)))
        db.execute("DELETE FROM source_archive_parts WHERE source_id=?", (definition["id"],))
        db.execute("DELETE FROM source_assets WHERE source_id=?", (definition["id"],))
        db.executemany("INSERT INTO source_assets VALUES (?,?,?,?)", assets)
        now = datetime.now(timezone.utc).isoformat()
        for console, archive in archives.items():
            filename = archive["parts"][0] if archive["parts"] else ""
            db.execute("""INSERT INTO source_archives(source_id,console,name,filename) VALUES (?,?,?,?)
                ON CONFLICT(source_id,console) DO UPDATE SET name=excluded.name,filename=excluded.filename""",
                (definition["id"], console, archive["name"], filename))
            db.executemany("INSERT INTO source_archive_parts VALUES (?,?,?)",
                           [(definition["id"], console, part) for part in archive["parts"]])
            if not archive["parts"]:
                db.execute("UPDATE source_archives SET last_import=? WHERE source_id=? AND console=?",
                           (now, definition["id"], console))
        save_entries(db, direct, definition["id"], definition["url"])
    progress(files_processed=len(archives) + len(assets), source_id=definition["id"],
             direct_games=len(direct), phase="source registered")


def save_entries(db, records, source_id, source_url):
    now = datetime.now(timezone.utc).isoformat()
    for record in records:
        db.execute("""INSERT INTO roms(url,title,console,tags,first_seen,last_seen,source_id)
            VALUES (?,?,?,'[]',?,?,?) ON CONFLICT(url) DO UPDATE SET
            title=excluded.title,last_seen=excluded.last_seen""",
            (record["url"], record["title"], record["console"], now, now, source_id))
        facts = {"file_name": record["file_name"], "file_size": f"{record['size']} bytes",
                 "file_format": PurePosixPath(record["file_name"]).suffix[1:].upper(), "source": source_url}
        db.execute("""INSERT INTO enrichments(rom_url,metadata,metadata_at)
            VALUES (?,?,?) ON CONFLICT(rom_url) DO UPDATE SET
            metadata=excluded.metadata,metadata_at=excluded.metadata_at""",
            (record["url"], json.dumps(facts), now))


def parse_archive_entries(html, source, archive):
    prefix = f"/download/{source['identifier']}/{archive['filename']}/"
    records = {}
    for row in Document(html).root.walk():
        if row.tag != "tr":
            continue
        cells = [node for node in row.walk() if node.tag == "td"]
        for node in row.walk():
            if node.tag != "a":
                continue
            url = urljoin("https://archive.org", node.attrs.get("href", ""))
            parts = urlsplit(url)
            decoded_path = unquote(parts.path)
            if parts.scheme != "https" or parts.netloc != "archive.org" or not decoded_path.startswith(prefix):
                continue
            member = decoded_path[len(prefix):]
            path = PurePosixPath(member)
            if path.is_absolute() or ".." in path.parts or "\\" in member:
                raise ValueError("Archive member path escapes its collection")
            if path.suffix.casefold() not in EXTENSIONS:
                continue
            if parts.query or parts.fragment:
                raise ValueError("Unexpected query or fragment in archive member link")
            size = cells[-1].text() if cells else ""
            if not size.isdigit():
                raise ValueError("Archive game entry has no valid size")
            records[url] = {"url": url, "title": path.stem, "file_name": path.name,
                            "size": int(size), "console": archive["console"],
                            "index_url": f"https://archive.org/download/{source['identifier']}/{quote(archive['filename'], safe='')}/"}
    if not records:
        raise ValueError("No individual game entries found; source may be restricted or markup changed")
    return list(records.values())


def import_archive_console(db, source_id, console, stop_event, progress):
    source = db.execute("SELECT * FROM catalog_sources WHERE id=? AND kind='archive'", (source_id,)).fetchone()
    archive = db.execute("SELECT * FROM source_archives WHERE source_id=? AND console=?",
                         (source_id, console)).fetchone()
    if source is None or archive is None:
        raise ValueError("This console is not available from the selected Archive.org source")
    progress(current_title=archive["name"], phase="reading archive contents")
    client = DownloadClient(stop_event, progress, kind="archive")
    parts = [row["filename"] for row in db.execute(
        "SELECT filename FROM source_archive_parts WHERE source_id=? AND console=? ORDER BY filename",
        (source_id, console))]
    if not parts and archive["filename"]:
        parts = [archive["filename"]]
    records = []
    for filename in parts:
        url = f"https://archive.org/download/{source['identifier']}/{quote(filename, safe='')}/"
        entries = parse_archive_entries(client.html(url), source, {**dict(archive), "filename": filename})
        records.extend(entries)
        if stop_event.is_set():
            raise InterruptedError("Console indexing stopped")
    if stop_event.is_set():
        raise InterruptedError("Console indexing stopped")
    now = datetime.now(timezone.utc).isoformat()
    with db:
        for record in records:
            save_entries(db, [record], source_id, record["index_url"])
        db.execute("UPDATE source_archives SET last_import=? WHERE source_id=? AND console=?",
                   (now, source_id, console))
    progress(files_processed=len(records), phase="console indexed")
