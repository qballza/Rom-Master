import hashlib
import json
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree
from urllib.error import HTTPError

from rom_catalog.metadata import apply_staged, atomic_write, stage_game
from rom_catalog.enrichment import Wikimedia, enrich_game, lookup_title
from test_catalog import ServerFixture
from test_downloads import DownloadFixture


class MetadataTests(DownloadFixture):
    def setUp(self):
        super().setUp()
        self.run_download()
        self.rom_path = self.root / "gba" / "Example & Game.zip"
        self.result = {"metadata": {"genre": "Action", "region": "Europe"},
                       "artwork": {"reason": "No reusable artwork"}, "artwork_status": "no_image"}

    def stage(self):
        with patch("rom_catalog.metadata.enrich_game", return_value=self.result):
            stage_game(self.db, self.path, self.url, self.rom_path, self.event, self.progress)

    def test_native_stage_and_merge_preserve_custom_fields_and_other_games(self):
        target = self.rom_path.parent / "gamelist.xml"
        original = (b'<gameList><!--keep--><game><path>./Example &amp; Game.zip</path>'
                    b'<name>My custom title</name><genre></genre><image>./images/custom.png</image>'
                    b'<favorite>true</favorite><playcount>7</playcount></game>'
                    b'<game><path>./Other.zip</path><name>Other</name></game></gameList>')
        target.write_bytes(original)
        self.stage()
        row = self.db.execute("SELECT * FROM accompaniments").fetchone()
        staged = ElementTree.parse(row["stage_path"]).getroot()
        self.assertEqual(staged.findtext("game/path"), "./Example & Game.zip")
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(row["status"], "staged")
        apply_staged(self.db, str(self.root), self.event, self.progress)
        game = ElementTree.parse(target).getroot().find("game")
        self.assertEqual(game.findtext("name"), "My custom title")
        self.assertEqual(game.findtext("genre"), "Action")
        self.assertEqual(game.findtext("image"), "./images/custom.png")
        self.assertEqual(game.findtext("favorite"), "true")
        self.assertEqual(game.findtext("playcount"), "7")
        self.assertEqual(len(ElementTree.parse(target).getroot().findall("game")), 2)
        self.assertIn(b"<!--keep-->", target.read_bytes())
        self.assertEqual(next(target.parent.glob("gamelist.xml.rom-catalog-*.bak")).read_bytes(), original)
        self.assertEqual(self.db.execute("SELECT status FROM accompaniments").fetchone()[0], "applied")

    def test_licensed_image_and_attribution_accompany_rom_with_relative_paths(self):
        content = b"\x89PNG\r\n\x1a\nsynthetic test image"
        name = hashlib.sha256(content).hexdigest() + ".png"
        cache = self.path.parent / "artwork"
        cache.mkdir()
        (cache / name).write_bytes(content)
        self.result["artwork_status"] = "cached"
        self.result["artwork"] = {"local_file": name, "artist": "Test artist", "license": "CC0",
                                 "source_page": "https://commons.wikimedia.org/wiki/File:Test.png"}
        self.stage()
        image = self.rom_path.parent / "images" / ("rom-catalog-" + name)
        self.assertEqual(image.read_bytes(), content)
        credit = json.loads(image.with_name(image.name + ".license.json").read_text())
        self.assertEqual(credit["artist"], "Test artist")
        apply_staged(self.db, str(self.root), self.event, self.progress)
        self.assertEqual(ElementTree.parse(self.rom_path.parent / "gamelist.xml").findtext("game/image"),
                         "./images/" + image.name)

    def test_failed_provider_keeps_rom_and_stages_partial_metadata_with_retry_warning(self):
        with patch("rom_catalog.metadata.enrich_game", side_effect=OSError("Provider offline")):
            warning = stage_game(self.db, self.path, self.url, self.rom_path, self.event, self.progress)
        self.assertIn("Provider offline", warning)
        row = self.db.execute("SELECT * FROM accompaniments").fetchone()
        self.assertEqual(row["status"], "staged")
        self.assertTrue(self.rom_path.is_file())
        self.assertEqual(self.db.execute("SELECT status FROM downloads").fetchone()[0], "completed")
        self.assertEqual(ElementTree.parse(row["stage_path"]).findtext("game/name"), "Example & Game")

    def test_changed_gamelist_and_invalid_xml_are_not_overwritten(self):
        self.stage()
        target = self.rom_path.parent / "gamelist.xml"
        original = b"<gameList/>"
        target.write_bytes(original)
        with patch("rom_catalog.metadata.read_xml", return_value=(b"<gameList>changed</gameList>", None)):
            with self.assertRaisesRegex(OSError, "changed during merge"):
                atomic_write(target, b"<gameList/>", original, check_previous=True)
        self.assertEqual(target.read_bytes(), original)
        target.write_bytes(b"<gameList><game>")
        with self.assertRaisesRegex(ValueError, "Invalid metadata XML"):
            apply_staged(self.db, str(self.root), self.event, self.progress)
        self.assertEqual(target.read_bytes(), b"<gameList><game>")
        self.assertEqual(self.db.execute("SELECT status FROM accompaniments").fetchone()[0], "staged")
        self.assertFalse(list(target.parent.glob("*.part")))

    def test_targeted_enrichment_only_updates_requested_game_including_archive_artwork(self):
        other = self.url + "-other"
        with self.db:
            self.db.execute("""INSERT INTO roms(url,title,console,tags,first_seen,last_seen)
                VALUES (?,'Other','gameboy-advance','[]','now','now')""", (other,))
            self.db.execute("""INSERT INTO enrichments(rom_url,metadata,metadata_at,artwork_at,artwork_status)
                VALUES (?,'{}','now','now','unsupported_source')""", (self.url,))
        provider = Mock()
        provider.find.return_value = {"status": "no_match", "reason": "No match"}
        enrich_game(self.db, self.path, self.url, self.event, provider=provider)
        provider.find.assert_called_once_with("Example & Game", "gameboy-advance")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM enrichments WHERE rom_url=?", (other,)).fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT artwork_status FROM enrichments").fetchone()[0], "no_match")
        provider.reset_mock()
        enrich_game(self.db, self.path, self.url, self.event, provider=provider, refresh_artwork=True)
        provider.find.assert_called_once_with("Example & Game", "gameboy-advance")

    def test_region_language_groups_do_not_prevent_exact_artwork_title_matching(self):
        self.assertEqual(lookup_title("Bubble Bobble Part 2 (USA, Europe)"), "Bubble Bobble Part 2")
        self.assertEqual(lookup_title("Game (En,Fr,De) (Rev 1)"), "Game")
        self.assertEqual(lookup_title("Game (The Final Chapter)"), "Game (The Final Chapter)")

    def test_title_separator_fallback_still_requires_exact_identity_and_console(self):
        provider = Wikimedia(self.path.parent / "artwork")
        claim = lambda value: {"mainsnak": {"datavalue": {"value": {"id": value}}}}
        for label, expected in (("X-Men: Mutant Apocalypse", "no_image"), ("Unrelated game", "no_match")):
            entity = {"id": "Q123", "labels": {"en": {"value": label}},
                      "claims": {"P31": [claim("Q7889")], "P400": [claim("Q183259")]}}
            with patch.object(provider, "api", side_effect=[
                    {"search": []}, {"search": [{"id": "Q123"}]}, {"entities": {"Q123": entity}}]) as api:
                result = provider._find("X-Men - Mutant Apocalypse", "super-nintendo")
            self.assertEqual(result["status"], expected)
            self.assertEqual(api.call_args_list[1].kwargs["search"], "X-Men: Mutant Apocalypse")

    def test_nested_rom_uses_console_gamelist_and_portable_subdirectory_path(self):
        folder = self.rom_path.parent / "Favorites"
        folder.mkdir()
        nested = folder / self.rom_path.name
        self.rom_path.rename(nested)
        with self.db:
            self.db.execute("UPDATE library_files SET relative_path=?", (str(nested.relative_to(self.root)),))
        self.rom_path = nested
        self.stage()
        apply_staged(self.db, str(self.root), self.event, self.progress)
        target = self.root / "gba" / "gamelist.xml"
        self.assertEqual(ElementTree.parse(target).findtext("game/path"), "./Favorites/Example & Game.zip")
        self.assertFalse((folder / "gamelist.xml").exists())

    def test_apply_does_not_report_success_for_a_different_rom_root(self):
        self.stage()
        other = self.root.parent / "other-roms"
        other.mkdir()
        with self.assertRaisesRegex(ValueError, "No staged metadata"):
            apply_staged(self.db, str(other), self.event, self.progress)
        self.assertEqual(self.db.execute("SELECT status FROM accompaniments").fetchone()[0], "staged")


class MetadataServerTests(ServerFixture):
    def test_apply_requires_explicit_frontend_stop_confirmation_and_shared_job(self):
        with self.assertRaises(HTTPError) as error:
            self.request("/api/metadata/apply", {"folder": str(self.path.parent), "frontend_stopped": False})
        self.assertEqual(error.exception.code, 400)
        error.exception.close()
        with patch("rom_catalog.server.apply_staged") as worker:
            with self.request("/api/metadata/apply", {"folder": str(self.path.parent), "frontend_stopped": True}) as response:
                self.assertEqual(response.status, 202)
            self.jobs.thread.join(timeout=5)
            worker.assert_called_once()
        self.assertEqual(self.jobs.snapshot()["status"], "completed")


if __name__ == "__main__":
    unittest.main()
