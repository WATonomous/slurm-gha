"""demand without GitHub: the pure functions on recorded GitHub answers, the reading functions against the fake GitHub."""

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import github_client

from demand import (
    Demand,
    HistoryPage,
    Job,
    Run,
    RunList,
    WaitingJob,
    demand_from_jobs,
    epoch_seconds,
    finished_run_leaves,
    next_history_page,
    read_history_page,
    read_job,
    read_latest_jobs,
    read_listed_run_id,
    read_run,
    read_run_id_to_watch,
    read_runs,
    stop_watching_finished_runs,
    watch_new_runs,
    watch_runs_from_history_page,
)
from config import (
    NEWEST_RUNS_PAGE_SIZE,
    OUTAGE_REMINDER_INTERVAL_S,
    RERUN_WINDOW_S,
    UNREADABLE_ENTRY_FORGOTTEN_AFTER_S,
)
from github_client import GitHubClient, GitHubUnavailable
from test_github_client import FakeGitHub, Reply, answer_304_to

# Saved by gha-queue-wait whenever a run with a waiting job was missing from runs?status=queued:
# each GitHub answer about that run, cut to a few fields
RECORDED = sorted((Path(__file__).parent / "recorded").glob("*.json"))
REPO = "/repos/WATonomous/infra-config"
NOW = 1_800_000_000.0
NEWEST_RUNS = (
    f"{REPO}/actions/runs?per_page={NEWEST_RUNS_PAGE_SIZE}&exclude_pull_requests=true"
)
QUEUED_RUNS = (
    f"{REPO}/actions/runs?status=queued&exclude_pull_requests=true&per_page=100"
)
IN_PROGRESS_RUNS = (
    f"{REPO}/actions/runs?status=in_progress&exclude_pull_requests=true&per_page=100"
)


def jobs_path(run_id):
    return f"{REPO}/actions/runs/{run_id}/jobs?filter=latest&per_page=100"


def run_path(run_id):
    return f"{REPO}/actions/runs/{run_id}?exclude_pull_requests=true"


def recorded(path):
    """One capture: the run it is about, its answers, and its jobs with the fields the capture left out."""
    capture = json.loads(path.read_text())
    run = capture["direct_run"]["response"]
    jobs = capture["jobs"]["response"]["jobs"]
    for job in jobs:
        job.update(run_id=run["id"], workflow_name=run["name"])
    return run, capture, jobs


def runs_of(capture, *answers):
    return [
        run
        for answer in answers
        for run in capture[answer]["response"]["workflow_runs"]
    ]


def job(
    job_id,
    status,
    labels=("slurm-runner-small",),
    runner_name=None,
    run_attempt=1,
    created_at=NOW - 60,
):
    return {
        "id": job_id,
        "status": status,
        "labels": list(labels),
        "runner_name": runner_name,
        "workflow_name": "Provision",
        "name": f"job-{job_id}",
        "run_attempt": run_attempt,
        "created_at": iso(created_at),
    }


def run(run_id, status, run_attempt=1):
    return {"id": run_id, "status": status, "run_attempt": run_attempt}


def read_jobs(*entries):
    return [read_job(entry, "GET jobs") for entry in entries]


def without(entry, field):
    return {key: value for key, value in entry.items() if key != field}


def runs_to_watch(*entries):
    """The runs a page of the newest runs or of the run history would add, and its entries left out."""
    runs = read_runs(list(entries), "GET newest", read_run_id_to_watch)
    return runs.run_ids_to_watch, [str(error) for error in runs.left_out]


def iso(epoch_s):
    return datetime.fromtimestamp(epoch_s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def history_path(page):
    return f"{REPO}/actions/runs?per_page=100&page={page}&exclude_pull_requests=true"


def history_runs(first_run_id, count, oldest_created_at, statuses=None):
    """count runs, newest first, the last one created at oldest_created_at."""
    statuses = statuses or {}
    runs = []
    for run_id in range(first_run_id, first_run_id - count, -1):
        runs.append(run(run_id, statuses.get(run_id, "completed")))
        runs[-1]["created_at"] = iso(NOW - 3600)
    runs[-1]["created_at"] = oldest_created_at
    return runs


def runs_answer(*runs):
    return {"total_count": len(runs), "workflow_runs": list(runs)}


def jobs_answer(*jobs):
    return {"total_count": len(jobs), "jobs": list(jobs)}


class RecordedAnswersTest(unittest.TestCase):
    def test_the_captures_are_the_cases_the_status_lists_missed(self):
        self.assertEqual(len(RECORDED), 5)
        for path in RECORDED:
            with self.subTest(capture=path.name):
                run, capture, _ = recorded(path)
                listed = runs_of(
                    capture, "list_status_queued", "list_status_in_progress"
                )
                self.assertNotIn(run["id"], {listed_run["id"] for listed_run in listed})

    def test_each_missed_run_is_watched_from_the_newest_runs(self):
        for path in RECORDED:
            with self.subTest(capture=path.name):
                run, capture, _ = recorded(path)
                newest = capture["list_unfiltered"]["response"]["workflow_runs"]
                self.assertIn(run["id"], runs_to_watch(*newest)[0])

    def test_each_queued_job_waits_whatever_its_run_says(self):
        run_statuses = set()
        for path in RECORDED:
            with self.subTest(capture=path.name):
                run, _, jobs = recorded(path)
                run_statuses.add(run["status"])
                demand = demand_from_jobs({run["id"]: read_jobs(*jobs)})
                queued = [job["id"] for job in jobs if job["status"] == "queued"]
                self.assertTrue(queued)
                self.assertEqual([job.job_id for job in demand.waiting_jobs], queued)
        self.assertEqual(run_statuses, {"pending", "queued"})

    def test_the_pending_run_with_a_queued_job(self):
        path = next(path for path in RECORDED if "run43326533215" in path.name)
        run, _, jobs = recorded(path)
        self.assertEqual(run["status"], "pending")
        self.assertEqual(
            demand_from_jobs({run["id"]: read_jobs(*jobs)}).waiting_jobs,
            [
                WaitingJob(
                    job_id=131560293044,
                    size_label="slurm-runner-small",
                    created_at=epoch_seconds("2026-11-12T23:10:19Z"),
                )
            ],
        )

    def test_runner_names_come_from_jobs_of_every_status(self):
        path = next(path for path in RECORDED if "run43368862162" in path.name)
        run, _, jobs = recorded(path)
        names = demand_from_jobs({run["id"]: read_jobs(*jobs)}).runner_names_on_jobs
        expected = {job["runner_name"] for job in jobs if job["runner_name"]}
        self.assertEqual(names, expected)
        self.assertGreater(len(names), 50)


class PureFunctionsTest(unittest.TestCase):
    def test_completed_runs_on_a_page_of_runs_are_not_watched(self):
        newest = [run(1, "completed"), run(2, "queued"), run(3, "pending")]
        newest += [run(4, "in_progress"), run(5, "waiting")]
        self.assertEqual(runs_to_watch(*newest), ({2, 3, 4, 5}, []))
        self.assertEqual(runs_to_watch(), (set(), []))

    def test_a_null_entry_of_a_run_list_is_left_out_and_the_rest_read(self):
        self.assertEqual(
            runs_to_watch(run(1, "queued"), None),
            (
                {1},
                [
                    "GET newest: an entry of the 'workflow_runs' list is not an object: null"
                ],
            ),
        )

    def test_only_queued_jobs_wait(self):
        statuses = [
            "queued",
            "in_progress",
            "completed",
            "waiting",
            "requested",
            "pending",
        ]
        jobs = [job(index, status) for index, status in enumerate(statuses)]
        waiting = demand_from_jobs({1: read_jobs(*jobs)}).waiting_jobs
        self.assertEqual([waiting_job.job_id for waiting_job in waiting], [0])

    def test_a_job_waits_for_us_only_if_runs_on_is_exactly_one_size_label(self):
        rows = [
            ([], None),
            (["ubuntu-latest"], None),
            (["self-hosted", "slurm-runner-medium"], None),
            (["slurm-runner-medium", "gpu"], None),
            (["slurm-runner-medium"], "slurm-runner-medium"),
            (["Slurm-Runner-Medium"], "slurm-runner-medium"),
            (["slurm-runner-4cpu-2mempercpu"], "slurm-runner-4cpu-2mempercpu"),
        ]
        for labels, size_label in rows:
            with self.subTest(labels=labels):
                jobs = read_jobs(job(7, "queued", labels))
                waiting = demand_from_jobs({1: jobs}).waiting_jobs
                self.assertEqual(
                    [j.size_label for j in waiting], [size_label] if size_label else []
                )

    def test_a_waiting_job_says_when_github_created_it(self):
        jobs = read_jobs(job(7, "queued", ["slurm-runner-medium"], created_at=NOW - 90))
        waiting = demand_from_jobs({9: jobs}).waiting_jobs
        self.assertEqual(
            waiting,
            [WaitingJob(7, "slurm-runner-medium", NOW - 90)],
        )

    def test_runner_names_skip_jobs_without_a_runner(self):
        jobs = [
            job(1, "queued"),
            job(2, "in_progress", runner_name="slurm-a-1"),
            job(3, "completed", runner_name="slurm-b-2"),
            job(4, "completed", runner_name=""),  # skipped jobs report an empty name
        ]
        self.assertEqual(
            demand_from_jobs({1: read_jobs(*jobs)}).runner_names_on_jobs,
            {"slurm-a-1", "slurm-b-2"},
        )

    def test_no_runs_no_demand(self):
        self.assertEqual(demand_from_jobs({}), Demand([], set()))
        self.assertEqual(demand_from_jobs({1: []}), Demand([], set()))


class ReadJobTest(unittest.TestCase):
    """read_job requires each field only where the daemon uses it."""

    def assert_unreadable(self, entry, message):
        with self.assertRaises(GitHubUnavailable) as raised:
            read_job(entry, "GET jobs")
        self.assertEqual(
            str(raised.exception), f"GET jobs: {message}: {json.dumps(entry)}"
        )

    def test_a_job_reads_into_what_the_daemon_uses(self):
        self.assertEqual(
            read_job(job(7, "queued", ["slurm-runner-medium"]), "GET jobs"),
            Job("queued", None, 1, WaitingJob(7, "slurm-runner-medium", NOW - 60)),
        )
        self.assertEqual(
            read_job(job(8, "completed", runner_name="r1", run_attempt=2), "GET jobs"),
            Job("completed", "r1", 2, None),
        )

    def test_every_job_needs_a_status_and_a_runner_name(self):
        for status in ("queued", "in_progress", "completed"):
            with self.subTest(status=status):
                entry = job(7, status)
                self.assert_unreadable(
                    without(entry, "status"), "a job (id 7) without 'status' (a string)"
                )
                self.assert_unreadable(
                    {**entry, "status": None},
                    "a job (id 7) whose 'status' is not a string",
                )
                self.assert_unreadable(
                    without(entry, "runner_name"),
                    "a job (id 7) without 'runner_name' (a string or null)",
                )
                self.assert_unreadable(
                    {**entry, "runner_name": 5},
                    "a job (id 7) whose 'runner_name' is not a string or null",
                )

    def test_a_queued_job_needs_its_labels(self):
        entry = job(7, "queued")
        expected = "a list, a single label a string"
        self.assert_unreadable(
            without(entry, "labels"),
            f"a queued job (id 7) without 'labels' ({expected})",
        )
        for labels in (None, "slurm-runner-small", [5], [None]):
            with self.subTest(labels=labels):
                self.assert_unreadable(
                    {**entry, "labels": labels},
                    f"a queued job (id 7) whose 'labels' is not {expected}",
                )

    def test_labels_are_read_only_as_far_as_runs_on_is_used(self):
        # Not exactly one label: not ours, whatever the labels are
        for labels in ([], ["self-hosted", 5], [None, None, "slurm-runner-small"]):
            with self.subTest(labels=labels):
                self.assertIsNone(
                    read_job(job(7, "queued", labels), "GET jobs").waiting
                )

    def test_a_queued_job_of_a_size_we_serve_needs_its_id_and_when_it_was_created(
        self,
    ):
        what = "a queued slurm-runner-medium job"
        entry = job(7, "queued", ["Slurm-Runner-Medium"])
        self.assert_unreadable(
            without(entry, "id"), f"{what} without 'id' (an integer)"
        )
        for job_id in ("7", 7.0, True, None):
            with self.subTest(job_id=job_id):
                self.assert_unreadable(
                    {**entry, "id": job_id}, f"{what} whose 'id' is not an integer"
                )
        expected = 'a time such as "2026-11-13T00:37:59Z"'
        self.assert_unreadable(
            without(entry, "created_at"),
            f"{what} (id 7) without 'created_at' ({expected})",
        )
        for created_at in (NOW, None, "yesterday", "2026-11-13T00:37:59"):
            with self.subTest(created_at=created_at):
                self.assert_unreadable(
                    {**entry, "created_at": created_at},
                    f"{what} (id 7) whose 'created_at' is not {expected}",
                )

    def test_a_field_is_not_required_where_it_is_not_used(self):
        rows = [
            # Not queued: its labels, id and created_at are not read
            (without(job(7, "in_progress", runner_name="r1"), "labels"), None),
            ({**job(7, "completed"), "labels": None}, None),
            (without(without(job(7, "completed"), "id"), "created_at"), None),
            # Queued, of no size we serve: its id and created_at are not read
            (without(job(7, "queued", ["ubuntu-latest"]), "id"), None),
            ({**job(7, "queued", ["a", "b"]), "created_at": None}, None),
        ]
        for entry, waiting in rows:
            with self.subTest(entry=entry):
                self.assertEqual(read_job(entry, "GET jobs").waiting, waiting)

    def test_a_run_attempt_that_is_not_an_integer_is_unknown(self):
        for entry in (
            without(job(7, "queued"), "run_attempt"),
            {**job(7, "queued"), "run_attempt": None},
            {**job(7, "queued"), "run_attempt": "1"},
        ):
            with self.subTest(entry=entry):
                read = read_job(entry, "GET jobs")
                self.assertIsNone(read.run_attempt)
                self.assertEqual(read.waiting.job_id, 7)


class ReadRunsTest(unittest.TestCase):
    """Run entries: each field only where it is used."""

    def test_a_run_needs_its_status_and_not_its_id_or_attempt(self):
        self.assertEqual(
            read_run(run(1, "completed", 2), "GET run"), Run("completed", 2)
        )
        self.assertEqual(
            read_run({"status": "completed"}, "GET run"), Run("completed", None)
        )
        for body in ({"id": 1, "run_attempt": 1}, {"id": 1, "status": 3}):
            with self.subTest(body=body):
                with self.assertRaises(GitHubUnavailable) as raised:
                    read_run(body, "GET run")
                self.assertIn("the run ", str(raised.exception))
                self.assertIn("'status'", str(raised.exception))

    def test_a_page_of_runs_needs_every_status_and_the_id_of_each_run_to_watch(self):
        self.assertEqual(
            runs_to_watch({"status": "completed"}, run(2, "queued")), ({2}, [])
        )
        rows = [
            ({"id": 1}, "GET newest: a run (id 1) without 'status' (a string)"),
            (
                {"id": 1, "status": None},
                "GET newest: a run (id 1) whose 'status' is not a string",
            ),
            (
                {"status": "queued"},
                "GET newest: a run not completed without 'id' (an integer)",
            ),
            (
                {"id": "1", "status": "queued"},
                "GET newest: a run not completed whose 'id' is not an integer",
            ),
        ]
        for entry, message in rows:
            with self.subTest(entry=entry):
                self.assertEqual(
                    runs_to_watch(run(2, "queued"), entry, run(3, "queued")),
                    ({2, 3}, [f"{message}: {json.dumps(entry)}"]),
                )

    def test_a_run_on_a_status_list_needs_only_its_id(self):
        self.assertEqual(read_listed_run_id({"id": 4}, "GET queued"), 4)
        for entry in ({"status": "queued"}, {"id": None, "status": "queued"}):
            with self.subTest(entry=entry):
                with self.assertRaises(GitHubUnavailable):
                    read_listed_run_id(entry, "GET queued")

    def test_only_the_last_run_on_a_history_page_with_a_next_page_needs_created_at(
        self,
    ):
        inside = iso(NOW - 60)
        newer = run(2, "queued")  # without created_at
        last = without(run(1, "completed"), "id")
        rows = [
            # (the last run's created_at, or None to leave it out; a next page; read)
            (inside, True, HistoryPage(RunList({2}, []), True, epoch_seconds(inside))),
            (None, False, HistoryPage(RunList({2}, []), False, None)),
            ("not a time", False, HistoryPage(RunList({2}, []), False, None)),
        ]
        for created_at, has_next_page, history_page in rows:
            with self.subTest(created_at=created_at, has_next_page=has_next_page):
                entry = (
                    last if created_at is None else {**last, "created_at": created_at}
                )
                body = runs_answer(newer, entry)
                self.assertEqual(
                    read_history_page(body, "GET page", has_next_page), history_page
                )
        self.assertEqual(
            read_history_page(runs_answer(), "GET page", True),
            HistoryPage(RunList(set(), []), False, None),
        )

    def test_a_last_run_whose_age_cannot_be_read_is_left_out_and_the_sweep_reads_on(
        self,
    ):
        for created_at in (None, "not a time", NOW):
            with self.subTest(created_at=created_at):
                last = run(1, "queued")
                if created_at is not None:
                    last["created_at"] = created_at
                history_page = read_history_page(
                    runs_answer(run(2, "queued"), last), "GET page", True
                )
                self.assertEqual(history_page.runs.run_ids_to_watch, {2})
                self.assertEqual(history_page.oldest_created_at, None)
                self.assertIn(
                    "the last run on a page with a next one",
                    str(history_page.runs.left_out[0]),
                )
                self.assertEqual(next_history_page(3, history_page, NOW), 4)

    def test_a_programming_error_in_a_reader_is_not_taken_for_an_unreadable_entry(
        self,
    ):
        def broken(entry, request):
            raise TypeError("a bug")

        with self.assertRaises(TypeError):
            read_runs([run(1, "queued")], "GET newest", broken)


class RunAttemptTest(unittest.TestCase):
    def test_a_finished_run_leaves_on_matching_attempts_or_two_cycles_unknown(self):
        rows = [
            # (the jobs' attempts, the run's attempt, seen finished last cycle, leaves)
            ([], 2, False, True),
            ([], None, False, True),  # with no job read, no attempt is compared
            ([1, 2], 2, False, True),
            ([1, 1], 2, False, False),
            ([1, 1], 2, True, False),  # known to differ: a re-run
            ([2], None, False, False),
            ([2], None, True, True),
            ([None], 1, False, False),
            ([None], 1, True, True),
            ([2, None], 2, False, False),
            ([2, None], 2, True, True),
        ]
        for attempts, run_attempt, seen_finished, expected in rows:
            with self.subTest(
                attempts=attempts, run_attempt=run_attempt, seen=seen_finished
            ):
                jobs = [Job("completed", None, attempt, None) for attempt in attempts]
                self.assertEqual(
                    finished_run_leaves(jobs, run_attempt, seen_finished), expected
                )


class ReadingTest(unittest.TestCase):
    """The reading functions against the fake GitHub, one GitHubClient cycle per demand cycle."""

    def setUp(self):
        self.fake = FakeGitHub()
        self.addCleanup(self.fake.close)
        self.github = GitHubClient("test-token")
        self.repo = self.fake.base_url + REPO
        for path in (NEWEST_RUNS, QUEUED_RUNS, IN_PROGRESS_RUNS):
            self.fake.script(path, Reply(200, body=runs_answer()))
        self.seen_finished = frozenset()  # as RepositoryMemory carries it

    def cycle(self, watched_run_ids):
        """main's order: watch; read every watched run and take the waiting jobs; stop watching. The
        waiting job ids and the runs still watched."""
        self.github.start_cycle()
        watched_run_ids = watch_new_runs(self.github, self.repo, watched_run_ids)
        jobs_by_run = read_latest_jobs(self.github, self.repo, watched_run_ids)
        waiting = [job.job_id for job in demand_from_jobs(jobs_by_run).waiting_jobs]
        still_watched, self.seen_finished = stop_watching_finished_runs(
            self.github, self.repo, watched_run_ids, jobs_by_run, self.seen_finished
        )
        return waiting, still_watched

    def test_runs_are_added_from_all_three_lists_and_never_removed_by_them(self):
        self.fake.script(
            NEWEST_RUNS,
            Reply(200, body=runs_answer(run(1, "pending"), run(2, "completed"))),
        )
        self.fake.script(QUEUED_RUNS, Reply(200, body=runs_answer(run(3, "queued"))))
        self.fake.script(
            IN_PROGRESS_RUNS, Reply(200, body=runs_answer(run(4, "in_progress")))
        )
        self.assertEqual(watch_new_runs(self.github, self.repo, {9}), {1, 3, 4, 9})

    def test_a_list_that_cannot_be_read_adds_nothing(self):
        self.fake.script(NEWEST_RUNS, Reply(502, body={"message": "Server Error"}))
        self.fake.script(QUEUED_RUNS, Reply(200, body=runs_answer(run(3, "queued"))))
        self.fake.script(IN_PROGRESS_RUNS, Reply(200, body={"message": "no list"}))
        with self.assertLogs("demand", level="WARNING"):
            self.assertEqual(watch_new_runs(self.github, self.repo, {9}), {3, 9})

    def test_jobs_are_read_from_the_latest_attempt_and_a_failed_run_is_left_out(self):
        self.fake.script(jobs_path(1), Reply(200, body=jobs_answer(job(11, "queued"))))
        self.fake.script(jobs_path(2), Reply(502, body={"message": "Server Error"}))
        self.fake.script(jobs_path(3), Reply(200, body=jobs_answer()))
        with self.assertLogs("demand", level="WARNING") as logs:
            jobs_by_run = read_latest_jobs(self.github, self.repo, {1, 2, 3})
        self.assertEqual(sorted(jobs_by_run), [1, 3])
        self.assertEqual(jobs_by_run[1][0].waiting.job_id, 11)
        self.assertIn("Left run 2 out of this cycle", logs.output[0])

    def test_a_run_whose_job_list_holds_a_null_is_left_out_and_stays_watched(self):
        self.fake.script(jobs_path(1), Reply(200, body=jobs_answer(job(11, "queued"))))
        self.fake.script(
            jobs_path(2), Reply(200, body=jobs_answer(job(21, "queued"), None))
        )
        with self.assertLogs("demand", level="WARNING") as logs:
            waiting, still_watched = self.cycle({1, 2})
        self.assertEqual(waiting, [11])
        self.assertEqual(still_watched, {1, 2})
        self.assertIn("Left run 2 out of this cycle", logs.output[0])

    def test_a_run_whose_job_list_holds_a_job_it_cannot_read_is_left_out_and_logged(
        self,
    ):
        """As GitHub answered on 2026-11-25 for a run it had just created: a job with no labels."""
        unreadable = without(job(21, "queued"), "labels")
        self.fake.script(jobs_path(1), Reply(200, body=jobs_answer(job(11, "queued"))))
        self.fake.script(
            jobs_path(2),
            Reply(200, body=jobs_answer(job(22, "completed"), unreadable)),
            Reply(200, body=jobs_answer(job(22, "completed"), job(21, "queued"))),
        )
        with self.assertLogs("demand", level="WARNING") as logs:
            self.assertEqual(self.cycle({1, 2}), ([11], {1, 2}))
        self.assertEqual(
            logs.output,
            [
                f"WARNING:demand:Left run 2 out of this cycle: GET {self.repo}/actions/runs/2"
                "/jobs?filter=latest: a queued job (id 21) without 'labels' (a list, a single label a"
                f" string): {json.dumps(unreadable)}"
            ],
        )
        waiting, still_watched = self.cycle({1, 2})
        self.assertEqual((sorted(waiting), still_watched), ([11, 21], {1, 2}))

    def test_a_run_list_entry_it_cannot_read_is_left_out_and_the_rest_watched(self):
        self.fake.script(
            NEWEST_RUNS, Reply(200, body=runs_answer(run(1, "queued"), {"id": 2}))
        )
        # The status lists' runs are all watched: their status is not read
        self.fake.script(QUEUED_RUNS, Reply(200, body=runs_answer({"id": 3})))
        self.fake.script(
            IN_PROGRESS_RUNS, Reply(200, body=runs_answer({"run": 4}, {"id": 5}))
        )
        with self.assertLogs("demand", level="WARNING") as logs:
            self.assertEqual(watch_new_runs(self.github, self.repo, {9}), {1, 3, 5, 9})
        self.assertEqual(len(logs.output), 2)
        self.assertIn("Left out an entry of the newest runs", logs.output[0])
        self.assertIn("a run (id 2) without 'status' (a string)", logs.output[0])
        self.assertIn("Left out an entry of the in_progress runs", logs.output[1])
        self.assertIn("a listed run without 'id' (an integer)", logs.output[1])

    def test_a_programming_error_while_reading_jobs_is_not_taken_for_an_unreadable_one(
        self,
    ):
        self.fake.script(jobs_path(1), Reply(200, body=jobs_answer(job(11, "queued"))))
        with mock.patch("demand.size_label_of_job", side_effect=TypeError("a bug")):
            with self.assertRaises(TypeError):
                read_latest_jobs(self.github, self.repo, {1})

    def test_two_bad_entries_with_the_same_problem_are_each_quoted(self):
        bad = [{"id": 2, "name": "a"}, {"id": 3, "name": "b"}]  # neither has a status
        self.fake.script(NEWEST_RUNS, Reply(200, body=runs_answer(*bad)))
        with self.assertLogs("demand", level="WARNING") as logs:
            watch_new_runs(self.github, self.repo, set())
        self.assertEqual(len(logs.output), 2)
        for entry, line in zip(bad, logs.output):
            self.assertIn(f"a run (id {entry['id']}) without 'status'", line)
            self.assertIn(json.dumps(entry), line)

    def test_a_null_in_a_run_list_is_left_out_and_the_rest_watched(self):
        self.fake.script(
            NEWEST_RUNS, Reply(200, body=runs_answer(run(1, "queued"), None))
        )
        self.fake.script(
            QUEUED_RUNS, Reply(200, body=runs_answer(run(3, "queued"), None))
        )
        with self.assertLogs("demand", level="WARNING"):
            self.assertEqual(watch_new_runs(self.github, self.repo, {9}), {1, 3, 9})

    def test_an_entry_met_every_minute_is_quoted_again_after_the_interval(self):
        unreadable = without(job(21, "queued"), "labels")
        self.fake.script(jobs_path(2), Reply(200, body=jobs_answer(unreadable)))
        clock = [1000.0]
        lines = []
        with mock.patch.object(github_client.time, "monotonic", lambda: clock[0]):
            # Met every minute, within UNREADABLE_ENTRY_FORGOTTEN_AFTER_S, for 12 minutes
            for _ in range(13):
                with self.assertLogs("demand", level="WARNING") as logs:
                    self.cycle({2})
                lines += logs.output
                clock[0] += 60
        quoted_at_minutes = [
            minute
            for minute, line in enumerate(lines)
            if json.dumps(unreadable) in line
        ]
        self.assertEqual(quoted_at_minutes, [0, OUTAGE_REMINDER_INTERVAL_S // 60])
        self.assertTrue(lines[9].endswith("(the entry is quoted 540 s earlier)"))

    def test_an_entry_github_keeps_sending_is_quoted_once_per_interval(self):
        unreadable = without(job(21, "queued"), "labels")
        self.fake.script(jobs_path(2), Reply(200, body=jobs_answer(unreadable)))
        clock = [1000.0]
        quoted = json.dumps(unreadable)
        with mock.patch.object(github_client.time, "monotonic", lambda: clock[0]):
            lines = []
            for advance in (
                0,  # first met: quoted
                5,  # met again: not quoted
                OUTAGE_REMINDER_INTERVAL_S - 5,  # the interval since it was quoted
                5,
                UNREADABLE_ENTRY_FORGOTTEN_AFTER_S,  # not met for that long: gone
            ):
                clock[0] += advance
                with self.assertLogs("demand", level="WARNING") as logs:
                    self.cycle({2})
                lines += logs.output
        self.assertEqual(
            [quoted in line for line in lines], [True, False, True, False, True]
        )
        self.assertTrue(
            lines[1].endswith(
                "(a list, a single label a string) (the entry is quoted 5 s earlier)"
            )
        )
        self.assertTrue(all(len(line) < 300 for line in lines[1::2][:2]))

    def test_a_run_whose_jobs_cannot_be_read_stays_watched_without_asking(self):
        self.assertEqual(
            stop_watching_finished_runs(self.github, self.repo, {2}, {}, frozenset()),
            ({2}, frozenset()),
        )
        self.assertEqual(self.fake.received, [])

    def test_a_run_with_an_unfinished_job_stays_watched_without_asking(self):
        jobs_by_run = {1: read_jobs(job(11, "completed"), job(12, "waiting"))}
        self.assertEqual(
            stop_watching_finished_runs(
                self.github, self.repo, {1}, jobs_by_run, frozenset()
            ),
            ({1}, frozenset()),
        )
        self.assertEqual(self.fake.received, [])

    def test_a_run_whose_own_read_fails_stays_watched(self):
        self.fake.script(run_path(1), Reply(502, body={"message": "Server Error"}))
        with self.assertLogs("demand", level="WARNING"):
            still_watched, _ = stop_watching_finished_runs(
                self.github,
                self.repo,
                {1},
                {1: read_jobs(job(11, "completed"))},
                frozenset(),
            )
        self.assertEqual(still_watched, {1})

    def test_a_run_with_no_jobs_stays_watched_until_it_completes(self):
        self.fake.script(NEWEST_RUNS, Reply(200, body=runs_answer(run(1, "queued"))))
        self.fake.script(jobs_path(1), answer_304_to('"none"', jobs_answer()))
        self.fake.script(run_path(1), Reply(200, body=run(1, "queued")))
        for _ in range(3):
            self.assertEqual(self.cycle(set()), ([], {1}))

        # Cancelled before any job was created, as a run replaced in its concurrency group is
        self.fake.script(NEWEST_RUNS, Reply(200, body=runs_answer(run(1, "completed"))))
        self.fake.script(run_path(1), Reply(200, body=run(1, "completed")))
        self.assertEqual(self.cycle({1}), ([], set()))
        self.assertEqual(self.cycle(set()), ([], set()))

    def test_a_run_between_two_waves_stays_watched_and_its_next_wave_waits(self):
        # The run is no longer on any list: only the watched set keeps it in view
        self.fake.script(
            jobs_path(1), Reply(200, body=jobs_answer(job(11, "completed")))
        )
        self.fake.script(run_path(1), Reply(200, body=run(1, "in_progress")))
        self.assertEqual(self.cycle({1}), ([], {1}))

        next_wave = jobs_answer(
            job(11, "completed"), job(12, "queued"), job(13, "queued")
        )
        self.fake.script(jobs_path(1), Reply(200, body=next_wave))
        self.assertEqual(self.cycle({1}), ([12, 13], {1}))
        self.assertEqual(len(self.fake.requests_to(run_path(1))), 1)

    def test_a_job_waits_through_its_runs_whole_life(self):
        """Blocked behind its concurrency group, released with a queued job while still saying pending
        (#39), between waves, then completed."""
        steps = [
            # (run status, jobs, expected waiting, expected still watched)
            ("pending", [], [], {1}),
            ("pending", [job(11, "queued")], [11], {1}),
            ("in_progress", [job(11, "in_progress", runner_name="r1")], [], {1}),
            ("in_progress", [job(11, "completed", runner_name="r1")], [], {1}),
            ("queued", [job(11, "completed"), job(12, "queued")], [12], {1}),
            ("completed", [job(11, "completed"), job(12, "completed")], [], set()),
        ]
        watched = set()
        for run_status, jobs, waiting, still_watched in steps:
            with self.subTest(run_status=run_status, jobs=jobs):
                newest = runs_answer(run(1, run_status))
                self.fake.script(NEWEST_RUNS, Reply(200, body=newest))
                self.fake.script(jobs_path(1), Reply(200, body=jobs_answer(*jobs)))
                self.fake.script(run_path(1), Reply(200, body=run(1, run_status)))
                found_waiting, watched = self.cycle(watched)
                self.assertEqual((found_waiting, watched), (waiting, still_watched))

    def test_a_failed_read_of_one_run_loses_only_that_run_for_one_cycle(self):
        self.fake.script(jobs_path(1), Reply(200, body=jobs_answer(job(11, "queued"))))
        self.fake.script(
            jobs_path(2),
            Reply(502, body={"message": "Server Error"}),
            Reply(200, body=jobs_answer(job(21, "queued"))),
        )
        with self.assertLogs("demand", level="WARNING"):
            self.assertEqual(self.cycle({1, 2}), ([11], {1, 2}))
        self.assertEqual(self.cycle({1, 2}), ([11, 21], {1, 2}))

    def test_a_rerun_of_a_finished_run_is_watched_again_from_the_status_lists(self):
        old_run_jobs = jobs_answer(job(11, "completed"))
        self.fake.script(jobs_path(1), Reply(200, body=old_run_jobs))
        self.fake.script(run_path(1), Reply(200, body=run(1, "completed")))
        self.assertEqual(self.cycle({1}), ([], set()))

        # Re-run: same run id, too old for the newest page, latest attempt's jobs only
        self.fake.script(QUEUED_RUNS, Reply(200, body=runs_answer(run(1, "queued"))))
        self.fake.script(jobs_path(1), Reply(200, body=jobs_answer(job(31, "queued"))))
        self.fake.script(run_path(1), Reply(200, body=run(1, "queued")))
        self.assertEqual(self.cycle(set()), ([31], {1}))

    def test_a_rerun_requested_after_the_jobs_were_read_keeps_the_run(self):
        """Attempt 1's jobs, all finished, are read; then a re-run starts, and the run's own read
        still says completed (run status lags its jobs, #39) but already names attempt 2."""
        self.fake.script(
            jobs_path(1), Reply(200, body=jobs_answer(job(11, "completed")))
        )
        self.fake.script(
            run_path(1), Reply(200, body=run(1, "completed", run_attempt=2))
        )
        self.assertEqual(self.cycle({1}), ([], {1}))

        rerun_jobs = jobs_answer(job(31, "queued", run_attempt=2))
        self.fake.script(jobs_path(1), Reply(200, body=rerun_jobs))
        self.assertEqual(self.cycle({1}), ([31], {1}))

    def test_a_run_leaves_when_its_newest_jobs_are_from_its_current_attempt(self):
        # Jobs kept from attempt 1 by "re-run failed jobs" do not hold the run back
        jobs = jobs_answer(job(11, "completed"), job(31, "completed", run_attempt=2))
        self.fake.script(jobs_path(1), Reply(200, body=jobs))
        self.fake.script(
            run_path(1), Reply(200, body=run(1, "completed", run_attempt=2))
        )
        self.assertEqual(self.cycle({1}), ([], set()))

    def test_a_run_whose_attempt_is_left_out_leaves_once_seen_finished_twice(self):
        rows = [
            # (a job, the run's own GET)
            (without(job(11, "completed"), "run_attempt"), run(1, "completed")),
            (job(11, "completed"), without(run(1, "completed"), "run_attempt")),
        ]
        for github_job, github_run in rows:
            with self.subTest(job=github_job, run=github_run):
                self.seen_finished = frozenset()
                self.fake.script(jobs_path(1), Reply(200, body=jobs_answer(github_job)))
                self.fake.script(run_path(1), Reply(200, body=github_run))
                self.assertEqual(self.cycle({1}), ([], {1}))
                self.assertEqual(self.seen_finished, {1})
                self.assertEqual(self.cycle({1}), ([], set()))
                self.assertEqual(self.seen_finished, set())

    def test_a_known_attempt_mismatch_does_not_count_as_seen_finished(self):
        """A re-run in progress: the run's own answer names attempt 1, its jobs attempt 2. Were it
        remembered, the run would leave as soon as a next cycle left the attempt out."""
        self.fake.script(
            jobs_path(1),
            Reply(200, body=jobs_answer(job(11, "completed", run_attempt=2))),
            Reply(200, body=jobs_answer(without(job(11, "completed"), "run_attempt"))),
        )
        self.fake.script(run_path(1), Reply(200, body=run(1, "completed", 1)))
        self.assertEqual(self.cycle({1}), ([], {1}))
        self.assertEqual(self.seen_finished, set())
        self.assertEqual(self.cycle({1}), ([], {1}))
        self.assertEqual(self.cycle({1}), ([], set()))

    def test_a_run_of_unknown_attempt_seen_unfinished_in_between_starts_over(self):
        finished = jobs_answer(without(job(11, "completed"), "run_attempt"))
        rerun = jobs_answer(without(job(31, "queued"), "run_attempt"))
        self.fake.script(
            jobs_path(1),
            Reply(200, body=finished),
            Reply(200, body=rerun),
            Reply(200, body=finished),
        )
        self.fake.script(run_path(1), Reply(200, body=run(1, "completed")))
        self.assertEqual(self.cycle({1}), ([], {1}))
        self.assertEqual(self.cycle({1}), ([31], {1}))
        self.assertEqual(self.cycle({1}), ([], {1}))
        self.assertEqual(self.cycle({1}), ([], set()))

    def test_a_run_with_no_jobs_leaves_when_it_completes_whatever_its_attempt(self):
        self.fake.script(jobs_path(1), Reply(200, body=jobs_answer()))
        self.fake.script(run_path(1), Reply(200, body={"status": "completed"}))
        self.assertEqual(self.cycle({1}), ([], set()))

    def test_a_run_whose_own_answer_has_no_status_stays_watched(self):
        self.fake.script(
            jobs_path(1), Reply(200, body=jobs_answer(job(11, "completed")))
        )
        self.fake.script(run_path(1), Reply(200, body={"id": 1, "run_attempt": 1}))
        with self.assertLogs("demand", level="WARNING") as logs:
            self.assertEqual(self.cycle({1}), ([], {1}))
        self.assertIn("Still watching run 1, could not read it", logs.output[0])
        self.assertIn("the run (id 1) without 'status' (a string)", logs.output[0])

    def test_a_deleted_run_leaves_when_its_jobs_and_itself_answer_404(self):
        not_found = Reply(404, body={"message": "Not Found"})
        self.fake.script(jobs_path(1), not_found)
        self.fake.script(run_path(1), not_found)
        self.assertEqual(self.cycle({1}), ([], set()))
        self.assertEqual(self.cycle(set()), ([], set()))
        self.assertEqual(len(self.fake.requests_to(jobs_path(1))), 1)

    def test_one_404_does_not_drop_a_run(self):
        not_found = Reply(404, body={"message": "Not Found"})
        # Its jobs answer 404 once, its own read says it is between waves
        self.fake.script(jobs_path(1), not_found)
        self.fake.script(run_path(1), Reply(200, body=run(1, "in_progress")))
        self.assertEqual(self.cycle({1}), ([], {1}))
        # Its jobs are read, all finished, and its own read answers 404 once
        self.fake.script(
            jobs_path(1), Reply(200, body=jobs_answer(job(11, "completed")))
        )
        self.fake.script(run_path(1), not_found)
        with self.assertLogs("demand", level="WARNING"):
            self.assertEqual(self.cycle({1}), ([], {1}))

    def test_a_run_dropped_on_two_stray_404s_comes_back_from_the_newest_page(self):
        not_found = Reply(404, body={"message": "Not Found"})
        self.fake.script(
            jobs_path(1), not_found, Reply(200, body=jobs_answer(job(11, "queued")))
        )
        self.fake.script(run_path(1), not_found)
        self.assertEqual(self.cycle({1}), ([], set()))
        self.fake.script(NEWEST_RUNS, Reply(200, body=runs_answer(run(1, "queued"))))
        self.assertEqual(self.cycle(set()), ([11], {1}))

    def test_an_idle_cycle_is_answered_by_304s(self):
        self.fake.script(
            NEWEST_RUNS, answer_304_to('"n"', runs_answer(run(1, "queued")))
        )
        self.fake.script(
            QUEUED_RUNS, answer_304_to('"q"', runs_answer(run(1, "queued")))
        )
        self.fake.script(IN_PROGRESS_RUNS, answer_304_to('"i"', runs_answer()))
        self.fake.script(jobs_path(1), answer_304_to('"j"', jobs_answer()))
        self.fake.script(run_path(1), answer_304_to('"r"', run(1, "queued")))
        watched = set()
        for _ in range(2):
            waiting, watched = self.cycle(watched)
        second_cycle = self.fake.received[5:]
        self.assertEqual(len(second_cycle), 5)
        self.assertTrue(
            all("If-None-Match" in headers for _, _, headers in second_cycle)
        )


class HistorySweepTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeGitHub()
        self.addCleanup(self.fake.close)
        self.github = GitHubClient("test-token")
        self.repo = self.fake.base_url + REPO

    def history_page(self, page, runs, has_next_page=True):
        link = f'<{self.fake.base_url}{history_path(page + 1)}>; rel="next"'
        headers = {"Link": link} if has_next_page else {}
        self.fake.script(history_path(page), Reply(200, headers, runs_answer(*runs)))

    def test_next_page_until_no_next_page_an_empty_page_or_the_rerun_window(self):
        inside = iso(NOW - RERUN_WINDOW_S + 60)
        outside = iso(NOW - RERUN_WINDOW_S - 60)
        rows = [
            (history_runs(500, 100, inside), True, 4),
            (history_runs(500, 87, inside), True, 4),  # short, and more pages follow
            (history_runs(500, 100, inside), False, 1),
            (history_runs(500, 100, outside), True, 1),
            ([], True, 1),
        ]
        for runs, has_next_page, next_page in rows:
            with self.subTest(runs=len(runs), has_next_page=has_next_page):
                history_page = read_history_page(
                    runs_answer(*runs), "GET page", has_next_page
                )
                self.assertEqual(next_history_page(3, history_page, NOW), next_page)

    def test_a_page_adds_its_runs_that_are_not_completed(self):
        statuses = {450: "in_progress", 420: "queued"}
        self.history_page(2, history_runs(500, 100, iso(NOW), statuses))
        watched, next_page = watch_runs_from_history_page(
            self.github, self.repo, {9}, 2, NOW
        )
        self.assertEqual((watched, next_page), ({9, 450, 420}, 3))

    def test_a_page_with_an_entry_it_cannot_read_adds_the_rest_and_the_sweep_goes_on(
        self,
    ):
        runs = history_runs(500, 100, iso(NOW), {450: "in_progress", 420: "queued"})
        runs[10] = without(runs[10], "status")
        self.history_page(2, runs)
        with self.assertLogs("demand", level="WARNING") as logs:
            watched, next_page = watch_runs_from_history_page(
                self.github, self.repo, {9}, 2, NOW
            )
        self.assertEqual((watched, next_page), ({9, 450, 420}, 3))
        self.assertIn("Left out an entry of page 2 of the run history", logs.output[0])

    def test_a_page_that_cannot_be_read_adds_nothing_and_is_read_again(self):
        self.fake.script(history_path(2), Reply(502, body={"message": "Server Error"}))
        with self.assertLogs("demand", level="WARNING"):
            self.assertEqual(
                watch_runs_from_history_page(self.github, self.repo, {9}, 2, NOW),
                ({9}, 2),
            )

    def test_a_run_every_list_misses_is_found_within_one_pass(self):
        """A re-run of an old run, or after a restart a run the status lists lost, as master run
        43268654241 was lost for 87 minutes. Page 1 comes back short and is not the end."""
        self.history_page(1, history_runs(300, 87, iso(NOW)))
        self.history_page(2, history_runs(213, 100, iso(NOW), {150: "in_progress"}))
        self.history_page(3, history_runs(113, 100, iso(NOW - RERUN_WINDOW_S - 1)))
        watched, page, pages_read = set(), 1, []
        for _ in range(4):
            self.github.start_cycle()
            pages_read.append(page)
            watched, page = watch_runs_from_history_page(
                self.github, self.repo, watched, page, NOW
            )
        self.assertEqual(pages_read, [1, 2, 3, 1])
        self.assertEqual(watched, {150})


if __name__ == "__main__":
    unittest.main()
