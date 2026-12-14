# Invoice Loader (Approvals)

Staff upload a vendor invoice (or a spreadsheet of titles to order), check what was read from
it, and the system creates the FOLIO orders and instances, and optionally an invoice. A person
confirms everything first: **nothing is sent to FOLIO until someone clicks "Create in FOLIO"
on the last screen.**

## The three screens

| Screen | What happens |
|---|---|
| 1. Upload File | Staff pick the file and how it should be read (see below). FOLIO is not asked anything yet. |
| 2. Review | One screen. At the top, what applies to the whole order: **vendor**, **default fund**, selector, currency, two **administrative notes** for every new instance, and a box to also create an invoice (with its number and date). Below, one row per book with every value in it (ISBN, title, author, publisher, place, year, pages, languages, quantity, price, fund): fix it, or remove it with the trash icon. The card uses the whole window (up to 1880px); on a narrower screen the table scrolls sideways. FOLIO is asked whether the vendor and funds exist when the user clicks Next step. |
| 3. Confirm | Exactly what will be created, every value as it will be sent. **Create in FOLIO** makes one order per book (each makes a **new** instance) and, if asked for, the invoice. When it is done, **Download report (CSV)** lists every PO number, instance HRID and instance link. |

Every screen after the first has a **Previous step** button. The buttons stay on screen however
long the list of lines is.

**Shipping, tax and other charges are not created.** Staff add them to the invoice in FOLIO
by hand. A PDF's charges are shown as a reminder only, so the FOLIO invoice holds the books
and its total will differ from the vendor's by those charges.

**Vendors and funds are searched, not listed.** There are thousands of vendors and hundreds
of funds, so those boxes search as you type (`GET /suggest/vendors?q=...`, at most 15
matches, from a list read from FOLIO and kept in memory; see `choices.py`). The vendor box
also suggests a vendor from the file's name or the vendor name found in a PDF. A code typed
in full is accepted and checked in FOLIO.

**The subtotal check is live.** For PDFs that print a subtotal, the review screen shows the
lines against it, recalculated after every edit and removal.

## Which parser reads a file

**Staff choose**, on the upload page, between three readers. Picking a file pre-selects
the one that fits its type, but nothing is chosen until then and the page refuses an
upload with no choice, so a PDF is never sent to Claude unless someone chose that. A
reader given the wrong kind of file says which one to choose instead.

* **Spreadsheet with standard columns** (`xlsx-columns`): Title and Price columns. ISBN, Author (or
  Author(s)), Publisher, Place, Year, Pages, Language and Quantity (or Qty) are
  optional (one copy when there is no Quantity column); the
  upload page lists them (from `COLUMNS` in `parsers/xlsx_columns.py`, the one place to
  change them), and so does the error when a file's headers are not recognised. A file
  with a repeated header, or a column that mentions ISBN without being plainly "ISBN",
  is refused rather than read with its ISBNs lost.

  Every line makes a new instance; FOLIO is never searched for an existing one. After
  each order opens, the instance gets Place, Year, Pages ("476" is sent as "476 pages")
  and Language where FOLIO left them empty, plus the library's statistical code
  (`folio_defaults.STATISTICAL_CODE_ID`) and the order's two administrative notes.
  Publisher and Year also go on the PO line. Staff can see and edit every value on the
  line's row of the review screen, and the confirm screen shows every value as
  it will be sent. Language names become MARC codes (`parsers/languages.py`); a name not listed
  there is shown on the line and left off the instance. Cells reading "n/a" count as
  empty.
* **A vendor's own format**: a list of vendor readers, each shown with its file type.
  Today: **Kenny's (.xlsx)** (`parsers/kennys_xlsx.py`): the invoice number and date
  from the top block, ISBN / author / publisher split from their one cell, each line's
  fund (`FUND` + "-SUL") and location (`LOCATION` mapped to a FOLIO location code in
  `LOCATIONS`), postage as a reminder; a line at no charge is kept with a warning, and
  the notes column is ignored. A line's location is looked up in FOLIO by code before
  anything is created; a line without one uses `folio_defaults.LOCATION_ID`.
  **OISSA (.xlsx)** (`parsers/oissa_xlsx.py`): one citation per book ("Chekh A.
  Title. -Place: Publisher, 2024. - 504 s."), split by rule, no AI: first author, the
  title without its description or compiler, place, publisher, year, pages; the invoice
  number (its date has no day, so staff enter it), the subtotal, postage as a reminder.
  No ISBN or language. A citation that cannot be split is kept whole with a warning.
  **Reprag (.xlsx)** (`parsers/reprag_xlsx.py`): the price after
  discount, the invoice number as staff enter it ("02/2024 (7315)" -> "220247315"), the
  date from "In Prague, January 8, 2024", postage as a reminder, the first author only
  (editors' names turned around), pages "168 (nečísl.)" sent as "168 pages", no language.
  And **Hogarth (.xlsx)** (`parsers/hogarth_xlsx.py`), Hogarth's own spreadsheet,
  which can hold several invoices. **One upload makes one draft per invoice number**;
  review and confirm show "Invoice 1 of 6 from this file" with links to the others, and
  each is created in FOLIO on its own. Its invoice date is never filled in: Hogarth
  writes dates day first and Excel may have swapped day and month, so the review screen
  names the probable date and staff enter it from the PDF. A file whose name
  looks like a vendor's (`filename_prefixes`) gets a hint on the review screen when
  another reader was chosen. Adding one: `parsers/README.md`.
* **PDF invoice, read by Claude** (`claude-pdf`): any PDF, including scans. One request
  per PDF, with a fixed JSON schema as the required answer format (structured outputs,
  `SCHEMA` in `parsers/claude_pdf.py`), so the answer always has the same structure. Its
  lines get the same fields and clean-ups as a spreadsheet's (publisher, place, year,
  pages, languages; one person per author; language only when the invoice prints it)
  and go through the same review screen and checks.

The command-line tool (below) uses the reader named with `--parser`; without it, Claude
for a `.pdf` and the standard spreadsheet reader for anything else. Whatever
the parser, the same warnings are added (bad ISBN check digits, repeated ISBNs, prices that
disagree with line totals) and a person reviews every line. The invoice's printed subtotal is
checked live on the review screen instead (`validation.reconcile`).

## Files

```
main.py                     registers the plugin with Airflow
apps/invoice_loader_approvals_view.py   the web pages, and the vendor/fund search endpoint
templates/invoice_loader_approvals/     wizard.html (layout), upload.html, review.html, confirm.html
parsers/                    reading invoices. README.md here explains adding a vendor
  __init__.py               the readers staff choose between, and the file-type check
  base.py                   ParseResult, ParseError, and the shapes every parser returns
  xlsx_columns.py           spreadsheet parser
  claude_pdf.py             Claude: the prompt, the API call, checking the answer
  checks.py                 sanity checks run on every parse
  __main__.py               command-line tool for trying a parser
  _template.py              copy this to write a new parser
choices.py                  the vendor and fund lists: loaded in the background, searched, never put in a page
validation.py               what the review screen checks; the subtotal check; the confirm numbers
payloads.py                 builds the JSON sent to FOLIO. No network. Read this for "what do we send?"
folio_defaults.py           library-wide FOLIO ids (location, acquisition method, ...) and tag
folio_load.py               the loader: calls FOLIO, resumable, records progress
drafts.py                   draft files on disk
settings.py                 where settings come from
```

## Setup

Python packages: `anthropic` and `openpyxl` (declared in `pyproject.toml`; refresh the lock files).

Settings. Each is read from an environment variable first, then from an Airflow Variable:

| Name | Default | |
|---|---|---|
| `ANTHROPIC_API_KEY` | none | Needed for PDFs: the Stanford AI API Gateway key (or a direct Anthropic key). Store it as an Airflow Variable. |
| `INVOICE_CLAUDE_BASE_URL` | `https://aiapi-prod.stanford.edu` | Stanford's AI API Gateway, which passes Anthropic's Messages API through; the key goes as `Authorization: Bearer`. For a direct Anthropic key (`sk-ant-api...`), set `https://api.anthropic.com`. |
| `INVOICE_CLAUDE_MODEL` | `claude-sonnet-5-5` | The model the Stanford gateway key can use (`GET /v1/models` lists them). |
| `INVOICE_CLAUDE_EFFORT` | `medium` | `low`, `medium`, `high`, or `none` to leave it unset. |
| `INVOICE_CLAUDE_MAX_TOKENS` | `32000` | Room for the answer plus any thinking. |

Drafts live in `/opt/airflow/data-export-files/invoice_loader_approvals/drafts` (`DRAFTS_BASE` in `drafts.py`).

The ids in `folio_defaults.py` come from production sample records. UUIDs differ between
FOLIO environments, so on a test tenant the check when the user clicks Next step on the review screen tells you
which ones to change.

## Debugging by hand

Everything is a plain file, named by the draft's id, in the drafts folder:

| File | What it is |
|---|---|
| `<id>.json` | The draft: what the user sees, and load progress. Open it in any editor. |
| `<id>.source.pdf` / `.xlsx` | The file that was uploaded. The review screen links to it. |
| `<id>.parse.json` | **What was sent to Claude and what came back**, plus token counts. |

**A PDF was read wrongly.** Open `<id>.parse.json`. `reply` is Claude's exact words,
`messages` is what it was asked, `stopReason` why it stopped, `usage` the tokens used, and
`parsed` what the review screen was given. To re-run without the web app:

```
python -m libsys_airflow.plugins.invoice_loader_approvals.parsers <id>.source.pdf
python -m libsys_airflow.plugins.invoice_loader_approvals.parsers <id>.source.pdf --show-request   # sends nothing
python -m libsys_airflow.plugins.invoice_loader_approvals.parsers <id>.source.pdf --debug-file /tmp/x.json
```

To change what Claude is told, edit `PROMPT` or `VENDOR_NOTES` in `parsers/claude_pdf.py`
(one line per vendor), then re-run the command above on the same file.

**An upload failed.** The error on the page says why. If Claude was involved, it names the
`.parse.json` file that was saved.

**A load failed.** The confirm screen shows the error. In `<id>.json`, `load.error` has the same
text (including FOLIO's own message), and each line's `folio` block lists what was already
created (`poNumber`, `instanceId`, `invoiceLineId`). The Airflow logs have one line per step,
for example `[<id>] Creating order 3 of 20`. The loader can be run again safely: every record
has an id computed from the draft (`payloads.make_id`), and each step checks whether FOLIO
already has it. To retry from a Python shell:

```python
from libsys_airflow.plugins.invoice_loader_approvals.folio_load import run_load
run_load("<draft id>")
```

**What would we send to FOLIO?** Read `payloads.py`. Each function is one request body.

**Run the tests:** `python -m pytest tests/invoice_loader_approvals tests/apps/invoice_loader_approvals`.
The Claude tests use the real Anthropic SDK against a fake local server
(`tests/invoice_loader_approvals/fake_anthropic.py`), and the loader tests use an in-memory FOLIO
(`fake_folio.py`). Neither needs a network.

## Not verified against live services

* **Through Stanford's gateway**, `/v1/messages` exists and the key can use
  `claude-sonnet-5-5`; whether the gateway passes PDFs, `output_config.format` (the fixed
  schema) and `effort` through unchanged is known only after the first real upload.
* **Claude has only been exercised against the fake server.** The request is built with the
  real SDK and accepted by it (`SCHEMA` also passes the SDK's structured-output check),
  but no real invoice has been sent. Try 10 to 20 real invoices
  and compare with what staff entered before relying on it.
* **FOLIO** has only been exercised against the in-memory fake. Every payload does pass the
  official FOLIO JSON schemas. Things to confirm on a test tenant: that opening an order
  creates the instance immediately, the `/batch-groups/{id}` and `/statistical-codes/{id}`
  checks, and that `PUT /inventory/instances/{id}` accepts the instance with place, pages,
  languages, the statistical code and the administrative notes filled in (and what FOLIO copies from the PO line's publisher and
  `publicationDate` on its own).
* A server restart during a load leaves the draft saying "running". There is no screen for
  that yet. Set `load.state` to `"failed"` in the draft file and retry.
* A load makes 9 FOLIO calls per book (11 when an invoice is also created), one after
  another. Books are not loaded in
  parallel on purpose: opening orders against the same fund at the same time risks
  conflicting budget updates in FOLIO.
* **Reading a PDF happens inside the upload request**, so the browser waits for Claude. That
  is probably seconds for a short invoice and longer for a long one, but it has not been
  timed. If a proxy in front of Airflow cuts requests at about a minute, long invoices will
  fail at upload. The fix would be to read in the background and poll, the way the load does.
