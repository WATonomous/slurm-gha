"""demand without GitHub: the pure functions on recorded GitHub answers, the reading functions against the fake GitHub."""

import json
import unittest
from datetime import datetime, timezone
from pathlib import Path

from demand import (
    Demand,
    WaitingJob,
    demand_from_jobs,
    next_history_page,
    epoch_seconds,
    problem_reading_job,
    read_latest_jobs,
    run_ids_to_watch,
    stop_watching_finished_runs,
    watch_new_runs,
    watch_runs_from_history_page,
    workflow_runs_in,
)
from config import NEWEST_RUNS_PAGE_SIZE, RERUN_WINDOW_S
from github_client import GitHubClient, GitHubUnavailable
from test_github_client import FakeGitHub, Reply, answer_304_to, page_quoted_in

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
                to_watch = run_ids_to_watch(
                    runs_of(capture, "list_unfiltered"),
                    runs_of(capture, "list_status_queued", "list_status_in_progress"),
                )
                self.assertIn(run["id"], to_watch)

    def test_each_queued_job_waits_whatever_its_run_says(self):
        run_statuses = set()
        for path in RECORDED:
            with self.subTest(capture=path.name):
                run, _, jobs = recorded(path)
                run_statuses.add(run["status"])
                demand = demand_from_jobs({run["id"]: jobs})
                queued = [job["id"] for job in jobs if job["status"] == "queued"]
                self.assertTrue(queued)
                self.assertEqual([job.job_id for job in demand.waiting_jobs], queued)
        self.assertEqual(run_statuses, {"pending", "queued"})

    def test_the_pending_run_with_a_queued_job(self):
        path = next(path for path in RECORDED if "run43326533215" in path.name)
        run, _, jobs = recorded(path)
        self.assertEqual(run["status"], "pending")
        self.assertEqual(
            demand_from_jobs({run["id"]: jobs}).waiting_jobs,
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
        names = demand_from_jobs({run["id"]: jobs}).runner_names_on_jobs
        expected = {job["runner_name"] for job in jobs if job["runner_name"]}
        self.assertEqual(names, expected)
        self.assertGreater(len(names), 50)


class PureFunctionsTest(unittest.TestCase):
    def test_completed_runs_on_the_newest_page_are_not_watched_but_listed_runs_are(
        self,
    ):
        newest = [run(1, "completed"), run(2, "queued"), run(3, "pending")]
        newest += [run(4, "in_progress"), run(5, "waiting")]
        listed = [run(1, "queued"), run(6, "in_progress")]
        self.assertEqual(run_ids_to_watch(newest, listed), {1, 2, 3, 4, 5, 6})
        self.assertEqual(run_ids_to_watch([], []), set())

    def test_a_job_is_a_problem_exactly_when_demand_from_jobs_would_end_on_it(self):
        self.assertIsNone(problem_reading_job(job(11, "queued")))
        self.assertIsNone(problem_reading_job(job(12, "completed", labels=())))
        without_labels = job(13, "queued")
        del without_labels["labels"]
        self.assertEqual(problem_reading_job(without_labels), "KeyError: 'labels'")
        with self.assertRaises(KeyError):
            demand_from_jobs({1: [without_labels]})
        self.assertIn(
            "TypeError", problem_reading_job({**job(14, "queued"), "labels": None})
        )
        self.assertIn(
            "ValueError",
            problem_reading_job({**job(15, "queued"), "created_at": "soon"}),
        )

    def test_a_run_list_with_a_null_entry_is_not_read_as_a_run_list(self):
        with self.assertRaises(GitHubUnavailable):
            workflow_runs_in(runs_answer(run(1, "queued"), None), "the-url")
        self.assertEqual(
            workflow_runs_in(runs_answer(run(1, "queued")), "the-url"),
            [run(1, "queued")],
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
        waiting = demand_from_jobs({1: jobs}).waiting_jobs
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
                waiting = demand_from_jobs({1: [job(7, "queued", labels)]}).waiting_jobs
                self.assertEqual(
                    [j.size_label for j in waiting], [size_label] if size_label else []
                )

    def test_a_waiting_job_says_when_github_created_it(self):
        waiting = demand_from_jobs(
            {9: [job(7, "queued", ["slurm-runner-medium"], created_at=NOW - 90)]}
        ).waiting_jobs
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
            demand_from_jobs({1: jobs}).runner_names_on_jobs, {"slurm-a-1", "slurm-b-2"}
        )

    def test_no_runs_no_demand(self):
        self.assertEqual(demand_from_jobs({}), Demand([], set()))
        self.assertEqual(demand_from_jobs({1: []}), Demand([], set()))


class ReadingTest(unittest.TestCase):
    """The reading functions against the fake GitHub, one GitHubClient cycle per demand cycle."""

    def setUp(self):
        self.fake = FakeGitHub()
        self.addCleanup(self.fake.close)
        self.github = GitHubClient("test-token")
        self.repo = self.fake.base_url + REPO
        for path in (NEWEST_RUNS, QUEUED_RUNS, IN_PROGRESS_RUNS):
            self.fake.script(path, Reply(200, body=runs_answer()))

    def cycle(self, watched_run_ids):
        """main's order: watch; read every watched run and take the waiting jobs; stop watching. The
        waiting job ids and the runs still watched."""
        self.github.start_cycle()
        watched_run_ids = watch_new_runs(self.github, self.repo, watched_run_ids)
        jobs_by_run = read_latest_jobs(self.github, self.repo, watched_run_ids)
        waiting = [job.job_id for job in demand_from_jobs(jobs_by_run).waiting_jobs]
        still_watched = stop_watching_finished_runs(
            self.github, self.repo, watched_run_ids, jobs_by_run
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
        self.assertEqual(jobs_by_run[1][0]["id"], 11)
        self.assertIn("Left run 2 out of this cycle", logs.output[0])

    def test_a_run_whose_job_list_holds_a_null_is_left_out_and_stays_watched(self):
        self.fake.script(jobs_path(1), Reply(200, body=jobs_answer(job(11, "queued"))))
        self.fake.script(
            jobs_path(2), Reply(200, body=jobs_answer(job(21, "queued"), None))
        )
        with self.assertLogs(level="WARNING") as logs:
            waiting, still_watched = self.cycle({1, 2})
        self.assertEqual(waiting, [11])
        self.assertEqual(still_watched, {1, 2})
        self.assertIn("Left run 2 out of this cycle", logs.output[0])
        self.assertTrue(logs.output[1].endswith("the entry: null"))

    def test_a_run_with_a_job_without_labels_is_left_out_and_its_page_is_quoted(self):
        without_labels = job(22, "queued")
        del without_labels["labels"]
        without_labels["steps"] = [{"name": "Upload base64, part 1 of 3: artifacts"}]
        sent = json.dumps(jobs_answer(job(21, "queued"), without_labels)).encode()
        self.fake.script(jobs_path(1), Reply(200, body=jobs_answer(job(11, "queued"))))
        self.fake.script(
            jobs_path(2), Reply(200, {"x-github-request-id": "AB12:34CD"}, sent)
        )
        with self.assertLogs(level="WARNING") as logs:
            waiting, still_watched = self.cycle({1, 2})
        self.assertEqual(waiting, [11])
        self.assertEqual(still_watched, {1, 2})
        left_out, entry, *page = logs.output
        self.assertIn("Left run 2 out of this cycle", left_out)
        self.assertIn("entry 2 of 2 in the 'jobs' list cannot be read", left_out)
        self.assertIn("KeyError: 'labels'", left_out)
        self.assertIn("x-github-request-id AB12:34CD", entry)
        self.assertTrue(entry.endswith(f"the entry: {json.dumps(without_labels)}"))
        self.assertEqual(len(page), 1)
        self.assertEqual(page_quoted_in(logs.output), sent)

    def test_a_run_list_that_holds_a_null_adds_nothing(self):
        self.fake.script(
            NEWEST_RUNS, Reply(200, body=runs_answer(run(1, "queued"), None))
        )
        self.fake.script(QUEUED_RUNS, Reply(200, body=runs_answer(run(3, "queued"))))
        with self.assertLogs("demand", level="WARNING"):
            self.assertEqual(watch_new_runs(self.github, self.repo, {9}), {3, 9})

    def test_a_run_whose_jobs_cannot_be_read_stays_watched_without_asking(self):
        self.assertEqual(
            stop_watching_finished_runs(self.github, self.repo, {2}, {}), {2}
        )
        self.assertEqual(self.fake.received, [])

    def test_a_run_with_an_unfinished_job_stays_watched_without_asking(self):
        jobs_by_run = {1: [job(11, "completed"), job(12, "waiting")]}
        self.assertEqual(
            stop_watching_finished_runs(self.github, self.repo, {1}, jobs_by_run), {1}
        )
        self.assertEqual(self.fake.received, [])

    def test_a_run_whose_own_read_fails_stays_watched(self):
        self.fake.script(run_path(1), Reply(502, body={"message": "Server Error"}))
        with self.assertLogs("demand", level="WARNING"):
            still_watched = stop_watching_finished_runs(
                self.github, self.repo, {1}, {1: [job(11, "completed")]}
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
                self.assertEqual(
                    next_history_page(3, runs, has_next_page, NOW), next_page
                )

    def test_a_page_adds_its_runs_that_are_not_completed(self):
        statuses = {450: "in_progress", 420: "queued"}
        self.history_page(2, history_runs(500, 100, iso(NOW), statuses))
        watched, next_page = watch_runs_from_history_page(
            self.github, self.repo, {9}, 2, NOW
        )
        self.assertEqual((watched, next_page), ({9, 450, 420}, 3))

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
