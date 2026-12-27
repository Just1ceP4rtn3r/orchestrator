# Acceptance and review

Read this when writing acceptance rows, choosing the deciding check, or preparing a review. Section numbers match `SKILL.md`.

## 3. Upfront Functional & Visual Acceptance (Define Before Dispatch)

During planning—and always **before dispatching workers**—explicitly define the verification method and acceptance criteria for the task:

- **Proactively design what "done" looks like**: Identify the task's core objectives and the specific points being emphasized, then autonomously formulate concrete, observable pass/fail criteria that prove those core goals are met—do not rely on vague checks or wait for the user to spell out every verification step.
- **Prioritize functional and visual acceptance**: Design verification around real behavior and observable outcomes (e.g., end-to-end functional flows, live UI/visual inspection, screenshots/captures, rendered outputs, or real endpoint responses) that directly validate what matters most.
- **Forbid excessive test-case bloat**: Do **not** instruct workers to write sprawling or redundant test suites just for coverage theater. Keep checks lean, targeted, and high-signal—only add automated tests when strictly necessary to verify a core requirement or regression risk.
- **Embed criteria in the brief**: Include the exact verification method and required evidence (e.g., specific functional checks or visual captures) in worker briefs up front so execution aims straight at acceptance.

### Acceptance table (mandatory in every brief)

```markdown
| ID | Step    | Criterion (observable)                              | How to verify                         | Evidence          |
|----|---------|-----------------------------------------------------|---------------------------------------|-------------------|
| G1 | Gate    | App builds, opens, and the pairing screen is usable | install on the device, open it        | one capture       |
| D1 | DECIDE  | A first-time user pairs the device without help     | two fresh users, real device          | session notes     |
| F1 | Harden  | Changed setting is applied on the device            | set in app, read back from the device | readback log line |
| V1 | Harden  | Transition has ≥10 frames, no blank first frame     | contact sheet row R3                  | sheet.png         |
```

- Every row traces back to a line in the intent record.
- Functional rows are verified by a round trip on the real target (write, then read back from the device or server), never by "the UI accepted the input".
- Visual rows are checkable properties (count, shape, ordering, presence, timing), not adjectives. Quote the user's original words next to the property they were translated into.
- A row without evidence is not passed, whatever the worker claims. A row blocks only the step it belongs to (§3.2): an open Harden row never delays the deciding check.

### 3.1 Examples of deciding checks

| Kind of work | Usually the deciding check | Not a substitute |
|---|---|---|
| Feature people use | A fresh user reaches the result unaided | A script or bot reaches it; the code matches the spec |
| Integration or device | One real request makes the full round trip on the real target | Mocks, a successful build, a reachable port |
| Bug fix | The original failure, reproduced first, no longer happens | New unit tests pass |
| Performance | The real workload on the real hardware meets the target | A microbenchmark |
| Data migration | Real records survive the trip and read back equal, on a copy | Schema validation |
| Visual or creative | The person who judges it accepts one finished piece in its real setting | A checklist of sizes and colors |
| Research or analysis | The key number or claim holds on independent data | A polished report |

## 7. Evidence-Based Acceptance & Surgical Iteration

- **Accept on evidence, never on claims**: every acceptance row needs a concrete artifact referenced in the receipt.
- **Review happens once per batch, after the deciding check passes and before merge** (§3.2). Until then, check receipts yourself against the Gate rows only. Send the Reviewer the receipt paths, evidence paths, and changed-file list. After fixes, it re-checks only what changed. Its output contract:
  ```text
  verdict: pass | fail
  F1 pass  <one-line reason>
  V2 fail  <observed defect> -> <cell/file>
  gating: none | <file:line of new disable/fallback/timeout-lock code>
  deviations: none | <ruling needed>
  ```
  At most 10 lines. The Reviewer also scans the diff for defensive gating (§2.1 rule 5) and checks the receipt's `deviations`.
- **Visual evidence budget**: Workers deliver one contact sheet per review round (all frames/states in a labeled grid, long edge ≤1600px) plus a self-check against the acceptance table. The Reviewer opens individual captures as needed; the orchestrator reads only the Reviewer's verdict and at most the contact sheet. Never read frames or screenshots one by one in the orchestrator context.
- **Iterate with narrow delta briefs**: Collect every defect from one review into ONE delta brief that names the exact defect, the root constraint, and the acceptance row it fails. Avoid rewriting unrelated working parts.
- **Synthesize concisely for the user**: Present clear milestone summaries, highlight verified vs. unverified boundaries honestly, and escalate only true design/product trade-offs or irreversible actions to the user.
