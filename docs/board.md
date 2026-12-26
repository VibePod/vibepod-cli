# Board automation

`vp board work` lets an agent work through a project on
[vibepod-board](https://github.com/VibePod/vibepod-board). It takes the next
**Planned** task, implements it on a branch of its own, and moves the task to
**Review** when done:

1. **Claim** the next planned task in the board's work order. Tasks whose
   dependencies are not done, blocked tasks and tasks someone holds are
   skipped. The card moves to In Progress, with the worker as its holder.
2. **Fetch** the task's remote, so that the run starts from the latest
   branches: a new branch from the remote's default branch, a continued one
   from where the remote has it (see
   [Fetching before a run](#fetching-before-a-run)).
3. **Check out** the task's branch in a clone of the repository of its own,
   next to the repository. The clone shares the repository's objects, so it is
   quick to make; the repository and its checkouts are left alone.
4. **Run the agent** headless, like `vp task create`, in that clone, with the
   task's title, description and acceptance criteria as the prompt. The agent
   commits its work; anything it leaves uncommitted is committed for it. It
   ends its run with a short structured result: done, needs input (with its
   question), or failed (with the reason).
5. **Verify** with an optional command, such as the test suite, run in the
   clone.
6. **Bring the branch back** into the repository: only the task's branch, and
   only forward (see [Safety](#safety)). A new branch the run did no work on
   is not brought back, so a later attempt starts afresh.
7. **Hand over** the task to Review with its branch name, or give it back to
   Planned (or block it) with a note saying why.

Every run adds a report to its task on the board: the agent's summary, the
commits it made, the verify output, the duration and the reason when it
failed.

Started with `--mode review`, the worker reviews the tasks in Review instead,
and decides whether they need rework or are ready for a pull request (see
[Review workers](#review-workers)).

## Connect to the board

Create an API token for the project on the board (**API Tokens**), then point
VibePod at the board in your config:

```yaml
# ~/.config/vibepod/config.yaml
board:
  url: http://localhost:3000
  token: vbp_... # project-scoped board API token
```

or in the environment, which wins over the config:

```bash
export VP_BOARD_URL=http://localhost:3000
export VP_BOARD_TOKEN=vbp_...
```

The token stays with `vp`: it is never passed to the agent's container.

## Example

Work through the planned tasks of project `VP` with Claude Code, in a local
checkout, running the tests before each hand-over:

```bash
vp config allow-dir ~/src/vibepod-cli       # once per repository
vp board work VP --agent claude \
  --repo ~/src/vibepod-cli \
  --verify "python -m pytest -q" \
  --ikwid
```

```text
Connected to the board as claude@laptop
Claimed VP-12: Add `vp board work`
Working on branch issue-201 in /home/me/src/vibepod-cli-worktrees/issue-201
Starting task on claude with image vibepod/claude:latest
Agent running as task 3f2c9a1b7e40 (vp task logs 3f2c9a1b7e40)
Verifying with: python -m pytest -q
Handed VP-12 over to Review on branch issue-201
No planned task can be claimed
Signed off: No planned task left to claim
Handed over 1 task(s), gave back 0.
```

Follow the agent while it works with `vp task logs <id> --follow`; every run is
a regular [background task](cli-reference.md).

To keep going as new tasks are planned, poll instead of exiting:

```bash
vp board work VP --agent codex --repo ~/src/app --poll 2m
```

## Options

| Option | Meaning |
| --- | --- |
| `--agent`, `-a` | The agent that implements or reviews the tasks (required; it needs headless mode). |
| `--mode implement\|review` | Implement planned tasks (default), or review the tasks in Review (see [Review workers](#review-workers)). |
| `--name` | The worker's name on the board, and the holder of its claims. Defaults to `<agent>@<host>`, or `<agent>-review@<host>` for a review worker. Give two workers on one machine different names. |
| `--label` | Only claim tasks carrying this label; repeat to require more. |
| `--min-readiness` | Only claim tasks with at least this readiness score. |
| `--task` | Work on this one task, such as `VP-12`, then exit. |
| `--once` / `--max N` | Exit after one / after `N` tasks. |
| `--poll 2m` | When no task is left, wait and look again instead of exiting. |
| `--repo` | The repository to work in. Defaults to the task's local repository path on the board. |
| `--worktree-dir` | Where the task clones go, one folder per task. Defaults to `<repo>-worktrees` next to the repository. |
| `--base` | Where new branches start, and what a review diffs the branch against. A branch the remote has is taken from the remote, unless the repository's is ahead of it. Defaults to the remote's default branch as just fetched, such as `origin/main`; for a repository without the remote, its current branch. |
| `--branch-template` | The branch name, from `{issue}` (GitHub issue number), `{number}` (task number), `{key}` (`vp-12`) and `{project}` (`vp`). Defaults to `issue-{issue}`; a task without a GitHub issue gets `{key}`, such as `vp-12`. |
| `--existing continue\|refuse` | When the task's branch exists, such as from an earlier attempt: continue on it (default) or refuse, which blocks the task. |
| `--keep-worktree` | Keep the task's clone after the hand-over or review; by default it is removed, and the branch stays in the repository. |
| `--require-fetch` | Block a task whose remote cannot be fetched, instead of working from the repository as it is (see [Fetching before a run](#fetching-before-a-run)). `board.require_fetch: true` in the config does the same. |
| `--push` / `--no-push` | By default a worker pushes only what a person asks for on the board, such as with Open PR. `--push` (`board.push: true`) also pushes the commit a reviewer approved, unless the branch changes CI configuration; `--no-push` (`board.push: false`) pushes nothing, not even on request (see [Pushing to GitHub](#pushing-to-github)). |
| `--profile`, `--provider`, `--ikwid`, `-e/--env`, `--network`, `--no-overlay` | Passed to every agent run, as for `vp task create`. |
| `--timeout 2h` | Time limit per task (`none` for no limit). |
| `--verify` | A command that must pass in the task's clone before the task moves to Review. In review mode, a failing command sends the task back for rework. |
| `--on-fail planned\|blocked` | Where failed and timed-out tasks go: back to Planned, counting a failed attempt (default), or blocked. The board blocks a task after too many failed attempts. |
| `--max-attempts` | Failed attempts before the board blocks a task. |
| `--parallel` | Run alongside other workers on the same profile (see below). |
| `--usage-limit-wait 30m` | How long to pause after a usage limit when the agent names no reset time. |

## Fetching before a run

Branches move on GitHub while the repository on the worker's machine stands
still: a reviewer's fix pushed to a pull request, a branch restacked, `main`
merged into. So before every run, implementing or reviewing, the worker
fetches the task's remote: the one whose URL is the card's repository URL
(`https` and `ssh` forms of one repository match), else `origin`. The
fetch only updates the repository's remote-tracking refs
(`refs/remotes/<remote>/*`), pruning those the remote no longer has; it never
creates or moves a branch or tag, or touches a checkout. Each run's clone
borrows the repository's objects, so it sees what was fetched.

- **New branches** start from the remote's default branch as just fetched,
  such as `origin/main`, not from whatever the repository has checked out.
  `--base main` starts them from `origin/main` too, unless the local `main`
  is ahead of it; a branch only the repository has is used as it is.
- **Continued branches**, such as a rework, an answered question, or an
  earlier attempt with `--existing continue`, are compared with the remote's:
    - only the remote has it: the branch is taken from the remote;
    - the local branch is behind: it is fast-forwarded to the remote's, unless
      it is checked out somewhere, such as in your own checkout, which is
      never worked on (the task is blocked as before);
    - the local branch is ahead, with work not pushed yet: it is used as it is;
    - the two have diverged: the task is blocked with both commits named, and
      neither is picked.
- **A renamed branch.** When a rework's branch is gone locally and on the
  remote but the branch of the card's GitHub issue (`issue-<n>`) exists, the
  run continues there, and the hand-over sends the new name.
- **Reviews** fetch before they check out the commit put up for review, so a
  head someone else pushed can be reviewed; a commit that is still missing
  blocks the review as before.

The fetch runs git as pushes do: no hooks, fsmonitor or submodules, no
prompt, the user's own git credentials, and the board token never reaches it.
It is given up after three minutes. When it fails, such as offline or
without credentials, the run works from the repository as it is and says so
in its run report; `--require-fetch` (or `board.require_fetch: true`) blocks
the task instead. A repository without the remote is not fetched.

## Questions and rework

The prompt asks the agent to end every run with a result block:

```text
<vibepod-result>
{"status": "done", "summary": "Added the command and its tests."}
</vibepod-result>
```

`status` is `done`, `needs_input` with a `question`, or `failed` with a
`reason`. Only the block that ends the output counts, so a block quoted from
the task does not stand in for one; agents that log JSON events, such as Pi,
have their messages decoded first. A run whose output does not end with a
readable result counts as failed.

With `done`, the agent may also suggest the pull request for its work:
`prTitle`, one short line, and `prBody`, a few lines of markdown on what
changed and why. The worker sends them with the hand-over, and the board
prefills **Open PR** with them. A rework's hand-over sends the new suggestion,
which replaces the earlier one; review runs never send one. The title is kept
to one line and both are cut to GitHub's limits; a suggestion that is not a
string is left out with a note in the worker's output, and the run goes on.
A board from before suggestions ignores them.

- **Needs input.** When the task is unclear, the agent asks instead of
  guessing. The task is blocked on the board with the question on its card,
  without counting a failed attempt, and the work so far stays on the branch.
  Once someone answers on the board, the task is planned again, and the next
  run gets the question and the answer in its prompt.
- **Rework.** When a reviewer sends a task back from Review with feedback, the
  next run continues on the branch the task was handed over on, as the remote
  has it when it is further along there, and gets the feedback in its prompt,
  instead of starting from scratch. A rework run that adds no commit fails
  rather than handing the same work over again.

A run needs the task's questions, answers and feedback: when the board cannot
give the task history, after retries, the task goes back without running.

## Review workers

A review worker answers one question about a task in Review: does it need
rework, or can its pull request be opened? It runs in the same repository and
worktree folder as the implementation workers, and several, with different
agents, can review the same task:

```bash
# implements
vp board work VP --agent codex --repo ~/src/app --poll 2m
# reviews
vp board work VP --agent claude --repo ~/src/app --poll 2m --mode review \
  --verify "python -m pytest -q"
# a second reviewer
vp board work VP --agent codex --repo ~/src/app --poll 2m --mode review \
  --name codex-review-2
```

The board moves each task along:

```text
Planned ──▶ In progress ──▶ Review ──▶ PR ready
   ▲                          │
   └──────── rework ──────────┘
```

How many approvals a task needs is the project's **required approvals**
setting on the board (1 by default; edit it in the project dialog). Each
reviewer name counts once: `claude-review@laptop` and `codex-review-2` make two
approvals. Once a task's head commit has the approvals it needs, it moves to
**PR ready**. A rework verdict sends it back to **Planned** with the feedback,
where an implementation worker continues on its branch, and ends the other
reviews of the task. After the project's maximum of rework rounds in a row,
the task is blocked in Review for a person instead.

For each task, a review worker:

1. **Claims** the next task in Review for a review. The card stays in Review;
   the claim names the commit the hand-over put up for review.
2. **Checks out** exactly that commit, detached, in a clone of its own
   (`<worktree-dir>/review-<key>-<worker>`), so reviewers of one task never
   share one. Punctuation and capital letters in worker names are
   percent-escaped in folder names (for example, `@` becomes `%40` and `A`
   becomes `%41`) to keep distinct names distinct, also on case-insensitive
   file systems. It fetches the task's remote first, so a commit someone else
   pushed can be reviewed (see [Fetching before a run](#fetching-before-a-run)).
   No branch of the repository is created or moved. A claim without a commit,
   a branch or commit that is still missing, or a branch that moved on since
   the hand-over blocks the task in Review with the reason. A review clone
   left by an earlier run is replaced only when nothing in it changed; one
   holding changes, such as a kept clone you edited, blocks the review until
   you remove it.
3. **Runs the agent** with a review prompt: the task's title, description and
   acceptance criteria, its history (questions, answers, earlier feedback and
   reviews), and the base to inspect `git diff <base>...HEAD` and the commit
   log against. The agent only reads: it must not change files or commit. A
   task whose history the board cannot give, after retries, is given back
   without a review.
4. **Verifies** with the optional `--verify` command. A failing command always
   sends the task back for rework, with its output as the feedback.
5. **Sends the verdict** from the agent's result block:

    ```text
    <vibepod-result>
    {"status": "rework", "summary": "Close, but untested.",
     "feedback": ["Add a test for an empty input.", "Handle a missing file."]}
    </vibepod-result>
    ```

    `status` is `approve`, `rework` with `feedback` (concrete points the next
    implementation run gets), `needs_input` with a `question` (the task is
    blocked in Review until someone answers), or `failed` with a `reason`. A
    run without a readable result fails the review, and the task stays in
    Review for other reviewers. Every review adds a run report with its
    verdict, summary, feedback and verify output.
6. **Removes** its clone, unless `--keep-worktree`. Nothing comes back into
   the repository: the branch is never touched.

A review changes nothing. The agent gets the clone's git directory read-only,
and if it committed, switched branches, moved refs or left changes in its
clone anyway, none of it reaches the repository: it goes with the clone, and
the review fails with that reason. Before `--verify`, files git does not
track, ignored ones too, are removed, so the command sees only the reviewed
commit. The same check runs again after `--verify`, which runs the code under
review: new files it leaves behind, such as caches, are fine, but changed
tracked files, such as from a formatter, or new branches and tags fail the
review.

When the task moved on during the review, because it was handed over again or
another reviewer sent it back, the review ends without a verdict. Pause, stop,
cancel, `--parallel`, the profile lock and usage limits work as for
implementation workers, and a review the board cannot renew is given up before
its lease runs out. A polling worker skips a board-cancelled review while the
task remains in Review at the same head and in the same review round. It can
review the task again after rework or a handover at a new head. A verdict the
board cannot take yet is kept and sent again; it is counted once delivered. `--branch-template`, `--existing`, `--on-fail` and
`--max-attempts` have no meaning for a review and are refused with
`--mode review`.

## Pushing to GitHub

Workers commit on local branches; a pull request needs the branch on GitHub.
The board has no access to your repositories, so the workers push, once, when
the task is ready for its pull request, and the board only coordinates:

```text
Review ──approve──▶ PR ready ──push──▶ on GitHub ──▶ Open PR
```

- **On approval, only with `--push`.** When a reviewer's approval completes
  the approvals a task needs, and the project's **push approved branches**
  setting is on (the default), the board's reply to the verdict asks that
  reviewer to push. A reviewer run with `--push` (or `board.push: true`)
  pushes the exact commit it approved to the task's branch and reports the
  result; the card then shows the branch as on GitHub. If it does not report
  within a few minutes, the request goes to the other workers, and only those
  with `--push` take it. A reviewer without `--push`, the default, reports the
  push as not made, so the card says that a person has to push the branch,
  and Open PR can ask for it.
- **On request.** **Open PR** on a PR ready card whose branch is not on GitHub
  offers **Push and open PR**. Any worker of the project, implementing or
  reviewing, picks the request up from its next heartbeat when it has the
  task's repository (the same `--repo`, or the task's local path on the
  allowed directories list) and the commit to push. It claims the request,
  pushes, reports, and the board opens the pull request. Workers serve one
  request at a time, also while an agent runs, and check on the agent between
  two pushes; their heartbeats go on while they push, and a request another
  worker claimed first is left to it.

A push goes from the repository itself, not from a task's clone:
`git push <remote> <commit>:refs/heads/<branch>`, to the remote whose URL is
the card's repository URL (`https` and `ssh` forms of one repository match),
else `origin`. It is never forced: when the branch on GitHub has commits the
pushed one does not contain, the push fails as non-fast-forward and the
branch is left as it is. Hooks do not run, git and ssh never prompt, and a
push that takes over two minutes is given up. A failed push reports a short
reason to the board: non-fast-forward, authentication, network, missing
commit, or what GitHub refused. The board token never reaches git or the
remote.

A push that no person asked for is never made when the branch changes CI
configuration: GitHub Actions workflows and actions (`.github/workflows/`,
`.github/actions/`), `.gitlab-ci.yml`, `.circleci/`, `Jenkinsfile`,
`azure-pipelines.yml`, `bitbucket-pipelines.yml` and the like. CI runs those
files with the repository's secrets as soon as the branch is on GitHub, so an
agent's change to them waits for a person. The worker compares the commit
with the remote's branch when the push continues it, else with where the
branch left the remote's default branch, as last fetched, and reports the
push as not made with the files it found; Open PR then pushes the branch at a
person's request. When git cannot tell what the push would change, the push
waits for a person too.

The worker pushes with the git credentials of the user it runs as, so set
them up on the worker's machine before relying on it: for `https` remotes, a
credential helper, such as the one `gh auth setup-git` configures for the
GitHub CLI; for `ssh` remotes, a key that loads without a passphrase prompt,
such as from a running `ssh-agent`. Check with `git push --dry-run` in the
repository. `--no-push`, or `board.push: false` in the config, keeps a worker
from pushing anything; its requests wait for another worker. With no worker
online, Open PR shows the `git push` command to run yourself.

VibePod 0.25 and earlier pushed approved branches by default. A worker
whose config has no `board.push` now leaves them for a person; set
`board.push: true`, or pass `--push`, to keep the old behavior for branches
that do not change CI configuration.

## Safety

The agent runs in its container; the worker keeps it there:

- Each run gets a clone of the repository of its own, in its own folder in the
  worktree folder, made with `git clone --shared`: it borrows the repository's
  objects instead of copying them. The container gets only that clone, and the
  repository's objects read-only; nothing else of the repository. Whatever the
  agent does to branches, tags or the git configuration stays in its clone, so
  workers running side by side, you in your own checkout, and other tools never
  undo each other's work.
- After the run, the worker brings only the task's branch back into the
  repository, with `git fetch <clone> <branch>:<branch>`. The new commits come
  with it into the repository's own objects, so removing the clone loses
  nothing. The branch only moves forward: when it moved in the repository during
  the run, such as by someone else's commit on a branch being reworked, and the
  run's work does not continue from there, it is left as it is and the task is
  blocked with the reason; the work stays in the clone. A review never brings
  anything back.
- Git on your machine never runs hooks, an fsmonitor or submodules in a clone,
  and never looks into nested repositories of a clone, whose configuration the
  agent could have written; a submodule change is committed only if the agent
  commits it. The clone's git configuration, hooks, `info` and its pointer to the borrowed
  objects are read-only in the container. A run that changed them anyway, or
  replaced the clone's git directory, or left its own branch, blocks the task for
  a look; its clone is kept and nothing of it is brought back.
- A clone an earlier run left behind, such as after a failed attempt, is worked
  on again where its branch is where the repository has it, so what the
  attempt left uncommitted carries on. It is replaced where nothing in it would
  be lost, and otherwise the task is blocked until you look at it: a clone with
  commits that are not in the repository, or with changes, is never thrown
  away. A worktree an earlier version of `vp board work` left in a task's
  folder is removed when it holds no changes (its branch stays), and otherwise
  the task is blocked until you remove it yourself.
- A branch checked out in a worktree of the repository, such as in your own
  checkout, is never worked on or moved: the task is blocked instead.
- Fetching before a run only moves the repository's remote-tracking refs. The
  only branch the worker ever moves is the task's own, and only forward: by
  the fast-forward to the remote's before a run and by the write-back after it.
- A repository named by a task on the board must be on the allowed directories list,
  like any `vp task` workspace, before the worker touches it.
- `--verify` runs on your machine, in the clone, with the agent's changes: it runs
  code the agent wrote with your permissions. The board token is left out of its
  environment. Use it in repositories you would run the agent's tests in yourself, or
  make the command run them in a container.

## Subscriptions and usage limits

The agent runs with the saved login of its [profile](profiles.md), so Claude
Code and Codex subscription logins work as they do for `vp run`. Log in once
with `vp run claude` (or `vp run codex`) and keep the profile for the worker.

Only one task runs at a time per profile, across all `vp board work` processes
on the machine, since runs on one login share its limits. A second worker on
the same profile waits for the first to finish its task; `--parallel` turns
the lock off.

When the agent stops at a usage limit, the task goes back to Planned without
counting a failed attempt (also when the agent exits cleanly with a limit
message and no work), and the worker pauses until the limit resets (when
the agent says when) or for `--usage-limit-wait`. The board shows the worker as
paused with the reason.

## The board's controls

The worker registers with the board when it starts and signs off when it stops,
so the board lists it with its status, current task and step. A heartbeat
every few seconds keeps the worker online and its claim alive, and the reply
carries the board's instructions:

- **Pause** automation of the project: the worker finishes its current task
  and takes no new one until automation is resumed.
- **Stop** the worker: the run in progress ends, its task goes back to
  Planned, and the worker signs off.
- **Cancel** a run: the task is already back in Planned; the worker ends the
  run and reports it as cancelled.

`Ctrl+C` stops the worker the same way. If the worker itself fails with an
unexpected error, it gives the task back to Planned before it exits, so the task
does not stay claimed until its lease runs out. The exception is an agent that
cannot be stopped: the worker exits without signing off, and the task stays
claimed until its lease runs out, so no other worker starts on it while the
agent may still be working.
