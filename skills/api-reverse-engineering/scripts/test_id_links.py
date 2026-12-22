#!/usr/bin/env python3
"""Tests for id_links.py: made-up data from unrelated businesses, no browser and no network.

Run: python3 test_id_links.py
"""
from __future__ import annotations

import contextlib
import io
import json
import random
import tempfile
import unittest
import uuid
from pathlib import Path

import capture_coverage as coverage
import cdp_toolkit
import id_links


class IdLinksTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name) / "data"
        self.random = random.Random(7)

    def _write(self, name: str, content: object) -> Path:
        path = self.dir / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content if isinstance(content, str) else json.dumps(content), encoding="utf-8")
        return path

    def _csv(self, name: str, header: str, rows: list[str]) -> Path:
        return self._write(name, "\n".join([header, *rows]) + "\n")

    def _numbers(self, count: int, low: int = 10**8, high: int = 10**9) -> list[int]:
        return self.random.sample(range(low, high), count)

    def _gaps(self, rules: dict | None = None) -> dict[tuple[str, str], set[str]]:
        report = coverage.build_coverage([self.dir], rules=rules)
        self.report = report
        return {(item["status"], item["name"]): set(item.get("ids", ())) for item in report["open"]}

    def _shop(self) -> tuple[list[int], list[int]]:
        """A web shop: order pages from an API, a payment export, a bank statement. No field name is shared."""
        orders = self._numbers(60)
        lost, paid = orders[:3], orders[:50]
        known = orders[3:]
        for page in range(3):
            rows = [{"id": n, "status": "shipped", "customer": {"name": f"C {n}", "phone": f"0{n}"}} for n in known[page * 20:page * 20 + 20]]
            self._write(f"orders/page-{page}.json", {"data": {"orders": rows, "total": 57}})
        self._csv("payments/export.csv", "Merchant ref;Paid on;Amount", [f"{n};2031-04-{n % 28 + 1:02};{n % 977},50" for n in paid])
        lines = [f'0{n % 9 + 1}/04/2031,"TRANSFER WEBSHOP {n}/EU 4471{i:04}",{n % 977}.50' for i, n in enumerate(paid)]
        self._write("bank.csv", "Account statement\nApril\n\nBooked,Description,Value\n" + "\n".join(lines) + "\n")
        return lost, orders[50:]

    def test_shop_orders_missing_from_the_order_list(self) -> None:
        lost, unpaid = self._shop()
        gaps = self._gaps()
        self.assertEqual(
            gaps,
            {
                ("disagree", "orders lacks IDs from bank, payments"): set(map(str, lost)),
                ("disagree", "bank, payments lacks IDs from orders"): set(map(str, unpaid)),
            },
        )
        self.assertEqual(self.report["result"], "open_items")

    def test_library_lookalike_numbers_are_not_mixed_up(self) -> None:
        """One database file. Books, members and loans all count up from 1001."""
        loans = [{"loan_id": 1001 + n, "bookId": 1001 + n % 60, "member_no": 1001 + n % 55} for n in range(300)]
        loans += [{"loan_id": 1301 + n, "bookId": 1071 + n, "member_no": 1002} for n in range(2)]
        self._write("library.json", {
            "books": [{"id": 1001 + n, "title": "t"} for n in range(60)],
            "members": [{"id": 1001 + n, "joined": "2029-01-01"} for n in range(55)],
            "loans": loans,
        })
        gaps = self._gaps()
        self.assertEqual(gaps, {("disagree", "library/books lacks IDs from library/loans"): {"1071", "1072"}})
        self.assertTrue(any("library/books:books[].id" in pair and "library/members:members[].id" in pair for pair in self.report["unsure_links"]))
        self.assertTrue(any("counting numbers" in line for line in self.report["blind_spots"]))

    def test_clinic_uuids_under_other_names_and_as_keys(self) -> None:
        visits = [str(uuid.UUID(int=self.random.getrandbits(128))) for _ in range(40)]
        self._write("visits.jsonl", "\n".join(json.dumps({"uuid": v.upper(), "note": "ok"}) for v in visits[1:]))
        self._write("invoices.json", {"byVisit": {v: {"lines": 2} for v in visits}})
        self.assertEqual(self._gaps(), {("disagree", "visits lacks IDs from invoices"): {visits[0]}})

    def test_timestamps_are_not_ids(self) -> None:
        ids = self._numbers(30)
        rows = [{"ticket_id": n, "closed": f"2031-05-{i + 1:02}T0{i % 10}:15:00Z", "seenAt": 1935000000 + i} for i, n in enumerate(ids)]
        self._write("tickets.json", rows)
        self._write("audit.json", [{**row, "by": "x"} for row in rows[:25]])
        self._gaps()
        self.assertEqual([family["columns"] for family in self.report["id_families"]], [["audit:[].ticket_id", "tickets:[].ticket_id"]])

    def test_ids_without_a_digit(self) -> None:
        letters = "abcdefghkmnpqrstuvwxyz"
        slugs = ["".join(self.random.choices(letters, k=9)) for _ in range(12)]
        self._csv("courses.csv", "course_id,level", [f"{slug},{'beginner' if n % 2 else 'advanced'}" for n, slug in enumerate(slugs)])
        self._csv("signups.csv", "Course ID,level", [f"{slug},beginner" for slug in slugs[1:]])
        self.assertEqual(self._gaps(), {("disagree", "signups lacks IDs from courses"): {slugs[0]}})

    def test_kinds_of_id_are_counted_apart_and_double_ids_once(self) -> None:
        """Machines have a number and a UUID; engineers are something else that is missing from the same file."""
        machines = [(n, str(uuid.UUID(int=self.random.getrandbits(128)))) for n in self._numbers(40)]
        staff = self._numbers(12, 10**5, 10**6)
        jobs = [{"machine_id": n, "machineUuid": u, "engineer_id": staff[i % 12]} for i, (n, u) in enumerate(machines)]
        self._write("jobs.json", jobs)
        self._write("reports.json", [{**job, "text": "ok"} for job in jobs[4:] if job["engineer_id"] != staff[11]])
        self._gaps()
        found = {frozenset([item["id"], *item.get("same_counts", ())]): item["count"] for item in self.report["open"]}
        self.assertEqual(found, {frozenset(["jobs:[].machine_id", "jobs:[].machineUuid"]): 7, frozenset(["jobs:[].engineer_id"]): 1})

    def test_same_ids_everywhere_leave_nothing_open(self) -> None:
        ids = self._numbers(30)
        self._csv("tickets.csv", "Ticket", [str(n) for n in ids])
        self._write("replies.json", [{"ticketId": n} for n in ids for _ in range(3)])
        self.assertEqual(self._gaps(), {})
        self.assertEqual(self.report["compared"], "1 kind of ID across 2 datasets")
        # A ticket with two replies instead of three looks the same, so the replies are unchecked.
        self.assertEqual(self.report["result"], "not_checked")
        self.assertEqual([item["name"] for item in self.report["not_checked"]], ["replies"])
        self._csv("queue.csv", "Ticket", [str(n) for n in ids])
        (self.dir / "replies.json").unlink()
        self.assertEqual(self._gaps(), {})
        self.assertEqual((self.report["result"], self.report["checked"]), ("no_known_gaps", "2 of 2 datasets"))

    def test_very_incomplete_list_is_reported_and_a_rule_lists_the_ids(self) -> None:
        ids = self._numbers(100)
        self._csv("shipments.csv", "Tracking number", [str(n) for n in ids])
        self._csv("deliveries.csv", "parcel_id", [str(n) for n in ids[:12]])
        self.assertEqual(list(self._gaps()), [("partial_ids", "deliveries against shipments")])
        gaps = self._gaps({"must_exist": [{"every": "shipments:Tracking", "in": ["deliveries"]}]})
        self.assertEqual(gaps, {("rule_broken", "deliveries lacks IDs from shipments"): set(map(str, ids[12:]))})

    def test_rule_accepts_any_of_several_places(self) -> None:
        ids = self._numbers(60)
        self._csv("payouts.csv", "Ref", [str(n) for n in ids])
        self._csv("current.csv", "Case,Opened by", [f"{n},x" for n in ids[:40]])
        self._csv("archive.csv", "Old case,Closed by,Shelf", [f"{n},x,B" for n in ids[36:58]])
        rules = {"must_exist": [{"every": "payouts:Ref", "in": ["current", "archive"]}]}
        self.assertEqual(self._gaps(rules), {("rule_broken", "archive or current lacks IDs from payouts"): set(map(str, ids[58:]))})

    def test_what_only_some_have_in_common_is_shown(self) -> None:
        ids = self._numbers(60)
        self._csv("payouts.csv", "Ref", [str(n) for n in ids])
        self._csv("orders.csv", "Order,By", [f"{n},x" for n in ids[:50]])
        self._csv("vouchers.csv", "Code,Shop,Until", [f"{n},x,B" for n in [*ids[54:], *self._numbers(1), *ids[:30]]])
        self._gaps({"must_exist": [{"every": "payouts:Ref", "in": ["orders"]}]})
        why = next(item["why"] for item in self.report["open"] if item["status"] == "rule_broken")
        self.assertEqual(why, "10 IDs are in payouts, but not in orders; some are also in vouchers (6)")

    def test_rule_without_data_is_not_silent(self) -> None:
        self._csv("payouts.csv", "Ref", [str(n) for n in self._numbers(30)])
        gaps = self._gaps({"must_exist": [{"every": "payouts:Ref", "in": ["orders"]}, {"every": "refunds:Ref", "in": ["payouts"]}]})
        self.assertEqual(set(gaps), {("rule_unmet", "orders"), ("rule_unmet", "refunds:Ref")})

    def test_explained_gaps_need_a_reason_and_do_not_hide_new_ones(self) -> None:
        lost, _unpaid = self._shop()
        rules = {
            "explained": [
                {"ids": lost[:2], "reason": "gift cards, not orders"},
                {"in": "^orders$", "not_in": "^payments$", "max": 10, "reason": "cancelled before payment"},
            ]
        }
        self.assertEqual(self._gaps(rules), {("disagree", "orders lacks IDs from bank, payments"): {str(lost[2])}})
        self.assertEqual(self.report["states"]["skipped"], 2)
        rules["explained"][1]["max"] = 9
        self.assertIn(("more_than_explained", "^payments$ lacks IDs from ^orders$"), self._gaps(rules))
        self.assertIn(("disagree", "bank, payments lacks IDs from orders"), self._gaps(rules))
        for bad in (
            {"explained": [{"ids": ["1"]}]}, {"explained": [{"in": "orders", "reason": "all fine"}]}, {"ignore": {"orders": ""}},
            {"must_exist": [{"every": "orders"}]}, {"must_exits": []}, {"ignore": {"(": "typo"}},
        ):
            with self.assertRaises(ValueError):
                id_links.check_rules(bad)

    def test_ignore_is_counted(self) -> None:
        self._shop()
        self.assertEqual(self._gaps({"ignore": {"^orders:": "test shop"}}), {})
        self.assertTrue(any("ignored because of your rules" in line for line in self.report["blind_spots"]))

    def test_parts_are_joined_and_versions_are_compared(self) -> None:
        ids = self._numbers(90)
        header = "Job,Site,Crew"
        for n, month in enumerate(("jan", "feb", "mar")):
            self._csv(f"jobs/{month}.csv", header, [f"{i},s,c" for i in ids[n * 30:n * 30 + 30]])
        self._csv("invoiced.csv", "job_no,sent", [f"{i},y" for i in ids])
        self.assertEqual(self._gaps(), {})
        self.assertEqual(self.report["id_families"][0]["datasets"], {"invoiced": 90, "jobs": 90})
        self._csv("jobs/apr-old.csv", header, [f"{i},s,c" for i in ids[1:30]])
        self.assertIn({str(ids[0])}, list(self._gaps().values()))

    def test_one_folder_per_branch_is_one_dataset(self) -> None:
        ids = self._numbers(60)
        for n, branch in enumerate(("north", "south")):
            self._csv(f"{branch}/repairs.csv", "Repair,Bike", [f"{i},b" for i in ids[n * 30:n * 30 + 30]])
        self._csv("warranty.csv", "claim_for", [str(i) for i in [*ids, 123456789]])
        self.assertEqual(self._gaps(), {("disagree", "repairs lacks IDs from warranty"): {"123456789"}})

    def test_files_that_cannot_be_used_are_named(self) -> None:
        self._shop()
        self._write("orders/page-8.json", "")
        self._write("orders/page-9.json", "<!doctype html><title>Sign in</title>")
        self._write("hours/2031.json", {"rows": []})
        self._write("scans/a.pdf", "x")
        self._write("storage-state.json", {"cookies": [{"value": "secret"}]})
        gaps = self._gaps()
        self.assertIn(("unreadable", "orders"), gaps)
        self.assertIn(("empty", "hours"), gaps)
        blind = " ".join(self.report["blind_spots"])
        self.assertIn("1 .pdf", blind)
        self.assertIn("storage-state.json", blind)
        self.assertNotIn("secret", json.dumps(self.report))
        self.assertEqual(set(next(i for i in self.report["open"] if i["status"] == "unreadable")["files"]), {"orders/page-8.json", "orders/page-9.json"})

    def test_reports_rules_and_requests_are_not_data(self) -> None:
        lost, _unpaid = self._shop()
        before = self._gaps()
        self._write("last-report.json", self.report)
        rules = self._write("my-rules.json", {"explained": [{"ids": [str(lost[0])], "reason": "voucher"}]})
        self.assertEqual(self._gaps(), before)
        with_rules = {i["name"]: i.get("ids") for i in coverage.build_coverage([self.dir], rules=rules)["open"]}
        self.assertEqual(set(with_rules["orders lacks IDs from bank, payments"]), set(map(str, lost[1:])))
        for n in lost:
            self._write(f"lookups/{n}.json", {"request": {"params": {"order": n}}, "response": {"error": "not found"}})
        self.assertEqual(self._gaps(), before)

    def test_ids_changed_by_spreadsheets(self) -> None:
        ids = self._numbers(25)
        self._csv("a.csv", "Case number", [f'"=""{n}"""' for n in ids])
        self._csv("b.csv", "case_id", [f"{n}.0" for n in ids])
        self._write("c.csv", "\n".join(f"01/02/2031,{n},open" for n in ids))
        self.assertEqual(self._gaps(), {})
        self.assertEqual(self.report["id_families"][0]["datasets"], {"a": 25, "b": 25, "c": 25})

    def test_amounts_dates_phones_and_secrets_are_not_ids(self) -> None:
        values = self._numbers(40)
        for name in ("one", "two"):
            rows = values if name == "one" else values[2:]
            self._write(f"{name}.json", [
                {"amount": n, "phone": str(n), "session_id": f"s{n}", "card_number": str(n), "day": f"2031-01-{i % 28 + 1:02}", "when": 20310101 + i % 28}
                for i, n in enumerate(rows)
            ])
        self.assertEqual(self._gaps(), {})
        self.assertEqual(self.report["id_families"], [])
        self.assertTrue(any("must_exist rule can compare them" in line for line in self.report["blind_spots"]))

    def test_captured_calls_are_compared_with_an_export(self) -> None:
        ids = self._numbers(30)
        body = {"tickets": [{"number": n} for n in ids[1:]]}
        self._write("capture/capture.json", {"url": "https://desk.test/a", "requests": [{
            "url": "https://desk.test/api/tickets", "method": "GET", "statusCode": 200, "mimeType": "application/json",
            "resourceType": "XHR", "responseBody": json.dumps(body),
        }]})
        self._write("capture/other.json", {"tickets": [{"number": n} for n in ids]})
        self._csv("export.csv", "Ticket", [str(n) for n in ids])
        self.assertEqual(self._gaps(), {("disagree", "/api/tickets lacks IDs from export"): {str(ids[0])}})

    def test_a_list_that_names_its_own_rows_does_not_hide_missing_ones(self) -> None:
        """Every employee names a manager from the same list. The payroll has everyone; two managers' own rows are gone."""
        staff = self._numbers(80)
        rows = [{"employee_id": n, "manager_id": staff[i % 8]} for i, n in enumerate(staff)]
        self._write("employees.json", rows[2:])
        self._csv("payroll.csv", "Employee,Pay", [f"{n},{n % 97}" for n in staff])
        self.assertEqual(self._gaps(), {("disagree", "employees lacks IDs from employees:[].manager_id, payroll"): set(map(str, staff[:2]))})

        (self.dir / "payroll.csv").unlink()
        self.assertEqual(self._gaps(), {("disagree", "employees lacks IDs from employees:[].manager_id"): set(map(str, staff[:2]))})

    def test_removed_rows_show_what_the_comparison_can_notice(self) -> None:
        parcels = self._numbers(100)
        self._csv("parcels.csv", "Parcel,Van", [f"{n},{n % 7}" for n in parcels])
        self._csv("invoiced.csv", "parcel_no,cents", [f"{n},{n % 991}" for n in parcels[:70]])  # In the same order.
        report = coverage.build_coverage([self.dir])
        noticed = {check["dataset"]: (check["noticed"], check["checked_by"]) for check in report["checks"]}
        self.assertEqual(noticed["invoiced"], ({"at random": "5 of 5", "from the end": "14 of 14"}, "IDs in other data"))
        self.assertEqual(noticed["parcels"][0]["from the end"], "0 of 20", "nothing has the last 30 parcels")
        self.assertIsNone(noticed["parcels"][1])
        self.assertEqual([item["name"] for item in report["not_checked"]], ["parcels"])
        self.assertEqual(report["checks"], coverage.build_coverage([self.dir])["checks"], "the same draw every time")

    def test_an_author_does_not_vouch_for_a_comment(self) -> None:
        people = self._numbers(30, 10**5, 10**6)
        self._csv("people.csv", "person_id", [str(n) for n in people])
        self._write("comments.json", [{"comment_id": c, "person_id": people[i % 30]} for i, c in enumerate(self._numbers(120))])
        self._csv("temperatures.csv", "Room,Degrees", [f"room {n % 4},{n % 9}" for n in range(50)])
        report = coverage.build_coverage([self.dir])
        self.assertEqual([item["name"] for item in report["not_checked"]], ["comments", "temperatures"])
        self.assertIn("50 rows", report["not_checked"][1]["why"])
        rules = {"ignore": {"^temperatures:": "a sensor log"}}
        self.assertEqual([item["name"] for item in coverage.build_coverage([self.dir], rules=rules)["not_checked"]], ["comments"])
        rules["ignore"]["^people:"] = "left out on purpose"
        (self.dir / "people.csv").unlink()
        self.assertEqual({item["status"] for item in coverage.build_coverage([self.dir], rules=rules, previous=report)["items"]}, {"not_checked"})

    def test_one_file_per_record_is_known_by_its_file_name(self) -> None:
        """A download loop that stopped halfway: the files say nothing about which prescriptions they are."""
        scripts = self._numbers(40)
        self._csv("prescriptions.csv", "Prescription no", [str(n) for n in scripts])
        for n in scripts[:30]:
            self._write(f"labels/label-{n}.json", {"dose": "2 a day", "lines": [{"text": "with water"}, {"text": "after food"}]})
        self.assertEqual(self._gaps(), {("disagree", "labels lacks IDs from prescriptions"): set(map(str, scripts[30:]))})
        check = next(check for check in self.report["checks"] if check["dataset"] == "labels")
        self.assertEqual((check["rows"], check["noticed"]["from the end"]), (30, "6 of 6"))

    def test_two_ids_in_a_file_name_stay_two_kinds_of_id(self) -> None:
        shops, orders = self._numbers(24), [str(uuid.UUID(int=self.random.getrandbits(128))) for _ in range(48)]
        self._csv("shops.csv", "shop_id", [str(n) for n in shops])
        self._csv("orders.csv", "order_id", orders)
        for n, order in enumerate(orders[:40]):
            self._write(f"receipts/{shops[n % 24]}_2026-03-01_{order}.json", {"text": "thank you"})
        self.assertEqual(self._gaps(), {("disagree", "receipts lacks IDs from orders"): set(orders[40:])})
        self.assertEqual(sorted(family["ids"] for family in self.report["id_families"]), [24, 48])

    def test_rows_are_counted_in_the_main_list_only(self) -> None:
        songs = self._numbers(50)
        for page in range(5):
            rows = [{"song_id": n} for n in songs[page * 10:page * 10 + 10]]
            self._write(f"songs/page-{page}.json", {"data": {"genres": [{"id": n} for n in range(6)], "songs": rows + [{"song_id": songs[0]}]}})
        report = coverage.build_coverage([self.dir])
        self.assertEqual(report["seen"]["datasets:songs"]["rows"], 50, "one song is on every page")
        self.assertEqual(set(report["seen"]["datasets:songs"]["fields"]), {"data.songs[].song_id"})

    def test_command_and_mcp_tool_show_counts_only(self) -> None:
        lost, unpaid = self._shop()
        rules = {"explained": [{"in": "orders", "not_in": "bank", "max": 10, "reason": "cancelled"}]}
        out = self.dir.parent / "report.json"
        screen = io.StringIO()
        with contextlib.redirect_stdout(screen):
            code = cdp_toolkit.main(["coverage", str(self.dir), "--rules", str(self._write("rules.json", rules)), "--out", str(out)])
        self.assertEqual(code, 1)
        answer = cdp_toolkit._mcp_call("coverage", {"paths": [str(self.dir)], "rules": rules}, None)
        for shown in (screen.getvalue(), json.dumps(answer)):
            self.assertIn("3 IDs are in bank, payments, but not in orders", shown)
            for n in [*lost, *unpaid]:
                self.assertNotIn(str(n), shown)
        self.assertEqual(json.loads(out.read_text())["open"][0]["ids"], sorted(map(str, lost)))
        self.assertEqual(out.stat().st_mode & 0o077, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
