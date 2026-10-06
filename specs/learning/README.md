# Daily Learning Record — the convention

One file per day: `specs/learning/YYYY-MM-DD.md`. This is the *engineering journal* — what we
learned, what surprised us, what broke and how we caught it. It is deliberately **not** a second
source of truth.

## The one hard boundary

| Artifact | Owns |
|---|---|
| `specs/requirements.md`, `specs/design.md` | contracts + decisions and their reasoning (authoritative) |
| `specs/features/<name>/` | per-feature spec + task ledger + Phase 4 findings |
| `specs/tasks.md` | the board — task state only |
| **`specs/learning/YYYY-MM-DD.md`** | **the narrative: what we learned today, in plain words, and the honest record of what went wrong** |

Never copy a decision or a schema into the journal — **link to it**. If the journal and the specs
disagree, the specs win and the journal is wrong.

## The six sections (same shape every day)

1. **Done** — what actually shipped/ran, in one line each. No prose.
2. **Learned** — concepts, each as *plain words first → then the technical term*. This is the
   section that makes the record worth keeping six months from now.
3. **Decisions** — what we chose and the one-line why. **Link** the spec/decision id (e.g. `D-19`).
4. **Bugs & mistakes** — the gold. What broke, how we *found* it (test / logs / live demo), and the
   guardrail that now makes that class of bug loud or impossible. Include our own mistakes —
   especially the ones the live environment caught that the tests didn't.
5. **Proof** — the evidence: test counts, log lines, live output. A claim without evidence is a guess.
6. **Open threads** — what's blocked, what's parked, what's next.

## Rules

- **No secrets, ever.** Not a token, not a key, not a `.env` value. (`.gitignore` already enforces
  `.env`; this rule is for anything pasted into prose.)
- **One file per calendar day.** Multiple sessions in a day append to that day's file.
- **Small is fine.** Five honest lines beat a page of padding. Skip a section if it's genuinely empty
  (`_none today_`), never fake one.
- **Commit the day's file at end of day** so the history doubles as a timeline of the project.