"""Failed boards, carry-forward and the publish guard, with fake boards and no network."""

import contextlib
import io
import json
import tempfile
import unittest
import urllib.error
from datetime import date, timedelta
from pathlib import Path
from unittest import mock

from jobscout import core, publish, sources

TODAY = date.today()


def day(ago):
    return (TODAY - timedelta(days=ago)).isoformat()


def company(name, ats="greenhouse"):
    c = {"ats": ats, "slug": name, "name": name}
    if ats == "workday":
        c.update(slug=f"{name}/Site", host=f"{name}.wd1.myworkdayjobs.com")
    return c


class PublishCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out = Path(tmp.name)
        self.boards = {}  # slug -> list of (id, posted), or an Exception, or a function of ctx
        self.companies = []

        def adapter(c, ctx):
            board = self.boards[c["slug"]]
            if isinstance(board, Exception):
                raise board
            for job_id, posted in board(ctx) if callable(board) else board:
                yield sources._job(c, id=job_id, title=f"Job {job_id}", url=None, locations=["Austin, TX"],
                                   posted=posted, description=f"About {job_id}")
        for p in (mock.patch.dict(publish.ADAPTERS, {"greenhouse": adapter, "workday": adapter}),
                  mock.patch.object(publish, "STATE", self.out / "state" / "details.sqlite"),
                  mock.patch.object(publish, "load_registry", lambda: {"companies": self.companies})):
            p.start()
            self.addCleanup(p.stop)

    def run_publish(self, **kw):
        with contextlib.redirect_stdout(io.StringIO()):
            publish.publish(self.out, **kw)
        return self.index()

    def index(self):
        return json.loads((self.out / "data" / "jobs.json").read_text(encoding="utf-8"))

    def seen(self, index):
        f = index["fields"]
        return {r[f.index("id")]: r[f.index("seen")] for r in index["jobs"]}

    def backdate(self, days):
        """Pretend the last run happened `days` ago."""
        index = self.index()
        i = index["fields"].index("seen")
        for r in index["jobs"]:
            r[i] = day(days)
        (self.out / "data" / "jobs.json").write_text(json.dumps(index), encoding="utf-8")

    def healthy(self, n=10):
        for i in range(n):
            self.companies.append(company(f"ok{i}"))
            self.boards[f"ok{i}"] = [(f"ok{i}-1", day(0))]


class FailedBoards(PublishCase):
    def test_jobs_carry_forward_and_are_not_new_afterwards(self):
        self.healthy()
        self.companies.append(company("acme"))
        self.boards["acme"] = [("a1", day(3))]
        self.run_publish()
        self.backdate(2)

        self.boards["acme"] = TimeoutError("timed out")
        index = self.run_publish()
        self.assertEqual(self.seen(index)["a1"], day(2))
        self.assertEqual(index["failed_boards"], ["greenhouse:acme"])
        self.assertEqual((index["stats"]["boards_failed"], index["stats"]["jobs_carried"]), (1, 1))

        self.boards["acme"] = [("a1", day(3)), ("a2", day(0))]
        seen = self.seen(self.run_publish())
        self.assertEqual((seen["a1"], seen["a2"]), (day(2), day(0)))

    def test_carried_jobs_respect_the_age_limit(self):
        self.healthy()
        self.companies.append(company("acme"))
        self.boards["acme"] = [("old", day(10)), ("recent", day(3))]
        self.run_publish()
        self.boards["acme"] = TimeoutError()
        seen = self.seen(self.run_publish(max_age_days=5))
        self.assertIn("recent", seen)
        self.assertNotIn("old", seen)

    def test_empty_or_deleted_board_is_not_carried(self):
        self.healthy()
        self.companies.append(company("acme"))
        self.boards["acme"] = [("a1", day(3))]
        self.run_publish()
        self.boards["acme"] = []  # adapters yield nothing for a 404 board
        self.assertNotIn("a1", self.seen(self.run_publish()))

    def test_hosted_descriptions_are_carried(self):
        self.healthy()
        self.companies.append(company("big", "workday"))
        self.boards["big/Site"] = [("w1", day(1))]
        self.run_publish()
        self.boards["big/Site"] = core.Refused("no")
        self.run_publish()
        descs = json.loads((self.out / "data" / "desc" / "workday-big_Site.json").read_text(encoding="utf-8"))
        self.assertEqual(descs, {"w1": "About w1"})

    def test_partly_read_board_keeps_only_what_is_missing(self):
        self.healthy()
        self.companies.append(company("big", "workday"))
        self.boards["big/Site"] = [("w1", day(1)), ("w2", day(1)), ("closed", day(1))]
        self.run_publish()

        def partial(ctx):
            ctx["missing"] = {"w2"}  # listed, but its details couldn't be fetched
            return [("w1", day(1))]
        self.boards["big/Site"] = partial
        seen = self.seen(self.run_publish())
        self.assertLessEqual({"w1", "w2"}, set(seen))
        self.assertNotIn("closed", seen)

    def test_backlog_of_a_returning_board_is_not_new(self):
        self.healthy()
        self.run_publish()
        self.companies.append(company("back"))
        self.boards["back"] = [("b-old", day(6)), ("b-new", day(0))]
        seen = self.seen(self.run_publish())
        self.assertEqual((seen["b-old"], seen["b-new"]), (day(6), day(0)))


class Guard(PublishCase):
    def test_does_not_publish_when_many_boards_fail(self):
        self.healthy(10)
        before = self.run_publish()
        for i in range(3):
            self.boards[f"ok{i}"] = TimeoutError()
        with self.assertRaises(publish.TooManyFailures):
            self.run_publish()
        self.assertEqual(self.index(), before)
        self.assertEqual(self.run_publish(guard=False)["stats"]["boards_failed"], 3)

    def test_limits(self):
        self.assertEqual(publish.check_failures(25, 100, 0.20), 0.25)
        for failed, last_time in ((31, 0.20), (51, None)):
            with self.assertRaises(publish.TooManyFailures):
                publish.check_failures(failed, 100, last_time)

    def test_unreadable_previous_index_stops_the_run(self):
        self.healthy(1)
        with mock.patch.object(publish, "http_json", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            self.run_publish(prev_url="https://example.invalid/data/jobs.json")


class PacerRules(unittest.TestCase):
    def test_backs_off_then_gives_up(self):
        p = core.Pacer(gap=0.001, max_gap=0.004, pause=0, give_up=3)
        refused = urllib.error.HTTPError("https://example.invalid", 429, "Too Many Requests", {}, io.BytesIO())
        self.addCleanup(refused.close)
        with mock.patch("urllib.request.urlopen", side_effect=refused):
            with self.assertRaises(urllib.error.HTTPError):
                core.http_json("https://example.invalid", pacer=p)
            self.assertEqual((p.requests, p.closed, p.gap), (3, True, 0.004))
            with self.assertRaises(core.Refused):
                core.http_json("https://example.invalid", pacer=p)
        self.assertEqual(p.requests, 3)  # no more requests once it gave up

    def test_success_resets_the_streak(self):
        p = core.Pacer(gap=0, pause=0, give_up=2)
        p.refused(), p.ok(), p.refused()
        self.assertFalse(p.closed)


if __name__ == "__main__":
    unittest.main()
