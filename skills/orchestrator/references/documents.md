# Durable documents and local facts

Read this when creating or updating a handoff, plan, execution file, guide or `LOCAL.md`. If the project already defines its own documents, use those (`SKILL.md`, "Whose rules apply"). Section numbers match `SKILL.md`.

## 2.2 Durable documents

Keep three kinds of document, each answering one question. Use the project's existing docs location, otherwise `docs/`. Commit them with the work. If the project has no repository, use the orchestrator's persistent memory.

| Document | Question | Update rule |
|---|---|---|
| `HANDOFF.md` | Where are we now? | Overwrite every batch; ≤120 lines. Commit, active tasks, what is unverified, next step |
| `plans/<goal>/README.md` | What are we making, and why? | Intent record, core outcomes, scope, batch order, one line per finished batch, retrospectives. Short enough for the user to approve in one sitting |
| `plans/<goal>/execution.md` | Exactly how, and how do we know it is done? | Tasks, exact values, files, and the acceptance table with a status per row. Workers build from this file |
| `guides/<topic>.md` | How is this done here? | Edit in place; working commands first; note the last successful run. Its scripts live with the project's tools, latest version only |

**Plan and execution are separate files because they change at different speeds.** The user approves the plan; the execution file changes every batch.

- Write `execution.md` whenever a goal takes more than one batch. A single-batch task keeps its acceptance table in the brief.
- Detail the current batch fully and the next one enough to start. Later batches get one line each: what they prove and what they depend on. Detail written for work nobody has tried yet is usually rewritten.
- Open the current batch with its deciding check and what happens on a "no" (§3.1). Order its acceptance rows by step, never as one flat list.
- Each task lists: inputs, numbered steps, exact values, files it owns, what must not change, and the acceptance rows it closes. Each value is marked decided, or a starting value to tune.
- Acceptance status lives only in this table, and task status only in `HANDOFF.md`. Every row has an ID, the check, its guard, who judges, and status plus evidence. Update it in the same commit as the work. Delete rows that no longer serve a core outcome; do not keep a separate ledger.
- Briefs cite task and row IDs instead of copying them, then add only what is specific to this run: commit, worktree, worker, time limit.
- If a value in the plan and the execution file disagree, the plan wins and the execution file is fixed at once. If the user's design document disagrees with the plan, ask.
- Briefs, receipts, logs, and captures are temporary. Before closing a batch, move anything still needed into one of the three.
- The user's design documents hold design only. Never put process notes there.
- A new session reads `HANDOFF.md` first. It links the current plan and the guides needed next.
- Every brief names the guide it follows. If the method changed, fix the guide in the same batch.
- Never create a second handoff, a dated copy, or a parallel status list. Git keeps history.
- A single-batch task needs none of these unless it taught something reusable.

## 2.3 Local facts: one `LOCAL.md` per task, never in a repository

Host addresses, ports, jump hosts, key and password locations, shared tools and accounts, and per-machine limits belong to the user's machines, not to a project's repository. Keep them outside every repository, on each machine that runs agents:

```text
~/.agents/local/INDEX.md            one row per task: name, what it is, its repository or workspace, its LOCAL.md
~/.agents/local/<task>/LOCAL.md     everything a new session needs to reach and use this task's machines and tools
```

- **Read the index, then this task's `LOCAL.md`, before any remote work, device use, or dispatch.** At kickoff, if the task has none, create it and add its index row. Copy known machines from other tasks' files, then ask the user only for what is missing.
- **Never commit these files or copy their contents into a repository**, public or private: no addresses in docs, guides, scripts, or commit messages. Scripts read addresses from a local config file or environment variable. Repository docs only name the `LOCAL.md` path.
- Write where a password or token is stored. Never write its value.
- Do not rely on one agent's private memory for these facts. Other sessions and other agent products cannot read it. Point to the index from the global instructions each product loads, such as `AGENTS.md`.
- `LOCAL.md` holds: for each machine, the exact command to enter it and from which machine, its purpose, and what must not be done there; for each shared tool, where it is, which skill or README explains it, and its limits; paths outside the repository; the date last checked. Progress and methods stay in the repository (§2.2).
- Each `LOCAL.md` is complete on its own, so a machine may appear in several. When a fact changes, search the whole directory and fix every copy, then sync all machines and compare hashes.
- **Every brief carries the few lines its worker needs**: how to enter the machine, where the password file is, what not to touch. Do not assume the worker has read the file. A worker outside the user's machines, such as a web assistant, gets no addresses or credentials.
