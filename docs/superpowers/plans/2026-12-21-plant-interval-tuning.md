# Plant interval tuning — Implementation Plan

> **For agentic workers:** implement task-by-task, tests first.

**Goal:** the plants engine proposes `interval_days` changes from watering dates + soil status, with guard rails; existing plants get proposals on deploy day.

**Architecture:** new pure module `source/src_utils/plant_tuning.py` (signals A and B); `build_suggestions` calls it with an extra 90-day history and the reset date; `plant_service` feeds it and stores rejections; UI shows/dismisses the proposals. No change to `/api/dashboard/plants` shape.

**Tech Stack:** Flask, psycopg2 (Neon), pytest (`tests/plant_fakes.py` in-memory store).

**Spec:** `docs/superpowers/specs/2026-12-21-plant-interval-tuning-design.md`

## Global Constraints
- Manual plants with no config only; never write an interval without the user's click.
- Signal A: ≥3 valid cycles, median, valid = dry day preceded by humid/wet day (day before ≥ watering day).
- Signal B: ≥5 waterings with soil after the cut-off, ≥60% humid/wet, +1 day; muted for `fern`, `birdsnest`; needs a watering in the last 14 days.
- Cut-off = latest of `interval_changed_at`, last `moved`/`repot` event. No proposal within 14 days of an interval change. Rejection blocks the plant for `interval_days` days.
- Interval range 1..60. New DB columns nullable (`Rejected_At DATE`, `Rejected_Interval INTEGER`), added in `PlantStore.ensure()` with `ADD COLUMN IF NOT EXISTS`.
- `/api/dashboard/plants` statuses stay `overdue/due/checked/ok/auto` (`no_data` is shown as `ok` there).
- Bump `/VERSION` patch/minor.

## Review Focus
- Plant watered but soil only ever checked on watering day (no cycle may be counted).
- Plant on an irrigation config or `auto` mode (no proposal).
- Interval changed yesterday (no proposal, signal B must not climb again).
- Rejected proposal does not return before one interval passed.
- Never-watered plant shows `no_data`, not overdue, and not counted in summary.

### Task 1: Pure tuning logic
**Files:** Create `source/src_utils/plant_tuning.py`; Test `tests/test_plant_tuning.py`.
**Produces:** `days_to_dry_cycles(rows, today, start=None) -> list[int]`; `soil_at_watering(rows, start=None) -> (n, moist)`; `tuned_suggestion(plant, rows, today, reset_at=None) -> (dict|None, bool enough_cycles)`.
- [ ] Tests for cycles (valid, unobserved day before, dry on next watering day, cut-off), signal B (threshold, muted types, stale), cooldown, rejection, insufficient_data.
- [ ] Implement, run `pytest tests/test_plant_tuning.py`.

### Task 2: Wire into suggestions + payload
**Files:** Modify `source/src_utils/plant_suggestions.py` (`build_suggestions(plant, rows, last_events, today, history=None)`), `source/plant_service.py` (`build_payload` 90-day fetch; `reject_tuning`), `source/src_utils/plant_logic.py` (`EVENT_TYPES += 'moved'`), `source/plant_store.py`, `tests/plant_fakes.py`, `source/routes/plant_routes.py`.
- [ ] Tests: seasonal suppressed when A has ≥3 cycles; overdue not emitted for never-watered; reject endpoint; payload contains `tuned`.
- [ ] Implement; `pytest tests/test_plant*.py`.

### Task 3: `no_data` status
**Files:** `plant_service._page_status`, `dashboard_plants` (maps to `ok`), `PlantTracker.html` (`localStatus`, pill, rank).
- [ ] Tests incl. dashboard shape unchanged; implement.

### Task 4: UI
**Files:** `source/html/PlantTracker.html`: `moved` event label/colour, hide `insufficient_data`, "דחה" button, drop kinds after apply.

### Task 5: Verify
- [ ] Full plant test suite, restart Flask on 5050, read-only check on real data that the expected plants get proposals, bump `/VERSION`.
