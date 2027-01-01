import io
import json
import threading
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from rom_catalog.catalog import connect, parse_listing, save_page
from rom_catalog.downloads import DownloadClient, DownloadRedirects, filename_for, remote_url
from rom_catalog.sources import (
    archive_definition, import_archive_console, parse_archive_entries, register_archive,
)
from test_catalog import CatalogFixture, ServerFixture, LISTING, URL
from test_downloads import DownloadFixture, Response, zip_bytes

DEFINITION = archive_definition("https://archive.org/download/test-collection", "Test archive")
ARCHIVE = {"console": "gameboy-advance", "filename": "Nintendo-GameBoyAdvance.zip", "name": "GBA"}
ENTRY = "https://archive.org/download/test-collection/Nintendo-GameBoyAdvance.zip/Folder%2FExample%20%26%20Game.zip"
CONTENTS = f'<table><tr><td><a href="{ENTRY}">Folder/Example &amp; Game.zip</a></td><td></td><td>2016-01-01</td><td>123</td></tr></table>'


def save_archive(db):
    with db:
        db.execute("INSERT INTO catalog_sources VALUES (:id,:name,:url,:kind,:identifier)", DEFINITION)
        db.execute("INSERT INTO source_archives(source_id,console,name,filename) VALUES (?,?,?,?)",
                   (DEFINITION["id"], ARCHIVE["console"], ARCHIVE["name"], ARCHIVE["filename"]))


class SourceTests(CatalogFixture):
    def test_scoped_sources_register_direct_files_and_multiple_console_archives(self):
        definition = archive_definition("https://archive.org/download/test-collection/En-ROMs/")
        metadata = {"metadata": {"identifier": "test-collection", "access-restricted-item": "true"}, "files": [
            {"name": "En-ROMs/Nintendo - GameCube (A-M).zip"},
            {"name": "En-ROMs/Nintendo - GameCube (N-Z).zip"},
            {"name": "En-ROMs/Game cube/Example (USA).rvz", "size": "123"},
            {"name": "En-ROMs/Nintendo - GameCube/_Nintendo Docs.zip", "size": "123"},
            {"name": "Unrelated/Nintendo - SNES.zip"}]}
        with patch("rom_catalog.sources.DownloadClient") as client:
            client.return_value.open.return_value = io.BytesIO(json.dumps(metadata).encode())
            register_archive(self.db, definition, threading.Event(), Mock())
        self.assertNotEqual(definition["id"], DEFINITION["id"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM source_archives").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM source_archive_parts").fetchone()[0], 2)
        rom = self.db.execute("SELECT * FROM roms").fetchone()
        self.assertEqual(rom["console"], "nintendo-gamecube")
        self.assertIn("/En-ROMs/Game%20cube/Example%20%28USA%29.rvz", rom["url"])
        self.assertEqual(self.db.execute("SELECT restricted FROM source_details").fetchone()[0], 1)
        for url in ("https://archive.org/download/test/En-ROMs/../",
                    "https://archive.org/details/test/folder/",
                    "https://archive.org/download/test/file.zip"):
            with self.assertRaises(ValueError):
                archive_definition(url)

    def test_system_archives_are_cataloged_separately_not_as_games(self):
        definition = archive_definition("https://archive.org/download/RetroarchSystemFiles/Retroarch-System/")
        metadata = {"metadata": {"identifier": "RetroarchSystemFiles"}, "files": [
            {"name": "Retroarch-System/Example BIOS.zip", "size": "123", "private": "true"},
            {"name": "Other.zip", "size": "1"}]}
        with patch("rom_catalog.sources.DownloadClient") as client:
            client.return_value.open.return_value = io.BytesIO(json.dumps(metadata).encode())
            register_archive(self.db, definition, threading.Event(), Mock())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM roms").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM source_assets").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT category FROM source_details").fetchone()[0], "system")

    def test_all_archive_parts_are_imported_without_fetching_whole_zip_files(self):
        save_archive(self.db)
        with self.db:
            self.db.executemany("INSERT INTO source_archive_parts VALUES (?,?,?)", [
                (DEFINITION["id"], ARCHIVE["console"], ARCHIVE["filename"]),
                (DEFINITION["id"], ARCHIVE["console"], "Nintendo-GameBoyAdvance (B).zip")])
        second = CONTENTS.replace("Nintendo-GameBoyAdvance.zip", "Nintendo-GameBoyAdvance%20%28B%29.zip").replace(
            "Example%20%26%20Game", "Second%20Game")
        with patch("rom_catalog.sources.DownloadClient") as client:
            client.return_value.html.side_effect = [second, CONTENTS]
            import_archive_console(self.db, DEFINITION["id"], ARCHIVE["console"], threading.Event(), Mock())
            self.assertEqual(client.return_value.html.call_count, 2)
            client.return_value.open.assert_not_called()
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM roms").fetchone()[0], 2)

    def test_definitions_are_stable_and_reject_unrelated_urls(self):
        self.assertEqual(DEFINITION["id"], archive_definition(
            "https://archive.org/details/test-collection")["id"])
        for url in ("http://archive.org/download/test", "https://example.org/download/test",
                    "https://archive.org/download/../test", "https://user:secret@archive.org/download/test"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                archive_definition(url)

    def test_registering_console_archives_does_not_download_or_catalog_whole_archives_as_games(self):
        metadata = {"metadata": {"identifier": "test-collection"}, "files": [
            {"name": "Nintendo-GameBoyAdvance.zip"}, {"name": "test-collection_meta.xml"}]}
        with patch("rom_catalog.sources.DownloadClient") as client:
            client.return_value.open.return_value = io.BytesIO(json.dumps(metadata).encode())
            register_archive(self.db, DEFINITION, threading.Event(), Mock())
            client.return_value.open.assert_called_once_with("https://archive.org/metadata/test-collection")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM source_archives").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM roms").fetchone()[0], 0)

    def test_individual_members_are_parsed_without_cross_collection_links(self):
        foreign = CONTENTS.replace("/test-collection/", "/another-collection/")
        records = parse_archive_entries(CONTENTS + foreign, DEFINITION, ARCHIVE)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["url"], ENTRY)
        self.assertEqual(records[0]["title"], "Example & Game")
        self.assertEqual(records[0]["size"], 123)
        for html in ("<p>Access restricted</p>", CONTENTS.replace("Folder%2F", "..%2F"),
                     CONTENTS.replace("<td>123</td>", "<td>unknown</td>")):
            with self.subTest(html=html), self.assertRaises(ValueError):
                parse_archive_entries(html, DEFINITION, ARCHIVE)

    def test_optional_cell_end_tags_on_live_archive_pages(self):
        records = parse_archive_entries(CONTENTS.replace("</td>", ""), DEFINITION, ARCHIVE)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["size"], 123)

    def test_nested_archive_paths_accept_encoded_and_literal_directory_separators(self):
        archive = {**ARCHIVE, "filename": "En-ROMs/" + ARCHIVE["filename"]}
        for name in ("En-ROMs%2FNintendo-GameBoyAdvance.zip", "En-ROMs/Nintendo-GameBoyAdvance.zip"):
            html = CONTENTS.replace(ARCHIVE["filename"], name)
            entries = parse_archive_entries(html, DEFINITION, archive)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["title"], "Example & Game")
            self.assertIn("En-ROMs%2F", entries[0]["index_url"])

    def test_imports_keep_sources_and_selections_separate(self):
        save_archive(self.db)
        records, pages = parse_listing(LISTING, URL, "gameboy-advance")
        save_page(self.db, URL, "gameboy-advance", records, pages)
        with patch("rom_catalog.sources.DownloadClient") as client:
            client.return_value.html.return_value = CONTENTS
            import_archive_console(self.db, DEFINITION["id"], "gameboy-advance", threading.Event(), Mock())
            with self.db:
                self.db.execute("UPDATE roms SET selected=1 WHERE url=?", (ENTRY,))
            import_archive_console(self.db, DEFINITION["id"], "gameboy-advance", threading.Event(), Mock())
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM roms").fetchone()[0], 2)
        self.assertEqual(self.db.execute("SELECT selected FROM roms WHERE url=?", (ENTRY,)).fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT source_id FROM roms WHERE url=?", (ENTRY,)).fetchone()[0], DEFINITION["id"])
        facts = json.loads(self.db.execute("SELECT metadata FROM enrichments WHERE rom_url=?", (ENTRY,)).fetchone()[0])
        self.assertEqual(facts["file_name"], "Example & Game.zip")

    def test_archive_downloads_cannot_switch_to_another_source(self):
        self.assertEqual(filename_for(ENTRY, "archive"), "Example & Game.zip")
        self.assertEqual(remote_url(ENTRY, "archive"), ENTRY)
        client = DownloadClient(threading.Event(), Mock(), kind="archive")
        with patch.object(client, "html") as html:
            self.assertEqual(client.resolve(ENTRY), (ENTRY, ENTRY))
            html.assert_not_called()
        with self.assertRaises(ValueError):
            client.resolve(ENTRY, "https://www.romspedia.com/roms/game/download")
        with self.assertRaises(ValueError):
            remote_url(ENTRY)
        with self.assertRaises(ValueError):
            remote_url("https://archive.org.attacker.test/file.zip", "archive")
        with self.assertRaises(ValueError):
            DownloadRedirects("archive").redirect_request(None, None, 302, "", {},
                                                          "https://downloads.romspedia.com/roms/game.zip")


class ProvenanceTests(DownloadFixture):
    def test_different_source_collision_keeps_both_origins_without_overwriting(self):
        self.run_download()
        original = self.root / "gba" / "Example & Game.zip"
        original_bytes = original.read_bytes()
        save_archive(self.db)
        with self.db:
            self.db.execute("""INSERT INTO roms(url,title,console,tags,first_seen,last_seen,source_id)
                VALUES (?,'Example & Game','gameboy-advance','[]','now','now',?)""", (ENTRY, DEFINITION["id"]))
        with patch("rom_catalog.downloads.DownloadClient") as client:
            client.return_value.resolve.return_value = (ENTRY, ENTRY)
            client.return_value.open.return_value = Response(zip_bytes())
            from rom_catalog.downloads import download_batch
            download_batch(self.db, [ENTRY], str(self.root), self.event, self.progress)
        self.assertEqual(original.read_bytes(), original_bytes)
        origins = {row["origin_source"] for row in self.db.execute("SELECT origin_source FROM library_files")}
        self.assertEqual(origins, {"romspedia", DEFINITION["id"]})
        self.assertEqual(len(list(original.parent.glob("*.zip"))), 2)

    def test_migration_preserves_records_and_backfills_only_known_download_paths(self):
        self.run_download()
        with self.db:
            self.db.execute("""INSERT INTO library_files
                (root,relative_path,system,console,title,size,mtime_ns,rom_url,match_status,last_seen)
                SELECT root,'Unknown.zip',system,console,title,size,mtime_ns,rom_url,match_status,last_seen
                FROM library_files LIMIT 1""")
            self.db.execute("ALTER TABLE library_files DROP COLUMN origin_source")
            self.db.execute("DROP INDEX roms_source")
            self.db.execute("ALTER TABLE roms DROP COLUMN source_id")
        reopened = connect(self.path)
        try:
            self.assertEqual(reopened.execute("SELECT source_id FROM roms").fetchone()[0], "romspedia")
            known = reopened.execute("SELECT origin_source FROM library_files WHERE relative_path<>?",
                                     ("Unknown.zip",)).fetchone()[0]
            unknown = reopened.execute("SELECT origin_source FROM library_files WHERE relative_path=?",
                                       ("Unknown.zip",)).fetchone()[0]
            self.assertEqual(known, "romspedia")
            self.assertIsNone(unknown)
        finally:
            reopened.close()


class SourceServerTests(ServerFixture):
    def setUp(self):
        super().setUp()
        save_archive(self.db)
        with patch("rom_catalog.sources.DownloadClient") as client:
            client.return_value.html.return_value = CONTENTS
            import_archive_console(self.db, DEFINITION["id"], "gameboy-advance", threading.Event(), Mock())

    def test_source_filters_exports_and_download_batches_do_not_mix(self):
        with self.db:
            self.db.execute("UPDATE roms SET selected=1")
        with self.request("/api/catalog") as response:
            default = json.load(response)
        self.assertEqual(default["total"], 1)
        self.assertEqual(default["items"][0]["catalog_source"]["id"], "romspedia")
        with self.request("/api/catalog?source=" + DEFINITION["id"]) as response:
            archive = json.load(response)
        self.assertEqual(archive["total"], 1)
        self.assertEqual(archive["selected_total"], 1)
        self.assertEqual(archive["items"][0]["url"], ENTRY)
        with self.request("/api/export?source=" + DEFINITION["id"]) as response:
            exported = json.load(response)
        self.assertEqual([item["url"] for item in exported["items"]], [ENTRY])
        with patch("rom_catalog.server.download_batch") as worker:
            with self.request("/api/downloads", {"selected": True, "source": DEFINITION["id"],
                                               "folder": str(self.path.parent), "confirmed": True}):
                pass
            self.jobs.thread.join(timeout=5)
            self.assertEqual(worker.call_args.args[1], [ENTRY])
        with self.assertRaises(HTTPError) as error:
            self.request("/api/downloads", {"urls": [ENTRY], "source": "romspedia",
                                           "folder": str(self.path.parent), "confirmed": True})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()

    def test_archive_console_import_uses_the_selected_source(self):
        with patch("rom_catalog.server.import_archive_console") as worker:
            with self.request("/api/crawl", {"console": "gameboy-advance", "source": DEFINITION["id"]}) as response:
                self.assertEqual(response.status, 202)
            self.jobs.thread.join(timeout=5)
            self.assertEqual(worker.call_args.args[1:3], (DEFINITION["id"], "gameboy-advance"))

    def test_all_source_search_filters_counts_and_exports_keep_record_origins(self):
        with self.db:
            self.db.execute("UPDATE roms SET selected=1")
            self.db.execute("""INSERT INTO roms(url,title,console,tags,first_seen,last_seen)
                VALUES (?,'Other console game','super-nintendo','[]','now','now')""",
                (URL + "/other-console",))
        with self.request("/api/catalog?source=all") as response:
            all_catalog = json.load(response)
        self.assertEqual(all_catalog["total"], 3)
        self.assertEqual(all_catalog["catalog_total"], 3)
        self.assertEqual(all_catalog["selected_total"], 2)
        self.assertEqual(all_catalog["source"]["kind"], "all")
        consoles = {row["slug"]: row["cataloged"] for row in all_catalog["consoles"]}
        self.assertEqual(consoles["gameboy-advance"], 2)
        self.assertEqual(consoles["super-nintendo"], 1)
        with self.request("/api/catalog?source=all&q=Example&console=gameboy-advance") as response:
            filtered = json.load(response)
        self.assertEqual(filtered["total"], 2)
        self.assertEqual({row["catalog_source"]["id"] for row in filtered["items"]},
                         {"romspedia", DEFINITION["id"]})
        self.assertTrue(any(row["metadata"] and row["metadata"]["file_size"] == "123 bytes"
                            for row in filtered["items"]))
        with self.request("/api/export?source=all") as response:
            exported = json.load(response)
        self.assertEqual(exported["source"], "all")
        self.assertEqual({row["url"] for row in exported["items"]}, {URL + "/example", ENTRY})
        with self.request("/api/export?source=all&format=csv") as response:
            self.assertIn(DEFINITION["name"], response.read().decode())
        with self.request("/api/catalog") as response:
            self.assertEqual(json.load(response)["total"], 2)

    def test_all_source_view_does_not_allow_mixed_download_or_crawl_jobs(self):
        for endpoint, body in [
            ("/api/downloads", {"source": "all", "selected": True, "confirmed": True,
                                "folder": str(self.path.parent)}),
            ("/api/crawl", {"source": "all", "console": "gameboy-advance"}),
        ]:
            with self.assertRaises(HTTPError) as error:
                self.request(endpoint, body)
            self.assertEqual(error.exception.code, 400)
            self.assertIn("single source", json.load(error.exception)["error"])
            error.exception.close()


if __name__ == "__main__":
    unittest.main()
