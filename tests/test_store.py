import shlex
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import json  # noqa: E402
import time  # noqa: E402

from publisher.store import (  # noqa: E402
    DRAFT,
    LIVE,
    MODIFIED,
    ORPHANED,
    PAUSED,
    PUBLISHED,
    PublishError,
    Store,
    with_title,
)

# Stands in for `open-slide build --out-dir {out}`: writes the deck ids it was
# given into index.html, plus one asset per deck and one they share. Fails if a
# deck contains a file named FAIL; a file named CLASH changes the shared asset.
FAKE_BUILD = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    out = Path(sys.argv[1])
    slides = sorted(p.name for p in Path("slides").iterdir() if not p.name.startswith("."))
    if any((Path("slides") / s / "FAIL").exists() for s in slides):
        print("boom: deck failed to compile")
        sys.exit(1)
    (out / "assets").mkdir(parents=True)
    (out / "index.html").write_text("<title>open-slide</title>" + ",".join(slides))
    clash = any((Path("slides") / s / "CLASH").exists() for s in slides)
    (out / "assets" / "shared.js").write_text("other" if clash else "same")
    for s in slides:
        (out / "assets" / f"{s}.js").write_text((Path("slides") / s / "index.tsx").read_text())
    """
)


class StoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.ws = root / "workspace"
        (self.ws / "node_modules").mkdir(parents=True)
        (self.ws / "package.json").write_text("{}")
        (self.ws / "open-slide.config.ts").write_text("export default {};")
        (self.ws / "themes").mkdir()
        script = root / "fake_build.py"
        script.write_text(FAKE_BUILD)
        cmd = f"{shlex.quote(sys.executable)} {shlex.quote(str(script))} {{out}}"
        self.store = Store(self.ws, root / "data", cmd)
        self.add_deck("alpha", "Alpha deck")
        self.add_deck("beta", "Beta deck")

    def tearDown(self):
        self._tmp.cleanup()

    def add_deck(self, deck_id, title, body="pages"):
        deck = self.ws / "slides" / deck_id
        deck.mkdir(parents=True, exist_ok=True)
        (deck / "index.tsx").write_text(
            f"export const meta = {{ title: '{title}' }};\n// {body}\n", encoding="utf-8"
        )
        return deck

    def status(self):
        return {d.id: d.status for d in self.store.decks()}

    def served(self):
        """Public deck ids, checking that each page was built from its deck alone."""
        pages = sorted((self.store.current / "s").glob("*.html"))
        for page in pages:
            self.assertEqual(page.read_text(encoding="utf-8").rsplit(">", 1)[-1], page.stem)
        return ",".join(page.stem for page in pages)

    def test_new_decks_are_drafts_and_nothing_is_served(self):
        self.assertEqual(self.status(), {"alpha": DRAFT, "beta": DRAFT})
        self.assertFalse(self.store.is_live())

    def test_titles_come_from_meta(self):
        titles = {d.id: d.title for d in self.store.decks()}
        self.assertEqual(titles, {"alpha": "Alpha deck", "beta": "Beta deck"})

    def test_publish_serves_only_that_deck(self):
        self.store.publish("alpha")
        self.assertEqual(self.status(), {"alpha": PUBLISHED, "beta": DRAFT})
        self.assertEqual(self.served(), "alpha")

    def test_editing_after_publish_does_not_leak(self):
        self.store.publish("alpha")
        self.add_deck("alpha", "Alpha deck", body="secret draft edit")
        self.assertEqual(self.status()["alpha"], MODIFIED)
        published = (self.store.stage_slides / "alpha" / "index.tsx").read_text()
        self.assertNotIn("secret draft edit", published)

    def test_republish_picks_up_edits(self):
        self.store.publish("alpha")
        self.add_deck("alpha", "Alpha deck", body="v2")
        self.store.publish("alpha")
        self.assertEqual(self.status()["alpha"], PUBLISHED)
        self.assertIn("v2", (self.store.stage_slides / "alpha" / "index.tsx").read_text())

    def test_unpublish_removes_deck_from_site(self):
        self.store.publish("alpha")
        self.store.publish("beta")
        self.assertEqual(self.served(), "alpha,beta")
        self.store.unpublish("alpha")
        self.assertEqual(self.status(), {"alpha": DRAFT, "beta": PUBLISHED})
        self.assertEqual(self.served(), "beta")

    def test_deleted_deck_shows_as_orphaned_and_can_be_unpublished(self):
        self.store.publish("alpha")
        for f in (self.ws / "slides" / "alpha").iterdir():
            f.unlink()
        (self.ws / "slides" / "alpha").rmdir()
        self.assertEqual(self.status()["alpha"], ORPHANED)
        self.store.unpublish("alpha")
        self.assertNotIn("alpha", self.status())

    def test_failed_first_publish_rolls_back(self):
        self.store.publish("beta")
        (self.ws / "slides" / "alpha" / "FAIL").write_text("")
        with self.assertRaises(PublishError) as ctx:
            self.store.publish("alpha")
        self.assertIn("boom", ctx.exception.log)
        self.assertEqual(self.status(), {"alpha": DRAFT, "beta": PUBLISHED})
        self.assertEqual(self.served(), "beta")

    def test_failed_republish_keeps_previous_snapshot(self):
        self.store.publish("alpha")
        self.add_deck("alpha", "Alpha deck", body="broken v2")
        (self.ws / "slides" / "alpha" / "FAIL").write_text("")
        with self.assertRaises(PublishError):
            self.store.publish("alpha")
        published = (self.store.stage_slides / "alpha" / "index.tsx").read_text()
        self.assertNotIn("broken v2", published)
        self.assertEqual(self.served(), "alpha")

    def test_a_deck_that_no_longer_builds_does_not_block_the_others(self):
        self.store.publish("alpha")
        self.store.publish("beta")
        # As after an open-slide upgrade that alpha's snapshot does not survive.
        (self.store.stage_slides / "alpha" / "FAIL").write_text("")
        self.add_deck("beta", "Beta deck", body="v2")
        self.store.publish("beta")
        self.assertEqual(self.served(), "alpha,beta")
        self.assertIn("v2", (self.store.current / "assets" / "beta.js").read_text())
        self.store.unpublish("beta")
        self.assertEqual(self.served(), "alpha")
        self.store.unpublish("alpha")
        self.assertEqual(self.served(), "")

    def test_public_page_carries_the_deck_title(self):
        self.add_deck("alpha", 'Q&A "簡報"')
        self.store.publish("alpha")
        page = (self.store.current / "s" / "alpha.html").read_text(encoding="utf-8")
        self.assertIn("<title>Q&amp;A &quot;簡報&quot;</title>", page)
        self.assertIn('<meta property="og:title" content="Q&amp;A &quot;簡報&quot;" />', page)
        self.assertNotIn("open-slide", page)

    def test_title_is_added_when_the_page_has_none(self):
        self.assertIn("<title>A \\1</title>", with_title("<head></head>", "A \\1"))
        self.assertEqual(with_title("no head", "A"), "no head")

    def test_unpublish_does_not_build_and_removes_the_decks_files(self):
        self.store.publish("alpha")
        self.store.publish("beta")
        self.store.build_cmd = "false"
        self.store.unpublish("alpha")
        self.assertEqual(sorted(p.name for p in (self.store.current / "assets").iterdir()), ["beta.js", "shared.js"])

    def test_decks_needing_different_files_of_the_same_name_are_refused(self):
        self.store.publish("alpha")
        (self.ws / "slides" / "beta" / "CLASH").write_text("")
        with self.assertRaises(PublishError) as ctx:
            self.store.publish("beta")
        self.assertIn("assets/shared.js", str(ctx.exception))
        self.assertEqual(self.served(), "alpha")
        self.assertEqual(self.status()["beta"], DRAFT)

    def test_rebuild_keeps_the_previous_build_of_a_failing_deck(self):
        self.store.publish("alpha")
        self.store.publish("beta")
        (self.store.stage_slides / "alpha" / "FAIL").write_text("")
        with self.assertRaises(PublishError) as ctx:
            self.store.rebuild()
        self.assertIn("alpha", str(ctx.exception))
        self.assertIn("boom", ctx.exception.log)
        self.assertEqual(self.served(), "alpha,beta")

    def test_decks_published_before_per_deck_builds_are_built_when_needed(self):
        self.store.publish("alpha")
        shutil.rmtree(self.store.builds)
        self.store.publish("beta")
        self.assertEqual(self.served(), "alpha,beta")

    def test_rejects_bad_ids(self):
        for bad in ("../etc", "a/b", "", ".hidden", "x y"):
            with self.assertRaises(PublishError):
                self.store.publish(bad)
        with self.assertRaises(PublishError):
            self.store.publish("missing")
        with self.assertRaises(PublishError):
            self.store.unpublish("alpha")

    def test_old_releases_are_pruned(self):
        for _ in range(5):
            self.store.rebuild()
        releases = [p for p in self.store.releases.iterdir() if p.is_dir()]
        self.assertLessEqual(len(releases), 3)
        self.assertIn(self.store.current.resolve(), [p.resolve() for p in releases])

    def test_publish_time_is_recorded_and_cleared(self):
        self.store.publish("alpha")
        when = {d.id: d.published_at for d in self.store.decks()}
        self.assertIsNotNone(when["alpha"])
        self.assertIsNone(when["beta"])
        self.store.unpublish("alpha")
        self.assertIsNone({d.id: d.published_at for d in self.store.decks()}["alpha"])

    def test_failed_publish_keeps_previous_time(self):
        self.store.publish("alpha")
        before = self.store.decks()[0].published_at
        (self.ws / "slides" / "alpha" / "FAIL").write_text("")
        with self.assertRaises(PublishError):
            self.store.publish("alpha")
        self.assertEqual(self.store.decks()[0].published_at, before)

    # ---- live / paused ------------------------------------------------

    def modes(self):
        return {d.id: d.mode for d in self.store.decks()}

    def later(self, seconds=3600):
        return time.time() + seconds

    def test_publish_makes_deck_live(self):
        self.store.publish("alpha")
        self.assertEqual(self.modes(), {"alpha": LIVE, "beta": None})

    def test_pause_and_resume(self):
        self.store.publish("alpha")
        self.store.pause("alpha")
        self.assertEqual(self.modes()["alpha"], PAUSED)
        self.store.resume("alpha")
        self.assertEqual(self.modes()["alpha"], LIVE)

    def test_republishing_a_paused_deck_keeps_it_paused(self):
        self.store.publish("alpha")
        self.store.pause("alpha")
        self.add_deck("alpha", "Alpha deck", body="v2")
        self.store.publish("alpha")
        self.assertEqual((self.status()["alpha"], self.modes()["alpha"]), (PUBLISHED, PAUSED))

    def test_pause_requires_a_published_deck(self):
        with self.assertRaises(PublishError):
            self.store.pause("alpha")

    def test_v01_state_file_is_read_as_live(self):
        self.store.publish("alpha")
        self.store.state_file.write_text(json.dumps({"alpha": "2026-11-12T05:37:03+00:00"}))
        deck = self.store.decks()[0]
        self.assertEqual((deck.mode, deck.published_at), (LIVE, "2026-11-12T05:37:03+00:00"))

    def test_sync_republishes_live_decks_once_edits_settle(self):
        self.store.publish("alpha")
        self.add_deck("alpha", "Alpha deck", body="v2")
        self.assertEqual(self.store.sync_ready(delay=60), [])  # just edited
        self.assertEqual(self.store.sync_ready(delay=60, now=self.later()), ["alpha"])
        self.assertEqual(self.status()["alpha"], PUBLISHED)
        self.assertIn("v2", (self.store.stage_slides / "alpha" / "index.tsx").read_text())

    def test_sync_skips_paused_and_draft_decks(self):
        self.store.publish("alpha")
        self.store.pause("alpha")
        self.add_deck("alpha", "Alpha deck", body="v2")
        self.add_deck("beta", "Beta deck", body="v2")
        self.assertEqual(self.store.sync_ready(delay=60, now=self.later()), [])
        self.assertEqual(self.status(), {"alpha": MODIFIED, "beta": DRAFT})

    def test_failed_sync_is_not_retried_until_the_deck_changes(self):
        self.store.publish("alpha")
        deck = self.add_deck("alpha", "Alpha deck", body="broken")
        (deck / "FAIL").write_text("")
        self.assertEqual(self.store.sync_ready(delay=60, now=self.later()), [])
        self.assertIn("Build failed", self.store.decks()[0].sync_error)
        log_before = self.store.last_log()
        self.store.log_file.write_text("untouched")
        self.store.sync_ready(delay=60, now=self.later())
        self.assertEqual(self.store.last_log(), "untouched")  # no second build
        (deck / "FAIL").unlink()
        self.assertEqual(self.store.sync_ready(delay=60, now=self.later()), ["alpha"])
        self.assertIsNone(self.store.decks()[0].sync_error)
        self.assertIn("boom", log_before)

    def test_build_workspace_links_node_modules_and_copies_config(self):
        self.store.publish("alpha")
        self.assertTrue((self.store.work / "node_modules").is_symlink())
        self.assertTrue((self.store.work / "open-slide.config.ts").is_file())
        self.assertTrue((self.store.work / "themes").is_dir())


if __name__ == "__main__":
    unittest.main()
