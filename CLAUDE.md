# BankDashBoard — Claude Context

## What this app is

A personal finance dashboard that parses raw Excel files downloaded from Bank Leumi, stores them in a PostgreSQL database (Neon, via psycopg2), and serves a Flask web app with monthly analysis, category breakdowns, a file organizer, and cash tracking.

---

## Repository layout

```
source/
  WebApp.py          — Flask app, all routes, HTML generation helpers
  AppManager.py      — CLI entry point, orchestrates parsing → DB → analysis
  database.py        — DataBase singleton (PostgreSQL via psycopg2, Neon-hosted)
  Constants.py       — All enums and reserved string constants
  src_utils/
    utils.py         — Core logic: generate_html, card_charge_validation,
                       handle_withdrawals, get_cash_transactions,
                       accumulate_cash_Balance, read_present_table, …
    calculations.py  — process_prices (classifies each transaction into Trans_Type)
  Configurations/
    Formats.py       — Per-bank-format config (column names, card numbers, tx names)
  routes/
    auth_routes.py   — Blueprint for /login /logout (separate from WebApp.py auth)
  html/              — Static HTML templates (Base_template.html, Files.html, …)
```

---

## Key domain concepts

### Transaction tables
- **BankTransactions** — direct bank debits/credits (transfers, CC charges, ATM debits)
- **CardTransactions** — individual credit card line items
- **CashTransactions** — manual cash entries created by the user

### Trans_Type (enum in Constants.py)
Each row in a processed DataFrame is classified by `process_prices()` in `calculations.py`:

| Value | Meaning |
|---|---|
| `payment` | instalment payment transaction |
| `flowing` | regular recurring expense |
| `payback` | refund |
| `withdrawl` | ATM cash withdrawal (note: intentional typo in codebase) |
| `excluded` | manually excluded or CC-charge rows |
| `default` | everything else |
| `bank` | bank-side transaction |

### ReservedNames (Constants.py)
| Constant | Value | Used for |
|---|---|---|
| `WITHDRAWAL` | `"משיכת מזומנים"` | Name of ATM withdrawal rows in CardTransactions |
| `WHITDRAWAL_CATEGORY` | `"withdrawal"` | Category tag applied to matched withdrawal rows |
| `EXCLUDED_CATEGORY` | `"Excluded"` | Manually excluded transactions |
| `CC_CHARGE_CATEGORY_NAME` | `"אשראי"` | Bank-side credit-card charge rows |

---

## ATM withdrawal handling — critical invariant

An ATM withdrawal creates **two rows**:
1. `CardTransactions` — name `"משיכת מזומנים"`, the card debit
2. `BankTransactions` — the matching bank debit the same month

`utils.handle_withdrawals()` matches them and tags **both** with `category = "withdrawal"`.

**Any function that sums money or counts transactions must exclude `WHITDRAWAL_CATEGORY`**, otherwise the same cash leaves is counted twice. The places that do (or must) apply this filter:

- `calculations.process_prices` — `is_withdrawals_transaction()` returns `Trans_Type.withdrawl`; these rows are excluded in general analysis
- `utils.card_charge_validation()` — filters `processed_df` by `Category != WHITDRAWAL_CATEGORY` before summing per-card totals (otherwise the card sum inflates and the charge validation fails)
- `utils.accumulate_cash_Balance()` — filters CashTransactions by `Category != WHITDRAWAL_CATEGORY` (bank-side debit already counted separately)
- `utils.get_cash_transactions()` — same filter on CashTransactions

---

## Housing (`/housing`) page — `process_prices` is inconsistently applied

Every housing-page number ultimately comes from one of these calls inside `AppManager.get_global_data()` (the function behind `/api/housing/data`, `AppManager.py` ~line 2357-2398):

| Data (rendered as) | Source | Runs `process_prices`? | Includes `CardTransactions`? |
|---|---|---|---|
| Balance/equity/milestones | `mortgage.full_schedule()` — pure amortization math | n/a (no DB) | n/a |
| `actual_payments()` | `database.get_mortgage_payments()` — raw SQL on `BankTransactions` | No | No |
| `actual_rental_income()` | `database.get_housing_income()` — raw SQL on `BankTransactions` | No | No |
| "This month" KPIs (`current_month_data()`: payment/rental/net/month_out/month_income) | raw SQL directly on `BankTransactions` | No | No |
| All-time KPIs (`alltime_category_data()`: alltime_out/alltime_income) | `get_housing_spending()` + `get_housing_income()` | Card slice only (`get_housing_spending`) | Card slice only |
| Transactions table **and** the spend/earn business-breakdown pies (`spending_pie_data`/`earning_pie_data`) | `database.get_all_category_transactions()` | Card slice only | Yes |

So most bank-sourced housing numbers bypass `process_prices` entirely (raw `Out`/`Income` from `BankTransactions`), and only the two functions that also pull in `CardTransactions` (`get_housing_spending`, `get_all_category_transactions`) run that card slice through it — because `process_prices`'s payment/flowing/payback logic only exists on the `TableName == 'CardTransactions'` branch (`calculations.py`'s `classify_and_handle`); bank rows just get folded into a signed `Final_Value` with no magnitude change. This means **card-sourced housing transactions never appear in `current_month_data()`, `actual_payments()`, or `actual_rental_income()`** — only in the transactions table and the pies. This asymmetry predates the pie feature (added in a Claude session, commit `4eaad87` on `Dev/GeneralFeatures`) and was not introduced by it; it was flagged to the user and left as-is by their choice, pending a decision on whether bank-only is intentional for mortgage/rent tracking.

---

## Organizer page regeneration — progress bar

`/api/organizer/regenerate` streams numeric progress to the client.

**Work breakdown** (approximate):
- 0–75 % → `read_present_table()` row loop — the only place that calls `progress_callback`
- 75–88 % → untagged-cells detection loop + HTML string building + file write (inside `_build_organizer_page`)
- 88–95 % → `_save_manifest()`
- 95–100 % → `done` signal

The progress callback passed to `_build_organizer_page` must be **scaled to 0–75** so the bar does not freeze at ~75 % and then jump to 100.

```python
def _scaled(p):
    pq.put(int(p * 0.75))   # maps read_present_table 0-100 → 0-75

deps, db_mtime = _capture_deps_and_run(
    lambda: _build_organizer_page(progress_callback=_scaled)
)
pq.put(88)   # after HTML written to disk
_save_manifest(...)
pq.put(95)   # after manifest
pq.put('done')
```

## Organizer — missing card file detection

A card column (`Format | card`) with no file for a charge month is flagged **"⚠ Missing file"** (table cell `untagged-match-missing`, and `utils.get_organizer_alerts_for_month` for the monthly alerts) only when an *untagged* bank charge
(`Category = NotCategorized`) with one of the card's configured names (`Formats.FORMATS[fmt]['Transaction Names'][card]`) exists in the following month — `_find_untagged_transaction_match`.
- A card **must have its names configured** or it is skipped (new cards need an entry in `Formats.py`). One bank charge explains one missing card. Several cards often share one bank name, so `utils.match_missing_cells` assigns in two passes: first a cell whose card's last known charge
  (`_recent_card_charge`: its CardTransactions by Charge_Date, this month or the two before) equals the bank charge within 20 ₪, then the remaining cells take what is left in column order. All three callers
  (`create_html_with_colored_dates`, `WebApp._build_organizer_page`, `get_organizer_alerts_for_month`) go through it.
- Postgres returns dates as `date` objects, SQLite returned text: parse with `str(d)[:10]` / accept `date` (the matcher and the file-table parse used `strptime("%Y-%m-%d %H:%M:%S")` and silently never matched).
- A column replaced by a newer format of the same card (`Isra-Card` → `Isra-Card-2026`) is *superseded* (`utils._superseded_columns`) and is not flagged for later months; different issuers with the same last digits are different cards.

---

## Page regeneration screen

When a monthly analysis doesn't exist yet, `_not_generated_html()` is shown. Its style/HTML/JS come from three shared helpers used by both monthly and category regeneration pages:

- `_log_float_style()` — `<style>` block (body background, `.box`, `.log-float`, `.lf-*`)
- `_log_float_html()` — the floating log panel markup
- `_log_float_js()` — `showLogFloat / hideLogFloat / appendLog / showCCPrompt`

**Do not add a separate copy of these helpers** — they are intentionally shared.

The log feed (`#lf-feed`) uses `flex-direction:column` with `appendChild` + `scrollTop = scrollHeight` so newest lines appear at the bottom. Do not switch back to `column-reverse` / `insertBefore`.

---

## Side menu — one list for every page

The menu links live only in `source/html/nav.js` (served publicly at `/nav.js`). Each page's sidebar
has an empty `<div class="sidebar-scroll" data-nav="KEY"></div>` followed by `<script src="/nav.js"></script>`;
`KEY` marks the current page (`""` on the landing page, `monthly-page` on `Base_template.html`, whose first
two items switch panels via `#nav-overview` / `#nav-accounts`). Add or rename a menu item in `nav.js`
only — never hard-code `class="nav-item"` links in a page (`tests/test_shared_nav.py` checks this).

---

## New-build apartment projects (Mona) — `/housing` tab + the "נכס מונה" asset

A second property next to שבזי on the housing page. Code: `source/src_utils/housing_projects.py` (pure money model),
`source/housing_project_service.py` (loading/validation over a `db`), `source/routes/housing_project_routes.py`
(`/api/housing/projects/<key>`), DB tables `HousingProjects` + `HousingTxKinds` (`database.py`, created on first use,
Mona seeded). Tests: `tests/test_housing_project*.py`, `tests/test_housing_projects_js.py`.

- **Payments** come from the bank/card transactions tagged with the project's tag (the **"Mona"** category from `categories.json` — whatever is tagged
  Mona shows in the tab's payments table, where each payment's expense type is flipped by a click on its type button; the tag is editable in the tab and is saved
  spelled as in `categories.json`, since transactions match on the exact spelling; the older **"דירת קבלן"** tag is no longer read);
  the timeline is the category labelled MONA (found by label, then remembered).
- **Every payment has a kind:** `price` (goes into the apartment price → builds equity, comes back on a sale, an *investment* in the monthly analysis),
  `cost` (extra expense: fees, taxes — spent, never an asset), `income` (rent etc.) or `refund`. **The default is `cost`** (income for money in) —
  nothing is assumed to be part of the value (`classify_kind`); the user says so with a click on the type button on the housing page (flips price ↔ cost) (`HousingTxKinds`, key `Table:id` or
  `split:id`) or **in the tagger**: for an apartment category (Mona, שלום שבאזי 7 — `GET /api/tagger/apartment-categories`) the row shows a small switch
  "הוצאה נלווית / בשווי הנכס" and `POST /api/tagger/tag` (and `tag-all-by-name`, the search re-tag and the change-category dialog) carries `kind`;
  `housing_project_service.apply_tag_kind` stores it (only `price` is stored, only for money out), drops a choice when the payment is tagged to another
  category, and leaves it alone when a request has no `kind`.
- **Financing plan (settings):** `down_pct` (initial payment, default 10 %) and `mortgage_pct` (share the mortgage covers at
  delivery, default 75 %). Own money before the loan = 100 − `mortgage_pct` (25 % = the 10 % now + another 15 % at delivery);
  `expected_mortgage` = price − max(paid so far, that share). `down_pct` may not exceed the own-money share.
- **Equity (the asset) = price payments − refunds + appreciation of the whole price**; growth is 0–15 %/yr (default 3, saved).
  Annual return is shown only after a year of history.
- **Accounts page:** the asset is added per request by `WebApp._accounts_with_projects` (not stored in the cached accounts
  payload, so edits show at once) and the Total series is shifted by it (`housing_projects.apply_overlay`).
  `Total` therefore already includes it wherever `/api/accounts/data` or `_landing_accounts` is used.
- **The page recomputes the money numbers in JS while the slider moves** (block between `MONA-CALC-BEGIN/END` in
  `Base_template.html`); `tests/test_housing_projects_js.py` runs it under node against the Python — change both together.
- The shared timeline engine got a `'project'` scope (`_tlScopeCategory`) so the tab can show/add events in its own category.
- **Landing:** there is no separate Mona block any more — the דיור block (`landing_service.build_housing(m, mona)`, `extra.rates`) shows the annual rate of both apartments; tapping a rate opens that apartment's tab (`hs_prop`). Mona's rate is its annual return, or the whole-period return marked "כוללת" until a year of history exists.
- **Settings form autosaves** on field `change` (no need to press שמירה).
- **"מידע חיוני" box** (both apartments): floating button bottom-left of `/housing` (`#housing-info-fab`, shown only on the housing panel) opening name : detail rows kept in table `HousingInfo` (`database.py`, seeded once on creation; שבזי got the details restored from the unmerged branch `claude/apartment-info-copy-button-mljshs`). Validation in `source/housing_info_service.py`, endpoints `GET/PUT /api/housing/info/<shabazi|mona>` in `housing_project_routes.py`, UI (`housingInfo*`) next to the Mona code in `Base_template.html`. Tests: `tests/test_housing_info.py`.
- **Monthly analysis:** a payment tagged with an apartment category is an expense by default, but one that went into the apartment's value is an
  *investment*: Mona payments of kind `price` (and `refund`s of such money) and any שבזי payment the user marks "בשווי הדירה (השקעה)" in the
  housing table (`HousingTxKinds`, project key `shabazi`; `POST /api/housing/shabazi/tx-kind`). `src_utils/property_investments.py` moves those rows to
  `INVESTMENT_CATEGORY` (the original category stays in `Property_Category`, shown on the investment item) inside
  `AppManagerUtils.retrieve_and_initialize_data(general_analysis=True)` and `SimpleMath.get_monthly_shifted` (no category/business filter), so the month's
  charts and the 12-month history agree. Keys are `Table:ID` / `split:ID` (`DataBase.get_all_category_transactions` returns them as `Key`).
  Changing a kind marks the DB changed (stale monthly pages). The housing page's session cache key is `hs_v2` — bump it when its payload shape changes.
- **Housing menus:** the apartments (שלום שבזי 7 / מונה) are the fixed top tab bar (`.hs-top`); סקירה כללית / ציר זמן are each
  apartment's in-flow sub-menu (`.hs-nav`). (`.hs-subtab-btn` is still used by the timeline category chips.)

---

## Files page — updating a stored credit-card file with a newer download

Credit-card formats are `Independent` (no cross-file `clean()`; that overlap logic is bank-only), and a file's identity is
`File(File_Name, Format, Card_Number)` plus its month. A statement downloaded before the charge date is partial; the full
one used to be thrown away (`/api/files/scan` deleted any input file whose name was stored) or inserted twice (other name).
Now (`source/file_update_service.py`, `source/src_utils/file_diff.py`, `source/routes/file_update_routes.py`, `Files.html`):

- **Scan:** a card file whose name is stored is deleted only when the archived copy (`Verified_…/<format>/<name>`) is byte-identical;
  otherwise it is listed as an update candidate ("השווה ועדכן"). A *new* name for a stored card+month (e.g. `… (1).xlsx`) is caught in the
  insert worker (`find_identity_conflict` → `__CONFLICT__:<stored name>`) and opens the same comparison.
- **Analyze (read-only, `POST /api/files/analyze`):** `Card.read_for_compare()` reads the file without any DB write (`File.dry_run`), `Card.records()`
  is the very mapping `insert()` stores, and `file_diff.compare()` matches those rows with `CardTransactions` of the stored file (amounts rounded like the
  INTEGER columns; same voucher serial + other values = *changed*). Status: `identical` / `new_transactions` / `missing_rows` / `other`.
  **`missing_rows` = any stored row absent from the new file** (a newer download only ever adds rows, so this is an anomaly to investigate: wrong
  file, truncated export, rows deleted or corrected by the issuer). It wins over every other difference except a different card/month/format (`other`).
  Its report carries an `investigation` block: each missing row in full (id, dates, amount, serial, extra info, category, description, links to other
  features, closest look-alikes among the new file's unmatched rows), both files' facts (rows, date range, total, size, mtime, when stored) and
  data-driven hints (are the missing rows the tail/head/a block/scattered, do they predate the new file's range, totals, work at stake).
  The page can copy it as a text report. Layout differences (header row, columns, header cells of both files when the archived copy exists, rows,
  tables) are listed for every status.
- **Decision (`POST /api/files/apply-update`, one DB transaction in `DataBase.apply_card_file_update`):** `update` keeps every row in place (same ID →
  category, description, splits, timeline/bill/recurring/Spotify/housing links survive), inserts only the new rows and corrects *changed* rows; it never
  deletes and is **refused while the status is `missing_rows`**. `replace` deletes all stored rows (and their splits) and inserts the new file — the only
  way forward after investigating. Afterwards the old archived copy moves to
  `Trash_ShmuelFamiliy_Inputs/<format>/<timestamp>_<name>` and the new file takes its place; `File.Updated_At/Update_Kind/Update_Added/_Changed/_Removed`
  drive the "⟳ עודכן" badge in the stored-files table.
- **History:** every update/replace writes a `FileUpdateHistory` row (keyed by format + card + month, since the file's name can change): the old file's
  name, rows, tagged rows, when it was stored, what the update added/changed/removed and whether the old copy went to the trash. Rows of an updated file
  never keep the old file's name (`Source_file` is the new name), so this table is the only trace of it; `/api/files/db-files` returns it per file
  (`history`) and the stored-files table shows it under the file. `DataBase.drop_file` deletes the history with the file (and deletes `TableMeta` before
  `File`, which it must because of the foreign key).
- `routes/file_update_routes._format_of` identifies the single file itself when `Parser`'s folder scan skipped it (Parser drops `x.xlsx` when `x (1).xlsx`
  is in the folder, because it treats a name contained in another as the same file with another extension).
- Never call `Card.insert()`-style code twice for the same month; when adding a card format, add its mapping in `Card.records()` only.

---

## Recurring page — spending forecast ("פנוי לבזבוז עד המשכורת")

Top of `/recurring` (`#fc` in `RecurringCharges.html`, `fc*` JS) answers "how much can I spend until the next salary without ever going below zero".
Backend: `source/SpendingForecast.py` (pure functions + `fetch_forecast_inputs`), endpoint `GET /api/recurring/forecast` —
computed live per request (balance changes with every bank file); the recurring groups come from the cached analysis. Tests: `tests/test_spending_forecast.py` (no DB).
**Nothing is typed by hand except an optional safety buffer** (balance = latest `BankTransactions.Balance`, rent = its recurring operations, salary day = from the data).

- **Both scenarios in one answer** (`compute_both` → `scenarios.max` harsh / `scenarios.avg`): switching the scenario and the buffer is view-only in the page
  (`fcView`: free = lowest_balance − buffer); no request is made.
- **Free amount** = lowest balance reached walking **all** the events of the month shown (until `chart_end`, salaries included as lifts), spending assumed to happen now: what is spent now is gone
  for the whole stretch, and the card charges that bill it land right *after* a salary — a free amount measured only up to the salary would let the account go negative on the card day.
  Events dated up to today (the "assumed done" ones, salary included) first move the starting balance (`balance_now`); only what is still ahead is walked for the lowest point
  (`compute_free_amount(..., today=...)`). Otherwise an assumed salary lifted the walk and the free amount came out equal to the bare balance.
  The chart **always shows a month ahead of today** (`chart_end` = same day next month, `_plus_month`), whatever the salary date: events and the salaries of the month are
  computed to `max(horizon, chart_end)`; `after_salary` marks what lies beyond the next salary — kept out of the *totals* ("חיובים עד המשכורת") but **inside** the lowest point.
  It shades the free stretch (zero line/buffer → lowest point, today → next salary) green and marks every salary with a vertical line + marker (no permanent labels; details on hover/tap).
  **Layout rule: in the top figures the number comes first, its label/details below** (`.fc-mini-v{order:-1}`, `.fc-big` before the eyebrow).
  **KPI text is minimal on the face, the full explanation opens from the KPI's own (i)** (`kpi()` / `tip*` in `fcRender`); the scenario switch and the safety buffer live inside the big KPI as small
  controls (`.fc-hctl`: a compact segmented control, a 64px input, a reset arrow) — there is no separate controls bar.
  The main figure shows only the number, "פנוי לבזבוז" and the status chip — no next-salary date, no per-day figure. Top-right block (`.fc-hero-side`): the monthly recurring figure spans the full width on top (`.fc-mini.wide`: the whole month 1st→end, all active recurring charges (bank + card) + rent operations, paid or not,
  independent of today's date — tested; no sub-text), under it *balance* | *total recurring charges* (a count, rent as one; no bank/card split), then *חיובים שנותרו החודש* full width: the non-income events dated after today up to the month's end
  (`month_left` = `{end,total,count}` — assumed-done ones are already behind us; no known/estimated split, no "lowest point" cube — that value is the main figure's lowest point).
- **Only recurring things count** — by the page's own definition (`recurring_months`, reusing `RecurringCharges` thresholds: ≥ 3 consecutive months, amount within 50 % of the
  median — not compared for salaries —, ≤ 3 runs, last one ≤ 6 months before the last completed month). A one-off deposit tagged salary (e.g. a bonus on the 20th) or one payment tagged rent is ignored.
- **Salary streams:** `BankTransactions` Income tagged `משכורת` (with `Name`), last 6 months, split **by payer** — the deposit names are clustered with `RecurringCharges.cluster_transactions`
  (not by day: days jump ±3 and two salaries can be only a few days apart in day-of-month distance). Each stream's cycle starts on `_pivot_day` (the day after its widest empty stretch of the month),
  so a salary landing between the 29th and the 3rd stays one cycle (`_cycle_key`). Per stream harsh = latest position + lowest amount, avg = mean of both.
  The forecast ends at the earliest upcoming salary of any stream. Two salaries from the *same* payer name would merge into one stream.
  The opposite case — **one** salary the bank names differently depending on the day it lands (end of month vs the 1st) — is merged back (see the merge rule below).
  An unreceived cycle is only *assumed* when no deposit of about that size (±25 %, `STEP_CHANGE_MAX`) landed within ±3 days (`SALARY_DAY_JITTER`) of its date under **any** payer name (`_deposit_near`).
- **"Assumed done" rule:** every event dated up to *today* that the data doesn't show (a charge whose usual day passed, a salary of an unreceived cycle) is taken as
  happened on its planned date — charges are deducted, salaries added (`assumed=True`, "הונח כבוצע" badge + (i) explanation). If it didn't happen, the next file
  update shows it and the recurring analysis absorbs it. (`_is_late` / `_usual_date_this_month`.)
- **Every card on its own day:** `CardTransactions` grouped by `CardID` + `Charge_Date` (withdrawals excluded, refunds subtract). Usual day = most common charge day
  (`usual_day`, never an average); amount = the card's mean month (avg) or largest month (max). A future `Charge_Date` the card already holds is used as the exact
  date and as a floor for the amount. `Card.description == "Auto Insertion"` (set by `insert_card_transaction` for a card the importer created) is not shown as a name;
  the page shows an (i) explaining it.
- **Rent** (`שכירות`) is treated as recurring operations, not as one sum (`fixed_monthly` uses the rent total, the latest amount of each operation — not an average): the category holds several payments that repeat every month with the same amount (the rent, the building fee…).
  `RecurringCharges.recurring_operations` splits them **by amount** (`cluster_by_amount`, ±3 %; a rent update is merged into one operation when the amounts never share a month and differ by ≤ 25 % (`STEP_CHANGE_MAX`) — a doubled payment, e.g. 560 after months of 280, is a one-off, not an update),
  `build_rent_profile` keeps each one only if it is recurring by `recurring_months` (a one-off is ignored), and each costs its latest amount on its usual day
  (`items`: "שכירות" = most repeated/biggest, "ועד בית" = the next). `collapse_rent` gives the recurring page the same names (one group per operation); the forecast skips those groups.
- **Recurring** groups paid from the bank are separate events of the free-amount walk (card-paid ones are inside the card charge there); stopped groups are skipped.
- **Estimates are labelled:** every projected figure carries a "משוער" tag, always at the **bottom** of its cube (`fcEst`, `.fc-est-foot`), never inline in the text; only one of them (the main figure) carries the (i) explaining it; `totals.known` = charges a card already holds, `totals.estimated` = the rest.
  `fixed_monthly` (top figure) = **all** the active recurring groups — paid from the bank *and* by card (`monthly_recurring_total`, stopped groups and rent groups left out) — + the rent operations;
  only the *estimate of the card bills themselves* is not part of it (the forecast's free amount is a different thing: there the card-paid groups are inside the card charge).
- The old active-bills pie card and the "סה\"כ חיוב חודשי חוזר" KPI were removed from this page; the per-group list below the forecast is unchanged.
- Rules-of-thumb month lists are collapsed (`<details class="fc-det">`). **Every section collapses** (`fcSection`, `<details class="fc-sec" data-sec=…>`): the whole rules panel (`rules`) and its parts
  (`sal`, `rent`, `cards`, `misc`), and the operations list under the chart (`ops`). **All of them start closed**; what the user opened is kept in `fcOpen` across re-renders (scenario/buffer changes) via a capturing `toggle` listener.
- The legend under the split bar names only the *types* (כרטיסי אשראי / שכירות — the building fee is part of "שכירות" there / חיובים חוזרים), no values: hover or tap a legend item or a bar segment and its total and
  items open in the details line under the chart (`fcLegTexts`, same box as the chart points, `FC_HIT` selector).
- **The (i) opens a hover popover that floats over the page and never pushes content** (`.fc-pop`, `position:fixed`, `pointer-events:none`, appended to `body`, placed from the icon's rect and clamped to the viewport, flipped above near the bottom;
  mouse: hover / keyboard focus, touch: tap toggles, tap elsewhere / scroll / resize closes). The (i) icon has no fill — only a thin outline (white inside the dark hero), low opacity. No CSS/`title` tooltips. A chart dot shows its details in the line under the chart (`#fc-chart-detail`).
  Delegated listeners on `#fc-body` (`canHover` = `(hover: hover)`); keep the hero `align-items:flex-start`. The big KPI's order is: number, label, sub, chip, "משוער" (+ its i), then the scenario/buffer controls pinned to the block's bottom edge (`.fc-hero-main{align-self:stretch}` + `.fc-hctl{margin-top:auto}`).
  The recurring-charge count shown in the KPI and its (i) is one number with the rent counted as one charge (`nAll = count + 1`), not "N + שכירות".
- Salary groups clustered apart by name are merged back into one salary when their **usual days of the month are within ±3 days** (`SALARY_DAY_JITTER`, circular: 31 and 2 are two days apart) —
  that is one operation that shifted a few days, whatever the bank called the deposits or the amounts were; if both pay in the same cycles the merged salary is their sum (instalments).
  Salaries further apart (e.g. the 2nd and the 9th) stay separate (merging is complete-linkage, so a chain of groups never bridges them).
  A salary stream is recurring by **months only** (`recurring_months(..., check_amount=False)`: ≥ 3 consecutive cycles; pay may vary), and a merge can never make a salary vanish: when the merged
  series is not recurring each name is judged on its own. The rules panel lists what was done with every payer name (`diagnostics`: kept / merged / not recurring) — read it first when a salary looks wrong. Chart: no permanent labels — salaries are a line with a marker, details open on hover/tap in the line under the chart.

---

## Category list — kept in the database

The names the tagger offers are the `Categories` table (`DataBase.get_categories` / `add_category`; `replace_category`
renames or drops the list entry in the same transaction as the rows). `personal information/categories.json` only
seeds the table the first time it is created — editing that file later changes nothing. It moved because a category
added on Vercel was written to a `/tmp` copy and lost at the next cold start. `personal_config.json` still lives
in a file, with that same weakness. Tests: `tests/test_categories_store.py`.

---

## Auto-tag rules — kept in the database

The `AutoTagRules` table (`Name`, `Category`) holds one rule per business name: a category, `"No Match"` (never tag
this name) or **NULL** (not decided yet — not the same as no rule: `find_auto_tag_rule` returns `(True, None)` vs
`(False, None)`). Read and written only through `DataBase.get_auto_tag_rules` / `find_auto_tag_rule` /
`set_auto_tag_rule` / `redirect_auto_tag_rules` (category rename and merge). Names are looked up stripped.
`personal information/auto_tagger.json` only seeds the table when it is first created — by whichever machine runs
this code first, from **its** copy of the file; editing the file later changes nothing.
Tests: `tests/test_auto_tag_rules_store.py`. They point `Paths.AUTO_TAGGER_JSON` at a temporary file — a test must
never reach the real one.

---

## Accounts page — account identity and balances

- An account is its **name** in `OtherAccountStatus.AccountName`. An owner makes a separate account of the same name: `POST /api/accounts/status`
  takes an optional `owner` and stores the entry under `account_key(name, owner)` = `"name (owner)"` (no owner → just the name), saving the owner in
  `AccountSettings` when the account is new. The creation box has an owner field; typing an existing name with no owner asks before adding to the
  existing account. Same name + same owner = the same account.
- **A balance of 0 is a balance** (it is what lets an account be marked inactive). The balance field's grey "0" was only a placeholder — submitting it empty
  was refused as "invalid" — so it now says "יתרה", an "אפס" button fills 0, and an empty field explains that 0 is allowed.
- **Full history:** `get_monthly_bank_balances()` and `get_account_entries_with_dates()` default to the *last year* only, which cut every
  account at the same date and showed earlier months as 0 — the accounts builders (`AppManager.get_accounts_data` / `get_global_data`) pass
  `from_date=_ACCOUNTS_HISTORY_FROM`. Don't call them without it for the accounts series. An **inactive** account (flag set and balance 0) stays on the
  chart as a dashed line "(לא פעיל)" up to its last non-zero balance and the closing point after it.

- **One value per day:** an account given several balances on the same day shows the one entered last (`src_utils/account_series.collapse_same_day`,
  entries are read ordered by date then ID; `latest_value` for the settings check). Page sorts must be stable for equal dates.

## Monthly page loader — one full-page indicator

While a month loads or is analysed, `Base_template.html` shows **one** loader (`#bb-loader`, controller `_bb`): a "Block Build" bar (one block per stage — 5 while analysing, 3 while only fetching — popping in one by one and fusing into a smooth bar as the
percentage rises) over the whole page below the month roller, with a stage timeline underneath (each finished stage gets a drawn green tick, the next becomes active).
It has no percentage of its own: `_loadBar._setRaw` (the single place every progress value passes) feeds it, `_loadBar.start/resume/done(failed)` show and finish it.
- `analysis` mode (month being analysed): stages end at 15 / 33 / 51 / 66 / 100 — the cumulative points `AppManager.monthly_analysis` reports (15, 8, 10, 12, 6, 10, 5), then the page loads.
  If the points in `monthly_analysis` change, change `STAGES.analysis` with them (`tests/test_monthly_loader.py` pins the numbers). `fetch` mode: an analysed month is only fetched (55 / 72 / 100).
- It appears after 120 ms, so a month that renders at once from the cache never flashes it; a failed analysis leaves without a fake 100 %.
- While it is up the top bar, the FAB progress panel and the floating log are hidden (`body.bb-on`); z-index 390, below the hamburger, so the menu stays reachable.

---

## Buttons — one button, eight states

`source/html/buttons.css` (linked by `nav.js` on every page, directly by `login.html`; public path `/buttons.css`) + `nav.js` (`initPress`, `btnState`, `btnRun`).
Hover = `brightness(1.08)` (hover devices only); pressed = scale 97 % (98.5 % on wide buttons); focus = `:focus-visible` 2px ring, 2px offset;
loading = `data-state="loading"` (spinner, width locked, second click swallowed); success = tick for 2 s; error = message + "נסו שוב", the next click is the retry;
selected = a ✓ before the label (never colour alone: aria-pressed / `.active` / `.sel` of the toggle classes listed in buttons.css); disabled = 50 % with the reason (`data-reason` → `.btn-reason`).
Use `btnRun(btn, () => fetch(...), {loading, success, error})` for an async action. A page's own `:disabled` rule must use opacity .5; no `.btn:hover` lift. Tests: `tests/test_button_states.py`.

---

## Wall tablet plant summary (`GET /api/dashboard/plants`)

Public in `_require_auth` (that exact path only); it checks `X-Dashboard-Key` against env `DASHBOARD_API_KEY` itself, with its
own failure counter (never the password's). Read-only: `plant_service.dashboard_plants` computes the automatic waterings in
memory and `get_read_store()` skips `ensure()` — keep it that way. Status comes from `_page_status`, shared with the page.
The tablet (separate HomeDashboard project) depends on the response shape: `docs/dashboard-plants-api.md`.
Tests: `tests/test_dashboard_plants.py`.

---

## Hebrew font

`design-system.css` puts a `'Hebrew UI'` family (local Segoe UI, at most Bold) right after IBM Plex Sans, which has no
Hebrew. Segoe UI's "Black" weight has no Hebrew either, so text at weight 800/900 used to show in a serif font.
Keep it before `'Segoe UI'` in `--font-body` (`tests/test_hebrew_font.py`).

---

## Color palette

| Token | Hex | Used for |
|---|---|---|
| Navy | `#1e2a4a` | Headings, sidebar background, body text |
| Teal | `#1e9d8b` | Accent, buttons, badges, links |
| Background | `#f4f6f9` | Dashboard page backgrounds |
| White | `#fff` | Card/panel backgrounds |
| Page regen bg | `linear-gradient(135deg, #0f1627 0%, #1a2e52 100%)` | Regeneration / loading screens only |

CSS variables used in the dashboard HTML: `var(--teal)`, `var(--navy)`, `var(--white)`, `var(--border)`, `var(--text-muted)`.

### Selectable palettes

Palettes live in `source/html/palettes.css` (`html[data-palette="id"]`, saved in `localStorage` key `bd-palette`) and are picked in the side menu: הגדרות → ערכות צבעים (`nav.js`, `PALETTES` list; `RAMPS` = chart colours per palette; the swatch colours are the `.pal-opt[data-pal=…]` lines at the end of `palettes.css`). The last four — `ocean`, `graphite`, `forest`, `sunset` — are the Home Dashboard palettes (same hex values as `HomeDashBoard/docs/PALETTES.md`): dark, page background = two radial glows over a base colour via `--page-bg`, accent `--blue` of the spec = `--teal` here, `--blue-deep` = `--teal-dark`, `--panel` = `--white`. Their statuses are the shared constants (`--red #e2574c`, `--green #3fbf75`, `--amber #e6c619`), unlike the older 60/30/10 palettes whose statuses follow the palette. To add a palette: one `html[data-palette]` block in `palettes.css`, one `PALETTES` entry, one `RAMPS` entry, one swatch line.

---

## Flask routes — duplicate-route pitfall

`WebApp.py` defines most routes inline. `source/routes/` contains Blueprints for newer features. **Never define the same route or endpoint name in both places.** Flask raises `AssertionError: View function mapping is overwriting an existing endpoint function` at startup if a route is registered twice. Check with:

```bash
grep -n "api/auth/verify\|api_auth_verify" source/WebApp.py
```

The canonical auth check endpoint is `POST /api/auth/verify` in `WebApp.py` — it uses `hmac.compare_digest` and falls back to `DASHBOARD_PASSWORD` → `'ofek'` if `ADMIN_PASSWORD` is not set.

---

## Database connection pools — "connection pool exhausted"

There are two psycopg2 pools, each capped at 10 connections: `DataBase` (`database.py`, connections
borrowed per thread) and `_pg_conn()` (`WebApp.py`, raw-SQL routes). psycopg2's pool **raises
immediately** when it is full, so both sit behind a `PoolGate` (`source/db_pool.py`,
`DataBase._gate` / `WebApp._pg_gate`): a borrower waits up to 30 s for a free connection instead of failing.
The landing page alone fires 11 requests at once.

- A `DataBase` connection is returned by `teardown_request` → `release_thread_connection()`. Background
  threads and streamed-response generators don't pass through teardown; a `_Lease` finalizer returns
  their connection when the thread ends. A long-lived thread that uses `DataBase` should still call
  `DataBase.release_thread_connection()` when done, since the lease only fires at thread exit.
- A `_pg_conn()` connection is returned by `close()` (idempotent); a wrapper dropped without `close()`
  returns it from `__del__`. Still close it in a `finally`.
- Every borrowed connection holds exactly one gate permit. Never call `getconn`/`putconn`
  directly; use `_checkout`/`_give_back` (`DataBase`) or `_pg_conn()`/`close()`.
  `tests/test_db_pool.py` checks the accounting with a fake pool.

---

## Stale monthly pages: which commit to use

`DataBase.commit_changes()` commits and marks every generated monthly page stale. Use it for what a monthly page shows:
transactions, categories, descriptions, splits, cash, files, and which payments are apartment investments. Use
`commit_without_stale_mark()` for the rest (bills, timeline, account balances) and for a write that changed nothing.

---

## Branch conventions

| Branch | Purpose |
|---|---|
| `main` | Stable, deployed to Vercel |
| `Dev/Analysis2-0` | Active local development branch |
| `features-and-fixes` | Claude-assisted features and bug fixes (branch from `main`) |
| `claude/session-*` | Auto-created per Claude session (ephemeral, not for long-lived work) |

Always develop on `features-and-fixes` (or a named feature branch), not on `claude/session-*` branches.

---

## Versioning — standing rule

- The version number lives in `/VERSION` (semver, one line, e.g. `1.1.0`).
- **On every commit and push to this repo, increment the patch version** (e.g. `1.1.0` → `1.1.1`). Minor bumps for new features, major bumps for breaking changes.
- The version is served by `GET /api/version` and displayed in **all sidebar footers** via `<div id="app-version-badge-*">`. There are currently two badges (`app-version-badge-1` in the category page sidebar, `app-version-badge-2` in the organizer/monthly page sidebar). Each sidebar's `<script>` block fetches `/api/version` and populates its badge.
- This rule applies to every Claude session and every repo — always bump the version as part of each commit.

---

## Deployment

The app runs on Vercel (serverless). Entry point: `source/WebApp.py`. The database is PostgreSQL (Neon), connected via `psycopg2.connect(os.environ['DATABASE_URL'])` in `database.py` — the same `DATABASE_URL` is used both locally (loaded from `.env`) and on Vercel, there is no SQLite fallback. Generated-file output paths (e.g. `Outputs/general_analysis`, `Outputs/category_analysis`) still differ between local and Vercel — those branch on `os.getenv('VERCEL')`, not on `DATABASE_URL` (a similarly-named check based on `DATABASE_URL` presence is a known latent bug in a few spots in `utils.py` — `DATABASE_URL` no longer implies "running on Vercel" now that it's required locally too). `fill_missing.py` is a one-off SQLite→Postgres gap-filler used during the migration, not part of the live path-resolution logic. Do not hardcode local Windows paths (e.g. `C:\\Users\\ofeks\\...`).
