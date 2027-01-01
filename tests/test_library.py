import hashlib
import json
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from rom_catalog.catalog import parse_listing, save_page
from rom_catalog.library import attach_downloads, file_hashes, matching_name, read_gamelist, scan_library
from test_catalog import CatalogFixture, ServerFixture, LISTING, URL


class LibraryTests(CatalogFixture):
    def setUp(self):
        super().setUp()
        records, pages = parse_listing(LISTING, URL, "gameboy-advance")
        save_page(self.db, URL, "gameboy-advance", records, pages)
        self.root = self.path.parent / "roms"
        self.system = self.root / "gba"
        self.system.mkdir(parents=True)
        self.file = self.system / "Example & Game.gba"
        self.file.write_bytes(b"123456789")

    def test_hashes_matching_import_and_unchanged_hash_reuse(self):
        (self.system / "gamelist.xml").write_text(
            "<gameList><game><path>./Example &amp; Game.gba</path><name>Example &amp; Game</name>"
            "<genre>Action</genre><lang>en</lang><publisher>Test publisher</publisher>"
            "</game></gameList>", encoding="utf-8")
        self.assertEqual(file_hashes(self.file), ("CBF43926", hashlib.sha1(b"123456789").hexdigest()))
        scan_library(self.db, str(self.root))
        row = self.db.execute("SELECT * FROM library_files").fetchone()
        self.assertEqual(row["rom_url"], URL + "/example")
        self.assertEqual(json.loads(row["gamelist_metadata"])["language"], "en")
        with patch("rom_catalog.library.file_hashes", side_effect=AssertionError("Hash was not reused")):
            scan_library(self.db, str(self.root))
        record = attach_downloads(self.db, [{"url": URL + "/example", "selected": False}])[0]
        self.assertTrue(record["downloaded"])
        self.assertFalse(record["selected"])
        self.assertEqual(record["batocera_metadata"]["genre"], "Action")

    def test_regions_and_ambiguous_matches_are_not_guessed(self):
        self.assertEqual(matching_name("Game (Europe) [!].zip"), matching_name("Game (EU)"))
        self.assertNotEqual(matching_name("Game (EU)"), matching_name("Game (USA)"))
        self.assertEqual(matching_name("Dr. Game"), "drgame")
        records, pages = parse_listing(LISTING, URL, "gameboy-advance")
        records[0]["url"] = URL + "/duplicate"
        save_page(self.db, URL, "gameboy-advance", records, pages)
        scan_library(self.db, str(self.root))
        row = self.db.execute("SELECT * FROM library_files").fetchone()
        self.assertEqual(row["match_status"], "ambiguous")
        self.assertIsNone(row["rom_url"])

    def test_removal_and_manual_exclusion_persist(self):
        scan_library(self.db, str(self.root))
        with self.db:
            self.db.execute("UPDATE library_files SET rom_url=NULL,manual_match=1,match_status='excluded'")
        scan_library(self.db, str(self.root))
        self.assertEqual(self.db.execute("SELECT match_status FROM library_files").fetchone()[0], "excluded")
        self.file.unlink()
        scan_library(self.db, str(self.root))
        self.assertEqual(self.db.execute("SELECT present FROM library_files").fetchone()[0], 0)
        self.assertFalse(attach_downloads(self.db, [{"url": URL + "/example"}])[0]["downloaded"])

    def test_failed_and_stopped_scans_keep_previous_snapshot(self):
        scan_library(self.db, str(self.root))
        with patch("rom_catalog.library.read_gamelist", side_effect=OSError("Share disconnected")):
            with self.assertRaisesRegex(OSError, "disconnected"):
                scan_library(self.db, str(self.root))
        self.assertEqual(self.db.execute("SELECT status FROM library_roots").fetchone()[0], "failed")
        event = threading.Event()
        event.set()
        with self.assertRaises(InterruptedError):
            scan_library(self.db, str(self.root), stop_event=event)
        self.assertEqual(self.db.execute("SELECT status FROM library_roots").fetchone()[0], "stopped")
        self.assertEqual(self.db.execute("SELECT present FROM library_files").fetchone()[0], 1)

    def test_changed_file_is_not_committed(self):
        def mutate(path, *args):
            path.write_bytes(b"changed during hashing")
            return "00000000", "invalid"
        with patch("rom_catalog.library.file_hashes", side_effect=mutate):
            with self.assertRaisesRegex(OSError, "changed during scan"):
                scan_library(self.db, str(self.root))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM library_files").fetchone()[0], 0)

    def test_manual_link_updated_during_scan_is_preserved(self):
        scan_library(self.db, str(self.root))
        def exclude(**values):
            with self.db:
                self.db.execute("UPDATE library_files SET rom_url=NULL,manual_match=1,match_status='excluded'")
        scan_library(self.db, str(self.root), progress=exclude)
        row = self.db.execute("SELECT * FROM library_files").fetchone()
        self.assertIsNone(row["rom_url"])
        self.assertEqual(row["match_status"], "excluded")

    def test_gamelist_rejects_escaping_paths_and_bad_xml(self):
        gamelist = self.system / "gamelist.xml"
        for content in ("<gameList><game><path>../escape.gba</path></game></gameList>",
                        "<gameList><game><path>C:\\escape.gba</path></game></gameList>",
                        "<gameList>"):
            gamelist.write_text(content, encoding="utf-8")
            with self.subTest(content=content), self.assertRaises(ValueError):
                read_gamelist(self.system)


class LibraryServerTests(ServerFixture):
    def test_manual_download_filter_export_and_selection_independence(self):
        with self.request("/api/downloaded", {"url": URL + "/example", "downloaded": True}):
            pass
        with self.request("/api/catalog?downloaded=1") as response:
            catalog = json.load(response)
        self.assertEqual(catalog["total"], 1)
        self.assertEqual(catalog["selected_total"], 0)
        self.assertTrue(catalog["items"][0]["manual_downloaded"])
        with self.request("/api/selection", {"url": URL + "/example", "selected": True}):
            pass
        with self.request("/api/export") as response:
            exported = json.load(response)
        self.assertEqual(exported["schema_version"], 4)
        self.assertTrue(exported["items"][0]["downloaded"])
        with self.request("/api/export?format=csv") as response:
            self.assertIn("local_sha1", response.read().decode())
        with self.request("/api/downloaded", {"url": URL + "/example", "downloaded": False}):
            pass
        with self.request("/api/catalog?downloaded=1") as response:
            self.assertEqual(json.load(response)["total"], 0)

    def test_index_job_link_unlink_and_export(self):
        root = self.path.parent / "roms"
        system = root / "gba"
        system.mkdir(parents=True)
        (system / "Unmatched.gba").write_bytes(b"synthetic test bytes")
        with self.request("/api/library/scan", {"folder": str(root), "hashes": True}) as response:
            self.assertEqual(response.status, 202)
        self.jobs.thread.join(timeout=5)
        self.assertEqual(self.jobs.snapshot()["status"], "completed")
        self.assertEqual(self.jobs.snapshot()["files_processed"], 1)
        self.assertEqual(self.jobs.snapshot()["bytes_read"], 20)
        with self.request("/api/library?console=gameboy-advance") as response:
            files = json.load(response)
        file_id = files["files"][0]["id"]
        with self.request("/api/library/link", {"file_id": file_id, "rom_url": URL + "/example"}):
            pass
        with self.request("/api/catalog?downloaded=1") as response:
            self.assertEqual(json.load(response)["total"], 1)
        with self.request("/api/library/link", {"file_id": file_id, "rom_url": None}):
            pass
        with self.request("/api/catalog?downloaded=1") as response:
            self.assertEqual(json.load(response)["total"], 0)

    def test_rejects_invalid_library_inputs(self):
        for path, payload, status in [
            ("/api/library/scan", {"folder": "relative", "hashes": True}, 400),
            ("/api/library/scan", {"folder": str(self.path.parent), "hashes": "yes"}, 400),
            ("/api/downloaded", {"url": URL + "/example", "downloaded": "yes"}, 400),
            ("/api/library/link", {"file_id": True, "rom_url": None}, 400),
            ("/api/library/link", {"file_id": 999, "rom_url": None}, 404),
        ]:
            with self.subTest(path=path, payload=payload), self.assertRaises(HTTPError) as error:
                self.request(path, payload)
            self.assertEqual(error.exception.code, status)
            error.exception.close()


if __name__ == "__main__":
    unittest.main()
