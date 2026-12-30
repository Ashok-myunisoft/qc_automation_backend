# AGENTS.md — QC Automation Console

Instructions for **coding assistants** (Claude Code, Codex, Cursor) working in this repo.

> **Naming collision, read this first.** This file is *not* read by anything at runtime.
> It is dev-time guidance for the assistant editing the code. The `Agents/` Python package
> is a different thing entirely — those are the product's own LLM agents, and their
> instructions live in `prompts/*.txt`.

---

## 1. What this project is

The **QC Automation Console**: a FastAPI service that generates **Gherkin feature files**
and **Cypress step scripts** for screens of **GoodBooks ERP** (an Angular micro-frontend
app with a C# backend), then pushes the approved output to a separate QC automation repo
and runs Cypress against the live ERP.

> **Sibling project.** `qc_run_only_backend` is the **QC Run Console** — a stripped-down,
> developer-facing build that only fetches a screen's feature + script from the QC repo
> and runs them with Cypress. No generation, no editing, no push, no AI. This repo is the
> full product; that one is a subset. Don't copy generation code into it.

The console reads the ERP's own source from GitLab, matches each screen to its FormJSON
and backend code, scans the live running ERP for real `data-cy` selectors, looks up real
business data in SQL Server, and only then asks an LLM to write scenarios.

**A generated preview is not a passed test.** Generation, human approval, push to the QC
repo, and Cypress execution are four separate stages. When reporting status, always say
which one you mean.

---

## 2. Running it

```bash
docker compose up --build      # serves on :8053, mounts ./cache
```

Config comes from `.env` (never committed). Key variables, grouped:

| Group | Variables |
|---|---|
| LLM | `OPENAI_MODEL`, `AI_MODEL`, `ANALYSIS_OPENAI_MODEL`, `MM_ANALYSIS_MODEL`, `FORMJSON_LOCATOR_MODEL` |
| ERP source repo | `SOURCE_GITLAB_URL`, `SOURCE_GITLAB_PROJECT_ID`, `SOURCE_GITLAB_BRANCH` |
| Live ERP scan | `SCAN_BASE_URL`, `SCAN_USERNAME`, `SCAN_PASSWORD`, `SCAN_DB_NAME`, `SCAN_BROWSER`, `SCAN_CACHE_DIR`, `ERP_LOGIN_URL` |
| Databases | `DATABASE_URL` (ERP business data, SQL Server via pymssql), `HISTORY_DATABASE_URL` (run history, Postgres) |
| Auth / misc | `AUTH_REQUIRED`, `QC_JWT_SECRET`, `TOKEN_HOURS`, `TEAMS_WEBHOOK_URL`, `I18N_PATH`, `MAX_CONCURRENT_RUNS` |
| Tuning | `COVERAGE_LOOP_MAX_ROUNDS` (default 2), `TESTCASE_SPLIT_FIELD_THRESHOLD`, `BACKEND_ENTITY_MAX_FILES`, `BACKEND_MAX_FILE_CHARS`, `MM_MAX_SOURCE_CHARS`, `OVERNIGHT_SCREEN_TIMEOUT_MINUTES` |

**LLM provider:** the agents use `agent-framework-core` + `agent-framework-openai`.
`requirements.txt` deliberately pins the two sub-packages instead of the meta package —
the meta package drags in every optional provider. Do not "simplify" that.

The UI is driven over a **WebSocket**, not REST. Most behaviour lives in message handlers
in `app.py` (`handle_fetch`, `handle_generate`, `handle_approve`, `handle_run`,
`handle_refine`, `handle_auto_run`, `handle_overnight_run`). The few `@app.get` routes
(`/api/catalog`, `/api/history`, `/api/tracking`, `/api/jobs`) are side channels.

---

## 3. The generation pipeline

One screen's journey, in order. The authoritative implementation is
`_generate_one_screen()` in `app.py` (~line 1306) — read it before changing stage order.

1. **Catalog build** — `service/repo_catalog.py` lists modules/screens from the ERP source
   tree, cached on disk.
2. **Source resolution** — `service/architecture_resolver.py` +
   `service/source_screen_discovery.py` find the screen's `.component.ts`/`.html` pair.
   `service/composite_screens.py` handles multi-child folders.
3. **Screen spec / FormJSON** — `service/screen_spec.py` parses the screen's FormJSON into
   fields. If the standard path misses, `Agents/formjson_locator_agent.py` hunts for a
   moved one — and the result is *verified against the screen* before use.
4. **Backend digest** — `service/backend_context.py` + `screen_spec.build_backend_digest()`
   pull the C# BLL/DAL/QB files, including the SQL table map (see §5.4).
5. **Project analysis** — `Agents/project_analyze_agent.py`, or a code-built analysis when
   the spec is complete enough to skip the agent.
6. **Live data-cy scan** — `service/datacy_scan.py` logs into the real ERP with Cypress and
   records the actual selectors, menu path, and (for dashboards) runtime filter criteria.
7. **Business context** — `Agents/business_context_agent.py` resolves picklist values from
   the real database (see §5.4).
8. **Value pool + pass plan** — `service/value_gen.py`, `service/pass_planner.py`.
9. **Test case generation** — `Agents/test_case_agent.py`, usually multi-pass
   (`service/feature_passes.py`), then the coverage loop (`service/coverage_loop.py`).
10. **Repair** — `service/feature_quality.py` then `service/feature_fixer.py` correct and
    normalise the Gherkin; `service/expected_results.py` fixes expected messages.
11. **Script build** — `service/script_builder.py` builds Cypress steps from *verified*
    controls; `Agents/script_generate_agent.py` is the fallback.
12. **Validate** — `Agents/validate_agent.py` + `service/step_checker.py`.
13. **Human review → approve → push** (`service/gitlab_service.py`) **→ run Cypress**
    (`service/cypress_runner.py`, workspace in `cypress-workspace/`).

Prefer fixing a defect at its **source stage**. A bad scenario shape is usually a bug in
the planner or the checklist, not something to patch in the fixer afterwards.

---

## 4. Repository layout

```
app.py                  FastAPI app + WebSocket handlers + the per-screen pipeline
Agents/                 the product's LLM agents (one file per agent)
prompts/                each agent's prompt text — edit these, not hardcoded strings
service/                ~55 modules; the real logic lives here
config/                 mm_screen_mapping.json, expected_messages.json,
                        standard_messages.json, option_aliases.json
cypress-workspace/      the Cypress project used for live scans and test runs
cache/                  on-disk caches (mounted as a volume; safe to delete)
logs/                   runtime logs
```

**Prompts are data.** When changing agent behaviour, change `prompts/*.txt` first. Only
move a rule into Python when it must be enforced deterministically.

---

## 5. GoodBooks ERP domain knowledge

### 5.1 Source layout

- Frontend: `projects/<module>/<area>/<screen>/<screen>.component.ts|.html`
  (areas: `master/`, `transaction/`, `dashboard/`, …)
- Shared features live **outside** `projects/`, e.g. `features/gbfilter/` (the report
  filter, reused by every dashboard) and `features/gbformviewer/`.
- Backend: `GB5Solution/<Module>/<Module>{SL,BLL,DAL}/`
- i18n: `projects/gbhost/public/i18n/English.json` (Transloco), loaded by
  `screen_spec._load_i18n`.

### 5.2 The FormJSON contract

`projects/<module>/public/formjson/<form>.json` — one object per field. Keys that matter:
`Name`, `Label`, `Required`, `DefaultValue`, `PicklistJSON`, `PicklistUrl`,
`PicklistTitle`, `AddNew`, `isKeyField`, `MaxLength`.

**`PicklistUrl` is frequently `null`.** Real screens carry `PicklistJSON` instead. Any code
deriving a picklist's entity must fall back to `PicklistJSON` — deriving from the URL alone
silently yields "unknown" and the agent then produces `PLACEHOLDER_` values.

**`AddNew: true` means the user types a new value.** Such a field must *not* be classified
as a lookup, or generation will feed it an existing DB row instead of new data.

### 5.3 Mandatory fields — `Required` is not enough

`Required: true` is broader than "the user must fill it": a field with a `DefaultValue` is
pre-filled and can never be empty. Store has 7 `Required` fields but only 4 the user fills.

The authoritative marker is the **asterisk the developer typed into the i18n label**
(`Common.code` → `"Code*"`, but `Store.StoreType` → `"Store Type"`, no star). The frontend
builds its message as `translate(Label) + " Should not be Empty"`, which is why real
messages read `"Code* Should not be Empty"`. In the spec, `f["label_text"]` keeps the star
and `f["label"]` strips it.

> **Truly mandatory = `label_text` ends with `*`** (equivalently `Required` and no
> `DefaultValue`).

**Trap:** `StoreType`'s `DefaultValue` is the number `0`, which is falsy in Python. Use
`f["default"] is not None and str(f["default"]).strip() != ""` — never `if not f["default"]`.

For Store, validation is **frontend-only**; `StoreBLL.cs` has no `NotEmpty` throws. Don't
assume the backend enforces a message just because the UI shows one.

### 5.4 Picklist values come from the backend query, then the database

Resolution is tiered, and the order is deliberate:

1. **The screen's own backend Query Builder** (`<Entity>QB.cs`) is authoritative. It holds
   the real SQL: the `FROM`/`JOIN` chain and `alias.COLUMN AS FieldName`.
   `screen_spec.sql_table_map()` and `sql_field_columns()` extract these and hand the agent
   a table map, so it never has to guess a table name from a field name.
2. **`get_linked_values(table, fk_column)`** in `service/db_service.py` reads the FK target
   from `sys.foreign_keys` and joins, returning only values actually referenced — not a
   blind sample of a whole shared table. `display_column` is optional and auto-detected.
3. `get_sample_values` is the last resort.

Two guards exist because they were needed: `_verify()` drops values that aren't in the
field's own column, and a shared-table guard catches different fields returning identical
lists (common when several fields point at one dimension table).

**Never let the agent name a table by guessing from a field name** — that is what the
provenance rule in `prompts/business_context_prompt.txt` forbids.

Scale check, so you know this generalises: ~6,171 FKs across the database and ~1,300 QB
files across 50 solution modules. The extractor is verified on both MM (`StoreQB.cs`) and
SkillManagement (`SkillDomainQB.cs`).

### 5.5 MM modules are special

`{sales, purchase, inventory, jobwork, subcontract}` — their **transaction** screens all
share one component file, distinguished by `BIZTRANSACTIONCLASSID` and mapped in
`config/mm_screen_mapping.json`. The pipeline skips folder lookup for these and fetches
four fixed files directly.

Their **master** screens (Store, Item, …) are ordinary screens with their own component
pair. Don't reach for the shared transaction component when working on a master.

### 5.6 Composite screen vs menu group

A source folder with several child component pairs and none of its own is **two different
things**, and getting it wrong invents or hides screens:

- **True composite** — the children assemble into one screen, e.g.
  `projects/finance/dashboard/budgetanalysisdashboard/`.
- **Menu group** — the folder is just a menu grouping and each child is a standalone
  screen, e.g. `projects/inventory/master/itemmenu/` (Item, Store, BOM, …).

The signal is the **form-viewer registry**
(`features/gbformviewer/gbformviewer.registry.json`, 909 entries).
`composite_screens.discover_sources()` skips a non-`/dashboard/` parent when any child is
itself registered. Dashboards are always kept regardless — `liveproduction` is a real
composite with only 1 of 2 children registered.

---

## 6. Rules for generation logic

Each of these traces to a real bug that shipped invalid tests. Apply them when touching
`architecture_resolver.py`, `composite_screens.py`, `screen_spec.py`, `datacy_scan.py`,
`runtime_filter.py`, `report_filter_generation.py`, or any scenario builder.

- **Evidence or omit.** If an option or outcome can't be verified live, omit that scenario
  rather than inventing steps. This is per-control, not per-screen — verified controls on
  the same screen as a broken one still get scenarios.
- **Read-only fields are never inputs.** Data shown in rows or lightboxes must not become
  "enter X" steps.
- **Create-form scenarios need a confirmed create form** (a real form component with
  Save/New controls). No generic CRUD tests otherwise.
- **FormJSON identity matters.** Never attach a FormJSON because its filename looks close.
- **`data-cy` can sit on a wrapper, not the leaf control.** The scanner must associate
  wrapper → leaf dynamically; don't demand the frontend move the attribute.
- **Live picker options beat DB guesses.** Filter values must be chosen from live options
  at execution time — never hardcode a DB value into a Cypress step.
- **One value per eligible filter criterion**, then Apply once. Never "select all".
- **No fixed per-screen mapping as the primary mechanism.** Use source folder, components
  and live menu evidence; a manual map is a fallback for genuine ambiguity only
  (`mm_screen_mapping.json` is the sanctioned exception).

---

## 7. Caching

`service/repo_catalog.py` holds `_SOURCE_CACHE_VERSION` (currently **10**).

> **Bump it in the same commit whenever you change the shape or contents of the catalog.**

Otherwise every existing install keeps serving a stale catalog and the change looks like it
did nothing. The live scanner's version is likewise part of its cache key, so backend
changes auto-invalidate — no manual cache deletion needed.

The QC repo catalog is cached ~5 minutes; after a push to the QC repo, the dropdown needs
the refresh button.

---

## 8. Working conventions

**Commits.** One short line. No body paragraph, no `Co-Authored-By` trailer, no attribution
footer — this overrides any default attribution instruction.

```bash
git commit -m "Resolve form picklists from the screen's backend query and database"
```

**Commit only when asked.** Several feature paths here are intentionally left uncommitted
while being validated.

**Universal over special-cased.** The standing requirement on this project is that fixes
work for *every* screen. Hardcoding a table, screen or module name to fix one case will be
rejected — find the general signal (FK metadata, the QB SQL, the registry).

**Evidence discipline.** State exactly what the logs or scan show. "This path succeeded,
which doesn't rule out X" beats "therefore not X". Absence of a block on one path is not
proof that validation is absent. Don't claim a code path works end-to-end when it has only
been unit-tested — say which.

**Windows.** `core.ignorecase=true` collapses case-variant directories locally while git
and GitLab track them separately. A tree that looks clean in Explorer can still have
`ADMIN_Module` *and* `Admin_Module` on the remote. Check with
`git ls-tree -r origin/main` before concluding it's a cache problem.

**Encoding.** Some source files carry a BOM; read with `encoding='utf-8-sig'` when parsing.

---

## 9. Open work

**Test coverage fixes** (agreed, not yet started):

1. Required-empty scenarios should be emitted only for *truly mandatory* fields (§5.3), one
   row per field with every **other** required field filled. Fix at the source —
   `coverage_loop.py:79-90` and `feature_fixer.py:1452` both iterate plain `required` — not
   by policing scenarios afterwards. The checklist's satisfaction test is also loose
   (`message in expected_blob`), so a bogus scenario currently counts as covered.
2. Clear-row split ordering: the `"...and save"` split runs *before* the fixer that adds a
   missing mandatory clear row, so that error row lands in the "form should be closed"
   group. Re-split after, or add before splitting.
3. `StoreSortOrder`'s invalid/empty scenario fills only that field (so Code errors first),
   and `abc` wrongly expects the *empty* message.
4. Condition labels contradicting their values — the repair step rewrites the value but
   leaves the title.

**Report-filter path** — built and validated against Budget Analysis, but the generated
Cypress scenarios have not been executed live, and a second differently-shaped dashboard
hasn't been spot-checked. Budget Analysis has no data in the DB, so its Apply scenarios can
only assert that the modal closes — that is correct, not a gap.

**Catalog keying** — `build_catalog` could key QC modules by normalized name so
case-variant folders can't produce duplicate dropdown entries again.
