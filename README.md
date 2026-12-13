# Ridgeline Quote Desk

Turns incoming requests for quotation (RFQs) — emails, PDFs, spreadsheets and a handwritten photo — into structured, catalog-matched **draft** line items for Ridgeline's quote desk. A person reviews and approves every quotation; the system never prices, approves or sends a quote.

> **Implemented vs proposed.** Everything under *How to Run*, *Approach* and *Evaluation* describes code that exists in this repository and was run. Everything under *Production* is a **proposed** architecture; none of it is deployed.

## Repository

https://github.com/Sahanaa-Chippa5/ridgeline-quote-desk

| Path | Contents |
|---|---|
| `src/config.py` | Paths (pathlib), confidence threshold (default 0.90), review flags |
| `src/schema.py` | Pydantic v2 output contract |
| `src/extractor.py` | Format-specific extraction (email, PDF, Excel, image stub) |
| `src/matcher.py` | Cross-reference, exact part number and spec-aware description matching |
| `src/pipeline.py`, `main.py` | End-to-end run and CLI |
| `evaluation/evaluate.py` | Independent evaluator, the only code that reads `answer_key/` |
| `evaluation/results.json` | Measured metrics |
| `tests/test_pipeline.py` | 57 pytest tests on synthetic data |
| `outputs/` | One JSON file per RFQ |
| `DATASET_README.md` | The original data-pack README |

## How to Run

Windows PowerShell, from the repository root, Python 3.13. Every command below was run on this machine.

Create the virtual environment and install pinned dependencies:

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Run the pipeline on all six RFQs (writes `outputs/*.json` and prints per-document line, match, review counts and timings):

```powershell
.\.venv\Scripts\python.exe main.py
```

Try another review threshold without overwriting the submitted outputs:

```powershell
.\.venv\Scripts\python.exe main.py --threshold 0.80 --out-dir "$env:TEMP\ridgeline-threshold-080"
```

The threshold can also be set with `$env:RIDGELINE_CONFIDENCE_THRESHOLD = "0.85"`. `--only rfq_01_email` processes a single RFQ.

Evaluate against the labelled RFQs (writes `evaluation/results.json` and prints the threshold table):

```powershell
.\.venv\Scripts\python.exe evaluation\evaluate.py
```

Run the tests:

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
```

Check the submission format and build the zip:

```powershell
.\.venv\Scripts\python.exe check_submission.py
```

## Approach

### Pipeline

`extract → match → build line + review decision → validate (Pydantic) → write JSON`. Each document is processed independently. A failure is reported for that document only, and any stale output from an earlier run is deleted so it cannot be mistaken for a current result.

### Extraction (`src/extractor.py`)

| Format | Method |
|---|---|
| Email / text | Splits forwarded chains into messages on `Forwarded message` / `Original message` / `On … wrote:` markers. Bullet lines are items; with no bullets, non-greeting body lines are items. Quoted (`>`) duplicates are dropped. Explicit later instructions are applied to earlier items ("make the motor 5HP not 3", "bump the gaskets to 40"), while `as_written` keeps the original text and `note` records the change. |
| PDF | `pdfplumber` table extraction with header detection (part / description / qty / UOM / notes); "Ship to:"-style lines become non-item rows. |
| Excel | `openpyxl` with header-row detection, blank cells kept as null, "same as above but 1/2"" / "same as line N" rows derived from the referenced row (with the new size, and **without** reusing that row's part number), instruction rows ("Deliver to…") routed to `non_item_rows`. |
| Image | Single-line stub (below). |

Quantities are parsed before or after the description (`20 ea …`, `… x 3`, `…, 2 boxes`, `qty 24`). Spec numbers such as `1/2-13`, `AS568-214` or `1/2-13 x 2` are not read as quantities. Vague amounts ("a few boxes") stay `null` with `quantity_unspecified`. Customers are identified by name in the text, then by sender email domain against `customers.csv`. Nothing is invented: unknown values stay `null` and the reason is flagged.

### Schema validation (`src/schema.py`)

Pydantic v2 models with `extra="forbid"` mirror `check_submission.py` exactly: `rfq_id`, `customer_id`, `customer_name`, `lines`, `non_item_rows`; each line has `line`, `as_written`, `quantity`, `unit`, `ridgeline_part_number`, `match_method`, `confidence`, `needs_review`, `flags`, optional `note`. Validators enforce confidence in [0, 1], one of four match methods, sequential line numbers, positive quantities, a method whenever a part is set, `needs_review=true` for every unmatched line, and the stub rules. Every output is validated again after serialisation, before it is written.

### Product matching (`src/matcher.py`)

1. **Competitor cross-reference** — whole-token lookup in `cross_reference.csv` (so `APX-10` never matches `APX-100`). A code mapping to two Ridgeline parts is not auto-picked. Cross-reference rows with notes ("close sub", "check thickness") are flagged. The written description is checked against the target's specs and contradictions are flagged.
2. **Exact Ridgeline part number** (`RL` + 6 digits), which must exist in `products.csv`.
3. **Description matching** — detect the product family, extract family-specific specs (bearing number and seal type, belt section, thread/length/grade, JIC size and shape, micron and media, HP, valve size and material, gasket size/class, glove size, O-ring dash number …). **Any candidate whose spec conflicts is rejected**; the rest are scored. If the top two candidates are within 0.05, there is **no match** (`ambiguous_match`); within 0.12 the match is kept but flagged `close_alternative`.
4. **Discontinued parts** are replaced by the documented `replaced_by` part, flagged `discontinued_replacement` and capped at confidence 0.75.

Every recommended part number is checked to exist in the catalog before output.

### Confidence and review flags

| Evidence | Confidence |
|---|---|
| Exact `RL` part number | 0.99 |
| Cross-reference | 0.97 (0.85 if the row has a note; 0.50 if the description contradicts it) |
| Discontinued → replacement | ≤ 0.75 |
| Description | `0.55 × spec coverage + 0.30 × RapidFuzz token-set similarity + 0.15 × unit fit`, capped at 0.95, reduced for close runner-ups or an inferred product type |

These are **heuristic scores, not calibrated probabilities**. `needs_review` is true when there is no part, no quantity, confidence is below the threshold (default **0.90**), or any review flag is set: `missing_quantity`, `quantity_unspecified`, `unit_ambiguous`, `references_previous_row`, `references_order_history`, `discontinued_replacement`, `cross_reference_note`, `ambiguous_cross_reference`, `unknown_competitor_part`, `unknown_ridgeline_part`, `cross_reference_spec_conflict`, `ambiguous_match`, `close_alternative`, `no_catalog_match`, `low_confidence`, `possible_duplicate`, `unit_mismatch`. `revised_in_thread` is informational.

### Most important design decision

**Reliable recommendations over maximum automation.** A wrong part number that looks confident is worse than an empty field a person fills in. The matcher therefore returns `null` for unresolvable requests — "same grease as last order" (order history unavailable), forklift tires and a chlorine test kit (not in the catalog), an unknown competitor code — instead of guessing, and identifier matches with caveats still go to review. This costs automation (31.6 % of labelled lines go to review) but produced zero wrong auto-accepted matches in evaluation.

### Handwritten image stub

`rfq_04_handwritten.png` is a photo. The runtime pipeline is local and deterministic and has no OCR, so it emits the permitted single stub line: flag `stub`, `needs_review=true`, a `note` explaining that a person must transcribe it, and `customer_id=null`. Only this RFQ may be stubbed (enforced by the extractor and the schema).

### External models

**The runtime pipeline uses no external model or API.** All processing is local Python (pdfplumber, openpyxl, RapidFuzz, Pydantic); `match_method` is never `"llm"`. No source data leaves the machine.

### Implementation limitations

- Spec rules are hand-written for the product families in this catalog; a new family falls back to weak fuzzy matching and is usually routed to review.
- Units not stated in the request stay `null`, and units as written (`PAIL`) are kept; the labelled data uses the catalog unit in these cases (3 of 57 extraction fields).
- Email revision parsing understands a few explicit phrasings ("make the X N not M", "bump/change the X to N"); other wording is not applied.
- A 4-digit spec at the start of a line with no stated quantity (e.g. `6205 bearings`) would be read as a quantity.
- PDF tables that continue on a second page without a repeated header are not read.
- "sealed" is interpreted as 2RS and an omitted thread pitch is taken from the catalog; both are noted on the line.
- No OCR: the handwritten RFQ needs manual transcription.

## Evaluation

`evaluation/evaluate.py` is the only code that reads `answer_key/` (`rfq_01`–`rfq_03`, 19 lines). It aligns expected and predicted lines one-to-one by `as_written` text similarity, so missing and extra lines are counted as such rather than shifting every later pair.

### Measured results (`evaluation/results.json`, threshold 0.90)

| Metric | Value |
|---|---|
| Lines expected / predicted / missing / extra | 19 / 19 / 0 / 0 |
| Extraction accuracy (identity + quantity + unit) | **0.9474** (54 / 57 fields; 3 unit mismatches) |
| Match precision (all candidate matches) | **1.0** |
| Match recall | **1.0** |
| Correct / incorrect / missed matches / correct abstentions | 17 / 0 / 0 / 2 |
| Customer id accuracy · match-method agreement | 1.0 · 1.0 |

| Threshold | Auto-accepted | Wrong auto-accepted | Sent to review | Qualified precision | Qualified recall | Review coverage |
|---|---|---|---|---|---|---|
| 0.70 | 13 | 0 | 6 | 1.000 | 0.765 | 0.316 |
| 0.80 | 13 | 0 | 6 | 1.000 | 0.765 | 0.316 |
| 0.90 | 13 | 0 | 6 | 1.000 | 0.765 | 0.316 |

Tests: **57 passed** (`pytest tests -q`).

### Metric definitions

- **Extraction accuracy** = correct fields / (3 × (expected lines + extra lines)); fields are item identity (the expected line was found), quantity, unit. Missing lines score 0/3; extra lines add 3 to the denominator.
- **Candidate metrics** count every proposed part number regardless of threshold: precision = correct / (correct + incorrect); recall = correct / expected part numbers. A correct abstention is `null` where the key expects `null`.
- **Threshold-qualified metrics** count only lines that would not need review at threshold T ("auto-accepted" means *pre-filled without a review flag*; the quotation is still approved by a person). Review coverage = lines sent to review / all lines. *Wrong auto-accepted* = incorrect matches with high confidence and no flag.
- **Zero denominators** — a ratio with denominator 0 is reported as `null` and listed in `undefined_metrics` (for example, the error-catch rate is undefined because there were no errors to catch). Required top-level numbers would be written as 0.0 and still listed.

### Threshold selection and trade-offs

The evaluator picks the threshold with the fewest wrong auto-accepted matches, then the lowest review coverage, and breaks ties toward the **higher** threshold. All three thresholds were identical on the labelled data, so **0.90** was selected as the safer tie and set as the default. On the unlabelled RFQs it sends two more lines to review than 0.80 (14 vs 12 of 29), including a "sealed → 2RS" bearing interpretation. A lower threshold reduces reviewer work; a higher one catches more uncertain matches. With this little data the choice is a policy decision, not a statistically proven optimum.

### Why three labelled RFQs are not enough

19 lines and 17 expected matches cannot establish production accuracy: zero errors in 17 matches is still consistent with a true error rate of up to roughly 16–20 % (95 % confidence bound). The hardest inputs (forwarded chain, messy email, handwritten photo) are unlabelled, the labelled ones are dominated by easy cross-reference lookups, and the rules were developed while looking at the same documents, so the scores are optimistic.

### Growing the evaluation set from reviewer corrections

Every reviewer decision in production is a label: the original `as_written`, the system's suggestion, and the reviewer's final part, quantity and unit. Storing these in the `answer_key` format turns each reviewed RFQ into a test case; a held-out, stratified sample (by customer, format and product family) gives an honest accuracy estimate and enough errors to compare thresholds and calibrate confidence.

## Production

Everything in this section is a **proposal**; the current implementation is the local batch pipeline above.

```mermaid
flowchart LR
    subgraph US["US region - encrypted at rest and in transit"]
        IN1[RFQ mailbox] --> ING[Ingestion service]
        IN2[Portal or SFTP upload] --> ING
        ING -->|original file| S3[(Object storage US region)]
        ING -->|job id| Q[[Processing queue]]
        Q --> EXT[Extraction worker]
        EXT -->|unsupported format or image| MAN[Manual intake queue]
        EXT --> VAL{Schema validation}
        VAL -->|transient error| RETRY[Retry with backoff max 3]
        RETRY --> Q
        RETRY -->|attempts exhausted| DLQ[[Dead-letter queue]]
        VAL -->|valid| MATCH[Catalog matching]
        CAT[(Catalog and cross-reference synced from ERP)] --> MATCH
        MATCH --> DRAFT[(Draft quote store)]
        DRAFT --> HR[Human review and approval UI]
        MAN --> HR
        DLQ --> HR
        HR -->|approved quotation only| ERP[Existing ERP]
        HR -->|corrections| FB[(Reviewer feedback store)]
        FB --> EVAL[Evaluation set and rule updates]
        EVAL -.->|tested release| MATCH
    end
    Q -.-> MON[Monitoring and alerting]
    DLQ -.-> MON
    EXT -.-> MON
    MATCH -.-> MON
    HR -.-> MON
```

### Architecture walkthrough

1. **Ingestion** receives RFQs from the quote mailbox or an upload portal, stores the original file in US-region object storage (versioned, encrypted) and enqueues a job id — the queue never carries document contents.
2. **Extraction workers** (the current `extractor.py` in a container) pull jobs. Supported formats are extracted; **unsupported formats** (e.g. `.docx`, `.msg`, password-protected PDFs, scans without OCR, images) are never guessed at: the job goes to a manual intake queue with the original file attached, and the format is counted in monitoring.
3. **Schema validation** (`schema.py`) gates every result. Transient failures retry with exponential backoff (3 attempts); persistent failures go to the **dead-letter queue**, which alerts and surfaces the RFQ to reviewers so nothing is lost.
4. **Catalog matching** (`matcher.py`) uses a catalog and cross-reference table synchronised from the ERP; the draft goes to a store keyed by RFQ.
5. **Human review** — every quotation, including lines without review flags, is approved by a person. Reviewers see `as_written`, the suggestion, confidence, flags and notes. **Pricing, inventory and discounts come from the existing ERP at approval time; this system never invents them.**
6. **ERP integration** — only approved quotations are written to the ERP through its existing quote API or import; the ERP remains the system of record.
7. **Feedback** — reviewer corrections flow to the feedback store and evaluation set (below).

### Security, access control, audit and data residency

- **Encryption**: TLS 1.2+ in transit; object storage, queues and databases encrypted at rest with customer-managed KMS keys; no RFQ contents in logs.
- **Access control**: least-privilege service roles per component; SSO with role-based access for reviewers (view/edit drafts) and approvers (send to ERP); no shared credentials; secrets in a managed secret store, never in code or `.env` files in the repository.
- **Audit logging**: immutable log of ingestion, every system suggestion, every reviewer change and every approval (who, when, before/after), retained per company policy.
- **US data residency**: all storage, queues, compute, backups and logs pinned to US regions. **Any external model or OCR service may be used only after verifying that processing and storage stay in the US, data is not retained or used for training, and the contract allows it**; otherwise it stays disabled and those documents go to manual intake.

### Monitoring and illustrative alerts

| Metric | Illustrative alert |
|---|---|
| Oldest message age in processing queue | > 15 min |
| Dead-letter queue depth | > 0 (page during business hours) |
| Processing failure rate | > 2 % of documents in 1 h |
| End-to-end time to draft (p95) | > 60 s |
| Unsupported-format rate | > 10 % of documents in a day |
| Lines sent to review | outside ± 15 points of the 7-day baseline |
| Reviewer override rate on unflagged lines | > 5 % in a week |
| Catalog / cross-reference sync age | > 24 h |

These thresholds are starting points to tune against real traffic, not measured values.

### Infrastructure, cost and latency (rough estimates)

Assumptions: 400 RFQs per week (~1,750 per month), average 2 pages or one small spreadsheet each, US region of a major cloud provider, on-demand list prices, review UI internal to the company. Figures are order-of-magnitude estimates to verify against a real quote, not measurements.

| Component | Assumption | Rough monthly cost |
|---|---|---|
| Containers for ingestion + extraction workers | 2 small tasks (0.5 vCPU, 1 GB) | $30–60 |
| Object storage + queue + dead-letter queue | < 5 GB, < 1 M messages | < $5 |
| Managed PostgreSQL for drafts, feedback, audit | small instance, multi-AZ | $60–150 |
| Review UI hosting | small container or internal app platform | $20–50 |
| Monitoring, logs, KMS, secrets | moderate log volume | $20–50 |
| Optional US-resident OCR for images | ~1,000 pages/month | < $10 |
| **Total** | | **≈ $150–300 per month** |

**Latency**: measured locally on a Windows laptop with the current pipeline, per document across five runs — text/email 8–36 ms, image stub 3–12 ms, PDF 0.45–0.90 s, Excel 1.0–1.8 s, all six RFQs 1.5–2.8 s. Adding queueing, storage and catalog lookups, a draft should be ready in well under a minute (p95 target 60 s). **Human review time dominates end-to-end turnaround.**

### How reviewer corrections improve the system

- Corrections become labelled examples in the evaluation set and regression tests, so every fix is measured and cannot silently regress.
- A confirmed new mapping (customer's competitor code → Ridgeline part) is proposed as a **cross-reference addition**, applied only after the catalog owner approves it.
- Recurring misses identify missing spec rules, synonyms or product families.
- With a few hundred labelled lines, confidence can be calibrated and the threshold re-selected on measured error rates.

### Business impact

Inputs given by the business: **400 RFQs per week**, **35 min** manual extraction and **40 min** manual matching per RFQ.

- Current manual workload: 400 × (35 + 40) min = **30,000 min ≈ 500 hours per week** (≈ 12.5 full-time people at 40 h).
- **Illustrative scenario — an assumption, not a measured outcome**: if review and approval take **15 minutes** per RFQ, the work is 400 × 15 = 6,000 min = **100 hours per week**, freeing about **400 hours per week (80 %)**.

The 15-minute figure has not been measured. Validate it with a pilot that times reviewers on real RFQs, and track how many lines they correct, before relying on it.

### Next two weeks

1. Run a pilot: label 50–100 historical RFQs (including forwarded chains and messy emails) and re-measure accuracy, review rate and reviewer time.
2. Agree the unit policy with the quote desk (stated unit vs catalog unit) and apply it consistently.
3. Add US-resident OCR for images and scanned PDFs, behind the data residency check, with all OCR lines forced to review.
4. Build the review UI and ERP draft-quote integration with audit logging.
5. Package the pipeline as a queue worker with retries, dead-letter handling and the monitoring above.
6. Extend extraction: multi-page PDF tables, more revision phrasings, `.msg`/`.docx` inputs.
