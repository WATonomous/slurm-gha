# run-gha-on-slurm

Runs GitHub Actions jobs on our Slurm cluster, each on an ephemeral runner in its own Slurm job.

## What it does

Every cycle (a few seconds apart), for each repository in `config.REPOS_TO_MONITOR`, the daemon (`main.py`)
reads our Slurm jobs (`squeue`) and our runner registrations (GitHub's runners list), then the jobs of every
run it watches. Per size label (`slurm-runner-medium` and so on) it compares the waiting jobs with our
runners that can still take one and submits a Slurm job for each runner missing. It never matches a runner to
a job: GitHub gives each waiting job to whichever of our runners asks first.

Nothing is submitted until every watched run has been read. Then the cycle's runners go out one a second,
oldest waiting job first, across runs and size labels: a label's runners that cover a job or can still take
one count for its oldest waiting jobs, each new runner counts for one of the rest, and they go in the order
those jobs were created (job id breaks a tie). The extra runner that retries a node (rule 2 below) goes just
ahead of its size's first new runner, so that it races its own size's runners from the front.

Each Slurm job runs `allocation_scripts/apptainer.sh`: rootless Docker for the job's containers, then one
just-in-time (JIT) runner in an apptainer container. A runner that has taken no job by its idle deadline
(`IDLE_ALLOWANCE_S`, 10 minutes) stops itself; a runner never runs a second job. The daemon never ends a
running Slurm job; it only cancels pending ones that can never start and deletes the registration of a runner
whose Slurm job has ended. Such a runner can stay listed online on GitHub for about a minute (68 s measured
after a cancel), and GitHub may offer it a job meanwhile.

Jobs with `container:` are not supported. The runner mounts its own files (`/home/runner/externals`, which
exist only inside the Apptainer image) into the job container, and the rootless Docker daemon runs on the
node, outside that image, where the path does not exist, so `docker start` fails. Only the work folder,
`/tmp/<runner name>/_work`, is the same path on both sides: a step may start its own containers with
`docker run` and mount the workspace (`-v "$GITHUB_WORKSPACE:..."`). `services:` mounts none of the runner's
own paths and has not been tried.

Where each size may go is the node rule, in `node_rule.py`, one line each:
1. A size is not sent to a node where its newest runner failed to launch; it is used there again once a runner
   of that size takes a job there.
2. Such a node gets one extra runner pinned to it 1 minute after the failure, then 2, 4, 8 and at most 10
   minutes after each further failure there.
3. A size with no node known to work (after a restart, or failing everywhere) gets one runner at a time.
4. A runner pending in Slurm's queue never keeps excluding a node a new runner of its size may use.
5. A failure that belongs to no node (Slurm refused the submission, or the failed job shows no node) makes the
   size's next runner wait 1, 2, 4, 8, at most 10 minutes.

`plan.py` says what our runners are doing (pending, booting, idle, took a job, failed to launch); `supply.py`
talks to Slurm and to GitHub's runner endpoints, `demand.py` reads the waiting jobs, `github_client.py`
paces and retries GitHub requests. Everything the daemon remembers is a cache: after a restart it reads the
state again and is careful (one runner per size) until it sees where each size works.

GitHub's answers are read where they enter the daemon, each entry into what the rest of it uses: in
`demand.py` a `Job`, a `Run`, or the ids of runs to watch; in `supply.py` a `RunnerRegistration` or a
`CreatedRunner`. A field is required only where it is used, as each definition says. An entry without such a
field, or with it of another type, cannot be read. A run list leaves that entry out and uses the rest: demand
is a lower bound. A run's job list fails as a whole, so the run is left out of the cycle and stays watched,
and a runners list stops the repository's cycle before anything is changed: supply is never guessed.
`run_attempt`, which GitHub's description makes optional, is never required: where it is missing or not an
integer the attempt is unknown, and a finished run is dropped only once seen finished in two cycles in a
row. The create-runner answer holds the runner's secret and is never quoted.

## Operating it

**Pause CI:** `kubectl -n gha-slurm scale deployment gha-slurm --replicas=0`, and `--replicas=1` to resume.
Whatever applies the deployment's configuration may set it back to 1. Holding runner jobs in Slurm does
**not** pause CI any more: the daemon cancels held pending runner jobs, which can never start, and submits new
ones. Runners already running finish their job or stop at their idle deadline.

**Keep runners off a node:** drain it, `scontrol update NodeName=<node> State=DRAIN Reason=<why>`. The daemon
reads no node list and needs no change. A runner pinned to a drained node stays pending and holds nothing; it is
cancelled once GitHub drops its unused registration, about a day after it was submitted.

**Cancelling runner jobs by hand:** `scancel` of a running runner job that has not taken a job, like a node
failure that kills it, counts as a failed launch on its node: its size skips that node until a runner of it
takes a job there, and the node is tried again a minute later while a job of the size waits. A runner that
already took a job, or one cancelled while still pending, counts for nothing against the node.

**A run cancelled as its runner comes online:** that runner can lose its registration on GitHub's side. It
exits without running anything (its log says the registration was deleted), its Slurm job ends FAILED, and it
counts as a failed launch on its node, as above. It is counted because a runner that dies as GitHub gives it a
job looks the same to the daemon.

**Log lines** (each starts with the repository; all but the outage lines then name the size label):
- `out on <node>: Slurm job N <how it failed> (its log: <path> on <node>); next pinned runner there in N s`
  (WARNING): runners of that size skip the node. How it failed points at where to look: *ended without
  taking a job* (the image, Docker, the runner), *was still offline 120 s after it started* (a slow boot, CVMFS,
  a hang), *stayed idle while a job of its size waited* (GitHub not giving it jobs). Start with the runner's
  log, `/var/log/slurm-ci/slurm-ci-<job id>.out` on that node.
- `still out on <node>: ...; 2nd failed retry; next pinned runner there in 240 s` (WARNING): the pinned retry
  failed too. A node that keeps going out for every size is a node problem: drain it and look at it.
- `usable again on <node> (Slurm job N took a job)` (INFO).
- `one runner at a time: <why>` (WARNING): no node is known to work for the size, or Slurm refused a
  submission, or a runner failed with no node. `works on some node again; every waiting job gets a runner`
  (INFO) when that ends.
- `Slurm refused <runner> (<sbatch's message>)...` and `sbatch failed and squeue shows no <runner>...`
  (WARNING): sbatch failed; the line says what the daemon concluded.
- `narrowed the exclusion of N pending runners from <nodes> to <nodes>` (INFO): pending runners released onto
  nodes that came back.
- `cycles stopped, Slurm|GitHub cannot be read: ...` (WARNING), then `cycles still stopped after N s and M
  cycles: ...` every 10 minutes while it lasts (or `cycles still stopped, now GitHub|Slurm cannot be read`),
  and `cycles recovered after N s and M failed cycles; the last: ...` (INFO). Nothing is submitted or
  cancelled while a read fails.

Reading GitHub logs without the repository (WARNING): `Could not read the newest runs: ...`, `Could not
list the queued runs: ...` (or `in_progress`), `Could not read page N of the run history: ...`, `Left run N out
of this cycle: ...`, `Still watching run N, could not read it: ...`, and `Left out an entry of the newest runs:
...` (or of the queued runs, the in_progress runs, page N of the run history). When an entry was the cause, the
line names it (with its id when that reads) and the field, and quotes the entry as GitHub sent it, cut after
8,000 characters: `Left run N out of this cycle: GET <url>: a queued job (id 21) without 'labels' (a list, a
single label a string): {"id": 21, "status": "queued", ...}`. The same problem with the same entry id is
quoted again after 10 minutes, or once it has not come for 2 minutes; in between the line ends `(the entry is
quoted N s earlier)`. The runners list's entries read the same way into the `cycles stopped, GitHub cannot be
read` line. `GET <url>: GitHub's headers name a wait of N s, longer than its rate-limit window; waiting at most
3600 s` (WARNING, at most every 10 minutes): a `retry-after` or `x-ratelimit-reset` beyond an hour, which the
daemon cuts to an hour.

One line covers every repository: `Last 61 s: 3 cycles, longest 26.0 s; GitHub reads 12.2 s, GitHub writes 3.5 s +
9.0 s spacing, Slurm 5.0 s, pause 14.0 s, other 2.2 s; 38 reads (19 charged), 18 writes; 18 runners submitted;
2 jobs queued at the end; rate limit 4512 left at this hour's lowest reading, resets in 41 min` (INFO), about once
a minute, only when a cycle that completed in that minute ended with a job queued, or a runner was submitted. An
outage alone does not log it; the `cycles stopped` lines speak for that. The times add up to the minute:
*spacing* is the wait that keeps writes 1 s apart, *pause* the sleep between cycles (including any wait GitHub
asked for), *other* the rest (planning, logging). *Charged* reads are those GitHub counts against the rate limit
(every read but a 304); writes count separately. *Runners submitted* are those sbatch confirmed; one whose sbatch
timed out is not counted here, and the next cycle counts it as in flight if `squeue` shows it. *Queued* jobs are
those the repositories whose cycle completed read as queued: they include jobs whose runner is still starting or
has just taken them. A cycle in which no repository's cycle completed is counted as failed
(`3 cycles (1 failed)`), and when the last one failed the line says `jobs queued at the end unknown: the last
cycle did not complete`. *This hour's lowest reading* is the lowest `x-ratelimit-remaining` seen since the rate
limit last reset, not in the last minute. The same split for each cycle is logged at DEBUG (`Cycle took 26.0 s:
...`), which the daemon's handlers do not print.

## Configuration

`config.py` holds every setting, each with the reason for its value. `REPOS_TO_MONITOR` lists the
repositories served; a runner or Slurm job is ours only if its name starts with the repository's
`runner_name_prefix`, and no prefix may start another (the daemon refuses to start otherwise).

`GITHUB_ACCESS_TOKEN` (environment) must be able to administer the repository's self-hosted runners: create
JIT configs, list runners and delete them. The daemon removes it from its environment at start, so it never
reaches a runner job.

## Development

- Tests: `python3 -m unittest discover -s tests`. The batch-script tests run only on Linux (they read
  `/proc`) and are skipped elsewhere; CI runs them.
- Lint: `scripts/lint.sh` (ruff check and format), and `shellcheck allocation_scripts/apptainer.sh start.sh
  scripts/lint.sh`.
