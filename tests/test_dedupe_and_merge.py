"""Tests for duplicate detection, ignore pairs, atomic person merging, and enhanced promote."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select

from perennote import api as api_mod
from perennote import db_session
from perennote.auth import LocalDevAuthAdapter
from perennote.media_store import LocalMediaStoreAdapter
from perennote.models import (
    Campaign,
    CampaignItem,
    CardDraft,
    DirectoryEntry,
    DuplicatePairIgnore,
    Interaction,
    InteractionParticipant,
    OccasionDate,
    Person,
    PersonChannel,
    ScheduledJob,
    SentMessage,
    Workspace,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = REPO_ROOT / "perennote" / "migrations"


def _setup_workspace(root: Path, ws_id: str = "ws-dedupe"):
    db_path = root / "test.db"
    url = f"sqlite:///{db_path}"
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    cfg.set_main_option("sqlalchemy.url", url)
    command.upgrade(cfg, "head")
    engine = db_session.create_db_engine(url)
    with db_session.open_system_session(engine, reason="seed dedupe test") as s:
        s.add(Workspace(id=ws_id, name="Test Workspace", slug=ws_id))
        s.add(Workspace(id="ws-other", name="Other Workspace", slug="ws-other"))
        s.commit()
    media = LocalMediaStoreAdapter(root / "media")
    auth = LocalDevAuthAdapter(engine, mode="solo", default_workspace_id=ws_id)
    app = api_mod.create_app(
        engine=engine,
        auth_adapter=auth,
        media_store=media,
        start_embedded_worker=False,
    )
    return engine, cfg, TestClient(
        app,
        client=("127.0.0.1", 50000),
        headers={"X-Requested-With": "perennote-app"},
    )


class TestDedupeMergeAndPromote(unittest.TestCase):
    def test_duplicate_suggestions_social_matching_and_ignore_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            engine, _cfg, client = _setup_workspace(Path(td))
            try:
                now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
                with db_session.open_workspace_session(engine, "ws-dedupe") as s:
                    # Pair 1: Abby Benson (name + email + linkedin + facebook + instagram)
                    s.add_all(
                        [
                            Person(id="p-abby-1", workspace_id="ws-dedupe", name="Abby Benson", circle="Friends"),
                            Person(id="p-abby-2", workspace_id="ws-dedupe", name="  abby   benson  ", circle="Network"),
                            # Pair 2: Facebook + Instagram handle match even with different names
                            Person(id="p-soc-1", workspace_id="ws-dedupe", name="Chris Doe"),
                            Person(id="p-soc-2", workspace_id="ws-dedupe", name="C. D. Example"),
                            # Pair 3: Phone match only
                            Person(id="p-ph-1", workspace_id="ws-dedupe", name="Dana North"),
                            Person(id="p-ph-2", workspace_id="ws-dedupe", name="D. North"),
                        ]
                    )
                    s.flush()
                    s.add_all(
                        [
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-abby-1", channel_type="email", value="Abby@Example.org", is_primary=True),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-abby-2", channel_type="email", value="abby@example.org", is_primary=True),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-abby-1", channel_type="linkedin", value="https://www.linkedin.com/in/abby-benson/"),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-abby-2", channel_type="website", value="https://m.linkedin.com/in/abby-benson?trk=x"),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-soc-1", channel_type="social", label="Facebook", value="https://www.facebook.com/chris.doe.example/"),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-soc-2", channel_type="social", label="Facebook", value="https://fb.com/chris.doe.example?ref=1"),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-soc-1", channel_type="social", label="Instagram", value="@chrisdoe_ig"),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-soc-2", channel_type="website", value="https://instagram.com/chrisdoe_ig/"),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-ph-1", channel_type="phone", value="+1 (555) 234-5678"),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-ph-2", channel_type="phone", value="555-234-5678"),
                        ]
                    )
                    s.commit()

                with db_session.open_system_session(engine, reason="seed foreign workspace person") as sys_s:
                    sys_s.add(Person(id="p-other-ws", workspace_id="ws-other", name="Abby Benson"))
                    sys_s.commit()

                resp = client.get("/api/people/duplicates")
                self.assertEqual(resp.status_code, 200)
                sugs = resp.json()["suggestions"]
                self.assertEqual(len(sugs), 3)

                by_pair = {(s["person_a_id"], s["person_b_id"]): s for s in sugs}
                abby_kinds = {r["kind"] for r in by_pair[("p-abby-1", "p-abby-2")]["match_reasons"]}
                self.assertTrue({"name", "email", "linkedin"}.issubset(abby_kinds))

                soc_kinds = {r["kind"] for r in by_pair[("p-soc-1", "p-soc-2")]["match_reasons"]}
                self.assertEqual(soc_kinds, {"facebook", "instagram"})

                ph_kinds = {r["kind"] for r in by_pair[("p-ph-1", "p-ph-2")]["match_reasons"]}
                self.assertEqual(ph_kinds, {"phone"})

                # Ignore Abby pair (pass reversed order to verify canonicalization)
                ig = client.post(
                    "/api/people/duplicates/ignore",
                    json={"person_a_id": "p-abby-2", "person_b_id": "p-abby-1", "reason": "testing"},
                )
                self.assertEqual(ig.status_code, 200)
                self.assertEqual((ig.json()["person_a_id"], ig.json()["person_b_id"]), ("p-abby-1", "p-abby-2"))

                active = client.get("/api/people/duplicates").json()["suggestions"]
                self.assertEqual(len(active), 2)
                with_ignored = client.get("/api/people/duplicates?include_ignored=true").json()["suggestions"]
                self.assertEqual(len(with_ignored), 3)
                ignored_entry = next(s for s in with_ignored if s["person_a_id"] == "p-abby-1")
                self.assertTrue(ignored_entry["ignored"])

                # Unignore restores it
                unig = client.post(
                    "/api/people/duplicates/unignore",
                    json={"person_a_id": "p-abby-1", "person_b_id": "p-abby-2"},
                )
                self.assertEqual(unig.status_code, 200)
                self.assertEqual(len(client.get("/api/people/duplicates").json()["suggestions"]), 3)
                _ = now
            finally:
                engine.dispose()

    def test_merge_people_repoints_all_fks_dedupes_and_merges_campaign_items(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            engine, _cfg, client = _setup_workspace(Path(td))
            try:
                now = datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
                with db_session.open_workspace_session(engine, "ws-dedupe") as s:
                    s.add_all(
                        [
                            Person(
                                id="p-keep",
                                workspace_id="ws-dedupe",
                                name="Abby Benson",
                                salutation_name="Abby",
                                circle="Friends",
                                affiliation="",
                                history="Met at conference in 2023.",
                                private_notes="Prefers short emails.",
                                extra_links_json=json.dumps({"blog": "https://example.org/blog"}),
                                extra_comments_json=json.dumps({"note": "From keep"}),
                            ),
                            Person(
                                id="p-dup",
                                workspace_id="ws-dedupe",
                                name="Abby Benson",
                                salutation_name="Abigail",
                                circle="Network",
                                affiliation="Northwind Lab",
                                position="Director",
                                history="Reconnected in 2026.",
                                followup_plan="Invite for coffee.",
                                extra_links_json=json.dumps({"github": "https://github.com/example"}),
                                extra_comments_json=json.dumps({"note": "From dup"}),
                            ),
                            Person(id="p-third", workspace_id="ws-dedupe", name="Third Person"),
                        ]
                    )
                    s.flush()
                    s.add_all(
                        [
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-keep", channel_type="email", value="abby@example.org", is_primary=True, verified=False),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-dup", channel_type="email", value="ABBY@example.org", is_primary=True, verified=True),
                            PersonChannel(workspace_id="ws-dedupe", person_id="p-dup", channel_type="linkedin", value="https://www.linkedin.com/in/abby-benson"),
                            OccasionDate(workspace_id="ws-dedupe", person_id="p-keep", occasion_type="birthday", label="Birthday", raw_date="04-10", month=4, day=10),
                            OccasionDate(workspace_id="ws-dedupe", person_id="p-dup", occasion_type="birthday", label="Birthday", raw_date="04-10", month=4, day=10),
                            OccasionDate(workspace_id="ws-dedupe", person_id="p-dup", occasion_type="work_anniversary", label="Joined", raw_date="09-01", month=9, day=1),
                            DirectoryEntry(id="dir-abby", workspace_id="ws-dedupe", name="Abby Benson", promoted_person_id="p-dup"),
                            Campaign(id="camp-1", workspace_id="ws-dedupe", name="Holiday 2026"),
                            Campaign(id="camp-2", workspace_id="ws-dedupe", name="Spring 2027"),
                            DuplicatePairIgnore(workspace_id="ws-dedupe", person_a_id="p-dup", person_b_id="p-third", reason="test"),
                        ]
                    )
                    s.flush()
                    s.add_all(
                        [
                            CampaignItem(id="ci-keep-1", workspace_id="ws-dedupe", campaign_id="camp-1", person_id="p-keep", decision="Draft", note_idea=""),
                            CampaignItem(id="ci-dup-1", workspace_id="ws-dedupe", campaign_id="camp-1", person_id="p-dup", decision="Review", note_idea="Ask about keynote"),
                            CampaignItem(id="ci-dup-2", workspace_id="ws-dedupe", campaign_id="camp-2", person_id="p-dup", decision="Review", note_idea="Coffee"),
                        ]
                    )
                    s.flush()
                    s.add_all(
                        [
                            CardDraft(id="draft-1", workspace_id="ws-dedupe", campaign_item_id="ci-dup-1", person_id="p-dup", subject="Hi Abby"),
                            CardDraft(id="draft-2", workspace_id="ws-dedupe", campaign_item_id="ci-dup-2", person_id="p-dup", subject="Spring"),
                            CardDraft(id="draft-adhoc", workspace_id="ws-dedupe", campaign_item_id=None, person_id="p-dup", subject="Ad-hoc"),
                            ScheduledJob(id="sj-1", workspace_id="ws-dedupe", person_id="p-dup", status="sent", send_at=now, subject="Hello"),
                            SentMessage(id="sm-1", workspace_id="ws-dedupe", person_id="p-dup", subject="Hello", sent_at=now),
                            Interaction(id="int-shared", workspace_id="ws-dedupe", interaction_type="email_sent", subject="Shared", occurred_at=now),
                            Interaction(id="int-dup-only", workspace_id="ws-dedupe", interaction_type="manual", subject="Note", occurred_at=now),
                        ]
                    )
                    s.flush()
                    s.add_all(
                        [
                            InteractionParticipant(workspace_id="ws-dedupe", interaction_id="int-shared", person_id="p-keep"),
                            InteractionParticipant(workspace_id="ws-dedupe", interaction_id="int-shared", person_id="p-dup"),
                            InteractionParticipant(workspace_id="ws-dedupe", interaction_id="int-dup-only", person_id="p-dup"),
                        ]
                    )
                    s.commit()

                # Self-merge refused
                self_resp = client.post(
                    "/api/people/merge",
                    json={"keep_person_id": "p-keep", "merge_person_id": "p-keep"},
                )
                self.assertEqual(self_resp.status_code, 400)

                merge_resp = client.post(
                    "/api/people/merge",
                    json={
                        "keep_person_id": "p-keep",
                        "merge_person_id": "p-dup",
                        "fields": {
                            "circle": "Close Friends",
                            "history": "Met at conference in 2023.\n\nReconnected in 2026.",
                        },
                    },
                )
                self.assertEqual(merge_resp.status_code, 200, merge_resp.text)
                body = merge_resp.json()
                self.assertTrue(body["merged"])
                p = body["person"]
                self.assertEqual(p["id"], "p-keep")
                self.assertEqual(p["circle"], "Close Friends")
                self.assertEqual(p["affiliation"], "Northwind Lab")  # auto-merged from dup
                self.assertEqual(p["position"], "Director")  # auto-merged from dup
                self.assertEqual(p["private_notes"], "Prefers short emails.")  # kept
                self.assertEqual(p["followup_plan"], "Invite for coffee.")  # auto-merged
                self.assertIn("Reconnected in 2026.", p["history"])
                self.assertEqual(len(p["channels"]), 2)
                email_ch = next(c for c in p["channels"] if c["channel_type"] == "email")
                self.assertTrue(email_ch["verified"])
                self.assertEqual(len(p["occasions"]), 2)

                with db_session.open_workspace_session(engine, "ws-dedupe") as s:
                    self.assertIsNone(s.scalars(select(Person).where(Person.id == "p-dup")).first())
                    self.assertEqual(s.scalars(select(DirectoryEntry).where(DirectoryEntry.id == "dir-abby")).one().promoted_person_id, "p-keep")
                    self.assertEqual(len(s.scalars(select(CampaignItem).where(CampaignItem.campaign_id == "camp-1")).all()), 1)
                    ci1 = s.scalars(select(CampaignItem).where(CampaignItem.id == "ci-keep-1")).one()
                    self.assertEqual(ci1.note_idea, "Ask about keynote")
                    self.assertEqual(s.scalars(select(CardDraft).where(CardDraft.id == "draft-1")).one().campaign_item_id, "ci-keep-1")
                    self.assertEqual(s.scalars(select(CardDraft).where(CardDraft.id == "draft-1")).one().person_id, "p-keep")
                    self.assertEqual(s.scalars(select(CardDraft).where(CardDraft.id == "draft-2")).one().person_id, "p-keep")
                    self.assertEqual(s.scalars(select(CardDraft).where(CardDraft.id == "draft-adhoc")).one().person_id, "p-keep")
                    self.assertEqual(s.scalars(select(ScheduledJob).where(ScheduledJob.id == "sj-1")).one().person_id, "p-keep")
                    self.assertEqual(s.scalars(select(SentMessage).where(SentMessage.id == "sm-1")).one().person_id, "p-keep")
                    self.assertEqual(len(s.scalars(select(InteractionParticipant).where(InteractionParticipant.person_id == "p-keep")).all()), 2)
                    self.assertEqual(len(s.scalars(select(DuplicatePairIgnore)).all()), 0)
            finally:
                engine.dispose()

    def test_directory_duplicates_promote_notes_and_link_existing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            engine, _cfg, client = _setup_workspace(Path(td))
            try:
                with db_session.open_workspace_session(engine, "ws-dedupe") as s:
                    s.add(Person(id="p-existing", workspace_id="ws-dedupe", name="Abby Benson", history="Old friend."))
                    s.flush()
                    s.add(PersonChannel(workspace_id="ws-dedupe", person_id="p-existing", channel_type="email", value="abby@example.org", is_primary=True))
                    s.add(DirectoryEntry(id="dir-match", workspace_id="ws-dedupe", name="Abby Benson", organization="Harbor Co", role_at_export="VP", export_email="abby@example.org", linkedin_url="https://www.linkedin.com/in/abby-benson"))
                    s.add(DirectoryEntry(id="dir-fresh", workspace_id="ws-dedupe", name="Evan Brooks", organization="River Lab", role_at_export="Scientist", export_email="evan@example.org", linkedin_url="https://www.linkedin.com/in/evan-brooks"))
                    s.commit()

                # Duplicate warning surfaced before promoting
                dups_resp = client.get("/api/directory/dir-match/duplicates")
                self.assertEqual(dups_resp.status_code, 200)
                matches = dups_resp.json()["matches"]
                self.assertEqual(len(matches), 1)
                self.assertEqual(matches[0]["person"]["id"], "p-existing")
                kinds = {r["kind"] for r in matches[0]["match_reasons"]}
                self.assertEqual(kinds, {"name", "email"})

                # Linking to existing contact merges notes + missing LinkedIn without duplicating Person
                link_resp = client.post(
                    "/api/directory/dir-match/promote",
                    json={
                        "link_to_person_id": "p-existing",
                        "private_notes": "Connected on LinkedIn.",
                        "history": "Worked together briefly.",
                        "followup_plan": "Check in next month.",
                        "geography": "Boston, MA",
                    },
                )
                self.assertEqual(link_resp.status_code, 200, link_resp.text)
                lbody = link_resp.json()
                self.assertTrue(lbody["linked_existing"])
                self.assertEqual(lbody["person"]["id"], "p-existing")
                self.assertIn("Old friend.", lbody["person"]["history"])
                self.assertIn("Worked together briefly.", lbody["person"]["history"])
                self.assertEqual(lbody["person"]["private_notes"], "Connected on LinkedIn.")
                self.assertEqual(lbody["person"]["followup_plan"], "Check in next month.")
                self.assertEqual(lbody["person"]["geography"], "Boston, MA")
                self.assertEqual(len(lbody["person"]["channels"]), 2)

                # Fresh promote captures private notes, relationship history, and follow-up plan
                promo_resp = client.post(
                    "/api/directory/dir-fresh/promote",
                    json={
                        "circle": "Mentors",
                        "salutation_name": "Evan",
                        "geography": "Chicago, IL",
                        "history": "Met at symposium.",
                        "private_notes": "Reads fiction.",
                        "followup_plan": "Send holiday card.",
                        "keep_in_touch_days": 120,
                    },
                )
                self.assertEqual(promo_resp.status_code, 200, promo_resp.text)
                ep = promo_resp.json()["person"]
                self.assertEqual(ep["circle"], "Mentors")
                self.assertEqual(ep["geography"], "Chicago, IL")
                self.assertEqual(ep["history"], "Met at symposium.")
                self.assertEqual(ep["private_notes"], "Reads fiction.")
                self.assertEqual(ep["followup_plan"], "Send holiday card.")
                self.assertEqual(ep["keep_in_touch_days"], 120)
            finally:
                engine.dispose()

    def test_migration_0003_downgrade_upgrade_and_offline_pg_rls(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            engine, cfg, _client = _setup_workspace(Path(td))
            engine.dispose()
            command.downgrade(cfg, "0002_hosted_rls_invites")
            command.upgrade(cfg, "head")

            import io
            from contextlib import redirect_stdout

            buf = io.StringIO()
            pg_cfg = Config()
            pg_cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
            pg_cfg.set_main_option("sqlalchemy.url", "postgresql://user:pass@localhost/db")
            with redirect_stdout(buf):
                command.upgrade(pg_cfg, "0002_hosted_rls_invites:0003_duplicate_pair_ignores", sql=True)
            sql = buf.getvalue()
            self.assertIn('ALTER TABLE "duplicate_pair_ignores" ENABLE ROW LEVEL SECURITY', sql)
            self.assertIn('ALTER TABLE "duplicate_pair_ignores" FORCE ROW LEVEL SECURITY', sql)
            self.assertIn('CREATE POLICY "tenant_isolation_duplicate_pair_ignores"', sql)


if __name__ == "__main__":
    unittest.main()
