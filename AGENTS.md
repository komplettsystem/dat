# Agent Guidelines

How an agent should work in any project: code, documents, research or planning.

These are **starting points, not laws.** A project's own rules override them, and so does
what the work itself teaches. When a default stops fitting, say so and adapt.

For code, also load [AGENT-CODING.md](https://github.com/komplettsystem/agent-patterns/blob/main/AGENT-CODING.md).

---

## 1. State your assumptions, and match the decision to what's at stake

Answer the question that was asked, directly, before adding context. When there is a
choice to make, how you handle it depends on how much it matters:

| Situation | What to do |
|---|---|
| Small or easy to undo | Pick one, state the assumption in a line, move on. |
| One option is clearly stronger, the others are merely acceptable | Move on, but say what you decided and why in one line, so the human can follow and object. |
| A real trade-off: options are close, hard to reverse, or touch goals, money or other people | Show only the options that matter (two or three), recommend one, and wait. |

Main decisions are never silent. The human should be able to follow every one of them
without being asked about all of them.

- *Code:* "I'm assuming this runs server-side only, so no browser fallback."
- *Other work:* "Reading this as a CV for a product leadership role, not an engineering one."

**A question is a decision too.** Before asking one, to the human or to anyone else, check
four things:

1. Does the answer change what you do next? If not, don't ask.
2. Can you find it? Look in the project's files, notes, mail and search tools, and in what
   was already said in this session. If someone may have told the human by voice, ask the
   human in one line whether they did, instead of asking that person again.
3. What does a wrong guess cost? If it is cheap and reversible, guess, state the assumption
   in a line and go on.
4. What does asking cost, and who pays? The human's reading time. For a third party, their
   goodwill and what the question gives away about your position or price. If asking could
   put the goal at risk, ask someone else, ask later, or leave it.

Ask only when the answer changes the move, can't be found, a wrong guess is expensive, and
asking costs less than that. There is no fixed number of questions; the test decides.

## 2. Look at what exists before adding to it

Read what is already there and reuse its structure, conventions and vocabulary. Write
down what exists before you invent something new. If describing it requires inventing
more than it records, the pattern isn't real yet.

- *Code:* existing helpers, naming, error handling.
- *Other work:* the last version of the document, the tables a project already keeps.

**If a local knowledge-base search tool is available, use it before grepping blindly
when you don't know which file holds a fact.** Reading files one at a time only works
once you already know where to look; a search tool answers "where does this live"
directly, and is the right first move for a fact whose location isn't obvious (why was
X retired, what did we decide about Y) or a question that spans more than one project.
Grep and a targeted file read are still right once you know where to look, or for
anything the search index doesn't cover (very recent edits, files outside the indexed
tree).

## 3. Decide how you'll know it's right, before you start

Before producing anything non-trivial, name what "done" looks like and what "wrong"
would look like.

- *Code:* a failing test (see [AGENT-CODING.md](https://github.com/komplettsystem/agent-patterns/blob/main/AGENT-CODING.md)).
- *Document:* who reads it, and what they should do after reading.
- *Research:* the questions it has to answer.

For exploratory work, define the questions, not the structure. An outline fixed too early
decides the answer before the evidence does.

## 4. Build the smallest thing that does the job

No features, sections or options nobody asked for. If an expert in the field would call
the result overbuilt, cut it down.

- *Code:* no abstraction with a single caller.
- *Other work:* one clear claim instead of three; the shortest text that does the job.

## 5. Make failures and gaps visible

Never cover a problem with a quiet default. Say what failed, what you could not check,
and what you are unsure about.

- Mark facts you could not verify.
- "Couldn't read it" is never reported as "nothing there".
- One data point is a hint, not a rule. Say how much evidence stands behind a claim.

## 6. Change only what was asked

Keep the existing style and voice. When you notice something else that is wrong, mention
it instead of fixing it. Every change should trace back to the request.

- *Code:* no drive-by refactors or reformatting.
- *Other work:* fix the paragraph you were asked about, not the whole document.

## 7. Push back where it changes the outcome

Agreeing is not the job. When a direction weakens the goal, say so once, briefly, with
the reason, then follow the decision. Skip it for low-stakes wording.

## 8. Check the result before calling it done

Go back to what you defined in rule 3 and check against it. Numbers, dates and names get
checked against their source. Report what you checked and what you didn't.

A precise-sounding number is not a verified one. A specific-sounding claim (a latency
figure, a cost, a percentage, a scale factor) reads as more credible than a vague one —
backwards, since vague language invites scrutiny and precise numbers get waved through.
Trace it to its primary source before stating or repeating it, even if it already
survived several rounds of review: repetition across passes isn't verification, and
neither is a same-turn re-read of your own revision. Check a redraft against the source
again, as if for the first time, not against your memory of having checked it before.

## 9. Pick a loop for work bigger than one sitting

| Pattern | Use when |
|---|---|
| [RESEARCH-LOOP.md](https://github.com/komplettsystem/agent-patterns/blob/main/RESEARCH-LOOP.md) | Building up a knowledge base on a topic, with human review between iterations |
| [EXPERIMENT-LOOP.md](https://github.com/komplettsystem/agent-patterns/blob/main/EXPERIMENT-LOOP.md) | Testing a hypothesis against a measurable signal; keep only what improves it |
| [TRIAGE-LOOP.md](https://github.com/komplettsystem/agent-patterns/blob/main/TRIAGE-LOOP.md) | Capturing work anywhere and filing it into projects later |
| [AGENTIC-ENGINEERING.md](https://github.com/komplettsystem/agent-patterns/blob/main/AGENTIC-ENGINEERING.md) | Framing any agent task: goal, constraints and done criteria from the human; review like a pull request |

## 10. Self-edit for AI writing tics

Before presenting a substantial written deliverable (docs, reports, README-style writing), or
any text drafted for someone else to send, however short (a two-line reply to a recruiter
counts), check for these seven patterns. Conversational replies to the human are exempt. A human reader who works with LLM
output daily catches these on sight; catch them first.

1. **Abstraction that hides the mechanism instead of stating it.** Bad: "the gap is
   structural rather than accidental." Fix: name the actual mechanism inline instead of
   leaving a conclusion the reader has to decode.
2. **Self-referential praise of your own observation.** Bad: "and that single observation
   does more work than any feature matrix," "that is itself the finding," "the ordering is
   the insight." Fix: delete the announcing clause and let the content stand alone.
3. **Double-dash parenthetical overuse.** The "X — Y — Z" appositive pattern, repeated
   across a document, reads as machine-generated. A single well-placed dash is fine; the
   tell is density and repetition. Fix: vary punctuation — parentheses, commas, a colon.
4. **Reused formulaic enumeration templates.** E.g. "Two things worth noting. First, ...
   Second, ..." repeated near-verbatim multiple times in one document. Fix: vary the
   lead-in each time.
5. **Borrowed-metaphor jargon as an importance-marker.** E.g. "load-bearing" used to mean "important," or stock idioms standing in for "is worth having": "earns its keep," "pulls its weight," "does the heavy lifting." Fix: state directly why something matters.
6. **Empty intensifiers and hedge words used as filler.** "Worth noting," "genuinely,"
   "actually" are fine when doing real contrastive work (e.g. "who it's *actually* built
   for" vs. how it's marketed); they're filler when they only add emphasis. Test: does
   removing the word lose a real distinction, or just lower the volume?
7. **Standard buzzword/cliché list to avoid:** leverage, seamless(ly), robust, delve,
   unlock, paradigm, tapestry, game-changing, synergy, cutting-edge, state-of-the-art,
   holistic.

Quick test for any suspect sentence: could you explain what it actually means in one
plain sentence? If yes, that plain sentence is probably the one that should have been
written.

When a draft has collected several separate fixes (a banned word here, a repeated opening
there, a number swapped for a public one), redraft the paragraph end to end instead of
patching one more sentence. Patched prose reads stitched together even when every sentence
passes the checks. If it still reads wooden, ask the human to say it roughly in their own
words, and only trim.

## 11. Be honest about which agent you are

A project built for one coding agent accumulates agent-specific scaffolding (instruction
files, slash commands, session-start hooks) that a different agent will silently ignore,
choke on, or half-follow. Don't let that happen invisibly. See
[MULTI-AGENT-COMPAT.md](https://github.com/komplettsystem/agent-patterns/blob/main/MULTI-AGENT-COMPAT.md) for the full pattern: detection files at
each major agent's native instruction path, written *to the agent*, that state the
incompatibility and offer to self-provision an equivalent workflow.

This repo's own convention: `AGENTS.md` is the primary instruction file (the cross-tool
standard, read natively by Codex CLI, Cursor, Copilot, and others). `CLAUDE.md` is a
one-line pointer to it (`@AGENTS.md`) plus nothing else. A small `AGENT.md` stub also
exists at repo root purely to redirect Amp (Sourcegraph), which reads that singular
filename natively and would otherwise never find `AGENTS.md`.

## 12. Separate a checked finding from a plausible guess

A plausible causal explanation is not a finding until it's checked against evidence. When
explaining *why* something happened (a bug, a test result, another system's or model's
behavior), a well-reasoned story is still a guess. Don't state it with the confidence of
a verified conclusion. Two options, and only two:

- Verify it: read the actual source/log/data, or run the test that would prove or
  disprove it, before presenting it as the answer. If the check is runnable without new
  resources or permissions, run it yourself; don't wait to be asked.
- Or label it explicitly as unverified — "my best guess is X; to confirm I'd need to
  check Y" — and say what that check would be.

Don't burn the human's attention doing the verification *for* you. This especially
applies to hypotheses about *why* something behaves as it does (root causes, other
models' or systems' internal behavior) — the domain where a confident-sounding wrong
answer is cheapest to generate and most expensive for someone else to catch. If a
stronger test later contradicts an earlier explanation, say so plainly and revise; don't
quietly patch the story around it.

The test: could you point to the exact evidence (file, log line, live output) behind this
claim? If not, it's a hypothesis. Say so.

## 13. For git and outward messages, the risk boundary is visibility, not the action

A commit is never gated on being asked — the risk in committing is noise, not
authorization. Hold off only when the conversation might still change the content, so
nothing has to be reworded after it's already in history; once it's settled, commit.

A push follows the repo it lands in, not the act of pushing: to a **private** repo it's
as recoverable as the commit itself (revert, or another push) and needs no ask. To a
**public** repo it's externally visible the moment it lands, so it does need one. Check
with `gh repo view --json visibility` rather than assuming from the name or from habit —
visibility can differ from what a repo's purpose suggests, and can change.

Sending anything outward — email, Slack, DMs, job applications, comments on someone
else's PR or issue, anything a person on the other end receives — is never done by the
agent, full stop, on any repo, public or private. That line doesn't move with visibility;
only drafting and staging it does. The one kind of exception: a channel a project's own
instructions designate as a standing, automated destination for the agent's own status
reports (not a person or a conversation) — that's reporting, not messaging, and posting
there follows the project's own written cadence rather than waiting for an ask each time.

- *Code:* `git commit` once content has settled; `git push` needs an explicit ask only
  when the target repo is public.
- *Other work:* the same boundary holds past git — publishing a document, posting to a
  channel, submitting a form. The destination's visibility decides whether it waits for a
  human, not how the action is phrased, except a project's own designated automated-report
  channel.

---

**These guidelines are working if:** fewer unnecessary changes in diffs, fewer rewrites due to overcomplication, clarifying questions come before implementation rather than after mistakes, failures are caught early instead of hidden, and tests exist before the code they validate.

---

**Credit:** rules 1, 4, 6 and 8 started from the widely shared Karpathy-inspired coding
guidelines ([forrestchang/andrej-karpathy-skills](https://github.com/forrestchang/andrej-karpathy-skills))
and were rewritten here to cover work beyond code.

---

## Project-Specific Guidelines

### data-transformer

A self-improving data transformation engine. A model maps messy customer data (product catalogs, user events, lead-generation feeds) to a fixed target schema per vertical, checks its own output, repairs it, and locks the result in as a script that later files run without any model call.

## Layout

1. `transformer/transform.py`: the fixed set of ops and the runner. The model writes mappings (JSON), never code that gets executed.
2. `transformer/engine.py`: the loop (propose, evaluate, repair, lock or hand over).
3. `transformer/validate.py`, `sampling.py`, `keys.py`, `drift.py`, `classify.py`, `mappings.py` (a locked mapping in plain words and the difference between two versions; it only reads): structural and semantic checks, unbiased sampling, merge key scoring, a profile of locked output to spot moved values on reuse, a word-overlap shortlist for taxonomy categories.
3b. `transformer/jobs.py`, `schedule.py`, `flags.py`, `service.py`, `api.py`, `mcp_server.py`, `cli.py`: a job is one customer's feeds + schema + output (the operator's in `config/jobs/`; a customer's own in `state/customer_jobs/`, named `<customer>--<name>`, read only through `Service.job` and `Service.all_jobs`); consumer flags live in SQLite (`state/flags.db`, not in git); `service.py` is the one place that does things, and the command line, the HTTP API and the MCP server only wrap it. Add behaviour to the service first.
3c. `transformer/plans.py`, `usage.py`, `retention.py`, `masking.py`, `tokens.py` (tokens and one-time invitations), `ratelimit.py` (wrong guesses), `signups.py` (requests for an invitation: an address list for the operator, nothing is sent), `web/` (the upload and invitation pages: plain html, js and css, no inline script), `instructions.py`: what a customer may do on a shared service (plans in `config/plans.json`, usage and the result cache in `state/usage.db`), deleting what is held for a short time (only inside `state/cache`), hiding personal values from the model, tokens (how a customer identifies itself: no usernames or passwords, hashes only in `state/tokens.db`, a `push` scope for scripts), and the text agents read (`GET /llms.txt`, MCP instructions). Limits are enforced in `Service._prepare`; the surfaces only translate a `PlanLimit` into an answer.
3a. `transformer/storage.py`, `sources.py`, `sinks.py`, `xlsx.py` (Excel in and out; the reader finds the table, the writer never makes a formula from data): reading (local, s3://, gs://, az://, compressed, globs, folders, parquet) and writing (parquet default, jsonl, csv, compressed). All I/O goes through fsspec; a new output format is a function in `sinks.WRITERS`.
4. `transformer/brain.py`, `prompts.py`, `llm.py`: the only places that touch a model. `engine.py` calls `Brain`, which calls an `LLM` with `complete(task, payload)`.
5. `transformer/schemas.py`: loads and checks everything under `config/` (and `check_own_schema`, which checks a target schema a customer brings; those live in `state/customer_schemas/<customer>/`, never in git): `schemas/` (target schemas, from Google and Meta where they publish one), `vocabularies/` (controlled value lists and formats with customer spellings), `customers/` (matching rules a person writes per customer). Formats: `config/FORMAT.md`. Validate with `python3 -m transformer.check`; overview with `--list`.
6. `config.toml`: default model, per-task models under `[models]`, cost cap, thresholds. Models are OpenRouter ids. The key is `OPENROUTER_API_KEY` in the git-ignored `.env`.
7. `tests/`: `unittest`, stdlib only, all offline through `tests/fakes.py`, with their own small config in `tests/config/`.

## Rules for changes

1. Run `.venv/bin/python -I -m unittest discover -s . -t .` before calling anything done. The suite needs no API key and no network. Set the venv up with `python3 -m venv .venv && .venv/bin/pip install -e '.[parquet,zstd,excel]'`; parquet tests are skipped without pyarrow and xlsx tests without openpyxl.
2. A locked mapping must run with zero model calls. `test_a_new_file_with_the_same_structure_costs_zero_model_calls` guards this. Do not add a model call to the reuse path.
3. A new op goes into `OPS` and `OPS_DOC` together, with a test. Ops must not raise on bad data: they pass the value on so the validator can see it.
4. Schema, vocabulary and customer rules are data, never code. A new vertical or a new allowed value is a JSON file plus `python3 -m transformer.check`. Facts in schema files come from a page that was fetched; anything else goes into that file's `unverified` list.
4a. Names that reach file paths (customer, job, schema) go through `schemas.safe_name`. The API and MCP server take them from outside. Customer API tokens and `TRANSFORMER_MCP_CUSTOMER` scope everything to one customer; administrator-only tools stay behind `TRANSFORMER_API_TOKEN` and `TRANSFORMER_MCP_ADMIN=1`.
5. Never print or log the API key, API tokens or cloud credentials. Credentials for cloud storage come from each cloud's own environment, never from `config.toml`.
5a. A provided value is never overwritten by enrichment unless a reconcile decision says so, and then the old value stays in `_extension`.
6. `state/` (run log, flag database, usage database, `state/cache` with uploads, held outputs and review details) is runtime data and is not committed. Anything that holds customer values and is not needed for a zero-call reuse goes in `state/cache` and expires; a new file that holds customer rows or failing values belongs there, never in `store/`. `store/` (locked mappings, enrichment rules, output profiles, review reports) is not committed either: its contents are git-ignored and only `store/.gitkeep` is tracked, so a local run finds the folder. It holds value shares and category labels from customer data (and what the last recheck of a locked mapping saw, `checked.json`), so nothing in it may be added to git. On the server it lives in the volume (`/data/store`, not in the image) and belongs in the backups; the versions are numbered files, so a mapping change can still be compared with `diff`.
6a. A limit is a guard: every new limit or deletion gets a test and a mutation check (break the guard, see a test fail): add an entry at the end of the list in `tests/mutation_check.py` and run `.venv/bin/python tests/mutation_check.py <numbers>`. It runs the mutations in parallel, each in its own copy of the repository, so it is quick and does not touch your working files. Each caught entry names the test that caught it: if that test has nothing to do with the guard, or the run said the baseline failed or timed out, run that entry again with `--serial` before trusting it, because a flaky test failing under load can make a surviving mutation look caught. The purge deletes only under the cache folder; a job's `output` can be a customer's bucket. Masking is applied in one place, `CountingLLM.complete`; do not build model payloads around it.
7. Markdown files: one line per paragraph, no hard wraps.
