import hashlib
import json
import logging
import os
import re
import zlib
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath
from xml.etree import ElementTree

SYSTEMS = {
    "snes": "super-nintendo", "nes": "nintendo", "gb": "gameboy",
    "gbc": "gameboy-color", "gba": "gameboy-advance", "nds": "nintendo-ds",
    "3ds": "nintendo-3ds", "psp": "playstation-portable", "ps2": "playstation-2",
    "psx": "playstation-1", "n64": "nintendo-64", "megadrive": "sega-genesis",
    "mastersystem": "sega-master-system", "gamegear": "sega-game-gear",
    "dreamcast": "sega-dreamcast", "saturn": "sega-saturn", "gamecube": "nintendo-gamecube",
    "wii": "nintendo-wii", "mame": "mame", "neogeo": "new-geo",
    "atari5200": "atari-5200", "atari7800": "atari-7800", "jaguar": "atari-jaguar",
    "lynx": "atari-lynx", "atarist": "atari-st", "wswan": "wonderswan",
    "wswanc": "wonderswan-color", "colecovision": "colecovision",
    "c64": "commodore-64", "amiga500": "commodore-amiga", "vic20": "commodore-vic-20",
    "arcadia": "arcadia-2001", "advision": "adventure-vision", "scv": "super-cassette-vision",
    "channelf": "fairchild-channel-f", "superacan": "super-acan", "gp32": "gamepark-gp32",
    "vectrex": "gce-vectrex", "odyssey2": "magnavox-odissey-2", "msx1": "msx",
    "msx2": "msx-2", "pcengine": "pc-engine", "supergrafx": "supergrafx",
    "fds": "famicom", "pokemini": "pokemon-mini", "satellaview": "satellaview",
    "sufami": "sufami-turbo", "virtualboy": "nintendo-virtual-boy", "sega32x": "sega-32x",
    "atari2600": "atari-2600", "pcenginecd": "pc-engine-cd",
    "segacd": "sega-cd", "ngp": "neo-geo-pocket", "ngpc": "neo-geo-pocket-color",
    "xbox": "xbox", "xbox360": "xbox-360", "ps3": "playstation-3",
    "wiiu": "nintendo-wii-u",
}
EXTENSIONS = {
    ".zip", ".7z", ".rar", ".sfc", ".smc", ".nes", ".fds", ".gb", ".gbc", ".gba",
    ".nds", ".3ds", ".cia", ".iso", ".chd", ".cso", ".cue", ".bin", ".mdf", ".mds",
    ".pbp", ".elf", ".n64", ".z64", ".v64", ".sms", ".gg", ".gen", ".md", ".32x",
    ".m3u", ".m3u8", ".a26", ".a52", ".a78", ".pce", ".ngp", ".ngc", ".ws",
    ".wsc", ".tap", ".tzx", ".d64", ".adf", ".ipf", ".rom", ".exe", ".wad",
    ".rvz", ".wbfs", ".wua", ".wud",
}


def validate_root(value):
    if not isinstance(value, str) or not value.strip() or len(value) > 1024:
        raise ValueError("Provide a Windows folder or UNC share path (1-1024 characters)")
    root = Path(value.strip())
    if not root.is_absolute() or root.parent == root:
        raise ValueError("Use an absolute ROM-folder path, not a drive/filesystem root")
    return root


def matching_name(value):
    value = Path(value).stem if Path(value).suffix.casefold() in EXTENSIONS else value
    aliases = {"e": "eu", "europe": "eu", "u": "usa", "us": "usa",
               "japan": "j", "jpn": "j", "world": "world"}
    value = re.sub(r"\(([^()]+)\)", lambda m: "(" + aliases.get(m[1].casefold(), m[1]) + ")", value)
    value = re.sub(r"\[(?:!|b\d*|o\d*|h\d*)\]", "", value, flags=re.IGNORECASE)
    return "".join(c for c in value.casefold() if c.isalnum())


def read_gamelist(directory):
    path = directory / "gamelist.xml"
    if not path.is_file():
        return {}
    if path.stat().st_size > 32 * 1024 * 1024:
        raise ValueError(f"Gamelist exceeds the 32 MiB import limit: {path}")
    try:
        root = ElementTree.parse(path).getroot()
    except ElementTree.ParseError as error:
        raise ValueError(f"Invalid gamelist XML at {path}: {error}") from error
    if root.tag != "gameList":
        raise ValueError(f"Expected gameList XML at {path}")
    result = {}
    fields = {"name": "title", "genre": "genre", "region": "region", "lang": "language",
              "language": "language", "publisher": "publisher", "developer": "developer",
              "releasedate": "release_date", "crc32": "gamelist_crc32"}
    for game in root.findall("game"):
        raw = game.findtext("path", "")
        # Windows rules accept both separators and reject drive or rooted paths on any host.
        relative = PureWindowsPath(raw)
        if not raw:
            raise ValueError(f"Gamelist game has no path: {path}")
        if relative.anchor or ".." in relative.parts:
            raise ValueError(f"Gamelist game path escapes its system directory: {raw}")
        metadata = {target: value.strip() for tag, target in fields.items()
                    if (value := game.findtext(tag)) and value.strip()}
        metadata["source"] = "Batocera gamelist.xml (existing scraper metadata)"
        result[relative.as_posix().casefold()] = metadata
    return result


def file_hashes(path, stop_event=None, progress=None):
    crc = 0
    sha = hashlib.sha1()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            if stop_event is not None and stop_event.is_set():
                raise InterruptedError("Library scan stopped")
            crc = zlib.crc32(chunk, crc)
            sha.update(chunk)
            if progress:
                progress(len(chunk))
    return f"{crc & 0xffffffff:08X}", sha.hexdigest()


def catalog_names(db):
    names = {}
    for row in db.execute("""SELECT r.url,r.title,r.console,e.metadata FROM roms r
        LEFT JOIN enrichments e ON e.rom_url=r.url"""):
        values = [row["title"]]
        if row["metadata"]:
            filename = json.loads(row["metadata"]).get("file_name")
            if filename:
                values.append(filename)
        for value in values:
            names.setdefault((row["console"], matching_name(value)), set()).add(row["url"])
    return names


def scan_library(db, folder, hashes=True, stop_event=None, progress=None):
    root = validate_root(folder)
    folder = str(root)
    with db:
        db.execute("""INSERT INTO library_roots(path,status) VALUES (?,'scanning')
            ON CONFLICT(path) DO UPDATE SET status='scanning',error=NULL""", (folder,))
    try:
        if not root.is_dir():
            raise FileNotFoundError(f"ROM folder is unavailable: {folder}. Power on Batocera and check its share.")
        previous = {row["relative_path"]: dict(row) for row in db.execute(
            "SELECT * FROM library_files WHERE root=?", (folder,))}
        names = catalog_names(db)
        gamelists = {}
        staged = []
        bytes_read = 0

        def report(amount=0):
            nonlocal bytes_read
            bytes_read += amount
            if progress:
                progress(files_processed=len(staged), bytes_read=bytes_read)

        def walk_error(error):
            raise error

        for directory, directories, files in os.walk(root, followlinks=False, onerror=walk_error):
            directories[:] = [name for name in directories if name.casefold() not in
                              ("images", "videos", "media", ".git", ".trash") and
                              not (Path(directory) / name).is_symlink() and
                              not (Path(directory) / name).is_junction()]
            for filename in sorted(files):
                if stop_event is not None and stop_event.is_set():
                    raise InterruptedError("Library scan stopped")
                path = Path(directory) / filename
                if path.suffix.casefold() not in EXTENSIONS or path.is_symlink():
                    continue
                relative = path.relative_to(root)
                key = str(relative)
                system = relative.parts[0].casefold() if len(relative.parts) > 1 else ""
                if system not in gamelists:
                    gamelists[system] = read_gamelist(root / system)
                system_relative = Path(*relative.parts[1:]) if system else relative
                metadata = gamelists[system].get(system_relative.as_posix().casefold(), {})
                info = path.stat()
                old = previous.get(key)
                if hashes:
                    if (old and old["size"] == info.st_size and old["mtime_ns"] == info.st_mtime_ns and
                            old["crc32"] and old["sha1"]):
                        crc, sha = old["crc32"], old["sha1"]
                    else:
                        crc, sha = file_hashes(path, stop_event, report)
                else:
                    crc, sha = None, None
                after = path.stat()
                if (info.st_size, info.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
                    raise OSError(f"File changed during scan; retry once copying finishes: {path}")
                console = SYSTEMS.get(system)
                candidates = names.get((console, matching_name(filename)), set())
                if not candidates and metadata.get("title") and not re.search(r"[\(\[]", path.stem):
                    candidates = names.get((console, matching_name(metadata["title"])), set())
                manual = bool(old and old["manual_match"])
                rom_url = old["rom_url"] if manual else next(iter(candidates)) if len(candidates) == 1 else None
                match_status = ("manual" if rom_url else "excluded") if manual else (
                    "matched" if rom_url else "ambiguous" if candidates else "unmatched")
                staged.append({
                    "root": folder, "relative_path": key, "system": system, "console": console,
                    "title": metadata.get("title") or path.stem, "size": info.st_size,
                    "mtime_ns": info.st_mtime_ns, "crc32": crc, "sha1": sha, "rom_url": rom_url,
                    "match_status": match_status, "manual_match": int(manual),
                    "gamelist_metadata": json.dumps(metadata),
                })
                report()
        if stop_event is not None and stop_event.is_set():
            raise InterruptedError("Library scan stopped")
        now = datetime.now(timezone.utc).isoformat()
        for item in staged:
            item["last_seen"] = now
        with db:
            db.execute("UPDATE library_files SET present=0 WHERE root=?", (folder,))
            for item in staged:
                db.execute("""INSERT INTO library_files
                    (root,relative_path,system,console,title,size,mtime_ns,crc32,sha1,rom_url,
                    match_status,manual_match,last_seen,gamelist_metadata)
                    VALUES (:root,:relative_path,:system,:console,:title,:size,:mtime_ns,:crc32,:sha1,
                    :rom_url,:match_status,:manual_match,:last_seen,:gamelist_metadata)
                    ON CONFLICT(root,relative_path) DO UPDATE SET system=excluded.system,
                    console=excluded.console,title=excluded.title,size=excluded.size,mtime_ns=excluded.mtime_ns,
                    crc32=excluded.crc32,sha1=excluded.sha1,
                    rom_url=CASE WHEN library_files.manual_match=1 THEN library_files.rom_url
                        ELSE excluded.rom_url END,
                    match_status=CASE WHEN library_files.manual_match=1 THEN library_files.match_status
                        ELSE excluded.match_status END,
                    manual_match=excluded.manual_match OR library_files.manual_match,present=1,
                    last_seen=excluded.last_seen,gamelist_metadata=excluded.gamelist_metadata""", item)
            db.execute("UPDATE library_roots SET status='completed',last_scan=?,error=NULL WHERE path=?",
                       (now, folder))
        logging.info("Indexed %d files from %s; remote files were not modified.", len(staged), folder)
    except (OSError, ValueError) as error:
        status = "stopped" if isinstance(error, InterruptedError) else "failed"
        with db:
            db.execute("UPDATE library_roots SET status=?,error=? WHERE path=?",
                       (status, str(error), folder))
        raise


def attach_downloads(db, records):
    urls = [item["url"] for item in records]
    if not urls:
        return records
    placeholders = ",".join("?" for _ in urls)
    manual = {row["rom_url"]: bool(row["manual_downloaded"]) for row in db.execute(
        "SELECT * FROM download_tracking WHERE rom_url IN (" + placeholders + ")", urls)}
    files = {}
    downloads = {row["rom_url"]: dict(row) for row in db.execute(
        "SELECT * FROM downloads WHERE rom_url IN (" + placeholders + ")", urls)}
    accompaniment = {row["rom_url"]: dict(row) for row in db.execute(
        "SELECT * FROM accompaniments WHERE rom_url IN (" + placeholders + ")", urls)}
    for row in db.execute("""SELECT f.*,r.status AS scan_status,r.last_scan,
        COALESCE(s.name,'Unknown') AS origin_name FROM library_files f
        JOIN library_roots r ON r.path=f.root LEFT JOIN catalog_sources s ON s.id=f.origin_source
        WHERE f.present=1 AND f.rom_url IN (""" + placeholders + ")", urls):
        item = dict(row)
        item["gamelist_metadata"] = json.loads(item["gamelist_metadata"])
        files.setdefault(item["rom_url"], []).append(item)
    for record in records:
        record["download"] = downloads.get(record["url"])
        record["accompaniment"] = accompaniment.get(record["url"])
        record["local_files"] = files.get(record["url"], [])
        record["manual_downloaded"] = manual.get(record["url"], False)
        record["downloaded"] = bool(record["local_files"]) or record["manual_downloaded"]
        imported = next((file["gamelist_metadata"] for file in record["local_files"]
                         if file["gamelist_metadata"]), {})
        record["batocera_metadata"] = imported
    return records
