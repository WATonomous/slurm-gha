"""
Where each size label may send runners, and how many to submit: the node rule, from what plan.py
says our runners are doing.

For each size and node, the daemon remembers how the newest runner of that size on that node fared:
1. A size is not sent to a node where its newest runner failed to launch. It is used there again as soon
   as a runner of that size takes a job there.
2. Such a node is tried again with one extra runner pinned to it, 1 minute after the failure, then 2, 4, 8
   and at most 10 minutes after each further failure there, while a job of that size waits.
3. A size with no node where it is known to work (after a restart, or when it fails everywhere) gets one
   runner at a time.
4. A runner still pending in Slurm's queue is never left excluding a node that a new runner of its size
   would now be allowed on.
5. A failure that belongs to no node (Slurm refused the submission, or the failed job shows no node)
   counts against the size: its next runner waits 1, 2, 4, 8, at most 10 minutes.

Words, as the code uses them (for one size):
- usable: the newest runner of the size on that node with evidence took a job there.
- out: that runner failed to launch there.
- untried: no record for the node, or a forgotten one; allowed like usable.
- due: out, and its retry wait has passed.
- usable somewhere: some node is usable, and nothing is outstanding.
- outstanding: a refusal or a failure with no node newer, by submit time, than the size's newest runner
  that took a job.
- nodeless failure: a failed launch whose squeue record shows no node.
- in flight: can still take a job (pending, booting or idle, with no evidence).
- covering: busy, not yet named on a job, for less than BUSY_COVER_S; it covers one waiting job.
- retry: a runner pinned to an out node after it went out, or a size's next runner after a nodeless
  failure.

No I/O: pure decisions over the records below, which the daemon keeps between cycles.
"""

from __future__ import annotations

import logging
from collections import Counter
from dataclasses import dataclass, field, replace

from config import (
    BOOT_ALLOWANCE_S,
    FIRST_RETRY_WAIT_S,
    MAX_RETRY_WAIT_S,
    REFUSED_NAMES_KEPT_S,
    SLURM_OUTPUT_PATH,
)
from plan import (
    Allocation,
    Demand,
    Evidence,
    RunnerRegistration,
    WaitingJob,
    launch_evidence,
    runner_can_still_take_a_job,
    uncovered_jobs_waiting_past_b_by_size_label,
)


@dataclass(frozen=True)
class NodeRecord:
    """Rules 1 and 2: how runners of one size have fared on one node, ordered by submit time. A cache: after
    a restart there is none. NodeRecord() is an untried node, allowed like a usable one."""

    # The newest runner of the size there that took a job, and its Slurm job (for the log)
    newest_success_submitted_at: float | None = None
    newest_success_slurm_job_id: int | None = None
    # The newest that failed to launch there; the node is out when this is newer (a tie is usable)
    newest_failure_submitted_at: float | None = None
    newest_failure_slurm_job_id: int | None = None
    newest_failure_kind: Evidence | None = None  # for the log: how it failed
    # When that failure was first seen: the retry wait counts from here
    newest_failure_seen_at: float | None = None
    # When the failure that put the node out was seen; None while usable
    out_since: float | None = None
    # Failures there of runners submitted after out_since: the wait doubles per one
    failed_retries: int = 0
    # When Slurm refused a submission naming the node and the record was forgotten: untried since, and
    # evidence from runners submitted before then is not filed again
    forgotten_at: float | None = None


@dataclass(frozen=True)
class SizeRecord:
    """What holds one size usable nowhere beyond its node records: refused submissions, and failures that
    belong to no node (rule 5). Ordered by submit time as rule 1 orders a node's evidence: outstanding while
    the newest of them is newer than the size's newest runner that took a job, on any node, a success
    winning a tie; when that ends, everything resets but the names and the two submit times."""

    # The size's newest runner that took a job, on any node
    newest_success_submitted_at: float | None = None
    # The newest refusal (when refused) or failure with no node (its runner's submit time)
    newest_failure_submitted_at: float | None = None
    # When the outstanding refusal or failure with no node was seen; None: nothing outstanding
    outstanding_since: float | None = None
    # Rule 5: the next runner waits from here; None: no failure with no node outstanding
    nodeless_failure_seen_at: float | None = None
    # Failures with no node of runners submitted after the previous one was seen
    nodeless_retries: int = 0
    # The nodes the last refused unpinned submission excluded; empty: none
    refused_exclusion: frozenset[str] = frozenset()
    # Every refused runner's name -> when; kept REFUSED_NAMES_KEPT_S, so the FAILED record its refusal may
    # leave in squeue is never counted as a launch failure
    refused_runner_names: dict[str, float] = field(default_factory=dict)
    # When GitHub's answer to generate-jitconfig last gave no runner we can use (a failure with no node,
    # logged where it happens); it names the cause in the log while it is the one outstanding
    unusable_answer_at: float | None = None


@dataclass(frozen=True)
class LaunchRecords:
    """Everything the node rule remembers. A cache: a restart starts with none, so every size is usable
    nowhere and gets one runner until squeue and the runners list show where it works."""

    by_node_and_size: dict[tuple[str, str], NodeRecord]
    by_size: dict[str, SizeRecord]


NO_LAUNCH_RECORDS = LaunchRecords(by_node_and_size={}, by_size={})


@dataclass(frozen=True)
class Submission:
    """One runner to submit, and where Slurm may put it."""

    size_label: str
    excluded_nodes: frozenset[str]  # sbatch --exclude; empty for a pinned runner
    # sbatch --nodes=1 --nodelist: the retry of a node that is out for the size (rule 2)
    pinned_node: str | None = None
    retry: int = 0  # for the log: which retry of that node this is, from 1


# Evidence, filed per node and size


def file_launch_evidence(
    records: LaunchRecords,
    allocations: list[Allocation],
    registrations_by_name: dict[str, RunnerRegistration],
    demand: Demand,
    runners_covering_a_job: dict[str, int],
    cycle_started_at: float,
) -> LaunchRecords:
    """Pure: launch_evidence for every allocation, oldest submission first, filed under (its node, its
    size) by record_node_evidence. A failure that shows no node is filed under its size by
    record_nodeless_failure, unless it is the FAILED record a refused submission left, and every runner that
    took a job under its size by record_size_took_a_job; oldest first, so a failure older than a runner of
    its size that took a job, filed in the same cycle or any later one, ends up saying nothing. Refused names
    older than REFUSED_NAMES_KEPT_S are dropped. Judged and stamped at cycle_started_at, when squeue and the
    runners list were read: no runner of the cycle is submitted before its evidence is filed."""
    uncovered = uncovered_jobs_waiting_past_b_by_size_label(
        demand, runners_covering_a_job, cycle_started_at
    )
    by_node_and_size = dict(records.by_node_and_size)
    by_size = {
        size_label: replace(
            record,
            refused_runner_names={
                name: refused_at
                for name, refused_at in record.refused_runner_names.items()
                if cycle_started_at - refused_at < REFUSED_NAMES_KEPT_S
            },
        )
        for size_label, record in records.by_size.items()
    }
    evidence_by_allocation = [
        (
            allocation,
            launch_evidence(
                allocation,
                registrations_by_name.get(allocation.runner_name),
                demand.runner_names_on_jobs,
                uncovered.get(allocation.size_label, 0),
                cycle_started_at,
            ),
        )
        for allocation in sorted(allocations, key=lambda each: each.submitted_at)
    ]
    for allocation, evidence in evidence_by_allocation:
        if evidence is None:
            continue
        size_label = allocation.size_label
        size_record = by_size.get(size_label)
        if evidence is Evidence.TOOK_A_JOB:
            by_size[size_label] = record_size_took_a_job(
                size_record, allocation.submitted_at
            )
        if allocation.node is not None:
            key = (allocation.node, size_label)
            by_node_and_size[key] = record_node_evidence(
                by_node_and_size.get(key), allocation, evidence, cycle_started_at
            )
        elif evidence.failed_to_launch and (
            size_record is None
            or allocation.runner_name not in size_record.refused_runner_names
        ):
            by_size[size_label] = record_nodeless_failure(
                size_record, allocation.submitted_at, cycle_started_at
            )
    return LaunchRecords(by_node_and_size, by_size)


# Rule 1: not sent to a node where its newest runner failed to launch; used there again once one takes a job


def record_node_evidence(
    record: NodeRecord | None,
    allocation: Allocation,
    evidence: Evidence,
    seen_at: float,
) -> NodeRecord:
    """Pure: the newest runner by submit time decides, a success winning a tie, and evidence from a runner
    no newer than the newest with evidence there changes nothing (the same failure seen on many cycles
    included). A success at or after the newest failure makes the node usable. A failure puts a usable node
    out; while the node is out, it restarts the wait from when it was seen, and doubles it only if its
    runner was submitted after the node went out (rule 2): runners already in flight then are one event.
    Runners submitted before the record was forgotten are not filed."""
    record = record or NodeRecord()
    submitted_at = allocation.submitted_at
    if record.forgotten_at is not None and submitted_at <= record.forgotten_at:
        return record
    if evidence is Evidence.TOOK_A_JOB:
        if submitted_at <= (record.newest_success_submitted_at or 0.0):
            return record
        record = replace(
            record,
            newest_success_submitted_at=submitted_at,
            newest_success_slurm_job_id=allocation.slurm_job_id,
        )
        if submitted_at >= (record.newest_failure_submitted_at or 0.0):
            return replace(record, out_since=None, failed_retries=0)
        return record
    newest = max(
        record.newest_success_submitted_at or 0.0,
        record.newest_failure_submitted_at or 0.0,
    )
    if submitted_at <= newest:
        return record
    record = replace(
        record,
        newest_failure_submitted_at=submitted_at,
        newest_failure_slurm_job_id=allocation.slurm_job_id,
        newest_failure_kind=evidence,
        newest_failure_seen_at=seen_at,
    )
    if record.out_since is None:
        return replace(record, out_since=seen_at, failed_retries=0)
    if submitted_at > record.out_since:
        return replace(record, failed_retries=record.failed_retries + 1)
    return record


def node_is_out(record: NodeRecord | None) -> bool:
    """Pure: the newest runner of the size with evidence on the node failed to launch."""
    return record is not None and record.out_since is not None


def node_records_of(records: LaunchRecords, size_label: str) -> dict[str, NodeRecord]:
    """Pure: the size's records, by node."""
    return {
        node: record
        for (node, record_size_label), record in records.by_node_and_size.items()
        if record_size_label == size_label
    }


def nodes_out(records: LaunchRecords, size_label: str) -> frozenset[str]:
    """Pure: the nodes out for the size."""
    return frozenset(
        node
        for node, record in node_records_of(records, size_label).items()
        if node_is_out(record)
    )


# Rule 2: such a node is retried with one extra pinned runner after 1, 2, 4, 8, at most 10 minutes. The wait
# doubles in record_node_evidence, where a failed retry is filed


def retry_wait_s(failed_retries: int) -> float:
    """Pure: FIRST_RETRY_WAIT_S doubled per failed retry, at most MAX_RETRY_WAIT_S (rules 2 and 5)."""
    return min(FIRST_RETRY_WAIT_S * 2**failed_retries, MAX_RETRY_WAIT_S)


def node_retry_due_at(record: NodeRecord) -> float:
    """Pure: when a node out for a size may get a runner of it pinned to it."""
    return (record.newest_failure_seen_at or 0.0) + retry_wait_s(record.failed_retries)


def nodes_due_a_pinned_runner(
    records: LaunchRecords,
    size_label: str,
    nodes_with_a_pinned_runner_in_flight: set[str],
    now: float,
) -> list[str]:
    """Pure: the nodes out for the size whose retry is due and with no runner of the size pinned to them in
    flight; none while the size is usable nowhere, whose one runner is the retry (rule 3)."""
    if not size_usable_somewhere(records, size_label):
        return []
    return sorted(
        node
        for node in nodes_out(records, size_label)
        if node not in nodes_with_a_pinned_runner_in_flight
        and now >= node_retry_due_at(records.by_node_and_size[(node, size_label)])
    )


# Rule 3: a size with no node where it is known to work gets one runner at a time


def size_usable_somewhere(records: LaunchRecords, size_label: str) -> bool:
    """Pure: some node is usable for the size, and nothing is outstanding (no refusal or failure with no
    node, rule 5)."""
    size_record = records.by_size.get(size_label)
    if size_record is not None and size_record.outstanding_since is not None:
        return False
    return any(
        not node_is_out(record) and record.newest_success_submitted_at is not None
        for record in node_records_of(records, size_label).values()
    )


def nodes_a_new_runner_excludes(
    records: LaunchRecords, size_label: str, now: float
) -> frozenset[str]:
    """Pure: usable somewhere, every node out for the size (rule 1). Usable nowhere, only those whose retry
    is not yet due, so that its one runner can be the retry of any other (rule 3)."""
    out = nodes_out(records, size_label)
    if size_usable_somewhere(records, size_label):
        return out
    return frozenset(
        node
        for node in out
        if now < node_retry_due_at(records.by_node_and_size[(node, size_label)])
    )


# Rule 4: a pending runner never keeps excluding a node a new runner of its size may use


def pending_runners_by_narrowed_exclusion(
    allocations: list[Allocation], records: LaunchRecords, now: float
) -> dict[frozenset[str], list[Allocation]]:
    """Pure: our unpinned runners pending in Slurm's queue whose exclusion names a node that a runner of
    their size submitted now would be allowed on, grouped by their new exclusion (the old one less those
    nodes), so that each group is one scontrol call. Never adds a node: a pending runner left out of nodes
    that came back would hold its job until they are full, and one that excluded every node would never
    start. A runner whose exclusion could not be read is left alone."""
    groups = {}
    for allocation in allocations:
        if (
            allocation.state != "PENDING"
            or allocation.is_held
            or allocation.pinned_node is not None
            or allocation.excluded_nodes is None
        ):
            continue
        kept = allocation.excluded_nodes & nodes_a_new_runner_excludes(
            records, allocation.size_label, now
        )
        if kept != allocation.excluded_nodes:
            groups.setdefault(kept, []).append(allocation)
    return groups


# Rule 5: a failure that belongs to no node makes the size's next runner wait 1, 2, 4, 8, at most 10 minutes


def record_nodeless_failure(
    record: SizeRecord | None, submitted_at: float, seen_at: float
) -> SizeRecord:
    """Pure: a runner of the size failed with no node (a refused one counts as submitted when refused). A
    runner no newer than the size's newest that took a job, or than the newest such failure, changes nothing
    (the same failure seen again included). Otherwise outstanding from seen_at, and the next runner waits
    retry_wait_s(nodeless_retries) from then: when to try again counts from when it was seen. The retries
    grow only if this runner was submitted after the previous outstanding failure with no node was seen."""
    record = record or SizeRecord()
    newest = max(
        record.newest_success_submitted_at or 0.0,
        record.newest_failure_submitted_at or 0.0,
    )
    if submitted_at <= newest:
        return record
    retries = 0
    if record.nodeless_failure_seen_at is not None:
        retries = record.nodeless_retries
        if submitted_at > record.nodeless_failure_seen_at:
            retries += 1
    return replace(
        record,
        outstanding_since=seen_at,
        nodeless_failure_seen_at=seen_at,
        nodeless_retries=retries,
        newest_failure_submitted_at=submitted_at,
    )


def record_size_took_a_job(
    record: SizeRecord | None, submitted_at: float
) -> SizeRecord:
    """Pure: a runner of the size took a job, on any node. At or after the newest refusal or failure with
    no node, by submit time, it clears what was outstanding, whenever that was seen."""
    record = record or SizeRecord()
    if submitted_at <= (record.newest_success_submitted_at or 0.0):
        return record
    record = replace(record, newest_success_submitted_at=submitted_at)
    if record.outstanding_since is None or submitted_at < (
        record.newest_failure_submitted_at or 0.0
    ):
        return record
    return replace(
        record,
        outstanding_since=None,
        nodeless_failure_seen_at=None,
        nodeless_retries=0,
        refused_exclusion=frozenset(),
    )


def record_unusable_runner_answer(
    records: LaunchRecords, size_label: str, answered_at: float
) -> LaunchRecords:
    """Pure: GitHub's answer to generate-jitconfig for a runner of the size gave none we can use. A failure
    that belongs to no node (rule 5), of a runner counted as submitted when answered: the size gets one
    runner at a time, the next after a wait that doubles per such answer, until a runner submitted after it
    takes a job. Outstanding whatever the newest success's submit time, as a refusal is: that is Slurm's
    clock and answered_at the daemon's, so a slurmctld clock ahead would otherwise make a fresh answer look
    older than a success and change nothing."""
    record = records.by_size.get(size_label) or SizeRecord()
    retries = 0
    if record.nodeless_failure_seen_at is not None:
        retries = record.nodeless_retries
        if answered_at > record.nodeless_failure_seen_at:
            retries += 1
    record = replace(
        record,
        outstanding_since=answered_at,
        nodeless_failure_seen_at=answered_at,
        nodeless_retries=retries,
        newest_failure_submitted_at=max(
            record.newest_failure_submitted_at or 0.0, answered_at
        ),
        unusable_answer_at=answered_at,
    )
    return replace(records, by_size={**records.by_size, size_label: record})


def next_unpinned_runner_at(records: LaunchRecords, size_label: str) -> float:
    """Pure: when a size usable nowhere may send its one runner, given what is outstanding; 0 when nothing
    is. The later of rule 5's wait after a failure with no node, and, after a refused exclusion, the
    earliest retry due among its nodes, or no wait if one of them is no longer out (usable again, or
    forgotten)."""
    record = records.by_size.get(size_label)
    if record is None or record.outstanding_since is None:
        return 0.0
    times = [0.0]
    if record.nodeless_failure_seen_at is not None:
        times.append(
            record.nodeless_failure_seen_at + retry_wait_s(record.nodeless_retries)
        )
    excluded = [
        records.by_node_and_size.get((node, size_label))
        for node in record.refused_exclusion
    ]
    if excluded and all(node_is_out(node_record) for node_record in excluded):
        times.append(min(node_retry_due_at(node_record) for node_record in excluded))
    return max(times)


# A failed sbatch: what squeue shows by the runner's name decides (supply.AfterFailedSbatch)


def record_refused_submission(
    records: LaunchRecords, submission: Submission, runner_name: str, refused_at: float
) -> LaunchRecords:
    """Pure: Slurm refused a submission for its constraints, leaving a FAILED record with no node. It counts
    as submitted at refused_at, newer than every runner already submitted, so it makes the size usable
    nowhere until a runner of it submitted at or after refused_at takes a job; and it keeps the runner's
    name, so that record is not counted again. Then:
    - unpinned with nothing excluded: a failure with no node (rule 5), whose wait doubles;
    - unpinned with nodes excluded: nothing doubles; the size's next runner waits for the earliest of those
      nodes to come due (next_unpinned_runner_at), when its own exclusion will be smaller;
    - pinned: the node's record is forgotten, or a node that can no longer hold the size would be refused
      at every retry; not rule 5."""
    size_label = submission.size_label
    record = records.by_size.get(size_label, SizeRecord())
    record = replace(
        record,
        outstanding_since=refused_at,
        refused_runner_names={**record.refused_runner_names, runner_name: refused_at},
    )
    by_node_and_size = dict(records.by_node_and_size)
    if submission.pinned_node is not None:
        by_node_and_size[(submission.pinned_node, size_label)] = NodeRecord(
            forgotten_at=refused_at
        )
    elif submission.excluded_nodes:
        record = replace(record, refused_exclusion=submission.excluded_nodes)
    else:
        record = record_nodeless_failure(record, refused_at, refused_at)
    record = replace(
        record,
        newest_failure_submitted_at=max(
            record.newest_failure_submitted_at or 0.0, refused_at
        ),
    )
    return LaunchRecords(by_node_and_size, {**records.by_size, size_label: record})


def forget_nodes_slurm_does_not_know(
    records: LaunchRecords, unknown_nodes: frozenset[str], forgotten_at: float
) -> LaunchRecords:
    """Pure: after a sbatch that left no job, named nodes Slurm does not know (removed or renamed): their
    records are forgotten for every size, or every submission naming them would fail the same way. Nothing
    is counted against any size."""
    by_node_and_size = dict(records.by_node_and_size)
    for node, size_label in records.by_node_and_size:
        if node in unknown_nodes:
            by_node_and_size[(node, size_label)] = NodeRecord(forgotten_at=forgotten_at)
    return replace(records, by_node_and_size=by_node_and_size)


# What to submit, from the five rules


def plan_submissions(
    allocations: list[Allocation],
    registrations_by_name: dict[str, RunnerRegistration],
    demand: Demand,
    records: LaunchRecords,
    runners_covering_a_job: dict[str, int],
    cycle_started_at: float,
) -> list[Submission]:
    """Pure: the cycle's wave, in order_oldest_job_first, per size label with a job waiting that no runner
    covers. Its runners covering a job, then its unpinned runners that can still take one, are counted
    against its oldest waiting jobs (jobs_left_for_new_runners); then:
    - Usable somewhere: a runner for each job left, excluding the nodes out for the size (rule 1), and one
      pinned runner per node due a retry (rule 2), placed by the size's oldest job left, or by its oldest
      job no runner covers when none is left.
    - Usable nowhere: one unpinned runner, for the oldest job left, only when no unpinned runner of the size
      can still take a job and next_unpinned_runner_at has come (rules 3 and 5); no pinned runner.
    Pinned runners never count as able to take a job, so one pending on a drained node never holds a size
    back. Everything is judged at cycle_started_at, when squeue and the runners list were read."""
    uncovered = uncovered_jobs_waiting_past_b_by_size_label(
        demand, runners_covering_a_job, cycle_started_at
    )
    unpinned_in_flight = Counter()
    pinned_in_flight = set()
    for allocation in allocations:
        if not runner_can_still_take_a_job(
            allocation,
            registrations_by_name.get(allocation.runner_name),
            demand,
            uncovered.get(allocation.size_label, 0),
            cycle_started_at,
        ):
            continue
        if allocation.pinned_node is None:
            unpinned_in_flight[allocation.size_label] += 1
        else:
            pinned_in_flight.add((allocation.pinned_node, allocation.size_label))

    waiting_jobs_by_size_label = {}
    for job in demand.waiting_jobs:
        waiting_jobs_by_size_label.setdefault(job.size_label, []).append(job)
    runners_by_job = []
    for size_label, waiting_jobs in sorted(waiting_jobs_by_size_label.items()):
        uncovered_jobs = jobs_left_for_new_runners(
            waiting_jobs, runners_covering_a_job.get(size_label, 0)
        )
        if not uncovered_jobs:
            continue
        jobs_left = jobs_left_for_new_runners(
            uncovered_jobs, unpinned_in_flight[size_label]
        )
        nodes_in_flight = {
            node
            for node, pinned_size_label in pinned_in_flight
            if pinned_size_label == size_label
        }
        for node in nodes_due_a_pinned_runner(
            records, size_label, nodes_in_flight, cycle_started_at
        ):
            retry = records.by_node_and_size[(node, size_label)].failed_retries + 1
            probe = Submission(size_label, frozenset(), node, retry)
            runners_by_job.append(((jobs_left or uncovered_jobs)[0], probe))
        excluded = nodes_a_new_runner_excludes(records, size_label, cycle_started_at)
        if size_usable_somewhere(records, size_label):
            runners_by_job += [
                (job, Submission(size_label, excluded)) for job in jobs_left
            ]
        elif (
            jobs_left
            and unpinned_in_flight[size_label] == 0
            and cycle_started_at >= next_unpinned_runner_at(records, size_label)
        ):
            runners_by_job.append((jobs_left[0], Submission(size_label, excluded)))
    return order_oldest_job_first(runners_by_job)


def jobs_left_for_new_runners(
    waiting_jobs: list[WaitingJob], runners_already_counted: int
) -> list[WaitingJob]:
    """Pure: waiting_jobs by_job_age without the oldest runners_already_counted of them: a runner that
    covers a job or can still take one is counted against the oldest job of its size."""
    return sorted(waiting_jobs, key=by_job_age)[runners_already_counted:]


def order_oldest_job_first(
    runners_by_job: list[tuple[WaitingJob, Submission]],
) -> list[Submission]:
    """Pure: the runners, across size labels, in by_job_age order of the job each is placed by; a pinned
    runner goes just ahead of the runner counted for the same job, so it races its own size's runners
    from the front, and pinned runners placed by one job go in node order."""
    return [
        submission
        for _, submission in sorted(
            runners_by_job,
            key=lambda pair: (
                by_job_age(pair[0]),
                pair[1].pinned_node is None,
                pair[1].pinned_node or "",
            ),
        )
    ]


def by_job_age(job: WaitingJob) -> tuple[float, int]:
    """Pure: oldest first; jobs created in the same second by job id, so the order never depends on the
    order in which the runs were read."""
    return job.created_at, job.job_id


def launch_record_log_lines(
    before: LaunchRecords, after: LaunchRecords, now: float
) -> list[tuple[int, str]]:
    """Pure: (logging level, line) per change. WARNING: a node out for a size, its retry failed, a size
    usable nowhere, a failure with no node. INFO: a node or a size usable again. A refusal, and what it made
    the daemon forget, is logged where it happens, with sbatch's message."""
    lines = []
    for (node, size_label), new in sorted(after.by_node_and_size.items()):
        old = before.by_node_and_size.get((node, size_label))
        if node_is_out(new) and not node_is_out(old):
            lines.append(
                (
                    logging.WARNING,
                    f"{size_label}: out on {node}: {failure_on_node(new, node)}; next pinned"
                    f" runner there in {node_retry_due_at(new) - now:.0f} s",
                )
            )
        elif node_is_out(new) and new.failed_retries != old.failed_retries:
            lines.append(
                (
                    logging.WARNING,
                    f"{size_label}: still out on {node}: {failure_on_node(new, node)};"
                    f" {ordinal(new.failed_retries)} failed retry; next pinned runner there in"
                    f" {node_retry_due_at(new) - now:.0f} s",
                )
            )
        elif node_is_out(old) and not node_is_out(new) and new.forgotten_at is None:
            lines.append(
                (
                    logging.INFO,
                    f"{size_label}: usable again on {node} (Slurm job"
                    f" {new.newest_success_slurm_job_id} took a job)",
                )
            )
    size_labels = {size_label for _, size_label in after.by_node_and_size}
    size_labels |= {size_label for _, size_label in before.by_node_and_size}
    for size_label in sorted(size_labels | set(before.by_size) | set(after.by_size)):
        new = after.by_size.get(size_label, SizeRecord())
        old = before.by_size.get(size_label, SizeRecord())
        refused = new.refused_runner_names.keys() - old.refused_runner_names.keys()
        if new.nodeless_failure_seen_at not in (None, old.nodeless_failure_seen_at):
            # A refusal, or an answer that gave no runner, is logged where it happens, with what it said
            if not refused and new.nodeless_failure_seen_at != new.unusable_answer_at:
                wait_s = next_unpinned_runner_at(after, size_label) - now
                lines.append(
                    (
                        logging.WARNING,
                        f"{size_label}: a runner failed with no node; next runner in"
                        f" {wait_s:.0f} s",
                    )
                )
        was_usable = size_usable_somewhere(before, size_label)
        if was_usable and not size_usable_somewhere(after, size_label):
            lines.append(
                (
                    logging.WARNING,
                    f"{size_label}: one runner at a time: {why_usable_nowhere(after, size_label)}",
                )
            )
        elif not was_usable and size_usable_somewhere(after, size_label):
            lines.append(
                (
                    logging.INFO,
                    f"{size_label}: works on some node again; every waiting job gets a runner",
                )
            )
    return lines


def failure_on_node(record: NodeRecord, node: str) -> str:
    """Pure: the newest failure on the node, and where its runner's log is."""
    slurm_job_id = record.newest_failure_slurm_job_id
    how = {
        Evidence.STILL_OFFLINE_AT_B: f"was still offline {BOOT_ALLOWANCE_S} s after it started",
        Evidence.LEFT_IDLE_WHILE_A_JOB_WAITED: (
            "stayed idle while a job of its size waited, and GitHub did not give it the job"
        ),
    }.get(record.newest_failure_kind, "ended without taking a job")
    log_path = SLURM_OUTPUT_PATH.replace("%j", str(slurm_job_id))
    return f"Slurm job {slurm_job_id} {how} (its log: {log_path} on {node})"


def why_usable_nowhere(records: LaunchRecords, size_label: str) -> str:
    """Pure: what holds the size to one runner at a time."""
    size_record = records.by_size.get(size_label, SizeRecord())
    if size_record.outstanding_since is None:
        return "no node is known to work for it"
    if size_record.outstanding_since in size_record.refused_runner_names.values():
        return "Slurm refused a submission (see above)"
    if size_record.outstanding_since == size_record.unusable_answer_at:
        return "GitHub's answer gave no runner we can use (see above)"
    return "a runner failed with no node"


def ordinal(number: int) -> str:
    """Pure: 1st, 2nd, 3rd, 4th ... 11th, 12th, 13th ... 21st."""
    if 10 <= number % 100 <= 20:
        return f"{number}th"
    return f"{number}{ {1: 'st', 2: 'nd', 3: 'rd'}.get(number % 10, 'th') }"
