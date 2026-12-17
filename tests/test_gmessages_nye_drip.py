#!/usr/bin/env python3
"""Unit tests for gmessages_nye_drip.py."""

from __future__ import annotations

import datetime
import json
import sys
import tempfile
import threading
import unittest
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import gmessages_nye_drip as mod


class TestPhoneAndNameHelpers(unittest.TestCase):
    def test_normalize_phone_nanp_and_intl(self) -> None:
        self.assertEqual(mod.normalize_phone("(555) 010-1002"), ("+15550101002", True))
        self.assertEqual(mod.normalize_phone("1-555-010-1004"), ("+15550101004", True))
        self.assertEqual(mod.normalize_phone("5550101005"), ("+15550101005", True))
        self.assertEqual(mod.normalize_phone("+44 20 7946 0958"), ("+442079460958", True))
        self.assertEqual(mod.normalize_phone("tel:+1-555-010-1010 ext 42"), ("+15550101010", True))
        # Shortcode fails validity
        norm, valid = mod.normalize_phone("729725")
        self.assertFalse(valid)
        self.assertEqual(norm, "729725")

    def test_sanitize_first_name(self) -> None:
        self.assertEqual(mod.sanitize_first_name("ELENA", "ELENA ROSTOVA"), "Elena")
        self.assertEqual(mod.sanitize_first_name("Dr. Marcus", "Dr. Marcus Vance"), "Marcus")
        self.assertEqual(mod.sanitize_first_name("Sarah (Work)", "Sarah (Work) Miller"), "Sarah")
        self.assertEqual(
            mod.sanitize_first_name("Robert", "Robert Chen", nickname="Rob", prefer_nickname=True),
            "Rob",
        )
        self.assertEqual(
            mod.sanitize_first_name("Robert", "Robert Chen", nickname="Rob", prefer_nickname=False),
            "Robert",
        )
        self.assertEqual(mod.sanitize_first_name("", "o'connor"), "O'Connor")
        self.assertEqual(mod.sanitize_first_name("", "555-010-1008"), "")
        self.assertEqual(mod.sanitize_first_name("", "user@example.com"), "")

    def test_select_best_phone_prefers_mobile_skips_fax(self) -> None:
        picked = mod.select_best_phone(
            [
                ("Fax", "555-010-9999"),
                ("Work", "555-010-1001"),
                ("Mobile", "(555) 010-1002"),
            ]
        )
        self.assertEqual(picked, ("+15550101002", "Mobile", True))

        fax_only = mod.select_best_phone([("Fax", "555-010-9999"), ("Pager", "555-010-8888")])
        self.assertIsNone(fax_only)


class TestContactParsers(unittest.TestCase):
    def test_google_csv_parsing_and_safety_filters(self) -> None:
        csv_path = PROJECT_ROOT / "examples" / "contacts.example.csv"
        raw = mod.parse_contacts_file(csv_path)
        recs = mod.convert_raw_contacts(raw, prefer_nickname=True)
        by_phone = {r.phone_e164: r for r in recs}

        # ELENA ROSTOVA picks Mobile over Work and normalizes capitalization
        self.assertIn("+15550101002", by_phone)
        self.assertNotIn("+15550101001", by_phone)
        self.assertTrue(by_phone["+15550101002"].enabled)
        self.assertEqual(by_phone["+15550101002"].first_name, "Elena")

        # Robert Chen uses nickname Rob and ignores Fax
        self.assertEqual(by_phone["+15550101003"].first_name, "Rob")
        self.assertNotIn("+15550101099", by_phone)

        # Dr. Marcus Vance strips honorific
        self.assertEqual(by_phone["+15550101004"].first_name, "Marcus")
        self.assertTrue(by_phone["+15550101004"].enabled)

        # Sarah (Work) Miller strips parenthetical tag & stays enabled
        self.assertEqual(by_phone["+15550101005"].first_name, "Sarah")
        self.assertTrue(by_phone["+15550101005"].enabled)

        # Maya Patel picks Cell over Home
        self.assertIn("+15550101010", by_phone)
        self.assertNotIn("+15550101009", by_phone)

        # Auto-disabled safety checks
        self.assertFalse(by_phone["+15550101006"].enabled)
        self.assertEqual(by_phone["+15550101006"].reason, "business_keyword")

        self.assertFalse(by_phone["+18005550199"].enabled)
        self.assertEqual(by_phone["+18005550199"].reason, "toll_free_or_service")

        self.assertFalse(by_phone["729725"].enabled)
        self.assertEqual(by_phone["729725"].reason, "shortcode_or_invalid")

        self.assertFalse(by_phone["+15550101008"].enabled)
        self.assertEqual(by_phone["+15550101008"].reason, "missing_name")

    def test_outlook_csv_format(self) -> None:
        outlook_csv = (
            "First Name,Last Name,Mobile Phone,Business Fax\n"
            "Alex,Rivera,555-010-3001,555-010-3099\n"
        )
        raw = mod.parse_csv_contacts(outlook_csv)
        recs = mod.convert_raw_contacts(raw)
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0].phone_e164, "+15550103001")
        self.assertEqual(recs[0].first_name, "Alex")
        self.assertTrue(recs[0].enabled)

    def test_vcard_parsing_folded_qp_and_merge_dedupe(self) -> None:
        csv_recs = mod.convert_raw_contacts(
            mod.parse_contacts_file(PROJECT_ROOT / "examples" / "contacts.example.csv")
        )
        # Simulate user editing Robert Chen's tier to 'close' before merging vCard
        for rec in csv_recs:
            if rec.phone_e164 == "+15550101003":
                rec.tier = "close"
                rec.custom_message = "Happy New Year buddy!"

        vcf_raw = mod.parse_contacts_file(PROJECT_ROOT / "examples" / "contacts.example.vcf")
        merged = mod.convert_raw_contacts(vcf_raw, existing_recipients=csv_recs)
        by_phone = {r.phone_e164: r for r in merged}

        # Quoted-printable UTF-8 José García
        self.assertIn("+15550102002", by_phone)
        self.assertEqual(by_phone["+15550102002"].first_name, "José")
        self.assertTrue(by_phone["+15550102002"].enabled)

        # Folded FN Liam O'Connor, skipping FAX and picking IPHONE
        self.assertIn("+15550102004", by_phone)
        self.assertEqual(by_phone["+15550102004"].full_name, "Liam O'Connor")
        self.assertEqual(by_phone["+15550102004"].first_name, "Liam")

        # City Pharmacy auto-disabled
        self.assertFalse(by_phone["+15550102005"].enabled)
        self.assertEqual(by_phone["+15550102005"].reason, "business_keyword")

        # Duplicate +15550101003 preserved user's custom_message & close tier
        self.assertEqual(by_phone["+15550101003"].tier, "close")
        self.assertEqual(by_phone["+15550101003"].custom_message, "Happy New Year buddy!")


class TestTemplatesAndPacing(unittest.TestCase):
    def setUp(self) -> None:
        self.templates = json.loads(
            (PROJECT_ROOT / "templates.default.json").read_text(encoding="utf-8")
        )

    def test_target_year_logic(self) -> None:
        dec = datetime.datetime(2026, 12, 17, 11, 22, 0, tzinfo=datetime.timezone.utc)
        jan = datetime.datetime(2027, 1, 1, 0, 5, 0, tzinfo=datetime.timezone.utc)
        self.assertEqual(mod.default_target_year(dec), 2027)
        self.assertEqual(mod.default_target_year(jan), 2027)

    def test_100_contacts_unique_templates_and_custom_override(self) -> None:
        recs = [
            mod.Recipient(
                enabled=True,
                phone_e164=f"+1555010{i:04d}",
                first_name=f"Friend{i}",
                full_name=f"Friend{i} Test",
                phone_label="Mobile",
                tier="general",
            )
            for i in range(100)
        ]
        recs[0].custom_message = "Special note for {first_name} in {year}!"
        recs[1].first_name = ""  # triggers no_name fallback

        assigned = mod.assign_messages(recs, self.templates, year=2027, seed=2027)
        self.assertEqual(assigned[recs[0].phone_e164], "Special note for Friend0 in 2027!")
        self.assertNotIn("{first_name}", assigned[recs[1].phone_e164])
        self.assertIn("2027", assigned[recs[1].phone_e164])

        # Strip names to verify template structures themselves are 100% unique across 98 general contacts
        templates_used = {
            assigned[r.phone_e164].replace(r.first_name, "{NAME}")
            for r in recs[2:]
        }
        self.assertEqual(len(templates_used), 98)

    def test_one_hour_jittered_schedule_and_rate_warning(self) -> None:
        tz = datetime.timezone(datetime.timedelta(hours=-5))
        start = datetime.datetime(2027, 1, 1, 0, 5, 0, tzinfo=tz)

        # 80 contacts fits cleanly within 60 minutes without rate warning
        recs_80 = [
            mod.Recipient(True, f"+1555011{i:04d}", f"User{i}", f"User{i}", "Mobile")
            for i in range(80)
        ]
        sched, warns = mod.build_schedule(
            recs_80, self.templates, start_at=start, window_minutes=60, min_delay_sec=20, max_per_hour=110
        )
        self.assertEqual(len(sched), 80)
        self.assertEqual(warns, [])
        span_sec = (sched[-1].scheduled_at - sched[0].scheduled_at).total_seconds()
        self.assertLessEqual(span_sec, 3600)
        self.assertGreaterEqual(span_sec, 3400)
        # Verify strictly ascending & min gap >= 25s (20 + 6 minus rounding)
        for prev, curr in zip(sched, sched[1:]):
            self.assertGreaterEqual((curr.scheduled_at - prev.scheduled_at).total_seconds(), 25)

        # 140 contacts triggers carrier/RCS rate warning and extends past 60 min safely
        recs_140 = [
            mod.Recipient(True, f"+1555012{i:04d}", f"User{i}", f"User{i}", "Mobile")
            for i in range(140)
        ]
        sched2, warns2 = mod.build_schedule(
            recs_140, self.templates, start_at=start, window_minutes=60, min_delay_sec=20, max_per_hour=110
        )
        self.assertEqual(len(sched2), 140)
        self.assertTrue(any("CARRIER/RCS SAFETY WARNING" in w for w in warns2))
        span_sec2 = (sched2[-1].scheduled_at - sched2[0].scheduled_at).total_seconds()
        self.assertGreater(span_sec2, 3600)

    def test_ledger_idempotency_and_abort_cutoff(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td)
            ledger_path = cfg / "state-2027.json"
            ledger = mod.StateLedger(ledger_path, year=2027)
            ledger.record("+15550101002", "sent", "Happy New Year, Elena!", "Elena")

            reloaded = mod.StateLedger(ledger_path, year=2027)
            self.assertTrue(reloaded.is_completed("+15550101002"))
            self.assertFalse(reloaded.is_completed("+15550101003"))

            recs = [
                mod.Recipient(True, "+15550101002", "Elena", "Elena Rostova", "Mobile"),
                mod.Recipient(True, "+15550101003", "Rob", "Robert Chen", "Mobile"),
            ]
            completed = {p for p in reloaded.entries if reloaded.is_completed(p)}
            start = datetime.datetime(2027, 1, 1, 0, 5, 0, tzinfo=datetime.timezone.utc)
            sched, _ = mod.build_schedule(recs, self.templates, start_at=start, completed_phones=completed)
            self.assertEqual([item.recipient.phone_e164 for item in sched], ["+15550101003"])

            # Verify --abort-after cutoff blocks belated runs
            mod.save_recipients_csv(cfg / "recipients.csv", recs)
            rc = mod.main(
                [
                    "--config-dir",
                    str(cfg),
                    "run",
                    "--no-inhibit",
                    "--start-at",
                    "2020-01-01T00:05:00",
                    "--abort-after",
                    "2020-01-01T04:05:00",
                ]
            )
            self.assertEqual(rc, 2)


class TestSystemdAndReviewServer(unittest.TestCase):
    def test_render_systemd_units(self) -> None:
        tz = datetime.timezone(datetime.timedelta(hours=-5))
        start = datetime.datetime(2027, 1, 1, 0, 5, 0, tzinfo=tz)
        svc, tmr = mod.render_systemd_units(
            exec_cmd=["/usr/local/bin/gmessages-nye-drip"],
            start_at=start,
            window_minutes=60,
            env_vars={"WAYLAND_DISPLAY": "wayland-0", "DISPLAY": ":0"},
        )
        self.assertIn('Environment="WAYLAND_DISPLAY=wayland-0"', svc)
        self.assertIn("ExecStart=/usr/local/bin/gmessages-nye-drip run --start-at 2027-01-01T00:05:00-05:00", svc)
        self.assertIn("OnCalendar=2027-01-01 00:05:00", tmr)
        self.assertIn("Persistent=true", tmr)

    def test_review_http_api_roundtrip(self) -> None:
        templates = json.loads((PROJECT_ROOT / "templates.default.json").read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as td:
            rec_path = Path(td) / "recipients.csv"
            mod.save_recipients_csv(
                rec_path,
                [
                    mod.Recipient(True, "+15550101002", "Elena", "Elena Rostova", "Mobile", "general", "ok", ""),
                    mod.Recipient(False, "+15550101006", "Downtown", "Downtown Dental", "Main", "general", "business_keyword", ""),
                ],
            )
            server = mod.create_review_server(rec_path, templates, year=2027, host="127.0.0.1", port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                # GET /api/recipients
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/recipients") as resp:
                    self.assertEqual(resp.status, 200)
                    data = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(len(data["recipients"]), 2)
                self.assertIn("+15550101002", data["previews"])

                # POST /api/recipients updating first_name, tier, custom_message
                updated = data["recipients"]
                updated[0]["first_name"] = "Elle"
                updated[0]["tier"] = "close"
                updated[0]["custom_message"] = "Cheers {first_name} for {year}!"
                body = json.dumps({"recipients": updated, "seed": 2027}).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/recipients",
                    data=body,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req) as resp:
                    self.assertEqual(resp.status, 200)
                    save_res = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(save_res["ok"])
                self.assertEqual(save_res["previews"]["+15550101002"], "Cheers Elle for 2027!")

                reloaded = mod.load_recipients_csv(rec_path)
                self.assertEqual(reloaded[0].first_name, "Elle")
                self.assertEqual(reloaded[0].tier, "close")
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
