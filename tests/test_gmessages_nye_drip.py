#!/usr/bin/env python3
"""Unit tests for gmessages_nye_drip.py."""

from __future__ import annotations

import datetime
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from zoneinfo import ZoneInfo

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


class TestPreNYEAuditHardening(unittest.TestCase):
    def setUp(self) -> None:
        self.templates = json.loads(
            (PROJECT_ROOT / "templates.default.json").read_text(encoding="utf-8")
        )

    def test_dst_safe_scheduling_across_summer_to_jan1(self) -> None:
        ny = ZoneInfo("America/New_York")
        # July is EDT (-04:00), Jan 1 is EST (-05:00)
        summer_now = datetime.datetime(2026, 7, 15, 12, 0, 0, tzinfo=ny)
        self.assertEqual(summer_now.utcoffset(), datetime.timedelta(hours=-4))

        jan_start = mod.default_start_time(summer_now)
        self.assertEqual(jan_start.year, 2027)
        self.assertEqual(jan_start.month, 1)
        self.assertEqual(jan_start.day, 1)
        self.assertEqual(jan_start.hour, 0)
        self.assertEqual(jan_start.minute, 5)
        self.assertEqual(jan_start.utcoffset(), datetime.timedelta(hours=-5))

        parsed_jan = mod.parse_local_datetime("2027-01-01 00:05:00", fallback_tz=ny)
        self.assertEqual(parsed_jan.utcoffset(), datetime.timedelta(hours=-5))

        parsed_utc = mod.parse_local_datetime("2027-01-01T05:05:00Z")
        self.assertEqual(parsed_utc.utcoffset(), datetime.timedelta(0))

        # Systemd unit preserves ZoneInfo key when dynamic ZoneInfo is used
        svc, tmr = mod.render_systemd_units(
            exec_cmd=["/usr/local/bin/gmessages-nye-drip"],
            start_at=jan_start,
        )
        self.assertIn("OnCalendar=2027-01-01 00:05:00 America/New_York", tmr)
        self.assertIn("2027-01-01T00:05:00-05:00", svc)

    def test_dec31_late_night_schedule_targets_upcoming_year(self) -> None:
        ny = ZoneInfo("America/New_York")
        dec31 = datetime.datetime(2026, 12, 31, 23, 55, 0, tzinfo=ny)
        recs = [mod.Recipient(True, "+15550101002", "Elena", "Elena Rostova", "Mobile")]
        sched, _ = mod.build_schedule(recs, self.templates, start_at=dec31)
        self.assertEqual(len(sched), 1)
        self.assertIn("2027", sched[0].message)
        self.assertNotIn("2026", sched[0].message)

    def test_duplicate_contact_variants_collapsed_everywhere(self) -> None:
        recs = [
            mod.Recipient(True, "(555) 010-1002", "Elena", "Elena Rostova", "Work", "general", "ok", ""),
            mod.Recipient(True, "+15550101002", "Elena", "Elena Rostova", "Mobile", "close", "ok", "Happy {year}, {first_name}!"),
            mod.Recipient(False, "1-555-010-1002", "", "", "Home", "general", "ok", ""),
            mod.Recipient(True, "+15550101003", "Rob", "Robert Chen", "Mobile", "general", "ok", ""),
        ]
        deduped, dupes = mod.deduplicate_recipients(recs)
        self.assertEqual(len(deduped), 2)
        self.assertEqual(dupes, [("+15550101002", 3)])
        elena = next(r for r in deduped if r.phone_e164 == "+15550101002")
        self.assertTrue(elena.enabled)
        self.assertEqual(elena.tier, "close")
        self.assertEqual(elena.phone_label, "Mobile")
        self.assertEqual(elena.custom_message, "Happy {year}, {first_name}!")

        start = datetime.datetime(2027, 1, 1, 0, 5, 0, tzinfo=datetime.timezone.utc)
        sched, warns = mod.build_schedule(recs, self.templates, start_at=start)
        self.assertEqual(len(sched), 2)
        self.assertTrue(any("DUPLICATE CONTACT GUARD" in w for w in warns))

    def test_crash_resume_idempotency_in_flight_uncertain_and_corrupt_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td)
            ledger_path = cfg / "state-2027.json"
            ledger = mod.StateLedger(ledger_path, year=2027)

            # Simulate write-ahead intent persisted right before a SIGKILL crash
            ledger.record_intent("+15550101002", "Happy New Year, Elena!", "Elena")
            # Simulate uncertain_sent after composer cleared then phone disconnected
            ledger.record_intent("+15550101003", "Happy New Year, Rob!", "Rob")
            ledger.record("+15550101003", "uncertain_sent", "Happy New Year, Rob!", "Rob", error="disconnected", from_intent=True)
            # Simulate pre-send failure (safe to retry!)
            ledger.record_intent("+15550101004", "Happy New Year, Marcus!", "Marcus")
            ledger.record("+15550101004", "failed", "Happy New Year, Marcus!", "Marcus", error="composer not opened", from_intent=True)
            # Simulate confirmed sent (cannot be downgraded!)
            ledger.record("+15550101005", "sent", "Happy New Year, Sarah!", "Sarah")
            ledger.record("+15550101005", "failed", "Happy New Year, Sarah!", "Sarah", error="spurious")

            reloaded = mod.StateLedger(ledger_path, year=2027)
            self.assertEqual(reloaded.get_entry("+15550101005")["status"], "sent")
            # Lookup works across phone formatting variants
            self.assertTrue(reloaded.blocks_retry("(555) 010-1002"))  # in_flight
            self.assertTrue(reloaded.blocks_retry("1-555-010-1003"))  # uncertain_sent
            self.assertFalse(reloaded.blocks_retry("+15550101004"))   # pre-send failed -> retryable
            self.assertTrue(reloaded.blocks_retry("+15550101005"))    # sent
            self.assertEqual(sorted(reloaded.ambiguous_entries().keys()), ["+15550101002", "+15550101003"])
            self.assertTrue((cfg / "state-2027.json.bak").exists())

            # Rebuild schedule on resume -> ONLY +15550101004 is scheduled (NEVER double-sends!)
            recs = [
                mod.Recipient(True, "+15550101002", "Elena", "Elena Rostova", "Mobile"),
                mod.Recipient(True, "+15550101003", "Rob", "Robert Chen", "Mobile"),
                mod.Recipient(True, "+15550101004", "Marcus", "Marcus Vance", "Mobile"),
                mod.Recipient(True, "+15550101005", "Sarah", "Sarah Miller", "Mobile"),
            ]
            start = datetime.datetime(2027, 1, 1, 0, 5, 0, tzinfo=datetime.timezone.utc)
            sched, _ = mod.build_schedule(recs, self.templates, start_at=start, completed_phones=reloaded.blocked_phones())
            self.assertEqual([item.recipient.phone_e164 for item in sched], ["+15550101004"])

            # Corrupt ledger MUST raise RuntimeError rather than silently resetting
            corrupt_path = cfg / "state-corrupt.json"
            corrupt_path.write_text("{corrupt json", encoding="utf-8")
            with self.assertRaises(RuntimeError):
                mod.StateLedger(corrupt_path, year=2027)

    def test_execute_drip_schedule_never_double_sends_and_enforces_min_delay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td)
            ledger = mod.StateLedger(cfg / "state-2027.json", year=2027)
            sent_calls: list[tuple[str, str]] = []
            sleeps: list[float] = []
            clock = [1000.0]

            class FakeDriver:
                def send_one_message(
                    self,
                    phone_e164: str,
                    message_text: str,
                    skip_if_draft: bool = True,
                    skip_if_recent_outbound: bool = True,
                    ui_dry_run: bool = False,
                    target_year: int | None = None,
                ) -> mod.SendResult:
                    sent_calls.append((phone_e164, message_text))
                    # Simulate a slow 25s send on item #1
                    clock[0] += 2.0
                    return mod.SendResult("sent", "mocked ok")

            tz = datetime.timezone.utc
            t0 = datetime.datetime(2027, 1, 1, 0, 5, 0, tzinfo=tz)
            r1 = mod.Recipient(True, "+15550101002", "Elena", "Elena Rostova", "Mobile")
            r1_dup = mod.Recipient(True, "(555) 010-1002", "Elena", "Elena Rostova", "Mobile")
            r2 = mod.Recipient(True, "+15550101003", "Rob", "Robert Chen", "Mobile")

            # Deliberately pass a duplicate item AND an item whose scheduled_at is already in the past
            sched = [
                mod.ScheduledSend(1, t0, r1, "Happy 2027, Elena!"),
                mod.ScheduledSend(2, t0, r1_dup, "Happy 2027, Elena!"),
                mod.ScheduledSend(3, t0, r2, "Happy 2027, Rob!"),
            ]

            def fake_sleep(sec: float) -> None:
                sleeps.append(sec)
                clock[0] += sec

            stats = mod._execute_drip_schedule(
                driver=FakeDriver(),
                schedule=sched,
                ledger=ledger,
                abort_after=t0 + datetime.timedelta(hours=4),
                year=2027,
                min_delay_sec=20.0,
                now_fn=lambda: t0 + datetime.timedelta(seconds=30),
                sleep_fn=fake_sleep,
                monotonic_fn=lambda: clock[0],
            )
            self.assertEqual(stats["sent"], 2)
            self.assertEqual(stats["skipped"], 1)
            self.assertEqual([p for p, _ in sent_calls], ["+15550101002", "+15550101003"])
            # Enforced 20s min_delay_sec between r1 and r2 even though t0 was already past!
            self.assertEqual(len(sleeps), 1)
            self.assertGreaterEqual(sleeps[0], 19.9)

            # Re-running the same schedule MUST send 0 times (idempotent)
            stats2 = mod._execute_drip_schedule(
                driver=FakeDriver(),
                schedule=sched,
                ledger=ledger,
                abort_after=t0 + datetime.timedelta(hours=4),
                year=2027,
                min_delay_sec=20.0,
                now_fn=lambda: t0 + datetime.timedelta(seconds=60),
                sleep_fn=fake_sleep,
                monotonic_fn=lambda: clock[0],
            )
            self.assertEqual(stats2["sent"], 0)
            self.assertEqual(stats2["skipped"], 3)
            self.assertEqual(len(sent_calls), 2)

    def test_run_lock_prevents_concurrent_runs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            lock_path = Path(td) / ".run-2027.lock"
            with mod.RunLock(lock_path):
                busy, holder = mod.check_run_lock_busy(lock_path)
                self.assertTrue(busy)
                self.assertIn(f"pid={os.getpid()}", holder)
                with self.assertRaises(RuntimeError):
                    mod.RunLock(lock_path).acquire()
            busy_after, _ = mod.check_run_lock_busy(lock_path)
            self.assertFalse(busy_after)

    def test_preflight_validate_cli_and_systemd_consistency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "cfg"
            data = Path(td) / "data"
            sysd = Path(td) / "systemd"
            mod.ensure_private_dir(cfg)
            mod.ensure_private_dir(data)
            profile = mod.ensure_private_dir(data / "chrome-profile")
            (profile / "Default").mkdir()
            sysd.mkdir()

            # 1. Missing recipients.csv -> exit 1 (not_ready)
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc_missing = mod.main(["--config-dir", str(cfg), "--data-dir", str(data), "--preflight", "--json"])
            self.assertEqual(rc_missing, 1)
            rep_missing = json.loads(buf.getvalue())
            self.assertEqual(rep_missing["status"], "not_ready")

            # 2. Populate valid recipients + matching systemd units -> exit 0
            recs = [
                mod.Recipient(True, "+15550101002", "Elena", "Elena Rostova", "Mobile", "close", "ok", ""),
                mod.Recipient(True, "+15550101003", "Rob", "Robert Chen", "Mobile", "general", "ok", ""),
            ]
            mod.save_recipients_csv(cfg / "recipients.csv", recs)
            start = mod.default_start_time()
            svc_txt, tmr_txt = mod.render_systemd_units(["/usr/local/bin/gmessages-nye-drip"], start_at=start)
            (sysd / "gmessages-nye-drip.service").write_text(svc_txt, encoding="utf-8")
            (sysd / "gmessages-nye-drip.timer").write_text(tmr_txt, encoding="utf-8")

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc_ok = mod.main(
                    [
                        "--config-dir",
                        str(cfg),
                        "--data-dir",
                        str(data),
                        "validate",
                        "--systemd-dir",
                        str(sysd),
                        "--json",
                    ]
                )
            self.assertEqual(rc_ok, 0)
            rep_ok = json.loads(buf2.getvalue())
            self.assertTrue(rep_ok["ready"])
            sysd_chk = next(c for c in rep_ok["checks"] if c["name"] == "systemd_units")
            self.assertEqual(sysd_chk["status"], "ok")

            # 3. Deliberate OnCalendar mismatch (e.g. DST drift) -> error!
            (sysd / "gmessages-nye-drip.timer").write_text(
                tmr_txt.replace("00:05:00", "01:05:00"),
                encoding="utf-8",
            )
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc_mismatch = mod.main(
                    [
                        "--config-dir",
                        str(cfg),
                        "--data-dir",
                        str(data),
                        "preflight",
                        "--systemd-dir",
                        str(sysd),
                        "--json",
                    ]
                )
            self.assertEqual(rc_mismatch, 1)
            rep_mm = json.loads(buf3.getvalue())
            self.assertTrue(any("systemd_units" in e for e in rep_mm["errors"]))

            # 4. status --json and plan --json work cleanly on isolated dir
            buf4 = io.StringIO()
            with redirect_stdout(buf4):
                rc_st = mod.main(["--config-dir", str(cfg), "--data-dir", str(data), "status", "--json"])
            self.assertEqual(rc_st, 0)
            st_json = json.loads(buf4.getvalue())
            self.assertEqual(st_json["recipients_enabled"], 2)
            self.assertEqual(st_json["recipients_pending"], 2)

            buf5 = io.StringIO()
            with redirect_stdout(buf5):
                rc_pl = mod.main(["--config-dir", str(cfg), "--data-dir", str(data), "plan", "--json"])
            self.assertEqual(rc_pl, 0)
            pl_json = json.loads(buf5.getvalue())
            self.assertEqual(pl_json["pending_count"], 2)

    def test_cycle2_edge_cases_dst_iana_ledger_and_post_click_crash(self) -> None:
        # 1. Fixed-offset summer `now` matching host EDT must STILL schedule Jan 1 in local standard time
        ny = ZoneInfo("America/New_York")
        summer_ny = datetime.datetime(2026, 7, 15, 12, 0, 0, tzinfo=ny)
        summer_fixed = datetime.datetime(2026, 7, 15, 12, 0, 0, tzinfo=datetime.timezone(summer_ny.utcoffset()))
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "cfg"
            data = Path(td) / "data"
            sysd = Path(td) / "systemd"
            mod.ensure_private_dir(cfg)
            mod.ensure_private_dir(data)
            sysd.mkdir()
            mod.save_recipients_csv(
                cfg / "recipients.csv",
                [mod.Recipient(True, "+15550101002", "Elena", "Elena Rostova", "Mobile")],
            )
            # Read-only plan & status must NOT create templates.json on disk
            buf_ro = io.StringIO()
            with redirect_stdout(buf_ro):
                rc_ro = mod.main(["--config-dir", str(cfg), "--data-dir", str(data), "--json", "plan"])
            self.assertEqual(rc_ro, 0)
            self.assertEqual(json.loads(buf_ro.getvalue())["pending_count"], 1)
            self.assertFalse((cfg / "templates.json").exists())

            # Global --json BEFORE subcommand must emit valid JSON for preflight
            buf_pre = io.StringIO()
            with redirect_stdout(buf_pre):
                rc_g = mod.main(["--config-dir", str(cfg), "--data-dir", str(data), "--json", "preflight"])
            self.assertEqual(rc_g, 0)
            self.assertEqual(json.loads(buf_pre.getvalue())["target_year"], 2027)

            # Summer fixed-offset local `now` in run_preflight -> schedule_window MUST be OK (no false TZ warning)
            if summer_fixed.astimezone().utcoffset() == summer_fixed.utcoffset():
                rep_sum = mod.run_preflight(cfg, data, now=summer_fixed)
                sw = next(c for c in rep_sum["checks"] if c["name"] == "schedule_window")
                self.assertEqual(sw["status"], "ok")

            # 2. Non-local IANA timezone in OnCalendar (America/Los_Angeles on EST host) validates cleanly!
            la = ZoneInfo("America/Los_Angeles")
            la_start = datetime.datetime(2027, 1, 1, 0, 5, 0, tzinfo=la)
            svc_la, tmr_la = mod.render_systemd_units(["/usr/local/bin/gmessages-nye-drip"], start_at=la_start)
            (sysd / "gmessages-nye-drip.service").write_text(svc_la, encoding="utf-8")
            (sysd / "gmessages-nye-drip.timer").write_text(tmr_la, encoding="utf-8")
            rep_la = mod.run_preflight(cfg, data, start_at=la_start, systemd_dir=sysd)
            sysd_la = next(c for c in rep_la["checks"] if c["name"] == "systemd_units")
            self.assertEqual(sysd_la["status"], "ok")

            # 3. StateLedger guards: record_intent rejects uncertain_sent/in_flight; record protects skipped_already_greeted;
            #    load() enforces status precedence (sent > in_flight) across duplicate key formats
            lp = cfg / "state-2027.json"
            ledger = mod.StateLedger(lp, year=2027)
            ledger.record("+15550101002", "uncertain_sent", "Hi!", "Elena")
            with self.assertRaises(RuntimeError):
                ledger.record_intent("+15550101002", "Hi again!", "Elena")
            ledger.record("+15550101002", "failed", "Hi!", "Elena", error="should not downgrade")
            self.assertEqual(ledger.get_entry("+15550101002")["status"], "uncertain_sent")

            ledger.record("+15550101003", "skipped_already_greeted", "Hi!", "Rob")
            ledger.record("+15550101003", "failed", "Hi!", "Rob", error="should not downgrade")
            self.assertEqual(ledger.get_entry("+15550101003")["status"], "skipped_already_greeted")

            # Duplicate phone keys in legacy ledger JSON: 'sent' must win over 'in_flight' regardless of order
            lp_dup = cfg / "state-dup.json"
            lp_dup.write_text(
                json.dumps(
                    {
                        "year": 2027,
                        "entries": {
                            "+15550101099": {"status": "sent", "attempts": 1},
                            "(555) 010-1099": {"status": "in_flight", "attempts": 2},
                        },
                    }
                ),
                encoding="utf-8",
            )
            dup_ledger = mod.StateLedger(lp_dup, year=2027)
            self.assertEqual(dup_ledger.get_entry("+15550101099")["status"], "sent")

            # 4. Post-click browser crash inside send_one_message Step 8 returns 'uncertain_sent' (NOT retryable 'failed')
            class FakeLoc:
                def __init__(self, click_ok: bool = True):
                    self.click_ok = click_ok
                    self.first = self

                def is_visible(self, timeout: int = 200) -> bool:
                    return True

                def is_enabled(self, timeout: int = 200) -> bool:
                    return True

                def click(self) -> None:
                    pass

                def fill(self, _v: str) -> None:
                    pass

                def type(self, _v: str, delay: int = 0) -> None:
                    pass

                def press(self, _k: str) -> None:
                    pass

                def count(self) -> int:
                    return 1

                def nth(self, _i: int):
                    return self

                def inner_text(self, timeout: int = 200) -> str:
                    return "Send to +15550101002"

            class FakePage:
                def locator(self, _sel: str):
                    return FakeLoc()

            drv = mod.GoogleMessagesDriver(profile_dir=data / "chrome-profile", headless=True)
            drv._page = FakePage()
            drv._check_phone_disconnected_banner = lambda: None  # type: ignore[method-assign]
            drv._has_recent_outbound_nye = lambda **_kw: False  # type: ignore[method-assign]
            calls = {"n": 0}

            def exploding_read(_comp):
                calls["n"] += 1
                if calls["n"] == 1:
                    return ""  # Step 5 draft check passes
                raise RuntimeError("TargetClosedError: browser crashed after click")

            drv._read_composer_text = exploding_read  # type: ignore[method-assign]
            res = drv.send_one_message("+15550101002", "Happy 2027, Elena!", target_year=2027)
            self.assertEqual(res.status, "uncertain_sent")
            self.assertIn("TargetClosedError", res.detail)


if __name__ == "__main__":
    unittest.main()
