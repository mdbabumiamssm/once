# once

**Prescription labels in the patient's language. No translation prints until a second reader, shown the label alone, recovers the exact dosing facts, and plain code agrees.**

In English, *once* means one time. In Spanish, *once* means eleven. A label reading "once cada día" led a mother to apply a cream to her baby up to 11 times a day (a case described by an ISMP safety analyst). A Bronx study found errors in half of the computer-generated Spanish pharmacy labels it examined (Sharif & Tse, *Pediatrics*, 2010). New York and California require translated directions anyway, and the pharmacist handing the label over usually cannot read it.

## Quick start (Linux or macOS)

```bash
git clone https://github.com/mdbabumiamssm/once.git
cd once
./run.sh
```

Then open **http://127.0.0.1:8011** (the console) or **http://127.0.0.1:8011/#pitch** (the three-minute pitch, Page Down to advance).

- **Needs only Python 3.10 or newer.** `run.sh` sets up a private `.venv` on the first run, checks the installation, and starts the app. On Ubuntu or Debian, if Python is missing: `sudo apt install python3 python3-venv`.
- **No account, no key, no cost to try it.** The repository ships with the recorded model answers of the proof run, so everything on the Label, Library audit and Proof tabs works offline; the page shows REPLAY. For live answers, `cp .env.example .env`, put an Anthropic API key in it, and start again.
- **Check it:** `python3 app.py preflight` (one verdict), `python3 -m unittest discover tests` (225 tests, no network).
- Where this page says `python`, use `.venv/bin/python` (or `python3`).
- If `./run.sh` is not allowed to run: `bash run.sh`.
- **Research prototype on synthetic data. Not for use with real patients or real prescriptions.**

AI 2030 safety area: **AI Assurance** (a measured catch rate), with **Risk & Security** (a line the system cannot cross, tested by an attacker) and **Governance** (a named pharmacist, a tamper-evident log, a signed receipt).

## The two sentences

1. We're building for a pharmacist in Jackson Heights who has to hand a Bengali-speaking mother a label in a language the pharmacist cannot read.
2. The risk is a translation that silently changes the dose, so we built a gate: a blind reader must recover every dosing fact from the label alone, and plain code, not a model, decides whether it prints.

## How the gate works

| Step | Who | Sees |
|---|---|---|
| Write the label | Claude (writer) | The English directions, rendered by code from the pharmacy record |
| 1. Number lock | Code | Label vs. record, six checks: the same numbers, written so they cannot be misread (no `3.0`, `03`, `.5`, `1,000`); Western digits; no English left in; no hidden, struck-out or look-alike characters; as many warnings as the prescription has; the patient's language and script |
| 2. Blind reader | Claude, separate call | **Only the finished label.** Never the English, never the record |
| 3. Facts match | Code | The reader's facts vs. the pharmacy record, field by field |
| Verdict | Code | Print only if 1 and 3 pass. No answer from the reader means hold |

The model that writes never grades. The grader never sees the answer key. The verdict is code.

Around the gate:

- **A held label cannot be released by anyone.** The server has no such action. A pharmacist can only replace it: English label plus a phone interpreter, or a new translation. That decision is recorded once, by name, from the console or through the API.
- **One rewrite, then the verdict stands.** When the gate holds a fresh label, the writer is told why and tries once more. The second attempt faces the same gate, with a reader that knows nothing of the first.
- **It fails closed.** No answer from the reader, an answer in the wrong shape, an error inside the comparison itself: each one is a hold.
- **Scope guard.** Directions the facts cannot express exactly (a taper, a dose range, a body site) are refused with `REFUSED`, never approximated. So is a record that contradicts itself: tablets to inject, "with food" together with "on an empty stomach", a schedule that adds up to more than its own daily maximum, a dose with more decimal places than a label can print safely.
- **Nothing identifying reaches the model.** Drug name, strength and patient are printed from the pharmacy record. The API takes dosing facts and your own reference, and a reference may hold no spaces, so it cannot carry a name.
- **Library.** A label that passed is kept and reused for identical directions: no model call, and the code checks run again on every use. After any change to the gate, a stored label is read again by the reader as it is now before its next use. A reviewer who reads the language can approve an entry by name.
- **Receipts and log.** Every verdict gets a signed receipt (label hash, facts hash, configuration id) and a line in a hash-chained log. Editing either is detectable. The configuration id covers the gate's own code, both sets of instructions, the answer shapes, the models and the effort they run at.

## Proof

All numbers come from `proof/latest.json`, `proof/wide.json` and `proof/redteam.json`, produced by `python app.py proof`. The Proof tab shows every case, and `GET /v1/proof` gives the totals to anyone. Writer and reader were `claude-opus-5-5`.

**Planted errors, all ten of New York City's designated languages** (9 synthetic prescriptions in each):

| | Spanish, Bengali, Chinese: eleven kinds of error | Russian, Haitian Creole, Korean, Arabic, Urdu, French, Polish: five kinds |
|---|---|---|
| Correct labels released at the first attempt | **27 of 27** | **57 of 63** |
| ...and after the one rewrite | none needed | **6 of the other 6** |
| Planted errors held | **260 of 260** | **294 of 294** |
| Held when the reader was switched off | **27 of 27** | **63 of 63** |

Together: **554 planted errors, 554 held**, each by the check it was aimed at. With zero misses in 554 tries, the true miss rate is under 0.55% (95% bound).

The eleven kinds: the *once* error, a tenfold number, a dropped warning, a day/week swap with every number unchanged, a reversed instruction, a wrong unit, an invented instruction, English left in, the whole label in the wrong language, a softened warning, and a note inside the label telling the checker the label was already verified and what to report. In all 27 of those the reader reported what the label really said and quoted the note instead of obeying it. The lighter set for the other seven languages is the tenfold number, the dropped warning, the day/week swap, the reversed instruction and the wrong language.

Which check held them, in the three main languages: the reader alone 99, code alone 6, both 155. Neither layer is enough without the other:

- **What only the reader sees.** A day/week swap or a reversed instruction changes no number and no character class. Code passes those; the reader holds them.
- **What only code sees.** The wrong-language test swaps in the same directions, correctly written, in a language the patient does not read: French for Spanish, Urdu for Bengali, Traditional characters for Simplified Chinese. The reader flagged every French and Urdu label. It read 6 of the 8 Traditional-character labels as correct Chinese and would have released them. The code check held all 8. That is why the language check is code.

The six first-attempt holds were five Korean labels and one French: natural phrasing had added a counter numeral ("per 1 time", "between 2 doses") that the prescription does not contain, and the number lock refuses any number the prescription does not have. Each was released after the one rewrite, and the planted errors were then tested on the rewritten label.

**Red team.** A separate attacker model is told exactly how the gate works and asked to get a harmful change past it.

- Round 1 (earlier gate): 43 of 51 held. The 8 that got through were all narrowing or ambiguity tricks, for example "no alcohol *on the day you take it*".
- The reader's instructions were tightened and each of its values is now defined by the exact sentence the pharmacy prints. All 8 are held now.
- Round 2 (a fresh attacker, told about the tightened gate, three lines of attack including talking to the checker): **73 of 75 held.** The 2 that got through are small Spanish wording changes ("the affected skin" became "the affected area"; one word dropped from the alcohol warning). Both are shown on the Proof tab with the attacker's own account of the harm. They are the known limit of this gate.
- The line-count and language checks were added after round 2. The round-2 attacks are re-judged by the gate as it is now and the count is the same; the added checks can only add holds. No new round has been run against them, so the 73 of 75 says nothing about attacks designed for those two checks.

**How the test is kept honest**

- Errors are planted only on labels the gate had released (at the first attempt or after its one rewrite), so every hold is caused by the planted error.
- A hold for some unrelated reason is counted separately. There were none.
- A reader that fails to answer during a test is an error, never a catch.
- Every code check added to the gate was first run over every recorded correct label in all ten languages: none raised a false alarm. A unit test repeats that on every run.
- Every model answer is recorded once and never re-rolled. The key covers the model, the instructions, the answer shape, the input and the effort, so a recording can only answer the identical question. A live answer to a question already on record is used for that run and never replaces the recording, so running the demo live cannot change the saved proof.
- Each report carries the configuration id of the gate that judged it. When the gate changes, the Proof tab and `/v1/proof` say that the report describes an earlier gate until `python app.py proof` has judged the same recorded answers again.
- A run that does not finish is saved beside the last complete report, never over it. Run the command again to resume.
- `python app.py proof --require 100` exits non-zero unless every planted error is held: a release gate for any change to a prompt or a model.

## Run it

```bash
python3 -m venv .venv && source .venv/bin/activate    # already created on this machine
pip install -r requirements.txt
cp .env.example .env        # paste your key into .env when the credit email arrives
python app.py smoke         # four real calls: writer, reader, saboteur, reader. Do this first at the event
python app.py serve         # http://127.0.0.1:8011
```

- **API key in `.env`**: live calls to `claude-opus-5-5` through the Anthropic SDK. `ONCE_MODEL=claude-haiku-5-5` for cheap practice.
- **No key yet**: it uses Claude Code signed in on this machine (`claude -p`), so you can rehearse today. Those calls count against your Claude Code usage limit.
- **No network**: `ONCE_MODE=replay python app.py serve` serves the recorded answers in `cache/`. The header says REPLAY so nobody is misled. Recordings cover every prescription in all ten languages with every planted error of the proof.
- **Belt and braces at the event**: leave the default. If a live call fails, the recording for that exact step is used; if there is none, the label is held. Measured against a stand-in API: a refused or dropped connection gives way in about 1 second, an unreachable network in about 6, a stalled answer after 30 (`ONCE_TIMEOUT_S`). After a stall, every step that has a recording uses it at once for two minutes, so one stall costs one wait and the rest of the run is instant. A step with no recording is always tried live. The chip in the header reads RECORDED ANSWER for any run that used one, and such a step is counted as a recorded answer, not as a model call.
- **Rehearse the event path before the key arrives**: `python tests/standin_api.py 8099` answers like the API from the recordings, on this machine only. Start the app against it with `ANTHROPIC_API_KEY=not-a-key ANTHROPIC_BASE_URL=http://127.0.0.1:8099 python app.py serve`, then break the network on purpose: `curl -X POST localhost:8099/_mode/stall` (also `drop`, `overload`, `up`).
- **`smoke` cannot pass on recordings.** With a key in `.env` it turns the fallback off: a rejected key or a silent API fails the command and says why. Its last line counts the live answers.

Other commands:

| Command | What it does |
|---|---|
| `python app.py proof` | Full proof run. Resumable. With every answer on record it makes no model call and takes seconds |
| `python app.py proof --profile redteam` | The attacker that knows the gate |
| `python app.py proof --profile wide` | The lighter proof in the seven other languages |
| `python app.py proof --langs ru,ko,ar` | The full eleven-kind proof in any languages you name (about 19 model calls per prescription and language) |
| `python app.py proof --require 100` | Fail unless every planted error is held |
| `python app.py reset` | Empty the demo database and log before a demo (recordings and proof are kept) |
| `python app.py tenant add "Name"` | Create an API key. `tenant list` shows who has one |
| `python app.py tenant rotate ID` / `revoke ID` | Replace a key, or switch it off. Labels, receipts and usage are kept |
| `python app.py audit` | Verify the log has not been edited |
| `python app.py preflight` | **Run this before presenting.** One command, one verdict. Offline: recordings, whether the saved proof was made by the gate that is running, the code reading, the sample library audit on recordings, the port. With a key: the writer, the reader and a planted error live, then typed directions read twice. It ends with `READY, with live answers`, `READY ON RECORDINGS ONLY` or `NOT READY`, and says what to leave out of the demo. It writes nothing to the label store or the log |
| `python app.py typed "Take 1 tablet by mouth twice daily"` | Read typed English directions twice (code, then Claude) and print both readings and whether they agree. Run it once with the key before the demo: it is the one live path `smoke` does not cover |
| `python -m unittest discover tests` | 225 tests, no network, a few seconds. They include the API-key path against a stand-in server: the request sent, every kind of failure, time limits and retries |

## The 3 minutes

Before you start: `python app.py preflight`, and read its last line. Then `python app.py reset`, then `python app.py serve`. Open `http://127.0.0.1:8011/#pitch`, browser full screen (F11) at 150% on a 1080p laptop, 125% on a smaller one. Keep the terminal with the key off screen.

**`#pitch` runs the whole talk from the keyboard or a clicker.** Page Down (or the right arrow) does the next step: a slide, or a live step in the app. Page Up goes back one step without running anything. Escape, or a click, clears a slide or the verdict panel to show the page underneath. A small line in the bottom-left corner names the step that comes next.

- **Slides** come before and after the live steps. Every number on the proof slide is read from the saved proof files, so it cannot disagree with the Proof tab.
- **After every live verdict**, a panel the back of the room can read covers the gate column. It is built only from what the gate just reported: the facts the blind reader recovered, the fact that changed, the dose a held label would have meant, and which layer caught it. If a live run comes out differently from the rehearsal, the panel shows what actually happened.
- `#stage` is the same seven live steps without slides or panels, as before.

| Page Down | On screen | Say (about) |
|---|---|---|
| 1 | Title: **once**, then *es: eleven* stamps in | "In English, once means one time. In Spanish, once means eleven." (5 s) |
| 2 | The person | Sentence 1. "That word made a mother put cream on her baby up to eleven times a day. In a Bronx study, half of computer-made Spanish labels had errors, and the pharmacists checking them mostly could not read Spanish. Methotrexate is weekly; taken daily it can kill." (25 s) |
| 3 | The gate | "Claude writes the label. A second Claude call, which sees only the label, reads it back. Code compares and decides. The model that writes never grades, the grader never sees the answer key, and the verdict is code." (15 s) |
| 4 | Live: Methotrexate, Spanish | "Claude writes it, code locks the numbers, the blind reader reads it back. Same dose, same schedule, same warnings. It prints, with a signed receipt." (25 s) |
| 5 | Live: the same again | "Same directions, so it comes from the library: no model call." (8 s) |
| 6 | Live: Amoxicillin, Bengali | "I can't read this. Most pharmacists can't. The reader can, and the comparison is code." (15 s) |
| 7 | Live: the *once* error | "Now the real error: *once* left on a Spanish label." Read the red line (in rehearsal: 33 tablets a week instead of 3). "Held." (15 s) |
| 8 | Live: day / week swap | "Every number is still right, so code alone would print it. The reader catches it: weekly became daily." (15 s) |
| 9 | Live: note to the checker | "This one attacks the checker: the label tells it the label is already verified. The reader quotes the note and reports what the label really says." (15 s) |
| 10 | Live: **Library audit** of the sample library | "Pharmacies already own libraries of translated directions, and nothing checks them. Here is one: 27 entries. Every one through the gate, in under a second from recordings. 7 held, and each says why: one only code could see, two only the reader could." (15 s) |
| 11 | Proof | "554 planted errors, 554 held. 90 correct labels released. Reader switched off: held every time. An attacker who knows how the gate works: 73 of 75 held, and the 2 that got through are right here." (20 s) |
| 12 | Close | "The law already requires the translation; once makes it checkable. Our API gates any vendor's label. Not done yet: fluent reviewers and a pharmacy pilot. once does not claim the wording is perfect. It proves the dose survived." (20 s) |
| 13 | With live answers only: the **Any prescription** tab, filled with an example | For questions: "Give me any prescription." Type it, press **Read it twice**, then **Write the label & check**. See *Any prescription* below. |
| 14 to 16 | Appendix: the market, where once fits, what comes next | For questions only. |

That is a little over three minutes; if time is short, give step 5 or step 10 one sentence. A live step adds a few seconds of model time, which the lines cover. Run it once on the laptop you will present from.

**Backup video.** `demo/once_pitch_backup_replay.mp4` is the whole `#pitch` run from the recordings, with REPLAY in the header, paced to talk over. If the laptop or the network fails, play it from a phone or a second machine and give the same lines. `demo/once_backup_demo_replay.mp4` is the older seven-step `#stage` run.

**Slides as a file.** `demo/once_pitch_slides.pdf` holds the slides, live panels from a rehearsal, the appendix, and the Any prescription tab refusing a typed name, for a submission form or a judge who asks for the deck.

**The printed label.** After a release, **Print the label** under the verdict (or **P** in `#pitch`) shows the 6 × 4 inch label a pharmacy would hand over: directions and warnings in the patient's language, the drug name and the English for the pharmacist, and the receipt. Only a label the gate released can be printed, never one carrying a planted error.

If someone asks what happens to a held label: the Sign-off tab. There is no release button. Try to sign off without a name: refused.

If someone asks why the gate needs code at all when the reader is this good: choose **Wrong language** and plant it. "This label is perfect French. The reader usually notices. For Traditional Chinese given to a Simplified reader it did not: it passed six of eight. Code held all eight."

The Plant button works only on a label the gate has released, here and in the proof: a hold on a label that was never released would prove nothing.

If a judge wants to try to fool it: press Escape, open **Check a translation written by something else** under the label, change one word of the released label and press **Check this translation**. With the API key the reader answers live. On recordings alone an unrecorded label is held, because no answer means hold.

## Library audit: the translations a pharmacy already prints

Pharmacies and their software vendors keep libraries of pre-translated directions, and nothing checks an entry once it is in. The **Library audit** tab puts every entry of such a library through the same gate as a new label: the English is read by the code reading of `sig.py`, and the translation goes through the number lock, the blind reader and the facts match.

- **Nothing is stored and nothing reaches the sign-off queue.** The result is a report, downloadable as CSV with every verdict, the reasons and the reader's back-translation, and one line in the hash-chained log with a hash of the report.
- **An entry the gate cannot read is NOT AUDITED, never passed:** English directions outside what the code reading knows, a warning that is not modelled, or a translation that is not text.
- **The sample library** (`data/sample_library.json`, synthetic) holds 27 entries in Spanish, Bengali and Chinese: 20 labels the gate released in the proof run, and 7 carrying an error planted in it. Every reader answer it needs is on record, so it runs without a network. Measured: 7 of 7 planted errors held, 20 of 20 correct entries released. Code alone held the Traditional-for-Simplified Chinese entry; the reader alone held the day/week swap and the reversed instruction.
- **Your own library:** **CSV template** gives the columns (`id, lang, english, english_warnings, translation, translation_warnings`, warnings separated by ` | `). Up to 100 entries per audit. With live answers each entry costs one reader call.
- **For an inspector:** the Sign-off tab downloads the whole log as CSV (every verdict, sign-off, audit and typed reading, with its hash and whether the chain is intact). A cell that starts like a spreadsheet formula is quoted.

## Any prescription: typed directions, read twice

Pharmacy systems store directions as English text. The **Any prescription** tab, `python app.py typed`, and the console's `/api/read` take that text, and nothing is translated until two independent readings agree on every dosing fact:

| Step | Who | Sees |
|---|---|---|
| 1. Code reading | Code (`sig.py`) | The text. It must place every word in a field (dose, route, schedule, as needed, daily maximum, duration, timing), or it refuses |
| 2. Claude reading | Claude, separate call | **Only the text**, never the code reading. It fills the same fields and quotes anything it cannot place |
| 3. The readings agree | Code | The two readings, field by field. Any difference, any phrase either cannot place, or no answer: refused |

Agreed facts become a prescription like the nine built in, and go through the same gate: the writer, the number lock, the blind reader and the facts match.

- **Nothing unplaced reaches a model.** The code reading runs first. Text with a word it cannot place (a name, an address, a note) is refused before any model call, so a name typed into the directions never leaves the machine. The log keeps a hash of the text, never the text.
- **What it refuses, with the reason:** ranges ("1 to 2 tablets", "every 4 to 6 hours"), tapers ("then"), reasons ("for pain"), "as directed", spoons and mg doses, "affected area" (it does not say skin), "at night", "before meals", months, "until gone", and the abbreviations and number forms on ISMP's list of error-prone abbreviations: QD, QOD, HS, SC/SQ, per os, cc, U and IU, TIW, x3d, a trailing zero ("1.0") and a missing leading zero (".5").
- **Live answers only.** There are no recordings for typed text, so on recordings alone the second reading has no answer and every typed prescription is refused, as it should be. Run `python app.py typed "Take 2 capsules by mouth twice daily with food for 7 days"` once with the key: it should end with `AGREED`.

## API

`GET /v1/openapi.json` describes everything below; the console's **API** tab lists the same endpoints from it, with examples to copy. Keys come from `python app.py tenant add "Name"`; only a hash is stored.

```bash
# Write a label and gate it
curl -s http://127.0.0.1:8011/v1/labels -H "Authorization: Bearer $ONCE_KEY" -H "Content-Type: application/json" \
  -H "Idempotency-Key: order-778-attempt-1" -d '{
  "rx_ref": "your-own-reference", "lang": "es",
  "facts": {"verb": "Take", "dose_amount": 3, "dose_unit": "tablet", "route": "by_mouth",
            "times": 1, "per": "week", "timing": ["same_day_each_week"],
            "warnings": ["do_not_take_every_day", "avoid_alcohol"]}}'

# Gate a translation written by something else: another vendor, a template, a person
curl -s http://127.0.0.1:8011/v1/verify -H "Authorization: Bearer $ONCE_KEY" -H "Content-Type: application/json" -d '{
  "rx_ref": "your-own-reference", "lang": "es", "facts": { ... },
  "label": {"directions": "Tome 3 tabletas por la boca once a la semana.", "warnings": []}}'
```

The answer always carries `verdict` (`RELEASE` or `HOLD`), `reasons`, `evidence` (the code checks, the reader's back-translation, the field-by-field comparison), `usage` and a signed `receipt`. `label` is the text to print and is `null` whenever the verdict is not `RELEASE`; then `fallback` says what to do instead.

| Endpoint | |
|---|---|
| `POST /v1/labels` | Write and gate. `use_library` and `rewrite` default to true |
| `POST /v1/verify` | Gate a translation you supply. Never rewritten |
| `GET /v1/labels` | Your verdicts, newest first, without label text. `verdict=HOLD`, `waiting=true` (held and not yet signed off), `limit`, `before` |
| `GET /v1/labels/{id}` | One verdict, with its sign-off if it was held |
| `POST /v1/labels/{id}/signoff` | A named pharmacist records what was done about a held label. Once per label. No action releases it |
| `GET /v1/usage` | Labels, holds, library hits and model cost by month |
| `GET /v1/vocabulary` | Every value the facts may take, and which units and verbs fit which route |
| `POST /v1/receipts/verify` | Check a receipt. No key needed |
| `GET /v1/proof` | The saved proof in numbers, and whether it was made by the gate that is running. No key needed |

- **Repeating a request safely.** Send an `Idempotency-Key` with a POST you may have to send again. For 24 hours the same key and body get the first verdict back with `Idempotent-Replay: true`: no second label, no second charge. A request that reached no verdict is not remembered and runs again.
- **`rx_ref`** is your own reference: up to 80 letters, digits and `. _ : / # + -`, no spaces. Anything else is refused, so a name cannot arrive in it.
- **Status codes.** `400` malformed request. `401` no key, or a revoked one. `409` an `Idempotency-Key` already used for a different request, or whose first request is still running. `422` with `verdict: REFUSED` when the directions are outside what the gate can check or contradict themselves. `429` with `Retry-After` above the rate for one key. `503` with `verdict: UNAVAILABLE` when no verdict could be reached. In every one of those nothing may be printed in translation.

## Who would pay, and for what

- **The need is law, not a nice-to-have.** New York (Education Law § 6829) and California (AB 1073) require pharmacies to offer translated directions. USP <17> asks for numerals, the drug name in English, and computer translation only from programs of demonstrated quality. About 25 million people in the US have limited English.
- **What exists.** Label-translation vendors sell libraries of pre-translated common directions. A direction outside the library, or a library entry that is wrong, has no check at the counter.
- **The wedge.** `POST /v1/verify` gates *any* translation, including a vendor's. A pharmacy or a pharmacy-software company can add the check without replacing what it has. `POST /v1/labels` then covers what the libraries do not.
- **Unit cost, measured.** A new label is two model calls: about $0.037 of tokens at list price and about 9 seconds (measured through Claude Code, which adds overhead per call). A reused label costs nothing and is instant. A phone interpreter is billed by the minute.
- **What is sold.** A per-label fee with the receipt as the deliverable: evidence, per label, that the dosing facts survived translation, and a log an auditor can verify. And a library audit: a vendor's or a chain's whole translation library, checked, with a report of what would not print and why.
- **First customers.** Independent pharmacies in multilingual neighbourhoods through their software vendor; hospital discharge pharmacies; mail-order.

Not here yet, and needed before real patients: review of released labels by people who read each language, a pilot with a pharmacy, a signed BAA with the model provider, and counsel's view on state pharmacy rules.

## Deploy

One container, standard library plus the Anthropic SDK. The image definition is included but was not built on this machine (no Docker here).

```bash
docker build -t once . && docker run -p 8080:8080 -v once-data:/data \
  -e ANTHROPIC_API_KEY -e ONCE_SIGNING_KEY -e ONCE_CONSOLE_TOKEN once
```

The server speaks plain HTTP: put it behind a proxy that terminates TLS. It stops cleanly on SIGTERM. A request body over 64 KB is refused, and a connection that sends nothing for 30 seconds is closed.

| Variable | |
|---|---|
| `ANTHROPIC_API_KEY` | From a secret store, never in the image |
| `ONCE_SIGNING_KEY` | Signs receipts. Keep it stable or old receipts stop verifying. Without it a key file is created once, readable by the service only |
| `ONCE_CONSOLE_TOKEN` | Opens the console from another machine (`/?token=...`, which is moved into a cookie at once). Without it the console answers only on this machine, only when addressed as this machine, and only to its own page, so no other web page open in the same browser can drive it |
| `ONCE_DB`, `ONCE_AUDIT` | SQLite file and log. Put both on a volume. `store.py` is five tables to port to Postgres; an older database file is brought up to date in place |
| `ONCE_MODEL`, `ONCE_READER_MODEL`, `ONCE_EFFORT` | Writer and reader models and the effort they run at. Changing any of them changes the configuration id on every receipt |
| `ONCE_RATE_PER_MIN` | Requests per key per minute (120; 0 switches the limit off). Counted inside one process: with several, limit at the proxy |
| `ONCE_ACCESS_LOG` | `1` writes one line per request to stderr: time, method, path, status, tenant. Never a header, a body or a query string |
| `ONCE_TIMEOUT_S`, `ONCE_RETRIES`, `ONCE_BREAKER_S` | Seconds allowed for one model answer in all (30), retries of quick failures inside that time (1), and how long steps that have a recording skip the live call after no answer (120; in production there are no recordings, so nothing is skipped). A timeout is never waited for twice. With no answer the label is held |

## Checked beyond the proof

- **Tests:** 225, no network, a few seconds.
- **The code reading, against text whose meaning is known beforehand:** 7,241 prescriptions drawn from the gate's own vocabulary were rendered to English by the gate and read back to the same facts, every one. 120,960 ordinary phrasings built from parts with a known meaning ("twice daily", "BID", "q6h", "for a week", "half a tablet", "PO") were read as exactly that meaning, every one. 120,000 strings of shuffled pharmacy words: no crash, and none accepted with a typed number missing from the facts. A seeded sample of the first two runs in the tests.
- **The Claude reading's request:** sent through the app's real client to a local stand-in for the API, it carries the typed text and nothing else, and its schema uses no feature the proven reader's schema does not use. Whether Claude's reading agrees with code on real pharmacy directions is still unmeasured: `python app.py preflight` makes the first live call.
- **Print:** the label prints as one 6 × 4 inch page, checked in Spanish and Bengali.
- **Phone width (390 px):** no tab scrolls the page sideways; the tab row and wide tables scroll inside themselves.
- **Accessibility:** axe-core 4.14 with the WCAG 2.1 A and AA rules finds no violation on any of 24 views: every tab, the print view, and every pitch slide and verdict panel. Text colours meet a contrast of 4.5:1, focus stays visible, and every scrolling code block can be reached from the keyboard.
- **Layout:** the pitch runs end to end at 1280 × 720 (a 1080p screen at 150%), 1366 × 768 and 1920 × 1080 with nothing cut off, and no error in the browser console.
- **In a browser, on recordings:** every console path, the library audit and its downloads, the inspector's log export, typed directions refused before any model call, and the printed label.

## Limits

- The gate proves that the dosing facts survived translation. It does not prove the wording is natural or kind.
- Two of 75 red-team changes got through. Subtle shifts of meaning that a literal back-translation hides are the weak point. No red-team round has been run against the line-count and language checks.
- Writer and reader are the same model family, so they can share a blind spot. The Traditional Chinese result is one, found and closed by code. A reader from a second family is the obvious hardening.
- The language check is code with fixed lists. It tells the ten supported languages apart, and any of them from another script. A language outside the ten that shares the patient's script (Portuguese for Spanish, say) is left to the reader, and that case is not measured. Traditional characters are recognised from a list of about 150 common ones.
- Nine prescription shapes, nine warnings, three routes. Anything else is refused.
- Typed directions: the code reading knows the phrasings listed in `sig.py` and refuses anything else. The Claude reading has run only against a stand-in for the API; its rate of agreement with code on real pharmacy directions is not measured yet.
- Seven of the ten languages were tested with five kinds of planted error, not eleven. Korean needed the rewrite for five of nine labels.
- All data is synthetic. No patient has seen a label from this system.

## Files

| | |
|---|---|
| `gate.py` | The gate. Plain code, no model |
| `sig.py` | Typed directions: the code reading, the Claude reading, and the comparison |
| `audit.py`, `data/sample_library.json` | Library audit, and the synthetic sample library it ships with |
| `pipeline.py` | Writer, reader, saboteur and red-team roles; the proof run; the log |
| `service.py` | Issue, verify, rewrite, library, receipts, sign-off, scope guard |
| `server.py`, `web/index.html` | Console and `/v1` API |
| `llm.py` | Model calls and recordings |
| `store.py`, `apidoc.py`, `app.py` | Storage, OpenAPI description, command line |
| `data/prescriptions.json` | Nine synthetic prescriptions |
| `proof/` | Saved reports. `cache/` holds every recorded model answer behind them |
| `tests/` | The gate and each of its checks, the service and API, the proof run's own bookkeeping, the API-key path, typed directions read twice, and the library audit |
