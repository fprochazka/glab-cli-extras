---
name: glab:glab-watch
description: >-
  This skill should be used when the session has to wait for something on GitLab or react to it as it
  happens: "watch this MR", "wait for the pipeline", "tell me when CI finishes", "let me know when someone
  comments", "watch the branch", "watch every MR of the project", "babysit the MR", "watch my merge
  requests", "watch my dashboard", "tell me when someone asks for my review", or when a
  `<glab-watcher>` message arrives. Covers starting glab-watch in the background, its startup
  header, event filters, reacting to its messages, stopping it, and the files it writes.
trigger-keywords: glab-watch, watch mr, wait for pipeline, wait for ci, glab-watcher, my-mrs, review requests
allowed-tools: ["Bash(glab-watch --help)", "Bash(glab-watch daemon status:*)", "Bash(glab-watch daemon logs:*)", "Bash(glab-mr-status:*)", "Bash(glab-my-mrs:*)"]
---

# glab-watch

`glab-watch` watches a merge request, a pipeline, every MR of a project, a branch, or your merge request dashboard, and reports each change as an event. Under Claude Code, the events arrive in this conversation as messages, so the session learns about a push, a comment or a finished pipeline without asking. It comes with glab-cli-extras (`uv tool install glab-cli-extras`).

## Watch or read once

- "What is it now?": run `glab-mr-status` or `glab-pipeline inspect`. One read, one answer. `glab-mr-status --help` describes its output. For your dashboard's lists (your MRs, your review requests) run `glab-my-mrs`, with the same `--list` and `--side` as the watch.
- "Tell me when it changes": start a watcher. **Never poll** with `sleep`, a loop, or repeated reads: a watcher costs a fraction of the API budget and reports the change within seconds of the next poll.

## Starting a watcher

Start every watcher with the Bash tool and `run_in_background: true`, one watcher per resource:

```bash
glab-watch mr https://gitlab.example.com/group/project/-/merge_requests/123
glab-watch pipeline https://gitlab.example.com/group/project/-/pipelines/4567 --until=finished
glab-watch mrs group/project --events=status
glab-watch branch group/project main
glab-watch my-mrs gitlab.example.com
```

- **`my-mrs`** watches `https://<host>/dashboard/merge_requests` across projects: MRs entering or leaving its lists, reviewers' review states, merges, and pipeline and other changes of the MRs in it. It takes a host or any URL on it; without one, the host of the current directory's repo, else glab's default host. It reads the dashboard every `--interval`, `15m` by default and at least `1m`. `--list=<ids>` and `--side=author|reviewer` report only MRs in those lists, before or after the change; `glab-my-mrs --help` names the lists. It runs until stopped.
- **Refs**: an MR or pipeline URL, `group/project!123`, `!123` or `123` with the repo of the current directory. Use URLs when the set spans repos or hosts: outside a checkout, glab falls back to its default host.
- **`--until=<kind>`** ends the watch after the first event of that kind, for example `--until=finished` to wait for one pipeline. **`--timeout=<duration>`** ends it that long after the start.
- **`--idle-after=<duration>`** ends it when nothing was reported for that long (`watch_ended` reason `idle`).
- **`--quiet-after=<duration>`** (`mr`, repeatable) reports `quiet` once per head when the head pipeline succeeded on it and nothing else was reported for that long. **`--stuck-after=<duration>`** (`mr`, `pipeline`) reports `pipeline_stuck` once per pipeline still `running` or `pending` that long. A babysitting run that waits for review uses all of them:

  ```bash
  glab-watch mr <url> --quiet-after=2m --quiet-after=15m --stuck-after=30m --idle-after=3h
  ```

- **Start watchers from the main session.** The main session, the orchestrator, starts and owns the watchers. A subagent does not start its own: its watcher's messages would land in the main session anyway, since Claude Code has no route to a subagent. When the main session has delegated work on the watched resource to a subagent, for example fixing the pipeline or answering threads, it forwards the events that concern that work to the subagent with SendMessage. It passes the event lines and the file paths from the event (thread file, job log), not its own summary, and it keeps back the events the subagent does not need.

### Leave `--events-stream` at its default

Start every watcher **without** `--events-stream`. The default, `auto`, sends each event to this session as a message when the watcher runs under a session that accepts them, so you learn about a change when it happens, without checking. When it cannot, it falls back to stdout and says why.

With `--events-stream=stdout`, the events go only to the background task's output and to `events.jsonl`. Nothing tells you when one arrives, so you would have to read those files yourself, again and again, to notice a change. `--events-stream=claude-message` gains nothing over `auto`, and fails at start where `auto` would fall back. The option is there for scripts and terminals.

## The startup header

Before anything else, read the header in the background task's output. Each line starts with `glab-watch: `:

- `stream:` confirms the mode. `claude-message` means the events arrive as messages. A `stream fallback:` line means they do not: read its reason, tell the user, and do not restart with a forced stream. Until the cause is fixed, the events are in the task output and in `events.jsonl`.
- `dir:`, `state:` and `changelog:` name the resource dir, its `state.json` and its `events.jsonl`. Take paths from here and from the events, never build them.
- `events:` and `ignored:` show the filter; `thresholds:` and `ends:` show the options above.
- `restart with:` is the command to start again with another filter.

## Filters

`--events=<kinds or groups>` reports only those, `--exclude-events=<kinds or groups>` leaves them out. Groups: `status`, `comments`, `push`, `pipeline`; `lifecycle` (`watch_started`, `watch_degraded`, `watch_ended`) is always on. A typo or a kind the resource never produces is a start-up error, not silence.

- An author waiting for CI and review: everything, the default.
- CI only: `--events=pipeline,push`. Leaving out `comments` also saves the thread fetches.
- A review queue: `glab-watch mrs group/project --events=status`.
- My review queue across projects: `glab-watch my-mrs <host> --list=reviews_requested`; MRs returned to me: `--list=returned_to_you`.

## The messages

Each batch arrives as one message:

```text
<glab-watcher resource="mr gitlab.example.com/group/project!123" seq="18-19">
{"kind":"head_pipeline_changed","seq":18,"data":{"pipeline_id":456,"status":"running","watch_command":"glab-watch pipeline https://gitlab.example.com/group/project/-/pipelines/456"}}
{"kind":"thread_created","seq":19,"data":{"discussion_id":"6a1f…","author":"reviewer-one","resolvable":true,"resolved":false,"notes":1},"artifacts":["/…/merge_requests/123/threads/2026-11-09T09-30-reviewer-one-6a1f….txt"]}
</glab-watcher>
```

- One JSON event per line. `artifacts` paths are always absolute. Only the first message, the one with `watch_started`, carries `dir="…"` and `changelog="…"`.
- A batch above 64 KB arrives as counts per kind instead of the events, and a gap in `seq` means messages were lost. In both cases read `events.jsonl` from the last `seq` you saw. Delivery is best effort; the changelog has every event.

## Reacting

`references/events.md` lists every kind with its data. The usual reactions:

- **`pipeline_finished` failed** (MR) or **`finished` failed** (pipeline): read `summary.txt` from `artifacts`, or run `glab-pipeline inspect`. Then follow the `glab:glab-pipeline` skill.
- **`job_finished` failed**: open the log in `artifacts`.
- **`watch_command`** in an event starts another watcher. Start it in the background like any watcher, never in the foreground: it does not return until that watch ends.
- **`external_status_changed` to `failed`**: a check outside the CI failed on the head. `glab-pipeline` does not see it; its `target_url` and `description` say what failed.
- **`target_branch_changed`**: the MR was re-targeted. A watch on the old target branch now watches the wrong branch.
- **`thread_created`, `thread_updated`**: read only the thread file in `artifacts`, and note who wrote it: a human, an AI reviewer, the author, or your own signed comment.
- **A verdict by an AI reviewer**: note the head it names.
- **`pushed`**: compare `to` with the SHA you pushed before you treat it as someone else's push. Verdicts and green pipelines on the old head are stale from now on.
- **`thread_unresolved` with `after_push: true`**: GitLab can show a thread unresolved for a moment after a force-push. Read the thread again before acting on it.
- **`approvals_changed`**: name who approved and whether it is a human or an AI approver.
- **`draft_changed`, `reviewers_changed`, `assignees_changed`**: if the caller defined a handover rule, evaluate it now.
- **`quiet`, `pipeline_stuck`**: act as the caller's purpose says; they report that nothing happened.
- **`watch_degraded`**: `auth`, tell the user to run `glab auth status`; `rate_limited`, nothing to do; `not_found`, check the ref; `daemon_mismatch`, run `glab-watch daemon stop`, and the watchers continue on a new daemon; `dir_gone`, the scratchpad was deleted, read the files from the new `dir` the event names.
- **`watch_ended`**: the reason says why: `merged`, `closed`, `finished`, `until`, `timeout`, `idle`, `not_found`, `session_gone`, or a signal. A background task that ends without a `watch_ended` event ended for an unknown reason. `merged`, `closed` and `finished` are the resource's own end, and `until`, `timeout` and `idle` are the ends you asked for; the caller's purpose decides what follows them. With `already_ended: true`, the resource had already ended when the watch started, so nothing happened while watching.
- **A watcher that ended for any other reason** while you still need it, and that you did not stop, leaves the resource unwatched. Start the same command again, with all its options, note the new task id, and tell the user in one line. On `not_found`, tell the user instead. When the same resource ends with the same reason again within minutes, do not restart it a second time: report it to the user as a failure.

### When to ask the user

Ask before acting on a product or design decision, an auth or install problem, a reviewer whose verdict words you cannot read, or anything the user has not already decided in this session. Report state; never promise work.

## Stopping

Stop a watcher by stopping its background task (the task stop tool, or SIGTERM). It also ends on its resource's end, `--until`, `--timeout`, `--idle-after`, and when the session ends. To change a filter, stop the watcher and start the `restart with:` command. One watcher per resource in this session: a second one of the same resource exits at start with "another watcher already watches …". Widen the filter of the one watcher instead. Watchers of the same resource in other sessions are fine; they share the daemon's polling.

## The files

Each resource has one dir under the session scratchpad (or in the temp dir, when the session has none; the header names it), mirroring its GitLab URL, with a `README.txt` that names its files:

- `state.json`: the latest state; `events.jsonl`: every event; `baseline.json`: the watcher's last snapshot.
- In a pipeline's dir, `job-logs/`: one file per job, the log or a placeholder that says how to download it; and the `glab-pipeline inspect` dump once the pipeline finished.
- In an MR's dir, `threads/`: one file per thread, in glab-discussion's format.

`glab-watch daemon status` shows the shared daemon's subscriptions and API budget, or that it runs but does not answer; `glab-watch daemon logs` shows its log. `glab-watch daemon stop` also ends a daemon that does not answer.

## Limits

- No ticket states: glab-watch reads GitLab only.
- A session in bypass-permissions mode holds the messages of a watcher it cannot verify as its own child until the user lets them in; the changelog still has every event. Start glab-watch from this session's own Bash tool, as above, so Claude Code can verify it. If the user's messages are still held, tell them rather than suggesting `"crossSessionInbound": "accept"` in their settings: that lets every local sender, other sessions included, drive a session that runs commands without asking. One run with `claude --settings '{"crossSessionInbound":"accept"}'`, or auto mode, is the narrower choice.
- `mr_updated` of an `mrs` watch is best effort: GitLab does not move `updated_at` for a second change within a minute.
- A `my-mrs` watch lags by its `--interval`, 15 minutes by default, on purpose: it rereads all your open MRs each time. A reviewer starting a draft review is seen only at the next poll. When one MR needs a reaction within seconds, watch it with `glab-watch mr`.
