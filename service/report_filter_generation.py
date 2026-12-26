"""Source and live-scan backed scenarios for read-only report filters.

Report criteria are actions in a modal, not editable fields in a create form.
This module deliberately keeps them outside the form-control map.
"""

from __future__ import annotations

import json
import re

from service import feature_fixer, runtime_filter, script_builder


def _page(analysis: dict) -> dict:
    return next(script_builder._pages(analysis), {})


def _filter(analysis: dict) -> dict:
    if analysis.get("create_form_confirmed") is not False:
        return {}
    value = _page(analysis).get("live_filter") or {}
    if not runtime_filter.usable(value) or value.get("opener_count") != 1:
        return {}
    if not (value.get("actions") or {}).get("close", {}).get("available"):
        return {}
    return value


def _cell(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").replace('"', "").replace("|", "/")).strip()


def _safe_value(value: object) -> str:
    text = str(value or "").strip()
    return text if text and len(text) <= 160 and not any(c in text for c in '"|<>\r\n') else ""


def attach_db_candidates(analysis: dict, candidates: list[dict]) -> tuple[int, int]:
    """Keep DB evidence separate from options actually selected in the UI."""
    rows = _filter(analysis).get("criteria") or []
    matched = fallback = 0
    for candidate in candidates:
        index = candidate.get("index")
        if type(index) is not int or index < 0 or index >= len(rows):
            continue
        row = rows[index]
        value = _safe_value(candidate.get("value"))
        if not value or not row.get("rendered") or not row.get("data_cy"):
            continue
        live = _safe_value(row.get("selected_option_text"))
        if live == value:
            row["db_cross_checked"] = True
            matched += 1
        elif (not live and row.get("option_available")
              and str(row.get("type") or "").upper() == "PICKLIST"):
            row["db_candidate"] = value
            row["db_source"] = f"{candidate['table']}.{candidate['column']}"
            fallback += 1
    return matched, fallback


def verified_controls(analysis: dict) -> dict[str, dict]:
    """A unique display key for every rendered criterion with a live selector."""
    controls: dict[str, dict] = {}
    labels: dict[str, int] = {}
    for item in _filter(analysis).get("criteria") or []:
        if not isinstance(item, dict) or not item.get("rendered") or not item.get("data_cy"):
            continue
        label = _cell(item.get("label") or item.get("name") or item["data_cy"])
        if not label:
            continue
        labels[label] = labels.get(label, 0) + 1
        key = label if labels[label] == 1 else f"{label} ({labels[label]})"
        controls[key] = {
            "data_cy": str(item["data_cy"]),
            "occurrence": int(item.get("selector_occurrence") or 0),
            "kind": str(item.get("type") or ""),
            "clear_empty": bool(item.get("clear_empty")),
            "option_available": bool(item.get("option_available")),
            "picker_kind": str(item.get("picker_kind") or ""),
            "selection_worked": bool(item.get("selection_worked")),
            "apply_worked": bool(item.get("apply_worked")),
            "selected_option_text": _safe_value(item.get("selected_option_text")),
            "db_candidate": _safe_value(item.get("db_candidate")),
            "db_source": str(item.get("db_source") or ""),
            "db_cross_checked": bool(item.get("db_cross_checked")),
        }
    return controls


def available(analysis: dict) -> bool:
    return bool(verified_controls(analysis))


def selectable_controls(analysis: dict) -> list[str]:
    return [name for name, item in verified_controls(analysis).items()
            if (item["selected_option_text"] and item["option_available"]
                and item["selection_worked"] and item["apply_worked"])
            or item["db_candidate"]]


def _navigation(analysis: dict) -> str:
    path = [hop["label"] for hop in script_builder.navigation_from_analysis(analysis)]
    if len(path) < 2 or not all(path):
        return ""
    return " -> ".join(json.dumps(label, ensure_ascii=False) for label in path)


def build_feature(analysis: dict, screen: str) -> str:
    controls = verified_controls(analysis)
    navigation = _navigation(analysis)
    if not controls or not navigation:
        return ""
    value = _filter(analysis)
    actions = value.get("actions") or {}
    rows = "\n".join(f"      | {_cell(key)} |" for key in controls)
    lines = [
        f"Feature: {_cell(screen)} report filter",
        "  Background:",
        f"    Given I navigate through the following path {navigation}",
        "",
        '  Scenario Outline: Verified report filter controls - "<Filter>"',
        "    When I open the report filter",
        "    Then the report filter should be open",
        '    And I should see the "<Filter>" report filter control',
        "    When I close the report filter",
        "    Then the report filter should be closed",
        "",
        "    Examples:",
        "      | Filter |",
        rows,
    ]
    live_values = {name: item["selected_option_text"] for name, item in controls.items()
                   if item["selected_option_text"] and item["option_available"]
                   and item["selection_worked"] and item["apply_worked"]}
    db_values = {name: item["db_candidate"] for name, item in controls.items()
                 if item["db_candidate"] and name not in live_values}
    apply = actions.get("apply") or {}
    if apply.get("defaults_worked") is True:
        lines += [
            "",
            "  Scenario: Apply the report filter with its existing defaults",
            "    When I open the report filter",
            "    And I apply the report filter",
            "    Then the report filter should be closed",
        ]
    # The combined live probe does not prove that one criterion by itself
    # satisfies every required filter. Existing defaults must already Apply.
    if live_values and apply.get("defaults_worked") is True:
        lines += [
            "",
            '  Scenario Outline: Select and apply a live report filter value - "<Filter>"',
            "    When I open the report filter",
            '    And I select "<Value>" in the "<Filter>" report filter control',
            '    Then the "<Filter>" report filter control should show "<Value>"',
            "    When I apply the report filter",
            "    Then the report filter should be closed",
            "",
            "    Examples:",
            "      | Filter | Value |",
            *(f"      | {_cell(key)} | {value} |" for key, value in live_values.items()),
        ]
    if db_values and apply.get("defaults_worked") is True:
        lines += [
            "",
            '  Scenario Outline: Check and apply a DB-backed report filter value - "<Filter>"',
            "    When I open the report filter",
            '    And I select "<Value>" in the "<Filter>" report filter control',
            '    Then the "<Filter>" report filter control should show "<Value>"',
            "    When I apply the report filter",
            "    Then the report filter should be closed",
            "",
            "    Examples:",
            "      | Filter | Value |",
            *(f"      | {_cell(key)} | {value} |" for key, value in db_values.items()),
        ]
    if len(live_values) > 1 and apply.get("combined_worked") is True:
        lines += [
            "",
            "  Scenario: Select the live report filter values together and apply",
            "    When I open the report filter",
            *(f'    And I select "{value}" in the "{_cell(key)}" report filter control'
              for key, value in live_values.items()),
            "    Then each selected report filter control should show its new option",
            "    When I apply the report filter",
            "    Then the report filter should be closed",
        ]
    cleared = [key for key, item in controls.items() if item["clear_empty"]]
    if actions.get("clear", {}).get("apply_worked") is True and cleared:
        lines += [
            "",
            '  Scenario Outline: Clear selected report criteria - "<Filter>"',
            "    When I open the report filter",
            "    And I clear the report filter",
            '    Then the "<Filter>" report filter control should be empty',
            "    When I apply the report filter",
            "    Then the report filter should be closed",
            "",
            "    Examples:",
            "      | Filter |",
            *(f"      | {_cell(key)} |" for key in cleared),
        ]
    return "\n".join(lines).rstrip() + "\n"


def _assertion(step: str) -> bool:
    return bool(re.match(r"^(?:I should |I should not |the .+ should |report filter should )", step, re.I))


def merge_feature(existing: str, filter_feature: str) -> tuple[str, int]:
    """Keep unrelated list/view scenarios; replace agent-guessed filter ones."""
    if not filter_feature:
        return existing, 0
    if not existing or "Feature:" not in existing:
        return filter_feature, 0
    items = feature_fixer.parse(existing)
    keep = []
    removed = 0
    for item in items:
        if not isinstance(item, feature_fixer.Outline):
            keep.append(item)
            continue
        steps = [step.text for step in item.steps]
        guessed_filter = bool(re.search(r"\bfilter\b", item.title, re.I) or any(
            re.search(r"\bfilter\b|^I click the (?:Reset|Close) button$", step, re.I)
            for step in steps))
        if guessed_filter or not any(_assertion(step) for step in steps):
            removed += 1
            continue
        keep.append(item)
    if not any(isinstance(item, feature_fixer.Outline) for item in keep):
        return filter_feature, removed
    keep.extend(item for item in feature_fixer.parse(filter_feature)
                if isinstance(item, feature_fixer.Outline))
    return feature_fixer.render(keep), removed


def validate_feature(feature: str, analysis: dict) -> None:
    """Reject orphan action sequences before they can be presented for review."""
    if not available(analysis) or not _navigation(analysis):
        return
    outlines = [item for item in feature_fixer.parse(feature)
                if isinstance(item, feature_fixer.Outline)]
    if not outlines or not any("Verified report filter controls" in item.title for item in outlines):
        raise ValueError("verified report filter scenarios are missing")
    weak = [item.title for item in outlines if not any(_assertion(step.text) for step in item.steps)]
    if weak:
        raise ValueError("report/dashboard scenario has no assertion: " + ", ".join(weak[:3]))


def add_script_steps(base: str, analysis: dict) -> str:
    controls = verified_controls(analysis)
    if not controls:
        return base
    actions = (_filter(analysis).get("actions") or {})
    config = json.dumps({"controls": controls, "actions": actions}, ensure_ascii=False)
    block = r'''
// ---- verified report filter steps ----
const REPORT_FILTER = __REPORT_FILTER_CONFIG__;
const reportSelected = {};
const reportExpected = {};
const REPORT_MODAL_SELECTOR = 'gb-filter .modal, gb-filter [role="dialog"], '
  + '.cdk-overlay-pane [role="dialog"], .cdk-overlay-pane .modal';
const reportHasControl = (_, el) => Object.values(REPORT_FILTER.controls).some((info) =>
  Cypress.$(el).find('[data-cy]').filter((_, node) =>
    node.getAttribute('data-cy') === info.data_cy).length > 0);
const reportIsInnermost = (_, el) => Cypress.$(el).find(REPORT_MODAL_SELECTOR)
  .filter(':visible').filter(reportHasControl).length === 0;
const reportModalNodes = ($body) => $body.find(REPORT_MODAL_SELECTOR).filter(':visible')
  .filter(reportHasControl).filter(reportIsInnermost);
const reportModal = () => cy.get('body').find(REPORT_MODAL_SELECTOR).filter(':visible')
  .filter(reportHasControl).filter(reportIsInnermost);
const reportOpener = () => cy.get('body').find('gb-filter .filterbutton, [title], [aria-label]')
  .filter((_, el) => el.matches('gb-filter .filterbutton')
    || /filter/i.test(el.getAttribute('title') || '')
    || /filter/i.test(el.getAttribute('aria-label') || '')).filter(':visible');
const reportControl = (name) => {
  const info = REPORT_FILTER.controls[name];
  expect(info, `verified report criterion ${name}`).to.exist;
  return reportModal().find('[data-cy]').filter(':visible').filter((_, el) =>
    el.getAttribute('data-cy') === info.data_cy).eq(info.occurrence);
};
const reportAction = (name) => {
  const info = REPORT_FILTER.actions[name];
  expect(info, `observed report filter action ${name}`).to.exist;
  return reportModal().find('button, [role="button"], .filter-actions .button_label').filter(':visible').filter((_, el) =>
    new RegExp('(?:^|\\s)' + name + '$').test(String(el.getAttribute('aria-label')
      || el.getAttribute('title') || Cypress.$(el).text()).replace(/\s+/g, ' ').trim().toLowerCase()));
};
When('I open the report filter', () => {
  Object.keys(reportSelected).forEach((name) => delete reportSelected[name]);
  Object.keys(reportExpected).forEach((name) => delete reportExpected[name]);
  reportOpener().should('have.length', 1).click({ force: true });
  reportModal().should('have.length', 1);
});
Then('the report filter should be open', () => {
  reportModal().should('have.length', 1);
});
Then('I should see the {string} report filter control', (name) => {
  reportControl(name).should('exist').and('be.visible');
});
const reportChoices = ($body, selected = [], wanted = '') => {
    const popup = $body.find('.cdk-overlay-pane:visible').filter((_, el) =>
      Cypress.$(el).find('#PicklistGrid').length > 0).last();
    const rows = popup.length ? popup.find('.ag-row').filter(':visible') : Cypress.$();
    const options = $body.find('.ng-dropdown-panel:visible .ng-option, '
      + '.cdk-overlay-pane:visible [role="option"], '
      + '.cdk-overlay-pane:visible mat-option, '
      + '[role="listbox"]:visible [role="option"]').filter(':visible');
    return rows.add(options).filter((_, el) => {
      const item = Cypress.$(el);
      const cells = item.find('.ag-cell').map((_, cell) =>
        String(cell.textContent || '').replace(/\s+/g, ' ').trim()).get().filter(Boolean);
      const label = String(el.matches('.ag-row') ? cells.join(' ') : item.text())
        .replace(/\s+/g, ' ').trim();
      const alreadyShown = selected.length && (el.matches('.ag-row')
        ? cells.some((value) => selected.includes(value)) : selected.includes(label));
      const matches = !wanted || (el.matches('.ag-row')
        ? cells.includes(wanted) || label === wanted : label === wanted);
      return label && matches && !alreadyShown && !item.hasClass('ng-option-disabled')
        && !item.hasClass('ng-option-selected')
        && item.attr('aria-selected') !== 'true'
        && !item.find('.ag-checkbox-input:checked, input[type="checkbox"]:checked').length;
    });
};
const selectReportOption = (name, value) => {
  const info = REPORT_FILTER.controls[name];
  expect(info && (info.selected_option_text === value || info.db_candidate === value),
    `sourced value for ${name}`).to.equal(true);
  return cy.get('body').then(($body) => {
    reportSelected[name] = reportControlSelectedText($body, info);
    reportExpected[name] = value;
  }).then(() => {
    if (reportSelected[name].includes(value)) return;
    return reportControl(name).click({ force: true });
  }).then(() => {
    if (reportSelected[name].includes(value)) return;
    return cy.get('body').should(($body) => {
      expect(reportChoices($body, reportSelected[name], value).length,
        `exact option ${value} for ${name}`).to.equal(1);
    });
  }).then(($body) => {
    if (reportSelected[name].includes(value)) return;
    const option = reportChoices($body, reportSelected[name], value).first();
    const checkbox = option.is('.ag-row') ? option.find('.ag-selection-checkbox').first() : Cypress.$();
    const cells = option.is('.ag-row') ? option.find('.ag-cell').filter((_, el) =>
      String(el.textContent || '').replace(/\s+/g, ' ').trim() === value) : Cypress.$();
    const cell = cells.length ? cells.first() : (option.is('.ag-row') ? option.find('.ag-cell').first() : Cypress.$());
    return cy.wrap(checkbox.length ? checkbox : (cell.length ? cell : option))
      .click({ force: true });
  }).then(() => cy.get('body').then(($body) => {
    if (reportSelected[name].includes(value)) return;
    const confirm = $body.find('.cdk-overlay-pane:visible .Titlecontainer .primary-s-text')
      .filter(':visible').filter((_, el) => /^select$/i.test(String(el.textContent || '').trim()));
    if (confirm.length === 1) return cy.wrap(confirm).click({ force: true });
  }));
};
When('I select {string} in the {string} report filter control', (value, name) =>
  selectReportOption(name, value));
Then('each selected report filter control should show its new option', () => {
  const names = Object.keys(reportSelected);
  expect(names.length, 'selected filter controls').to.be.greaterThan(1);
  return cy.wrap(names).each((name) => cy.get('body').should(($body) => {
    const after = reportControlSelectedText($body, REPORT_FILTER.controls[name]);
    expect(after, `selected value in ${name}`).to.include(reportExpected[name]);
  }));
});
const reportControlSelectedText = ($body, info) => {
  const controls = reportModalNodes($body).last().find('[data-cy]').filter(':visible').filter((_, el) =>
    el.getAttribute('data-cy') === info.data_cy);
  const root = controls.eq(info.occurrence).closest('.filter-control, .filter-field, .form-group');
  const labels = root.find('.ng-value-label').filter(':visible').map((_, el) =>
    String(el.textContent || '').replace(/\s+/g, ' ').trim()).get().filter(Boolean);
  if (labels.length) return labels;
  return root.find('input[data-cy$="-PickList"]').filter(':visible').map((_, el) =>
    String(el.value || '').replace(/\s+/g, ' ').trim()).get().filter(Boolean);
};
Then('the {string} report filter control should show {string}', (name, value) => {
  const info = REPORT_FILTER.controls[name];
  expect(reportExpected[name], `expected value for ${name}`).to.equal(value);
  cy.get('body').should(($body) => {
    const after = reportControlSelectedText($body, info);
    expect(after, `selected option in ${name}`).to.include(value);
  });
});
When('I close the report filter', () => {
  reportModal().find('.closeicon, [aria-label], [title]').filter((_, el) =>
    el.matches('.closeicon') || /close/i.test(el.getAttribute('aria-label') || '')
      || /close/i.test(el.getAttribute('title') || '')).filter(':visible').first().click({ force: true });
});
Then('the report filter should be closed', () => {
  cy.get('body').should(($body) => {
    expect(reportModalNodes($body), 'visible report filter modal').to.have.length(0);
  });
});
When('I apply the report filter', () => {
  reportAction('apply').should('have.length', 1).click({ force: true });
});
When('I clear the report filter', () => {
  reportAction('clear').should('have.length', 1).click({ force: true });
});
Then('the {string} report filter control should be empty', (name) => {
  const info = REPORT_FILTER.controls[name];
  cy.get('body').should(($body) => {
    expect(reportControlSelectedText($body, info), `cleared ${name}`).to.be.empty;
  });
});
'''.replace("__REPORT_FILTER_CONFIG__", config)
    return base.rstrip() + "\n\n" + block
