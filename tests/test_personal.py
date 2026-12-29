"""The personal report's live check, screening questions, tracker matching and copied row. No network;
all companies and applications here are made up."""

import io
import json
import os
import tempfile
import unittest
import urllib.error
from datetime import date
from pathlib import Path
from unittest import mock

from jobscout import cards, personal, scoring, sources, tracker

CSV = '''Fill in every role you apply to,,,,,,
,,,,,,
Company,Role Title,Source (LinkedIn/etc),Date Applied,Status,Salary Range,Location / Remote,Notes,,
Acme (LOL),"Director, Data",LinkedIn,7/17/26,Rejected,200-250,NY City,,,
Acme Internal,Lead Analyst,Internal,2026-08-02,Applied,,Remote,"two
lines",,
Block Party (Rocket App),Staff Analyst,LinkedIn,soon,,,,,,
,,,,,,,,,
'''


def http_error(code, body=b""):
    return urllib.error.HTTPError("https://example.invalid", code, "x", {}, io.BytesIO(body))


class LiveCheck(unittest.TestCase):
    def status(self, ats, answer, slug="acme", **kw):
        how = {"side_effect": answer} if isinstance(answer, Exception) else {"return_value": answer}
        with mock.patch.object(sources, "http_json", **how):
            status = sources.fetch_job(ats, slug, "1", **kw)["status"]
        if isinstance(answer, urllib.error.HTTPError):
            answer.close()
        return status

    def test_closed_only_when_clearly_not_found(self):
        for ats in ("greenhouse", "lever", "smartrecruiters"):
            self.assertEqual(self.status(ats, None), "closed", ats)  # http_json returns None for 404/410
        self.assertEqual(self.status("workday", None, slug="acme/Site", host="h"), "closed")
        self.assertEqual(self.status("smartrecruiters", {"active": False}), "closed")
        self.assertEqual(self.status("smartrecruiters", {"active": True}), "open")

    def test_trouble_is_never_closed(self):
        for ats, slug in (("greenhouse", "acme"), ("lever", "acme"), ("smartrecruiters", "acme"),
                          ("ashby", "acme"), ("workday", "acme/Site")):
            for trouble in (TimeoutError(), http_error(429), http_error(500), http_error(403), ValueError("not JSON")):
                self.assertEqual(self.status(ats, trouble, slug=slug, host="h"), "unknown", (ats, trouble))

    def test_workday_permission_denied_is_only_a_maybe(self):
        denied = http_error(403, b'{"errorCode":"S22","message":"permission denied"}')
        self.assertEqual(self.status("workday", denied, slug="acme/Site", host="h"), "maybe_closed")

    def test_ashby_looks_in_the_whole_board(self):
        self.assertEqual(self.status("ashby", {"jobs": [{"id": "1"}]}), "open")
        self.assertEqual(self.status("ashby", {"jobs": [{"id": "2"}]}), "closed")
        self.assertEqual(self.status("ashby", None), "unknown")  # the board itself is missing


class Greenhouse(unittest.TestCase):
    def question(self, label, required=True, name="question_1", kind="input_text", values=()):
        return {"label": label, "required": required,
                "fields": [{"name": name, "type": kind, "values": [{"label": v} for v in values]}]}

    def test_screening_questions(self):
        found = sources.screening_questions({"questions": [
            self.question("First Name", name="first_name"), self.question("LinkedIn Profile"),
            self.question("How did you hear about this job?"), self.question("I consent to text messages"),
            self.question("Optional thing", required=False),
            self.question("Will you require visa sponsorship?", values=["Yes", "No"]),
            self.question("Years of SQL?", values=["0-2", "3-5", "6+"]),
            self.question("Why us?", kind="textarea"),
        ]})
        self.assertEqual(found, [{"label": "Will you require visa sponsorship?", "answer": ""},
                                 {"label": "Years of SQL?", "answer": "0-2 / 3-5 / 6+"},
                                 {"label": "Why us?", "answer": "written answer"}])

    def pay(self, *ranges, where=""):
        rows = [dict(zip(("title", "min_cents", "max_cents", "currency_type"), r)) for r in ranges]
        return sources.greenhouse_pay({"pay_input_ranges": rows}, [where])

    def test_pay_ranges(self):
        self.assertEqual(self.pay(("Annual Salary:", 20000000, 25000000, "USD")), (200_000, 250_000, False))
        self.assertEqual(self.pay(("Hourly pay", 4500, 6000, "USD")), (93_600, 124_800, False))
        self.assertEqual(self.pay(("Pay", 4500, 6000, "USD")), (None, None, False))
        self.assertEqual(self.pay(("Annual Salary", 20000000, 25000000, "CAD")), (None, None, False))
        zones = ("New York", 20000000, 25000000, "USD"), ("Colorado", 17000000, 21000000, "USD")
        self.assertEqual(self.pay(*zones, where="Denver, CO"), (170_000, 210_000, False))


class TrackerFile(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def load(self, text=CSV):
        (self.folder / "export.csv").write_text(text, encoding="utf-8")
        return tracker.load(self.folder)

    def test_past_applications_newest_first(self):
        past = self.load().past("Acme, Inc.")
        self.assertEqual([(a["role"], a["status"], a["day"]) for a in past],
                         [("Lead Analyst", "Applied", date(2026, 8, 2)), ("Director, Data", "Rejected", date(2026, 7, 17))])

    def test_company_matching(self):
        for a, b, same in [("SampleWorks", "Sample Works", True), ("Block Party (Rocket App)", "RocketApp", True),
                           ("Acme", "Acme Robotics", True), ("Acme", "Acmeson", False),
                           ("Big Bank", "Big Bakery", False), ("AB", "AB Foods", False)]:
            self.assertEqual(tracker.same_company(a, b), same, (a, b))

    def test_newest_usable_csv_wins(self):
        self.load()
        other = self.folder / "other.csv"
        other.write_text("a,b\n1,2\n", encoding="utf-8")
        os.utime(other, (4e9, 4e9))
        self.assertEqual(tracker.load(self.folder).path.name, "export.csv")

    def test_no_csv(self):
        t = tracker.load(self.folder)
        self.assertEqual((t.past("Acme"), t.columns), ([], tracker.DEFAULT_COLUMNS))
        self.assertIn("No tracker CSV", t.note)

    JOB = {"company": "Acme", "title": "Director,\tData", "salary_min": 209_600, "salary_max": 250_000,
           "location": "London; New York, NY", "local_place": "New York, NY", "loc_label": "NYC/NJ · Hybrid"}

    def test_row_for_the_default_columns(self):
        self.assertEqual(tracker.Tracker().row(self.JOB),
                         ["Acme", "Director, Data", "JobScout", tracker.TODAY, "Applied", "", "", "210-250",
                          "NY City", "", "", "", ""])

    def test_row_follows_the_exports_columns(self):
        self.assertEqual(self.load().row(self.JOB), ["Acme", "Director, Data", "JobScout", tracker.TODAY, "Applied",
                                                     "210-250", "NY City", ""])

    def test_row_cells(self):
        job = self.JOB | {"title": "=HYPERLINK(1)", "salary_min": None, "salary_max": None, "loc_label": "Remote (US)"}
        row = tracker.Tracker().row(job)
        self.assertEqual((row[1], row[7], row[8]), ("'=HYPERLINK(1)", "", "Remote"))
        self.assertEqual(tracker.location_cell(self.JOB | {"local_place": "Jersey City, NJ"}), "Jersey City")

    def test_page_pieces_are_escaped(self):
        t = tracker.Tracker(applications=[{"company": "Acme", "role": "<b>x</b>", "date": "", "status": "", "day": None}])
        self.assertIn("&lt;b&gt;", cards.past_html({"company": "Acme"}, t))
        self.assertNotIn('"Acme"', cards.track_button(self.JOB, t))

    def test_both_pages_show_everything(self):
        t = self.load()
        job = self.JOB | {"key": "k", "ats": "greenhouse", "level": "", "posted": "2026-12-01", "url": "https://x.invalid",
                          "apply_url": None, "salary_varies": False, "live_status": "maybe_closed", "description": "JD",
                          "questions": [{"label": "Visa?", "answer": ""}]}
        shut = job | {"title": "Gone Job", "live_status": "closed"}
        stats = {"companies": 1, "scanned": 1, "matched": 1, "data_generated": "2026-12-29T10:00:00+00:00"}

        def fake_scores(jobs, cfg, on_batch):
            for j in jobs:
                j.update(score=90, reason="Fits", flags=[])
            on_batch(jobs)
        with mock.patch.object(personal, "OUT", self.folder), mock.patch.object(scoring, "score_jobs", fake_scores), \
                mock.patch("builtins.print"):
            personal.write_html(self.folder / "plain.html", [job], [shut], [], stats, t)
            scored = personal.score_report([job], [shut], {}, "2026-12-29", stats["data_generated"], t)
        for page in (self.folder / "plain.html", scored):
            text = page.read_text(encoding="utf-8")
            for piece in ("Copy tracker row", "You applied here once", "Acme Internal (similar name)", "Lead Analyst", "Visa?", "May be closed",
                          "Gone Job", "export.csv"):
                self.assertIn(piece, text, page.name)

    def test_past_applications_stay_out_of_the_scoring_prompt(self):
        sent = {}

        def fake_run(cmd, input, **kw):
            sent["prompt"] = input
            return mock.Mock(returncode=0, stdout=json.dumps({"structured_output": {"scores": []}}))
        record = {"id": "j0", "company": "Acme", "title": "T", "location": "", "salary_text": "", "posted": "",
                  "description": "JD", "extra_html": cards.past_html({"company": "Acme"}, self.load())}
        self.assertIn("Lead Analyst", record["extra_html"])
        with mock.patch.object(scoring, "_claude_exe", lambda: "claude"), mock.patch("subprocess.run", fake_run):
            scoring.score_batch([record], "profile", "rubric")
        self.assertNotIn("Lead Analyst", sent["prompt"])

    def test_private_folder_is_git_ignored(self):
        ignored = (Path(__file__).parent.parent / ".gitignore").read_text(encoding="utf-8").split()
        self.assertLessEqual({"private/", "output/"}, set(ignored))


if __name__ == "__main__":
    unittest.main()
