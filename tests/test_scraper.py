import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import f1_docs_scraper as f1  # noqa: E402

PREFIX = "/system/files/decision-document/2026_test_grand_prix_-_"


def anchor(slug, title):
    return (f'<li><a href="{PREFIX}{slug}.pdf" target="_blank"><div class="title">'
            f'{title}</div><div>Published on <span>06.12.26 14:40</span> CET</div></a></li>')


def page(*docs):
    """Docs are (slug, title), newest first like the real page."""
    return "<ul>" + "\n".join(anchor(*d) for d in docs) + "</ul>"


OLD = ("entry_list", "Doc 1 - Entry List")
PENALTY = ("infringement_-_car_10", "Doc 5 - Infringement - Car 10 - Collision with Car 41")
LAPS = ("deleted", "Doc 4 - Infringement - Race Deleted Lap Times")
SUMMONS = ("summons_-_car_4", "Doc 3 - Summons - Car 4 - Alleged infringement")
TIMETABLE = ("timetable", "Doc 6 - Timetable")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.pushes = []
        self.push_ok = True
        self.html = page(OLD)

        def push(title, message, click_url="", priority="high", tags=""):
            if self.push_ok:
                self.pushes.append({"title": title, "message": message,
                                    "priority": priority, "click": click_url})
            return self.push_ok

        def get(url, timeout=30):
            if url != f1.FIA_URL:
                return b"%PDF"
            if isinstance(self.html, Exception):
                raise self.html
            return self.html.encode()

        self.patch("STATE_FILE", self.dir / "notify_state.json")
        self.patch("send_push", push)
        self.patch("http_get", get)
        self.patch("GEMINI_API_KEY", "")
        self.patch("GEMINI_MIN_GAP", 0)
        self.patch("FAVOURITES", set())
        self.patch("log", lambda msg: None)

    def patch(self, name, value):
        p = mock.patch.object(f1, name, value)
        p.start()
        self.addCleanup(p.stop)

    def seed(self):
        f1.check_once(notify_only=True)
        self.assertEqual(self.pushes, [])

    def check(self, *docs):
        self.html = page(*docs, OLD)
        return f1.check_once(notify_only=True)


class ParsingTest(unittest.TestCase):
    def test_document_fields(self):
        doc, = f1.parse_documents(page(PENALTY))
        self.assertEqual(doc["title"], PENALTY[1])
        self.assertEqual(doc["published"], "06.12.26 14:40 CET")
        self.assertEqual(f1.event_folder_for(doc["filename"]), "2026 Test Grand Prix")

    def test_keyword_categories(self):
        for title, expected in {
            "Doc 5 - Infringement - Car 10 - Collision": "penalty",
            "Doc 58 - Decision - Car 04": "penalty",
            "Doc 51 - Decision - Car 6 - Alleged leaving the track": "no_action",
            "Doc 4 - Infringement - Race Deleted Lap Times": "lap_deleted",
            "Doc 3 - Summons - Car 4 - Alleged infringement": "summons",
            "Doc 6 - Final Race Classification": "routine",
        }.items():
            self.assertEqual(
                f1.keyword_category({"title": title, "filename": "x.pdf"}), expected, title)

    def test_title_cars_ignores_the_other_car(self):
        self.assertEqual(f1.title_cars(PENALTY[1]), [10])
        self.assertEqual(f1.title_cars("Decision - Car 04"), [4])


class AlertTest(Base):
    def test_penalty_is_loud_and_minor_updates_are_one_quiet_push(self):
        self.seed()
        self.check(TIMETABLE, PENALTY, LAPS, SUMMONS)
        self.assertEqual([p["priority"] for p in self.pushes], ["high", "low"])
        self.assertIn("Car 10", self.pushes[0]["title"])
        self.assertTrue(self.pushes[0]["click"].endswith("car_10.pdf"))
        self.assertIn("2 minor", self.pushes[1]["title"])
        self.assertNotIn("Timetable", self.pushes[1]["message"])
        self.check(TIMETABLE, PENALTY, LAPS, SUMMONS)
        self.assertEqual(len(self.pushes), 2)

    def test_failed_push_is_retried_until_delivered(self):
        self.seed()
        self.push_ok = False
        self.assertEqual(self.check(PENALTY, LAPS), (True, False))
        self.push_ok = True
        self.assertEqual(self.check(PENALTY, LAPS), (True, True))
        self.assertEqual(len(self.pushes), 2)
        self.check(PENALTY, LAPS)
        self.assertEqual(len(self.pushes), 2)

    def test_pending_push_is_retried_while_fia_is_down(self):
        self.seed()
        self.push_ok = False
        self.check(PENALTY)
        self.push_ok = True
        self.html = OSError("down")
        self.assertEqual(f1.check_once(notify_only=True), (False, True))
        self.assertEqual(len(self.pushes), 1)

    def test_favourites_keep_high_priority(self):
        f1.FAVOURITES.add(4)
        self.assertEqual(f1.push_priority([4]), "high")
        self.assertEqual(f1.push_priority([10]), "default")
        self.assertEqual(f1.push_priority([]), "high")

    def test_long_digest_is_split_below_ntfy_limit(self):
        now = datetime.now(timezone.utc).isoformat()
        state = {f"/x/{i}.pdf": {"title": "t", "published": "", "seen_at": now,
                                 "level": "low", "pending": True, "summary": "é" * 200}
                 for i in range(30)}
        self.assertTrue(f1.flush_pending(state))
        self.assertGreater(len(self.pushes), 1)
        self.assertTrue(all(len(p["message"].encode()) <= 4096 for p in self.pushes))
        self.assertEqual(sum(p["message"].count("•") for p in self.pushes), 30)

    def test_existing_state_format_still_loads(self):
        f1.STATE_FILE.write_text((ROOT / "notify_state.json").read_text())
        self.check(PENALTY)
        self.assertEqual(len(self.pushes), 1)

    def test_laptop_mode_saves_pdf(self):
        self.patch("DOWNLOAD_DIR", self.dir / "docs")
        f1.check_once()
        self.assertTrue(list((self.dir / "docs").rglob("*entry_list.pdf")))


def gemini_payload(finish="STOP", **fields):
    data = {"category": "penalty", "summary": "Fined.", "cars": [10], "penalty_points": 2}
    data.update(fields)
    return {"candidates": [{"finishReason": finish,
                            "content": {"parts": [{"text": json.dumps(data)}]}}]}


class GeminiTest(Base):
    def setUp(self):
        super().setUp()
        self.patch("GEMINI_API_KEY", "test-key")
        self.patch("GEMINI_RETRY_DELAY", 0)
        self.patch("GEMINI_MODEL_CANDIDATES", ["a", "b"])
        self.patch("_gemini_model_ok", None)

    def answers(self, *items):
        def reply(item):
            if isinstance(item, int):
                return urllib.error.HTTPError("u", item, "x", {}, None)
            return io.BytesIO(json.dumps(item).encode())
        p = mock.patch.object(f1.urllib.request, "urlopen",
                              side_effect=[reply(i) for i in items])
        self.addCleanup(p.stop)
        return p.start()

    def test_retries_overload_then_succeeds(self):
        calls = self.answers(503, gemini_payload())
        self.assertEqual(f1.gemini_assess(b"", "t")["penalty_points"], 2)
        self.assertNotIn("test-key", calls.call_args[0][0].full_url)

    def test_rejected_model_moves_to_next_and_is_remembered(self):
        calls = self.answers(404, gemini_payload(), gemini_payload())
        f1.gemini_assess(b"", "t")
        f1.gemini_assess(b"", "t")
        self.assertEqual(["/a:" in c[0][0].full_url for c in calls.call_args_list],
                         [True, False, False])

    def test_truncated_answer_is_rejected(self):
        with self.assertRaises(ValueError):
            f1.parse_gemini(gemini_payload(finish="MAX_TOKENS"))

    def test_malformed_answer_is_rejected(self):
        for bad in ({}, {"candidates": []}, gemini_payload(category="other")):
            with self.assertRaises(ValueError):
                f1.parse_gemini(bad)

    def test_all_failures_fall_back_to_keywords(self):
        self.seed()
        self.answers(503, 503, 503, 503)
        self.check(PENALTY)
        self.assertEqual(self.pushes[0]["priority"], "high")

    def test_model_cannot_drop_a_keyword_match(self):
        self.seed()
        self.answers(gemini_payload(category="routine", summary="", cars=[]))
        self.check(PENALTY)
        self.assertEqual([p["priority"] for p in self.pushes], ["low"])

    def test_model_can_promote_a_routine_title(self):
        self.seed()
        self.answers(gemini_payload(summary="Car 10 fined."))
        self.check(TIMETABLE)
        self.assertIn("Car 10 fined.", self.pushes[0]["message"])

    def test_gives_up_for_the_check_after_repeated_failures(self):
        self.seed()
        self.patch("GEMINI_MAX_FAILURES", 1)
        calls = self.answers(429, 429)
        self.check(PENALTY, LAPS, SUMMONS)
        self.assertEqual(calls.call_count, 2)
        self.assertEqual(len(self.pushes), 2)


class LoopTest(Base):
    NOW = datetime(2026, 12, 6, 14, tzinfo=timezone.utc)  # a Sunday

    def state(self, days_ago):
        return {"x": {"seen_at": (self.NOW - timedelta(days=days_ago)).isoformat()}}

    def test_race_weekend_detection(self):
        self.assertTrue(f1.is_race_weekend(self.state(1), self.NOW))
        self.assertTrue(f1.is_race_weekend(self.state(10), self.NOW))
        self.assertFalse(f1.is_race_weekend(self.state(40), self.NOW))
        tuesday = self.NOW + timedelta(days=2)
        self.assertFalse(f1.is_race_weekend(self.state(8), tuesday))
        self.assertFalse(f1.is_race_weekend({}, self.NOW))

    def test_outage_warns_once_then_reports_recovery(self):
        def at(minutes, ok=False):
            return f1.track_health(ok, self.NOW + timedelta(minutes=minutes))
        at(0), at(10)
        self.assertEqual(len(self.pushes), 0)
        at(25), at(400)
        self.assertEqual(len(self.pushes), 1)
        at(500, ok=True), at(501, ok=True)
        self.assertEqual([p["title"] for p in self.pushes],
                         ["F1 notifier can't read the FIA page", "F1 notifier recovered"])

    def test_undelivered_outage_warning_is_retried(self):
        f1.track_health(False, self.NOW)
        self.push_ok = False
        self.assertFalse(f1.track_health(False, self.NOW + timedelta(hours=1)))
        self.push_ok = True
        self.assertTrue(f1.track_health(False, self.NOW + timedelta(hours=2)))
        self.assertEqual(len(self.pushes), 1)

    def test_loop_retries_failed_save_then_saves_only_on_change(self):
        clock = [0.0]
        hooks = []
        self.patch("run_state_hook", lambda: hooks.append(clock[0]) or len(hooks) > 1)
        out = self.dir / "out"
        with mock.patch.object(f1.time, "monotonic", lambda: clock[0]), \
             mock.patch.object(f1.time, "sleep",
                               lambda s: clock.__setitem__(0, clock[0] + s)), \
             mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}):
            self.assertEqual(f1.notify_loop(10), 0)
        self.assertGreater(clock[0], 400)
        self.assertLess(clock[0], 600)
        self.assertEqual(hooks, [0.0, f1.POLL_INTERVAL])
        self.assertEqual(out.read_text(), "active=true\n")

    def test_exit_code_reports_undelivered_alerts(self):
        self.seed()
        self.push_ok = False
        self.html = page(PENALTY, OLD)
        self.assertEqual(f1.notify_loop(0), 1)

    def test_single_check_never_starts_another_run(self):
        out = self.dir / "out"
        with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(out)}):
            f1.notify_loop(0)
        self.assertEqual(out.read_text(), "active=false\n")


class ReportTest(unittest.TestCase):
    def test_counts_old_and_new_entries_once(self):
        def entry(title, **kw):
            return {"title": title, "important": True, **kw}
        state = {
            PREFIX + "infringement_a.pdf": entry(
                "Infringement - Car 43 - Yellow flags",
                summary="Driver Franco Colapinto (Car 43) received a 10-second time "
                        "penalty and one penalty point for not slowing."),
            PREFIX + "infringement_b.pdf": entry(
                "Infringement - Car 43 - Collision", category="penalty", cars=[43],
                penalty_points=2, summary="Car 43 (Franco Colapinto) got a drive-through."),
            PREFIX + "decision_c.pdf": entry(
                "Decision - Car 43 - Alleged X", summary="No further action was taken."),
            PREFIX + "final_race_classification.pdf": entry(
                "Final Race Classification", category="repeat_listing", cars=[43],
                summary="Car 43 (Franco Colapinto) was penalized."),
        }
        report = f1.season_report(state)
        self.assertIn("| Franco Colapinto (43) | 2 | 3 |", report)
        self.assertNotIn("minimum", report)

    def test_empty(self):
        self.assertIn("No penalties", f1.season_report({}))


class CommitScriptTest(unittest.TestCase):
    """Runs the real script against a throwaway remote."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.git(self.dir, "init", "-q", "--bare", "-b", "main", "remote.git")
        self.clones = [self.clone("a")]
        self.commit(self.clones[0], "notify_state.json", "{}")
        self.clones.append(self.clone("b"))

    def git(self, cwd, *args, **env):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                              text=True, env={**os.environ, **env}).stdout.strip()

    def clone(self, name):
        self.git(self.dir, "clone", "-q", "remote.git", name)
        path = self.dir / name
        for k, v in (("user.name", "t"), ("user.email", "t@example.com"),
                     ("commit.gpgsign", "false")):
            self.git(path, "config", k, v)
        self.git(path, "checkout", "-q", "-B", "main")
        return path

    def commit(self, path, name, text, **env):
        (path / name).write_text(text)
        self.git(path, "add", name)
        self.git(path, "commit", "-qm", name, **env)
        self.git(path, "push", "-q", "origin", "main")

    def run_script(self, path):
        (path / ".github").mkdir(exist_ok=True)
        subprocess.run([str(ROOT / ".github/scripts/commit_state.sh")], cwd=path,
                       check=True, capture_output=True,
                       env={**os.environ, "GITHUB_REF_NAME": "main"})

    def remote(self, *args):
        return self.git(self.dir / "remote.git", *args)

    def test_no_change_makes_no_commit(self):
        self.run_script(self.clones[0])
        self.assertEqual(self.remote("rev-list", "--count", "main"), "1")

    def test_pushes_state_on_top_of_someone_elses_commit(self):
        a, b = self.clones
        self.commit(b, "README.md", "hi")
        (a / "notify_state.json").write_text('{"x": 1}')
        (a / "notify_state_health.json").write_text("{}")
        self.run_script(a)
        self.assertEqual(self.remote("show", "main:notify_state.json"), '{"x": 1}')
        self.assertEqual(self.remote("show", "main:README.md"), "hi")
        (a / "notify_state_health.json").unlink()
        self.run_script(a)
        self.assertNotIn("health", self.remote("ls-tree", "--name-only", "main"))

    def test_keepalive_after_a_quiet_month(self):
        a = self.clones[0]
        old = (datetime.now(timezone.utc) - timedelta(days=31)).isoformat()
        self.commit(a, "README.md", "x", GIT_COMMITTER_DATE=old, GIT_AUTHOR_DATE=old)
        self.run_script(a)
        self.assertIn("keepalive", self.remote("ls-tree", "-r", "--name-only", "main"))
        self.run_script(a)
        self.assertEqual(self.remote("rev-list", "--count", "main"), "3")


if __name__ == "__main__":
    unittest.main()
