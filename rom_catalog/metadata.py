import hashlib
import json
import logging
import os
import re
import sqlite3
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from xml.etree import ElementTree

from .enrichment import enrich_game
from .library import read_gamelist, validate_root

MAX_XML = 32 * 1024 * 1024


def safe_directory(path):
    if not path.is_dir() or path.is_symlink() or path.is_junction():
        raise ValueError(f"Metadata directory must be an existing non-linked folder: {path}")


def read_xml(path):
    if path.is_symlink():
        raise ValueError("Metadata XML must not be a symbolic link")
    with path.open("rb") as stream:
        data = stream.read(MAX_XML + 1)
    declarations = data.replace(b"\x00", b"").upper()
    if len(data) > MAX_XML or b"<!DOCTYPE" in declarations or b"<!ENTITY" in declarations:
        raise ValueError("Metadata XML exceeds limits or contains unsupported declarations")
    try:
        parser = ElementTree.XMLParser(target=ElementTree.TreeBuilder(insert_comments=True, insert_pis=True))
        root = ElementTree.fromstring(data, parser)
    except ElementTree.ParseError as error:
        raise ValueError(f"Invalid metadata XML at {path}: {error}") from error
    if root.tag != "gameList":
        raise ValueError("Expected native Batocera gameList XML")
    return data, root


def path_key(raw):
    path = PurePosixPath(raw.replace("\\", "/"))
    if not raw or path.is_absolute() or ".." in path.parts or ":" in raw:
        raise ValueError("Gamelist entry must use a relative path within its console folder")
    return str(path).casefold()


def atomic_write(path, data, previous=None, check_previous=False):
    if path.is_symlink():
        raise ValueError("Metadata output must not be a symbolic link")
    descriptor, name = tempfile.mkstemp(prefix=".rom-catalog-", suffix=".part", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        if check_previous:
            current = read_xml(path)[0] if path.exists() else None
            if current != previous:
                raise OSError("Gamelist changed during merge; no update applied. Stop the frontend and retry.")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_new(path, data):
    descriptor, name = tempfile.mkstemp(prefix=".rom-catalog-", suffix=".part", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(data)
        if path.exists():
            if path.is_symlink() or path.read_bytes() != data:
                raise FileExistsError(f"Existing metadata/media file differs; not overwritten: {path}")
        elif os.name == "nt":
            os.rename(temporary, path)
        else:
            os.link(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def xml_bytes(root):
    data = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
    try:
        ElementTree.fromstring(data)
    except ElementTree.ParseError as error:
        raise ValueError(f"Metadata contains invalid XML characters: {error}") from error
    return data


def save_status(db, url, path, status, warning=None, stage_path=None):
    with db:
        db.execute("""INSERT INTO accompaniments VALUES (?,?,?,?,?,?)
            ON CONFLICT(rom_url) DO UPDATE SET local_path=excluded.local_path,
            status=excluded.status,warning=excluded.warning,stage_path=excluded.stage_path,
            updated_at=excluded.updated_at""",
            (url, str(path), status, warning, str(stage_path) if stage_path else None,
             datetime.now(timezone.utc).isoformat()))


def stage_game(db, db_path, url, path, stop_event, progress, refresh_artwork=False):
    path = Path(path)
    stage_path = None
    warning = None
    try:
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError("The downloaded ROM is unavailable for metadata")
        safe_directory(path.parent)
        indexed = next((row for row in db.execute(
            "SELECT root,relative_path FROM library_files WHERE rom_url=? AND present=1", (url,))
            if Path(row["root"]) / row["relative_path"] == path), None)
        if indexed is None:
            raise ValueError("Metadata requires an indexed ROM")
        relative = Path(indexed["relative_path"])
        path_key(relative.as_posix())
        if len(relative.parts) < 2:
            raise ValueError("Metadata requires a ROM inside a console folder")
        console_directory = Path(indexed["root"]) / relative.parts[0]
        safe_directory(console_directory)
        system_relative = Path(*relative.parts[1:]).as_posix()
        save_status(db, url, path, "running")
        progress(phase="fetching metadata")
        try:
            result = enrich_game(db, db_path, url, stop_event, refresh_artwork=refresh_artwork)
        except InterruptedError:
            raise
        except (OSError, ValueError, subprocess.TimeoutExpired) as error:
            warning = f"Metadata/artwork fetch failed: {error}"
            logging.warning("%s: %s", url, warning, exc_info=True)
            row = db.execute("SELECT * FROM enrichments WHERE rom_url=?", (url,)).fetchone()
            result = {"metadata": json.loads(row["metadata"]) if row else {},
                      "artwork": json.loads(row["artwork"]) if row else {},
                      "artwork_status": row["artwork_status"] if row else "failed"}
        if stop_event.is_set():
            raise InterruptedError("Metadata staging stopped")
        rom = db.execute("SELECT * FROM roms WHERE url=?", (url,)).fetchone()
        if rom is None:
            raise ValueError("Game is no longer in the catalog")
        facts = result["metadata"]
        root = ElementTree.Element("gameList")
        game = ElementTree.SubElement(root, "game")
        ElementTree.SubElement(game, "path").text = "./" + system_relative
        ElementTree.SubElement(game, "name").text = rom["title"]
        for key, tag in (("genre", "genre"), ("region", "region"), ("language", "lang"),
                         ("publisher", "publisher"), ("developer", "developer")):
            if facts.get(key):
                ElementTree.SubElement(game, tag).text = str(facts[key])
        date = facts.get("release_date")
        if date and re.fullmatch(r"\d{8}T\d{6}", date):
            ElementTree.SubElement(game, "releasedate").text = date
        artwork = result["artwork"]
        if result["artwork_status"] == "cached":
            name = artwork.get("local_file", "")
            if not re.fullmatch(r"[a-f0-9]{64}\.(png|jpg|webp)", name):
                raise ValueError("Invalid cached artwork filename")
            cached = Path(db_path).resolve().parent / "artwork" / name
            data = cached.read_bytes()
            if hashlib.sha256(data).hexdigest() != name.split(".")[0]:
                raise ValueError("Cached artwork content does not match its checksum")
            images = console_directory / "images"
            images.mkdir(exist_ok=True)
            safe_directory(images)
            target = images / ("rom-catalog-" + name)
            write_new(target, data)
            credit = target.with_name(target.name + ".license.json")
            write_new(credit, json.dumps(artwork, indent=2).encode("utf-8"))
            ElementTree.SubElement(game, "image").text = "./images/" + target.name
        elif not warning:
            warning = artwork.get("reason") or f"Artwork unavailable: {result['artwork_status']}"
        progress(phase="staging Batocera metadata")
        directory = Path(db_path).resolve().parent / "metadata"
        directory.mkdir(exist_ok=True)
        safe_directory(directory)
        stage_path = directory / (hashlib.sha256(url.encode()).hexdigest() + ".xml")
        atomic_write(stage_path, xml_bytes(root))
        save_status(db, url, path, "staged", warning, stage_path)
        if warning:
            progress(metadata_warning=warning)
        return warning
    except InterruptedError as error:
        save_status(db, url, path, "stopped", str(error), stage_path)
        raise
    except (OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as error:
        warning = f"Metadata staging failed: {error}"
        logging.warning("%s: %s", url, warning, exc_info=True)
        save_status(db, url, path, "failed", warning, stage_path)
        progress(metadata_warning=warning)
        return warning


def apply_staged(db, folder, stop_event, progress):
    root = validate_root(folder)
    if not root.is_dir():
        raise FileNotFoundError("Batocera ROM folder is unavailable")
    records = [row for row in db.execute("SELECT * FROM accompaniments WHERE status='staged'")
               if Path(row["local_path"]).is_relative_to(root)]
    if not records:
        raise ValueError("No staged metadata is available for the selected ROM folder")
    processed = 0
    for record in records:
        if stop_event.is_set():
            raise InterruptedError("Metadata merge stopped")
        path = Path(record["local_path"])
        relative = path.relative_to(root)
        if len(relative.parts) < 2:
            raise ValueError("Staged ROM must be inside a console directory")
        console_directory = root / relative.parts[0]
        safe_directory(console_directory)
        safe_directory(path.parent)
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError(f"Staged ROM no longer exists: {path}")
        _, staged = read_xml(Path(record["stage_path"]))
        entries = staged.findall("game")
        system_relative = Path(*relative.parts[1:]).as_posix()
        if len(entries) != 1 or path_key(entries[0].findtext("path", "")) != path_key(system_relative):
            raise ValueError("Staged metadata does not identify its downloaded ROM")
        target = console_directory / "gamelist.xml"
        previous, gamelist = read_xml(target) if target.exists() else (None, ElementTree.Element("gameList"))
        matches = [game for game in gamelist.findall("game")
                   if path_key(game.findtext("path", "")) == path_key(system_relative)]
        if len(matches) > 1:
            raise ValueError("Existing gamelist has duplicate entries for this ROM; resolve before merging")
        if matches:
            game = matches[0]
            for field in entries[0]:
                current = game.find(field.tag)
                if current is None:
                    game.append(field)
                elif not (current.text or "").strip():
                    current.text = field.text
        else:
            gamelist.append(entries[0])
        if stop_event.is_set():
            raise InterruptedError("Metadata merge stopped")
        data = xml_bytes(gamelist)
        if len(data) > MAX_XML:
            raise ValueError("Merged gamelist exceeds the 32 MiB limit")
        if previous is not None:
            backup = target.with_name("gamelist.xml.rom-catalog-" + hashlib.sha256(previous).hexdigest()[:16] + ".bak")
            write_new(backup, previous)
        atomic_write(target, data, previous, check_previous=True)
        save_status(db, record["rom_url"], path, "applied", record["warning"], record["stage_path"])
        imported = read_gamelist(console_directory).get(str(Path(system_relative)).casefold(), {})
        with db:
            db.execute("UPDATE library_files SET gamelist_metadata=? WHERE root=? AND relative_path=?",
                       (json.dumps(imported), str(root), str(relative)))
        processed += 1
        progress(files_processed=processed, current_title=path.name, phase="merging Batocera metadata")
    progress(files_processed=processed, phase="metadata applied; restart the Batocera frontend")
