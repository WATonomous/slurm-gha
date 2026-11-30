"""
Which jobs are waiting for a runner. A run's status and the status-filtered run lists lag behind its
jobs (WATonomous/slurm-gha#39), so they only decide which runs to watch; whether a job waits is read
from the job's own status, in the jobs of every watched run, every cycle.

GitHub's answers about runs and jobs are read here, entry by entry, into what the rest of the daemon uses:
a Job, a Run, the ids of runs to watch. A field is read only where it is used (each record says where). An
entry without it there, or with it of another type, cannot be read: a run list leaves that entry out, while
a job list or a run's own answer fails as an answer that cannot be read does. The warning quotes the entry.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from config import NEWEST_RUNS_PAGE_SIZE, RERUN_WINDOW_S
from github_client import (
    PAGE_SIZE,
    GitHubClient,
    GitHubEntryUnreadable,
    GitHubNotFound,
    GitHubUnavailable,
    extract_list,
    is_integer,
    read_integer_field,
    read_object,
    read_string_field,
    unreadable_entry,
)
from plan import Demand, WaitingJob
from runner_size_config import size_label_of_job

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Job:
    """One entry of a run's job list. Required, each where it is used: status (a string) and runner_name (a
    string or null) of every job; labels (a list, a single label a string) of a queued job; id (an integer)
    and created_at (a time) of a queued job of a size we serve. run_attempt is never required: GitHub may
    leave it out."""

    status: str
    runner_name: str | None  # None or "" when no runner has it (skipped jobs report "")
    # None, unknown, when it is not an integer, as when left out
    run_attempt: int | None
    waiting: WaitingJob | None  # a queued job of a size we serve


@dataclass(frozen=True)
class Run:
    """A run as its own GET answers it, read once every job read of it is completed. Required: status (a
    string). run_attempt is never required: GitHub may leave it out."""

    status: str
    # None, unknown, when it is not an integer, as when left out
    run_attempt: int | None


@dataclass(frozen=True)
class RunList:
    """The runs to watch on one answer of a run list, and the entries left out because they cannot be read.
    The rest of the list is used: demand is a lower bound, so a run stays unwatched for as long as GitHub
    describes it badly, while every other run is still found."""

    run_ids_to_watch: set[int]
    left_out: list[GitHubEntryUnreadable]


@dataclass(frozen=True)
class HistoryPage:
    """One page of all runs, newest first. Required, each where it is used: status (a string) of every run,
    id (an integer) of each one not completed, and created_at (a time) of the last one when GitHub names a
    next page."""

    runs: RunList
    has_next_page: bool  # False also for an empty page
    # Of the last run; None when has_next_page is False, or the last run was left out: then unknown
    oldest_created_at: float | None


def watch_new_runs(
    github: GitHubClient, repo_api_base_url: str, watched_run_ids: set[int]
) -> set[int]:
    """watched_run_ids plus not-completed runs on the newest page and every run listed queued/in_progress;
    never removes; a failed list adds nothing, an entry that cannot be read is left out."""
    run_ids = set()
    newest_page_url = f"{repo_api_base_url}/actions/runs?per_page={NEWEST_RUNS_PAGE_SIZE}&exclude_pull_requests=true"
    try:
        request = f"GET {newest_page_url}"
        entries = extract_list(
            github.get_json(newest_page_url), "workflow_runs", request
        )
        runs = read_runs(entries, request, read_run_id_to_watch)
        run_ids |= runs.run_ids_to_watch
        log_left_out(github, runs, "the newest runs")
    except GitHubUnavailable as e:
        logger.warning(f"Could not read the newest runs: {github.text_to_log(e)}")

    for status in ("queued", "in_progress"):
        url = f"{repo_api_base_url}/actions/runs?status={status}&exclude_pull_requests=true"
        try:
            entries = github.get_all_entries(url, "workflow_runs")
            runs = read_runs(entries, f"GET {url}", read_listed_run_id)
            run_ids |= runs.run_ids_to_watch
            log_left_out(github, runs, f"the {status} runs")
        except GitHubUnavailable as e:
            logger.warning(f"Could not list the {status} runs: {github.text_to_log(e)}")

    new_run_ids = run_ids - watched_run_ids
    for run_id in sorted(new_run_ids):
        logger.info(f"Watching run {run_id}")
    return watched_run_ids | new_run_ids


def watch_runs_from_history_page(
    github: GitHubClient,
    repo_api_base_url: str,
    watched_run_ids: set[int],
    page: int,
    now: float,
) -> tuple[set[int], int]:
    """watched_run_ids plus the not-completed runs on one page of all runs, newest first, and the page to
    read next; finds a re-run or, after a restart, a run that neither the newest page nor the status
    lists show. A failed read adds nothing and keeps the page; an entry that cannot be read is left out."""
    page_url = f"{repo_api_base_url}/actions/runs?per_page={PAGE_SIZE}&page={page}&exclude_pull_requests=true"
    try:
        body, next_page_url = github.get_page(page_url)
        history_page = read_history_page(
            body, f"GET {page_url}", has_next_page=next_page_url is not None
        )
    except GitHubUnavailable as e:
        logger.warning(
            f"Could not read page {page} of the run history: {github.text_to_log(e)}"
        )
        return watched_run_ids, page

    log_left_out(github, history_page.runs, f"page {page} of the run history")
    new_run_ids = history_page.runs.run_ids_to_watch - watched_run_ids
    for run_id in sorted(new_run_ids):
        logger.info(f"Watching run {run_id}, found on page {page} of the run history")
    next_page = next_history_page(page, history_page, now)
    return watched_run_ids | new_run_ids, next_page


def next_history_page(page: int, history_page: HistoryPage, now: float) -> int:
    """Pure: the next page while the oldest run on this one could still be re-run, or its age is unknown; 1
    again once it could not, or when there is no next page. Never judged by length: GitHub may return a
    short page with more after it."""
    if not history_page.has_next_page:
        return 1
    oldest_created_at = history_page.oldest_created_at
    if oldest_created_at is not None and oldest_created_at < now - RERUN_WINDOW_S:
        return 1
    return page + 1


def log_left_out(github: GitHubClient, runs: RunList, run_list: str) -> None:
    """One warning per entry of run_list left out."""
    for error in runs.left_out:
        logger.warning(f"Left out an entry of {run_list}: {github.text_to_log(error)}")


def read_latest_jobs(
    github: GitHubClient, repo_api_base_url: str, run_ids: set[int]
) -> dict[int, list[Job]]:
    """Each run's latest-attempt jobs (filter=latest, all pages); none for a run GitHub no longer has (404);
    a run whose read failed otherwise, also on an entry read_job cannot read, is left out: its demand is
    not read in part."""
    jobs_by_run = {}
    for run_id in sorted(run_ids):
        url = f"{repo_api_base_url}/actions/runs/{run_id}/jobs?filter=latest"
        try:
            entries = github.get_all_pages(url, "jobs")
            jobs_by_run[run_id] = [read_job(entry, f"GET {url}") for entry in entries]
        except GitHubNotFound:
            jobs_by_run[run_id] = []
        except GitHubUnavailable as e:
            logger.warning(
                f"Left run {run_id} out of this cycle: {github.text_to_log(e)}"
            )
    return jobs_by_run


def stop_watching_finished_runs(
    github: GitHubClient,
    repo_api_base_url: str,
    watched_run_ids: set[int],
    jobs_by_run: dict[int, list[Job]],
    seen_finished_last_cycle: frozenset[int],
) -> tuple[set[int], frozenset[int]]:
    """watched_run_ids minus the runs whose jobs, read this cycle, are all completed, whose own GET then
    says completed, and that finished_run_leaves lets go; or that answer 404 with no jobs read. Also the
    runs seen finished this cycle with an unknown attempt that stay watched, for the next cycle."""
    still_watched = set(watched_run_ids)
    seen_finished = set()
    for run_id in sorted(watched_run_ids):
        jobs = jobs_by_run.get(run_id)
        # Between two waves every job can be completed while the run will still queue more
        if jobs is None or any(job.status != "completed" for job in jobs):
            continue
        url = f"{repo_api_base_url}/actions/runs/{run_id}?exclude_pull_requests=true"
        try:
            run = read_run(github.get_json(url), f"GET {url}")
        except GitHubNotFound as e:
            # Its jobs answered 404 or nothing too: one stray 404 cannot drop a run between waves
            if not jobs:
                still_watched.discard(run_id)
                logger.info(f"Stopped watching run {run_id}, GitHub no longer has it")
            else:
                logger.warning(f"Still watching run {run_id}, its jobs exist: {e}")
            continue
        except GitHubUnavailable as e:
            logger.warning(
                f"Still watching run {run_id}, could not read it: {github.text_to_log(e)}"
            )
            continue
        if run.status != "completed":
            continue
        if finished_run_leaves(
            jobs, run.run_attempt, run_id in seen_finished_last_cycle
        ):
            still_watched.discard(run_id)
            logger.info(f"Stopped watching run {run_id}, it has completed")
        elif attempt_is_unknown(jobs, run.run_attempt):
            # Not on a known mismatch: that is a re-run in progress
            seen_finished.add(run_id)
    return still_watched, frozenset(seen_finished)


def finished_run_leaves(
    jobs: list[Job], run_attempt: int | None, seen_finished_last_cycle: bool
) -> bool:
    """Pure: whether to stop watching a run whose jobs read are all completed and whose own GET, read after
    them, says completed. Yes with no jobs read; otherwise if their highest attempt is run_attempt, which
    it is not for a re-run requested between the two reads. With the attempt unknown, only if the run was
    seen finished, attempt unknown, in the previous cycle too: this relies on GitHub's job list showing a
    re-run's jobs by the next cycle's read; if that list lags too, the run is dropped and the queued list
    brings it back, usually a cycle later."""
    if not jobs:
        return True
    if attempt_is_unknown(jobs, run_attempt):
        return seen_finished_last_cycle
    return max(job.run_attempt for job in jobs) == run_attempt


def attempt_is_unknown(jobs: list[Job], run_attempt: int | None) -> bool:
    """Pure: whether the run's own GET or one of its jobs read leaves run_attempt out."""
    return run_attempt is None or any(job.run_attempt is None for job in jobs)


def demand_from_jobs(jobs_by_run: dict[int, list[Job]]) -> Demand:
    """Pure: the waiting jobs (queued, with a size label we serve), and every job's runner_name."""
    waiting_jobs = []
    runner_names_on_jobs = set()
    for _, jobs in sorted(jobs_by_run.items()):
        for job in jobs:
            if job.runner_name:
                runner_names_on_jobs.add(job.runner_name)
            if job.waiting is not None:
                waiting_jobs.append(job.waiting)
    return Demand(waiting_jobs, runner_names_on_jobs)


def read_job(entry: dict, request: str) -> Job:
    """Pure: one entry of a run's job list; GitHubEntryUnreadable, quoting the entry, without a field Job
    requires of it, or with one of another type."""
    status = read_string_field(entry, "status", what="a job", request=request)
    runner_name = read_runner_name(entry, request)
    waiting = None
    if status == "queued":
        size_label = size_label_of_job(read_labels(entry, request))
        if size_label is not None:
            what = f"a queued {size_label} job"
            waiting = WaitingJob(
                job_id=read_integer_field(entry, "id", what=what, request=request),
                size_label=size_label,
                created_at=read_time_field(
                    entry, "created_at", what=what, request=request
                ),
            )
    return Job(status, runner_name, read_run_attempt(entry), waiting)


def read_runner_name(entry: dict, request: str) -> str | None:
    """Pure: a job's runner_name, which GitHub always sends, null while no runner has the job; otherwise
    unreadable_entry."""
    runner_name = entry.get("runner_name")
    if "runner_name" in entry and (runner_name is None or isinstance(runner_name, str)):
        return runner_name
    raise unreadable_entry(
        entry, "runner_name", "a string or null", what="a job", request=request
    )


def read_labels(entry: dict, request: str) -> list:
    """Pure: a queued job's labels, its runs-on: a list, whose label must be a string when it is the only
    one (size_label_of_job reads no other); otherwise unreadable_entry."""
    labels = entry.get("labels")
    if isinstance(labels, list) and (len(labels) != 1 or isinstance(labels[0], str)):
        return labels
    raise unreadable_entry(
        entry,
        "labels",
        "a list, a single label a string",
        what="a queued job",
        request=request,
    )


def read_run(body: dict, request: str) -> Run:
    """Pure: a run's own GET; GitHubEntryUnreadable, quoting the answer, without a status string."""
    return Run(
        status=read_string_field(body, "status", what="the run", request=request),
        run_attempt=read_run_attempt(body),
    )


def read_runs(
    entries: list,
    request: str,
    read_entry: Callable[[dict, str], int | None],
) -> RunList:
    """Pure: read_entry on each entry of a run list (the id of a run to watch, or None); an entry that is not
    an object, or that read_entry cannot read (GitHubEntryUnreadable), is left out."""
    run_ids = set()
    left_out = []
    for entry in entries:
        try:
            run_id = read_entry(read_object(entry, "workflow_runs", request), request)
        except GitHubEntryUnreadable as error:
            left_out.append(error)
            continue
        if run_id is not None:
            run_ids.add(run_id)
    return RunList(run_ids, left_out)


def read_history_page(body: dict, request: str, has_next_page: bool) -> HistoryPage:
    """Pure: a page of all runs, newest first, as HistoryPage says. GitHubUnavailable without a runs list."""
    entries = extract_list(body, "workflow_runs", request)
    if not entries or not has_next_page:
        runs = read_runs(entries, request, read_run_id_to_watch)
        return HistoryPage(runs, has_next_page=False, oldest_created_at=None)
    runs = read_runs(entries[:-1], request, read_run_id_to_watch)
    run_ids, left_out = set(runs.run_ids_to_watch), list(runs.left_out)
    oldest_created_at = None
    try:
        last = read_object(entries[-1], "workflow_runs", request)
        last_run_id = read_run_id_to_watch(last, request)
        oldest_created_at = read_time_field(
            last,
            "created_at",
            what="the last run on a page with a next one",
            request=request,
        )
    except GitHubEntryUnreadable as error:
        left_out.append(error)
    else:
        if last_run_id is not None:
            run_ids.add(last_run_id)
    return HistoryPage(RunList(run_ids, left_out), True, oldest_created_at)


def read_run_id_to_watch(entry: dict, request: str) -> int | None:
    """Pure: a run on the newest page or a page of the run history: its id (an integer) unless its status (a
    string, read from every run) is "completed", None then; otherwise unreadable_entry."""
    if read_string_field(entry, "status", what="a run", request=request) == "completed":
        return None
    return read_integer_field(entry, "id", what="a run not completed", request=request)


def read_listed_run_id(entry: dict, request: str) -> int:
    """Pure: the id (an integer) of a run on a status-filtered list, all of whose runs are watched."""
    return read_integer_field(entry, "id", what="a listed run", request=request)


def read_run_attempt(entry: dict) -> int | None:
    """Pure: a job's or run's run_attempt; None, unknown, when it is not an integer, as when GitHub, whose
    description makes it optional, leaves it out."""
    run_attempt = entry.get("run_attempt")
    return run_attempt if is_integer(run_attempt) else None


def read_time_field(entry: dict, field: str, *, what: str, request: str) -> float:
    """Pure: entry[field], a time such as "2026-11-13T00:37:59Z", in epoch seconds; otherwise
    unreadable_entry, naming the entry as what."""
    value = entry.get(field)
    if isinstance(value, str):
        try:
            return epoch_seconds(value)
        except ValueError:
            pass
    raise unreadable_entry(
        entry,
        field,
        'a time such as "2026-11-13T00:37:59Z"',
        what=what,
        request=request,
    )


def epoch_seconds(github_time: str) -> float:
    """Pure: a GitHub timestamp such as "2026-11-13T00:37:59Z" in seconds since the epoch; ValueError for a
    string that is not a time with its offset from UTC."""
    parsed = datetime.fromisoformat(github_time.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"{github_time!r} has no offset from UTC")
    return parsed.timestamp()
