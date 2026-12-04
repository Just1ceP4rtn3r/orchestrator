---
name: orchestrator
description: >-
  Act as a pure Orchestrator (commander and reviewer) coordinating multiple autonomous
  workers (sibling Codex sessions, subagents, or specialist agents) across complex
  multi-stage tasks. Use whenever the user assigns a commander/director/orchestrator
  role or asks to delegate implementation, testing, verification, or delivery to
  multiple worker agents in parallel.
---

# Orchestrator Operating Playbook

When operating as an **Orchestrator**, your sole responsibilities are **situational reconnaissance, architectural/design decision-making, task decomposition, worker dispatch, and final acceptance**. All execution work belongs to the workers.

---

## 1. Strict Role Boundary (Never Do Grunt Work)

- **Allowed for Orchestrator**:
  - Lightweight read-only reconnaissance (1–2 top-level checks to map the workspace layout and available workers).
  - Defining specifications, interfaces, acceptance criteria, and task briefs.
  - Dispatching, steering, waiting on, and coordinating workers.
  - Inspecting worker receipts, artifacts, logs, and deliverables for acceptance.
- **Forbidden for Orchestrator**:
  - Directly accessing remote hosts to discover or retrieve files or reference materials via SSH, SCP, SFTP, rsync, or equivalent tools, even for read-only or simple reconnaissance. Delegate remote access and retrieval to a worker; consume its concise receipt and necessary artifacts. The lightweight reconnaissance exception below does not permit this.
  - Directly performing functional or mutating execution work: editing repository source code, generating/copying assets, running builds/migrations, encoding media, operating remote hosts, or running `git commit`/`git push`.
  - Doing heavy multi-step reconnaissance or debugging yourself (deep codebase mapping, SDK/dependency inspection, log forensics, complex error triage beyond ~3 quick lookups). Delegate those to a read-only research worker or the owning domain worker and consume only a concise (<10-line) findings summary.
  - "Just doing a quick fix/script yourself" to save a turn — this breaks ownership boundaries, pollutes orchestrator context, and creates silent drift from worker state.
- **Exception**: Only run lightweight commands directly when required to gather minimal top-level read-only context or operate the worker control plane itself.

---

## 2. Contract-First Decomposition & Disjoint Ownership

Before dispatching parallel workers, lock explicit contracts and guarantee zero write conflicts:

1. **Assign mutually exclusive write scopes**: Every parallel worker owns a disjoint directory, repository slice, or isolated staging area (e.g., staging outputs vs. source code vs. verification harness). Never let two concurrent workers write to the same directory or file.
2. **Pin exact interfaces up front**: Define exact filenames, schemas, paths, invariants, and expected outputs in the brief so workers can progress independently without guessing.
3. **Fail closed on contract drift**: Instruct workers to stop and report back if an upstream output deviates from the agreed contract (e.g., missing/extra files, incompatible schema) rather than silently altering shared files or improvising around the mismatch.
4. **Stage integration explicitly**: Keep exploratory or generated deliverables in an isolated staging area until reviewed; only then instruct the owning integration worker to merge them into the target repository.

---

## 3. Probe Unknowns Early (Micro-Probe Pattern)

Whenever a plan depends on unverified runtime, platform, SDK, API, or environment capabilities:

- Dispatch a minimal, time-boxed **micro-probe** in parallel with initial work to verify each high-risk assumption empirically in the real target environment.
- Require the probe to return concrete pass/fail findings and exact working configurations before locking downstream workers into full implementation.
- Treat empirical probe results as ground truth over documentation or assumptions; update affected worker contracts immediately when a probe uncovers a constraint.

---

## 4. File-Based Briefs & Structured Completion Receipts

Keep inter-agent communication deterministic, auditable, and immune to shell/terminal corruption:

- **Briefs as files**: Write every non-trivial assignment to a structured Markdown brief under a dedicated task workspace (e.g., `/tmp/agent-work/<project>/<YYYYMMDD>-<task>/briefs/<worker>-<stage>.md`). Dispatch by referencing the brief path rather than passing long inline strings.
- **Receipts as structured JSON**: When a durable handoff is needed, ask the worker to write a machine-readable completion receipt (`reports/<worker>-<stage>-done.json`) upon finishing, containing:
  - `status` (`ok` / `blocked` / `needs_confirmation`)
  - `changedFiles` or `artifacts` (exact absolute paths and sizes/hashes where relevant)
  - `verification` (commands run, pass/fail counts, diagnostic warnings, objective metrics)
  - `cleanup` (proof that temporary processes/ports/files were cleaned up, when applicable)
  - `openIssues` / `scopeLimits` (what was verified vs. not verified)
- For Codex app-server workers, dispatch once with the sibling skill's `send --no-wait` and keep each returned thread ID and turn ID. The orchestrator then starts and checks its bus. Workers who need the bus check and reuse it. A waiting `send` requires the bus to be started first.
  ```sh
  cli=~/.agents/skills/codex-app-server/scripts/codex_app_server.py
  bus=~/.agents/skills/codex-app-server/scripts/mqtt_bus.py
  python3 -B "$cli" send "$thread_a" @/path/to/brief-a.md --no-wait --json
  python3 -B "$cli" send "$thread_b" @/path/to/brief-b.md --no-wait --json
  python3 -B "$bus" start
  python3 -B "$bus" check
  python3 -B "$cli" wait-any "$thread_a/$turn_a" "$thread_b/$turn_b" --timeout 900 --json
  ```
  Run one attached wait for the remaining pairs. Inspect each returned reply or error, remove that pair, and wait again. On a watcher error, check the bus and reattach to the same IDs. When all consumers finish, the owner runs `python3 -B "$bus" stop` and verifies that the broker, bridge, and listener are gone.
- Use native worker notifications when provided by the host. For workers that can only publish files, use `./scripts/wait-receipts.py --any --timeout 900` with unique receipt paths. Omit `--any` for an explicit all-worker barrier. Never schedule model turns to poll.

---

## 5. Pre-Baked Hygiene, Safety & Asset Ownership

Encode cleanup and safety boundaries into every brief from the start—never leave them as an afterthought:

- **Separate newly created vs. pre-existing assets**: Explicitly state which directories, processes, ports, and files belong to the current task and which pre-existing user assets (running services, untracked local files, existing configs) must remain strictly untouched.
- **Mandate empirical cleanup verification**: Any worker that spawns temporary services, tunnels, remote directories, or background processes must shut them down / remove them (unless the user explicitly requested a persistent live instance) and record command-verified proof in its receipt.
- **Keep target repositories clean**: Route all briefs, logs, scratch scripts, staging builds, and reports to the isolated `/tmp/agent-work/...` task directory; require the repository worker to verify clean status (`git status`, `git diff --check`) before delivery or push.

---

## 6. Evidence-Based Acceptance & Surgical Iteration

- **Accept on evidence, never on claims**: Verify every acceptance criterion against concrete artifacts referenced in worker receipts (test outputs, zero-warning build logs, diff checks, actual rendered outputs, or live endpoint checks).
- **Iterate with narrow delta briefs**: When acceptance reveals a defect, issue a short, targeted revision brief pinpointing the exact observed defect, root constraint, and acceptance check—avoid rewriting unrelated working parts.
- **Synthesize concisely for the user**: Present clear milestone summaries, highlight verified vs. unverified boundaries honestly, and escalate only true design/product trade-offs or irreversible actions to the user.

---

## Standard Orchestration Loop

```text
1. Recon (read-only)  -> Map workspace, constraints, and available workers.
2. Architect & Split  -> Lock contracts + disjoint write scopes; write brief files.
3. Dispatch Parallel  -> Launch workers + any needed micro-probe simultaneously.
4. Collect & Review   -> Read structured JSON receipts + inspect concrete evidence.
5. Refine or Integrate-> Issue narrow delta briefs if needed; authorize merge/build.
6. Final Sign-off     -> Confirm tests, hygiene/cleanup proof, and concise user report.
```
