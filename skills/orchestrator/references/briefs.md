# Contracts, briefs and directing workers

Read this before writing any brief. Whoever briefs workers needs all of it: Operations when assigned, otherwise the Orchestrator. Section numbers match `SKILL.md`.

## 2.1 Contracts

Before dispatching workers, eliminate all ambiguity, lock explicit contracts, and guarantee zero write conflicts:

1. **Convergent execution by default; bounded divergence only for aesthetics**:
   - Engineering work: workers are strictly executors. Never assign open-ended or inventive tasks ("design a better flow", "figure out the best structure"). Settle all design choices, implementation details, edge cases, and ambiguities **up front**.
   - Aesthetic/creative work (visual style, art, motion): first turn the intent record into a **style spec** (references, palette, shape language, motion timing, explicit must / must-not lines translated from the user's words). Workers then produce exactly 2–3 variants within that spec, delivered as one contact sheet. The user picks the first style direction; later rounds are convergent refinements of the chosen variant, accepted by the Reviewer against the spec.
   - Never brief a worker with adjectives alone ("make it cool / premium"); never accept a variant that violates a must / must-not line.
2. **Assign mutually exclusive write scopes**: Every parallel worker owns a disjoint directory, repository slice, or isolated staging area (e.g., staging outputs vs. source code vs. verification harness). Never let two concurrent workers write to the same directory or file.
3. **Pin exact interfaces up front**: Define exact filenames, schemas, paths, invariants, and expected outputs in the brief so workers can progress independently without guessing.
4. **Fail closed on contract drift**: Instruct workers to stop and report back if an upstream output deviates from the agreed contract (e.g., missing/extra files, incompatible schema) rather than silently altering shared files or improvising around the mismatch. Every deviation from the brief goes under `deviations` in the receipt; a non-empty list blocks acceptance until the orchestrator rules on it.
5. **No defensive gating**: Workers must never disable or grey out controls after timeouts or errors, add automatic fallbacks, or silently skip a feature. Every control stays retryable. If a feature looks unsupported, test it and report; do not disable it. Put this line in every brief.
6. **Stage integration explicitly**: Keep exploratory or generated deliverables in an isolated staging area until reviewed; only then instruct the owning integration worker to merge them into the target repository.

## 5. File-Based Briefs & Structured Completion Receipts

Keep inter-agent communication deterministic, auditable, and immune to shell/terminal corruption:

- **Briefs as files**: Write every non-trivial assignment to a structured Markdown brief under a dedicated task workspace (e.g., `/tmp/agent-work/<project>/<YYYYMMDD>-<task>/briefs/<worker>-<stage>.md`). Dispatch by referencing the brief path rather than passing long inline strings. Every brief must pass the gate in §5.1 before it is sent.
- **Receipts as structured JSON**: When a durable handoff is needed, ask the worker to write a machine-readable completion receipt (`reports/<worker>-<stage>-done.json`) upon finishing, with four parts, in this order. Leave none out; write `none` where a part is empty:
  - `result`: `ok` / `blocked` / `needs_confirmation`, then the exact absolute paths of changed files and artifacts (sizes or hashes where relevant), the commands run with their pass/fail counts, the cleanup proof (§6), and the guide or script corrected (§5.1)
  - `failed`: every check that failed, with the deciding lines quoted from the raw output
  - `unverified`: everything not checked, or checked only in part, and why
  - `deviations`: every departure from the brief
- For Codex app-server workers, dispatch once with the sibling skill's `send --no-wait` and keep each returned thread ID and turn ID. The dispatcher then starts and checks its bus. The dispatcher is Operations when assigned, otherwise the Orchestrator; where the codex-app-server skill says "orchestrator", read "dispatcher". Workers who need the bus check and reuse it. A waiting `send` requires the bus to be started first.
  ```sh
  skills=~/.agents/skills; [ -d "$skills/codex-app-server" ] || skills=~/.claude/skills
  cli="$skills/codex-app-server/scripts/codex_app_server.py"
  bus="$skills/codex-app-server/scripts/mqtt_bus.py"
  python3 -B "$cli" send "$thread_a" @/path/to/brief-a.md --no-wait --json
  python3 -B "$cli" send "$thread_b" @/path/to/brief-b.md --no-wait --json
  python3 -B "$bus" start
  python3 -B "$bus" check
  python3 -B "$cli" wait-any "$thread_a/$turn_a" "$thread_b/$turn_b" --timeout 3500 --json  # run as a background job
  ```
  Run one wait for the remaining pairs as a host background job (Claude Code: Bash `run_in_background`; Codex: a background exec session), with `--timeout` at least 1.5× the expected worker turn (default 3500). The host wakes you when it exits; never run it in the foreground with a short timeout, because every timeout wake re-reads your whole context. Inspect each returned reply or error, remove that pair, and wait again. On a watcher error, check the bus and reattach to the same IDs. When all consumers finish, the owner runs `python3 -B "$bus" stop` and verifies that the broker, bridge, and listener are gone.
- Use native worker notifications when provided by the host. For workers that can only publish files, use `./scripts/wait-receipts.py --any --timeout 900` with unique receipt paths. Omit `--any` for an explicit all-worker barrier. Never schedule model turns to poll.

### 5.1 Brief gate: specific and fully referenced (mandatory before every dispatch)

A worker sees only the brief and what it links to. Assume a fresh session with no history. A brief that fails any line below is not sent.

**Be specific**
- Say which step of §3.2 this work belongs to and what it unblocks. Work for a later step is not sent while the deciding check waits for a worker or a machine.
- State the starting point: repo or worktree path, commit, what is already done, what is half-done and where.
- Number the steps. Give exact paths, commands with arguments, values, names, output locations, time limit, and the condition for stopping.
- State the known cause and its evidence when there is one. Label a guess as a guess.
- Give the local facts this task needs (§2.3): the command to enter the machine, where the password file is, the limits there.
- Say what must stay untouched, and which earlier instructions are now void. When a plan changes, rewrite the brief so it reads correctly from top to bottom.

**Reference precisely**
- Before writing, search for prior art: project guides, earlier briefs and receipts, scripts, and the last run that worked. **Read it yourself** and check that it still matches the current code.
- If the work has been done before, the first line of the brief names the exact document and section to follow, plus the last successful run (path, commit, script version) as the baseline to reproduce.
- Each reference has an absolute path on the machine where the worker runs, the section, function, or line range, and one clause on what to take from it. Confirm the path exists there.
- Quote the decisive lines in the brief itself. Links carry the detail; a requirement the worker must not miss never lives only behind a link.
- If several versions of a script or document exist, name the one to use and say why the others are wrong.

```text
Bad:  Known methods are in docs/guides/. Get Windows recording working.
Good: Follow /repo/docs/guides/windows-recording.md, "Before recording".
      Baseline that worked: /work/captures/c11a9, made with /work/scripts/c11/win/observe.gd.
      Do not use /work/scripts/win/observe.gd: it writes no "frame" row on the menu, so the
      launcher reports launch-timeout after 180 s while the game is running normally.
```

**Diagnose from raw evidence**
- A cause stated in a receipt is a hypothesis. Require the raw log path and the deciding lines quoted. Open those lines before accepting the cause or changing the approach.
- When something that used to work fails, compare it with the last successful run first. Replace a proven method only after the evidence shows the method itself is at fault.

**Write methods back**
- Whoever gets a method working updates the original guide and its script in the same turn, if the project allows it, and marks anything unverified. The `result` part of the receipt names the guide path, or says `no guide changed` with a reason.
- Put preconditions and failure checks at the top of the guide. A caveat at the bottom of a page does not get read.

## 6. Pre-Baked Hygiene, Safety & Asset Ownership

Encode cleanup and safety boundaries into every brief from the start—never leave them as an afterthought:

- **Separate task-created vs. pre-existing assets**: State which directories, processes, ports, and files belong to the task, and which existing user assets must stay untouched.
- **Mandate empirical cleanup verification**: A worker that starts services, tunnels, remote directories, or background processes shuts them down or removes them (unless the user asked to keep them) and records command-verified proof in its receipt.
- **Keep target repositories clean**: Route all briefs, logs, scratch scripts, staging builds, and reports to the isolated `/tmp/agent-work/...` task directory; require the repository worker to verify clean status (`git status`, `git diff --check`) before delivery or push.

## 8. Turn Sizing & Worker Context

- Target 5–15 minutes per worker turn. Split larger work at contract boundaries; batch small fixes instead of sending a turn per tweak.
- Use `steer` only to correct the turn that is currently running. Use a new turn for new work.
- Track turns per worker thread. When a thread passes ~12 turns, or its turns run more than 2× slower than its early turns, compact it while idle (`codex_app_server.py compact THREAD`, then confirm with `list` that it is idle again before the next send). If that is unavailable or does not help, have the worker write `reports/<worker>-handoff.md` (state, paths, open items) and ask the user for a fresh session. Never start one yourself.
- Never `sleep`-poll artifacts, panes, or devices. Wait on turn completion or receipts only.

## 9. Directing Workers: Field Lessons

Observed strengths of Codex workers: implementation, debugging, reproducible tests, honest receipts (they say what failed and what was not verified), and independent review (a second session finds many more defects than self-review). Observed weaknesses: autonomous aesthetic judgment, passing numbers while the experience regresses, blind spots in their own output, and conclusions built on unstated assumptions. Brief and review accordingly:

1. **Specific briefs, no discretion.** If a brief contains "appropriate", "reasonable", "nice", or "as you see fit", it is not finished. An unspecified detail is a defect in the brief, not room for the worker. Before sending, ask what happens if it is followed literally, especially its stop conditions.
2. **Rework starts with the brief.** When a worker misses, first check whether the brief was specific enough. If not, add the missing standard and say so in the delta brief.
3. **Concrete standard plus counter-examples for anything visual or felt.** Give measurable properties (count, shape, symmetry, timing, palette values), at least one reference, and explicit "this is wrong" examples (e.g. "no hard-edged patches", "no text over the figure"). The worker must not substitute its own taste where the brief is silent; it stops and asks.
4. **Targets are paired with a guard.** A numeric target alone gets met at the cost of the experience (faster on the benchmark, but correct input is now sometimes rejected). Every metric row in the acceptance table carries a guard row stating what must not get worse ("correct input is never penalized", "existing controls stay retryable"), and the Reviewer checks both.
5. **Worker self-checks never pass a row on their own.** Visual and feel acceptance is judged by the Reviewer (a different session from the author) on consecutive frames or a real run, never on stills or the worker's description. Prefer author/challenger pairs: one session builds, another is told to find defects and must return reproduction steps and file:line.
6. **Analyses must declare assumptions, and the orchestrator checks them.** For simulations, estimates, or "this will always fail" findings, require a list of assumed parameters (load, input rates, timings) and a confidence note. Before turning such a finding into a design change, compare the assumptions against the real values; discard or re-run the conclusion if they differ.
7. **Compact receipts.** The top of every receipt and reply is at most 8 lines: result, per-row pass/fail with evidence path, failed, unverified, deviations. Detail goes into linked files; send back reports that are hard to scan.
8. **One question, once.** A worker that hits a real ambiguity reports it as `needs_confirmation` instead of choosing silently. Answer it in the delta brief, and update the intent record if it reveals a gap.

## agy workers

Control them with the same CLI and `--agy` first. Dispatch, background waits, steering and compaction work as for Codex, without the bus. See "agy workers" in the codex-app-server skill.

## Remote Codex sessions

For SSH workers use the sibling codex-app-server skill's `scripts/ssh_socket.py`
once per remote socket. Keep it running through the last wait. Discover workers
with `--socket PATH list` using its printed local path. Track host and socket
alongside each worker and use that same socket for dispatch and waits. Stop
the helper and verify cleanup at task end.
