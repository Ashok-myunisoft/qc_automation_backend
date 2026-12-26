"""Live discovery for report/dashboard filters.

The ERP builds report criteria at runtime. This scanner keeps field metadata
and one selected display value per verified picker, never complete responses.
"""

from __future__ import annotations

import json
import re


PREAMBLE = r'''
const reportFilterResponses = [];
const reportFilterArrayKeys = new Set(['ReportCriteriaArray', 'WebServiceSettingArray', 'CriteriaConfigArray']);
const reportFilterMetaKeys = [
  'WebServiceCriteriaAttributeId', 'CriteriaAttributeId', 'WebServiceCriteriaFieldName',
  'WebServiceCriteriaDisplayName', 'CriteriaAttributeName', 'CriteriaAttributeTypeName',
  'WebServiceSettingDetailDisplayName', 'WebServiceSettingDetailIsVisible',
  'WebServiceCriteriaDisplaySlNo', 'CriteriaConfigAttributeFieldDisplayName',
  'CriteriaAttributePicklistURI', 'CriteriaAttributePicklistSecondURI',
  'CriteriaAttributePicklistDisplayFieldName', 'CriteriaAttributePicklistSelectionFieldName'
];
function installReportFilterCapture() {
  cy.intercept('**/*', (request) => {
    if (request.resourceType && !['xhr', 'fetch'].includes(request.resourceType)) return;
    request.on('response', (response) => {
      if (reportFilterResponses.length >= 200) return;
      let body = response.body;
      if (typeof body === 'string' && body.length < 500000 && /^[\s]*[\[{]/.test(body)) {
        try { body = JSON.parse(body); } catch (_) { return; }
      }
      const decode = (value) => {
        if (typeof value !== 'string' || value.length > 500000 || !/^[\s]*[\[{]/.test(value)) return value;
        try { return JSON.parse(value); } catch (_) { return value; }
      };
      const visit = (input, depth) => {
        const node = decode(input);
        if (!node || typeof node !== 'object' || depth > 10) return;
        if (Array.isArray(node)) { node.slice(0, 200).forEach((item) => visit(item, depth + 1)); return; }
        const arrays = {};
        Object.entries(node).forEach(([key, raw]) => {
          const value = decode(raw);
          if (reportFilterArrayKeys.has(key) && Array.isArray(value)) {
            arrays[key] = value.slice(0, 200).map((row) => {
              if (!row || typeof row !== 'object') return null;
              const meta = {};
              reportFilterMetaKeys.forEach((name) => {
                if (row[name] !== undefined && row[name] !== null) meta[name] = String(row[name]).slice(0, 120);
              });
              return meta;
            }).filter(Boolean);
          } else if (value && typeof value === 'object') visit(value, depth + 1);
        });
        if (Object.values(arrays).some((rows) => rows.length) && reportFilterResponses.length < 200) {
          reportFilterResponses.push({ arrays, menu_name: String(node.MenuDisplayName || node.MenuName || '').slice(0, 120) });
        }
      };
      visit(body, 0);
    });
  });
}
'''


SCAN_STEPS = r'''
Then('I inspect live report filters', () => {
  const clean = (value) => String(value || '').replace(/\s+/g, ' ').trim().slice(0, 160);
  const write = (value) => cy.readFile(Cypress.env('SCAN_OUT')).then((result) => {
    result.report_filter = value;
    cy.writeFile(Cypress.env('SCAN_OUT'), result);
  });
  const picklistChoices = ($body, selected = []) => {
    const popup = $body.find('.cdk-overlay-pane:visible').filter((_, el) =>
      Cypress.$(el).find('#PicklistGrid').length > 0).last();
    const rows = popup.length ? popup.find('.ag-row').filter(':visible') : Cypress.$();
    const options = $body.find('.ng-dropdown-panel:visible .ng-option, '
      + '.cdk-overlay-pane:visible [role="option"], '
      + '.cdk-overlay-pane:visible mat-option, '
      + '[role="listbox"]:visible [role="option"]').filter(':visible');
    return rows.add(options).filter((_, el) => {
      const item = Cypress.$(el);
      const cells = item.find('.ag-cell').map((_, cell) => clean(cell.textContent)).get().filter(Boolean);
      const label = clean(el.matches('.ag-row') ? cells.join(' ') : item.text());
      const alreadyShown = selected.length && (el.matches('.ag-row')
        ? cells.some((value) => selected.includes(value)) : selected.includes(label));
      return label && !alreadyShown && !item.hasClass('ng-option-disabled')
        && !item.hasClass('ng-option-selected')
        && item.attr('aria-selected') !== 'true'
        && !item.find('.ag-checkbox-input:checked, input[type="checkbox"]:checked').length;
    });
  };
  const picklistPane = ($body) => $body.find('.cdk-overlay-pane:visible').filter((_, el) =>
    Cypress.$(el).find('#PicklistGrid').length > 0).last();
  const waitForPicklistClose = (remaining) => cy.get('body').then(($body) => {
    if (!picklistPane($body).length || remaining <= 0) return;
    return cy.wait(250).then(() => waitForPicklistClose(remaining - 1));
  });
  const dismissPicklist = () => cy.get('body').then(($body) => {
    const close = picklistPane($body).find('.closebutton mat-icon').filter(':visible').first();
    if (close.length) cy.wrap(close).click({ force: true });
  }).then(() => waitForPicklistClose(20));
  const waitForChoices = (remaining, selected = []) => cy.get('body').then(($body) => {
    if (picklistChoices($body, selected).length || remaining <= 0) return;
    return cy.wait(350).then(() => waitForChoices(remaining - 1, selected));
  });
  const selectedValuesFor = (control) => {
    const root = control.closest('.filter-control, .filter-field, .form-group');
    const labels = root.find('.ng-value-label').filter(':visible')
      .map((_, el) => clean(el.textContent)).get().filter(Boolean);
    if (labels.length) return labels;
    return root.find('input[data-cy$="-PickList"]').filter(':visible')
      .map((_, el) => clean(el.value)).get().filter(Boolean);
  };
  const waitForSelection = (read, before, remaining) => cy.get('body').then(() => {
    const after = read();
    if ((after.length > 0 && JSON.stringify(after) !== JSON.stringify(before)) || remaining <= 0) return;
    return cy.wait(250).then(() => waitForSelection(read, before, remaining - 1));
  });
  // Report dashboards often render the gb-filter after the menu navigation and
  // after the first data request. Give that component a short settling window;
  // a missing filter remains a valid result for non-report screens.
  cy.wait(3000);
  dismissPopups({ quietMs: 1000, max: 12, quietChecks: 3 });
  cy.get('body').then(($body) => {
    const doc = $body[0].ownerDocument;
    const pageMeta = { url: String(doc.location.href || ''), title: clean($body.find('h1,h2,h3,.title,.screen-title').first().text()) };
    const openerSelector = 'gb-filter .filterbutton, [title], [aria-label]';
    const filterOpeners = ($root) => $root.find(openerSelector).filter((_, el) =>
      el.matches('gb-filter .filterbutton') || /filter/i.test(el.getAttribute('title') || '')
        || /filter/i.test(el.getAttribute('aria-label') || '')).filter(':visible');
    const currentModal = () => {
      const report = Cypress.$(doc).find('gb-filter .modal, gb-filter [role="dialog"]')
        .filter(':visible').last();
      if (report.length) return report;
      const overlaySelector = '.cdk-overlay-pane [role="dialog"], .cdk-overlay-pane .modal';
      const hasFilterControls = (_, el) => Cypress.$(el)
        .find('.filter-control, .filter-field, .filter-date, [data-cy$="-PickListDrop"]').length > 0;
      const overlay = Cypress.$(doc).find(overlaySelector).filter(':visible')
        .filter(hasFilterControls).filter((_, el) => Cypress.$(el).find(overlaySelector)
          .filter(':visible').filter(hasFilterControls).length === 0);
      return overlay.length === 1 ? overlay : Cypress.$();
    };
    const waitForModal = (remaining) => cy.get('body').then(() => {
      if (currentModal().length || remaining <= 0) return;
      return cy.wait(250).then(() => waitForModal(remaining - 1));
    });
    // The modal shell and picklist hosts can appear before their child controls.
    // Give visible hosts time to render their own data-cy controls before taking
    // the snapshot; hosts that never expose one remain rendered without a selector.
    const waitForPicklistControls = (remaining) => cy.get('body').then(() => {
      const hosts = currentModal().find('gb-newpicklist').filter(':visible');
      const pending = hosts.filter((_, el) => Cypress.$(el).find('[data-cy]:visible').length === 0);
      if (!pending.length || remaining <= 0) return;
      return cy.wait(250).then(() => waitForPicklistControls(remaining - 1));
    });
    const fieldSelector = 'input, select, textarea, ng-select, mat-select, gb-newpicklist, [role="combobox"], [data-cy$="-PickListDrop"], [data-cy$="-DatePickerToggle"]';
    const waitForFieldSettle = (remaining, previous = -1, quiet = 0) => cy.get('body').then(() => {
      const count = currentModal().find(fieldSelector).filter(':visible').length;
      if (remaining <= 0 || (quiet >= 7 && count > 0)) return;
      return cy.wait(300).then(() => waitForFieldSettle(
        remaining - 1, count, count === previous ? quiet + 1 : 0));
    });
    const modalDiagnostics = () => {
      const describe = (el) => ({
        tag: el.tagName.toLowerCase(),
        class: clean(el.getAttribute('class')).slice(0, 100),
        role: el.getAttribute('role') || '',
        data_cy: el.getAttribute('data-cy') || '',
      });
      const visible = (selector) => Cypress.$(doc).find(selector).filter(':visible');
      const actions = visible('button, [role="button"], .filter-actions .button_label')
        .filter((_, el) => /^(apply|clear)$/i.test(clean(el.getAttribute('aria-label')
          || el.getAttribute('title') || el.textContent)));
      const filterModal = visible('.cdk-overlay-pane .modal').filter((_, el) => Cypress.$(el)
        .find('.filter-control, .filter-field, .filter-date, [data-cy$="-PickListDrop"]').length > 0).last();
      return {
        candidates: visible('gb-filter, .modal, [role="dialog"], .cdk-overlay-pane')
          .slice(0, 20).map((_, el) => describe(el)).get(),
        actions: actions.slice(0, 8).map((_, el) => ({
          ...describe(el), ancestors: Cypress.$(el).parents().slice(0, 5)
            .map((_, parent) => describe(parent)).get(),
        })).get(),
        action_text: filterModal.find('*').filter(':visible').filter((_, el) =>
          /^(apply|clear)$/i.test(clean(el.textContent)))
          .slice(0, 12).map((_, el) => describe(el)).get(),
        controls: visible('[data-cy$="-PickListDrop"], input, select, textarea, [role="combobox"]')
          .slice(0, 20).map((_, el) => describe(el)).get(),
      };
    };
    const actionSelector = 'button, [role="button"], .filter-actions .button_label';
    const action = (name) => {
      const matches = currentModal().find(actionSelector).filter(':visible').filter((_, el) =>
        new RegExp('(?:^|\\s)' + name + '$').test(
          clean(el.getAttribute('aria-label') || el.getAttribute('title') || Cypress.$(el).text()).toLowerCase()));
      return matches.length === 1 ? matches.first() : Cypress.$();
    };
    const openers = filterOpeners(Cypress.$(doc));
    if (!openers.length) {
      write({ available: false, reason: 'no live filter opener', ...pageMeta, dialogs: [], response_candidates: reportFilterResponses });
      return;
    }
    const dialogs = [];
    cy.wrap(Array.from({ length: openers.length }, (_, index) => index)).each((index) => {
      cy.get(openerSelector).filter((_, el) =>
        el.matches('gb-filter .filterbutton') || /filter/i.test(el.getAttribute('title') || '')
          || /filter/i.test(el.getAttribute('aria-label') || '')).filter(':visible').eq(index)
        .click({ force: true });
      waitForModal(32);
      waitForPicklistControls(40);
      waitForFieldSettle(30);
      cy.get('body').then(($current) => {
        const doc = $current[0].ownerDocument;
        const modal = currentModal();
        const diagnostics = modalDiagnostics();
        const fields = [];
        const seenGroups = new Set();
        const controls = fieldSelector;
        const collect = () => {
          currentModal().find(controls).filter(':visible').each((_, control) => {
            const item = Cypress.$(control);
            const group = item.closest('.filter-control, .filter-date, .filter-field, .form-group, mat-form-field, .mat-mdc-form-field');
            const root = group.length ? group : item;
            if (seenGroups.has(root[0])) return;
            seenGroups.add(root[0]);
            const dataCyValues = root.find('[data-cy]').addBack('[data-cy]')
              .map((_, el) => el.getAttribute('data-cy')).get().filter(Boolean);
            const labelNode = root.find('label, mat-label, .input_value, .mat-mdc-floating-label, .mat-form-field-label').first();
            const label = clean(labelNode.text() || root.prev('label').text()
              || item.attr('aria-label') || item.attr('placeholder')
              || (dataCyValues[0] || '').replace(/-(PickListDrop|PickList|Input|DatePickerToggle)$/i, ''));
            if (!label && !dataCyValues.length) return;
            const primary = dataCyValues.find((value) => /-(?:Input|PickList|PickListDrop|DatePickerToggle|CheckBox|UnCheckBox|ComboBox|Textarea)$/i.test(value)) || dataCyValues[0] || '';
            fields.push({ label, kind: control.tagName.toLowerCase(), data_cy: primary,
              data_cy_values: [...new Set(dataCyValues)] });
          });
        };
        collect();
        const scrollers = modal.find('*').addBack().filter((_, el) => {
          const overflow = doc.defaultView.getComputedStyle(el).overflowY;
          return el.clientHeight > 0 && el.scrollHeight > el.clientHeight + 40
            && (/auto|scroll|overlay/.test(overflow) || el.scrollTop < el.scrollHeight - el.clientHeight);
        }).get();
        scrollers.forEach((el) => {
          el.scrollTop = el.scrollHeight;
          el.dispatchEvent(new doc.defaultView.Event('scroll', { bubbles: true }));
        });
        const finish = () => {
          collect();
          // Discovery may leave the modal scrolled to its last field. Return
          // to the top before probing choices so earlier pickers are visible.
          scrollers.forEach((el) => {
            el.scrollTop = 0;
            el.dispatchEvent(new doc.defaultView.Event('scroll', { bubbles: true }));
          });
          const current = currentModal();
          const actions = {};
          ['apply', 'clear'].forEach((name) => {
            const found = action(name);
            if (found.length) actions[name] = { tag: found[0].tagName.toLowerCase(),
              data_cy: found.attr('data-cy') || '', text: name };
          });
          const close = current.find('.closeicon, [aria-label], [title]').filter((_, el) =>
            el.matches('.closeicon') || /close/i.test(el.getAttribute('aria-label') || '')
              || /close/i.test(el.getAttribute('title') || '')).filter(':visible').first();
          actions.close = { available: close.length === 1 };
          const heading = clean(current.find('.sticky-header, h1, h2, h3').first().text());
          // A selector proves that a picklist is present, not that it has
          // selectable choices. Wait for its own rendered rows; AG Grid often
          // opens before the picklist request has returned. Test one selection
          // while those rows are still open. Retain the exact UI display value.
          const picklists = fields.filter((field) => field.data_cy_values.some(
            (value) => /-PickListDrop$/i.test(value)));
          picklists.forEach((field) => {
            const selector = field.data_cy_values.find((value) => /-PickListDrop$/i.test(value));
            const prior = fields.slice(0, fields.indexOf(field)).filter((item) =>
              item.data_cy_values.includes(selector)).length;
            const control = currentModal().find('[data-cy]').filter(':visible').filter((_, el) =>
              el.getAttribute('data-cy') === selector).eq(prior);
            field.initial_selection_count = selectedValuesFor(control).length;
            field.has_selection = field.initial_selection_count > 0;
          });
          picklists.sort((a, b) => Number(Boolean(a.has_selection)) - Number(Boolean(b.has_selection)));
          let selectedForApply = false;
          cy.wrap(picklists).each((field) => {
            const selector = field.data_cy_values.find((value) => /-PickListDrop$/i.test(value));
            const prior = fields.slice(0, fields.indexOf(field)).filter((item) =>
              item.data_cy_values.includes(selector)).length;
            let selectedValues = [];
            let attempted = false;
            let opened = false;
            const controlForField = () => currentModal().find('[data-cy]').filter(':visible').filter((_, el) =>
              el.getAttribute('data-cy') === selector).eq(prior);
            dismissPicklist();
            cy.get('body').then(() => {
              const target = currentModal().find('[data-cy]').filter((_, el) =>
                el.getAttribute('data-cy') === selector).eq(prior);
              if (target.length) target[0].scrollIntoView({ block: 'center', inline: 'nearest' });
            });
            cy.get('body').then(() => {
              const control = controlForField();
              if (control.length) {
                selectedValues = selectedValuesFor(control);
                field.has_selection = selectedValues.length > 0;
                opened = true;
                cy.wrap(control).click({ force: true });
              }
            });
            cy.then(() => opened ? waitForChoices(28, selectedValues) : null);
            cy.get('body').then(($body) => {
              const pane = picklistPane($body);
              const rows = pane.find('.ag-row').filter(':visible');
              field.option_probe = {
                control_found: opened,
                matching_controls: currentModal().find('[data-cy]').filter((_, el) =>
                  el.getAttribute('data-cy') === selector).length,
                picklist_dialog: pane.length > 0,
                grid_rows: rows.length,
                text_rows: rows.filter((_, el) => clean(Cypress.$(el).find('.ag-cell').text())).length,
                checked_rows: rows.filter((_, el) => Cypress.$(el)
                  .find('.ag-checkbox-input:checked, input[type="checkbox"]:checked').length > 0).length,
                aria_selected_rows: rows.filter('[aria-selected="true"]').length,
                ng_options: $body.find('.ng-dropdown-panel .ng-option').filter(':visible').length,
              };
              field.option_available = opened && picklistChoices($body, selectedValues).length > 0;
              const popup = pane;
              const confirm = popup.find('.Titlecontainer .primary-s-text').filter(':visible')
                .filter((_, el) => /^select$/i.test(clean(el.textContent)));
              field.picker_kind = confirm.length === 1 ? 'multi' : (popup.length ? 'single' : 'dropdown');
              if (field.option_available && actions.apply && openers.length === 1) {
                const option = picklistChoices($body, selectedValues).first();
                const checkbox = option.is('.ag-row') ? option.find('.ag-selection-checkbox').first() : Cypress.$();
                const cell = option.is('.ag-row') ? option.find('.ag-cell').first() : Cypress.$();
                field.apply_probe = { control: controlForField().length,
                  before: selectedValues.length, choices: picklistChoices($body, selectedValues).length,
                  checkbox: checkbox.length };
                attempted = true;
                cy.wrap(checkbox.length ? checkbox : (cell.length ? cell : option)).click({ force: true });
              }
            });
            cy.get('body').then(($body) => {
              if (!attempted) return;
              const confirm = $body.find('.cdk-overlay-pane:visible .Titlecontainer .primary-s-text')
                .filter(':visible').filter((_, el) => /^select$/i.test(clean(el.textContent)));
              field.apply_probe.confirm = confirm.length;
              if (confirm.length === 1) cy.wrap(confirm).click({ force: true });
            });
            cy.then(() => attempted ? waitForSelection(
              () => selectedValuesFor(controlForField()), selectedValues, 20) : null);
            cy.get('body').then(($body) => {
              if (attempted) {
                const after = selectedValuesFor(controlForField());
                field.apply_probe.after = after.length;
                field.selection_worked = after.length > 0
                  && JSON.stringify(after) !== JSON.stringify(selectedValues);
                if (field.selection_worked) {
                  const added = after.filter((value) => !selectedValues.includes(value));
                  if (added.length === 1) field.selected_option_text = clean(added[0]);
                  selectedForApply = true;
                }
              }
            });
            dismissPicklist();
            cy.get('body').then(($body) => {
              field.option_probe.picklist_closed = picklistPane($body).length === 0;
            });
          }).then(() => {
            dialogs.push({ heading, fields, visible: current.length > 0,
              scroll_sections: scrollers.length, actions, diagnostics });
            if (!selectedForApply) {
              const currentClose = currentModal().find('.closeicon, [aria-label], [title]')
                .filter((_, el) => el.matches('.closeicon')
                  || /close/i.test(el.getAttribute('aria-label') || '')
                  || /close/i.test(el.getAttribute('title') || '')).filter(':visible').first();
              if (currentClose.length) cy.wrap(currentClose).click({ force: true });
            }
          });
        };
        if (scrollers.length) cy.wait(400).then(finish);
        else finish();
      });
    }).then(() => {
      // Probe action outcomes only when this page has one unambiguous report
      // filter. The generated assertions will use only outcomes observed here.
      if (dialogs.length !== 1 || openers.length !== 1 || !dialogs[0].actions.close.available) return;
      const dialog = dialogs[0];
      const open = () => cy.get('body').then(($body) => {
        if (currentModal().length) return;
        const matches = filterOpeners(Cypress.$($body[0].ownerDocument));
        if (matches.length === 1) cy.wrap(matches.first()).click({ force: true });
      });
      const selected = () => dialog.fields.map((field) => {
        const selector = field.data_cy_values.find((value) => /-PickListDrop$/i.test(value)) || field.data_cy;
        if (!selector) return 0;
        const matches = currentModal().find('[data-cy]').filter(':visible')
          .filter((_, el) => el.getAttribute('data-cy') === selector);
        const occurrence = dialog.fields.slice(0, dialog.fields.indexOf(field)).filter((prior) =>
          (prior.data_cy_values.find((value) => /-PickListDrop$/i.test(value)) || prior.data_cy) === selector).length;
        const control = matches.eq(occurrence);
        return selectedValuesFor(control).length;
      });
      const close = () => {
        const hit = currentModal().find('.closeicon, [aria-label], [title]').filter((_, el) =>
          el.matches('.closeicon') || /close/i.test(el.getAttribute('aria-label') || '')
            || /close/i.test(el.getAttribute('title') || '')).filter(':visible').first();
        if (hit.length) cy.wrap(hit).click({ force: true });
      };
      if (dialog.actions.apply) {
        // Each picker supplied one new option during discovery. Apply all of
        // those choices together without reopening a picker or storing values.
        const candidates = dialog.fields.filter((field) => field.selection_worked);
        if (candidates.length) {
          let clicked = false;
          cy.get('body').then(() => {
            const hit = action('apply');
            if (hit.length === 1) {
              clicked = true;
              cy.wrap(hit).click({ force: true });
            }
          });
          cy.then(() => clicked ? cy.wait(650) : null);
          cy.get('body').then(() => {
            const worked = clicked && currentModal().length === 0;
            candidates.forEach((field) => { field.apply_worked = worked; });
            dialog.actions.apply.combined_worked = worked;
            if (worked) dialog.actions.apply.closes_modal = true;
            else if (currentModal().length) close();
          });
        }
        // Check the no-change Apply path after discovery so its refresh cannot
        // interrupt option loading. No picker is touched during this probe.
        // Reopen the filter fresh and Apply the state it shows on opening -
        // that reopened state is the correct baseline, because the generated
        // "apply with existing defaults" scenario opens the same way at run
        // time. Comparing against the pre-discovery counts would wrongly abort
        // whenever the combined Apply persisted a selection.
        let defaultClicked = false;
        open();
        cy.get('body').then(() => {
          if (!currentModal().length) return;
          const hit = action('apply');
          if (hit.length === 1) {
            defaultClicked = true;
            cy.wrap(hit).click({ force: true });
          }
        });
        cy.then(() => defaultClicked ? cy.wait(650) : null);
        cy.get('body').then(() => {
          dialog.actions.apply.defaults_worked = defaultClicked && currentModal().length === 0;
          if (dialog.actions.apply.defaults_worked) dialog.actions.apply.closes_modal = true;
          else if (currentModal().length) close();
        });
      }
      if (dialog.actions.clear) {
        open();
        let before = [];
        let clicked = false;
        cy.get('body').then(() => {
          before = selected();
          const hit = action('clear');
          if (hit.length) {
            clicked = true;
            cy.wrap(hit).click({ force: true });
          }
        });
        cy.wait(350);
        cy.get('body').then(() => {
          if (currentModal().length) {
            const after = selected();
            if (clicked) dialog.fields.forEach((field, index) => {
              field.clear_empty = before[index] > 0 && after[index] === 0;
            });
            const hit = action('apply');
            if (clicked && dialog.fields.some((field) => field.clear_empty) && hit.length === 1) {
              cy.wrap(hit).click({ force: true });
              cy.wait(650).then(() => {
                dialog.actions.clear.apply_worked = currentModal().length === 0;
                if (currentModal().length) close();
              });
            } else close();
          }
        });
      }
    }).then(() => write({ available: dialogs.some((item) => item.visible), ...pageMeta,
      opener_count: openers.length, dialogs, response_candidates: reportFilterResponses }));
  });
});
'''


def _key(value: object) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def reconcile(value: object, screen: str) -> dict:
    """Match runtime criteria to rendered controls without inventing selectors.

    The response can arrive more than once, and labels can repeat within one
    report. Match each occurrence separately; keep controls without data-cy as
    rendered but without a verified selector.
    """
    if not isinstance(value, dict):
        return {}
    result = dict(value)
    candidates = []
    fingerprints = set()
    for candidate in value.get("response_candidates") or []:
        if not isinstance(candidate, dict):
            continue
        fingerprint = json.dumps(candidate, sort_keys=True, ensure_ascii=False)
        if fingerprint not in fingerprints:
            fingerprints.add(fingerprint)
            candidates.append(candidate)
    result["response_candidates"] = candidates

    exact = [item for item in candidates if _key(item.get("menu_name")) == _key(screen)]
    selected = exact[0] if exact else next(
        (item for item in candidates if not item.get("menu_name")), None)
    if selected is None and len(candidates) == 1:
        selected = candidates[0]
    arrays = selected.get("arrays") or {} if selected else {}
    rows = arrays.get("ReportCriteriaArray") or []
    if not rows:
        rows = [row for group in ("CriteriaConfigArray", "WebServiceSettingArray")
                for row in arrays.get(group) or [] if isinstance(row, dict)
                and any(row.get(name) for name in (
                    "WebServiceCriteriaDisplayName", "CriteriaConfigAttributeFieldDisplayName",
                    "WebServiceSettingDetailDisplayName"))]

    dialogs = [dialog for dialog in value.get("dialogs") or []
               if isinstance(dialog, dict) and dialog.get("visible")]
    result["actions"] = dialogs[0].get("actions") or {} if len(dialogs) == 1 else {}
    rendered = [field for dialog in dialogs
                if isinstance(dialog, dict) and dialog.get("visible")
                for field in dialog.get("fields") or [] if isinstance(field, dict)]
    used = set()
    criteria = []
    selector_occurrences: dict[str, int] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        label = next((str(row[name]).strip() for name in (
            "WebServiceCriteriaDisplayName", "CriteriaConfigAttributeFieldDisplayName",
            "WebServiceSettingDetailDisplayName", "CriteriaAttributeName") if row.get(name)), "")
        name = next((str(row[name]).strip() for name in (
            "WebServiceCriteriaFieldName", "CriteriaAttributeName") if row.get(name)), "")
        match = next((index for index, field in enumerate(rendered) if index not in used
                      and _key(field.get("label")) in {_key(label), _key(name)}), None)
        field = rendered[match] if match is not None else {}
        if match is not None:
            used.add(match)
        selectors = list(dict.fromkeys(str(item) for item in field.get("data_cy_values") or [] if item))
        if "date" in _key(label):
            dated = [item for item in selectors if _key(label) in _key(item)]
            preferred = dated[0] if len(dated) == 1 else ""
        else:
            preferred = next((item for item in selectors if item.lower().endswith("-picklistdrop")),
                             field.get("data_cy") or (selectors[0] if selectors else ""))
        occurrence = selector_occurrences.get(preferred, 0) if preferred else None
        if preferred and match is not None:
            selector_occurrences[preferred] = occurrence + 1
        criteria.append({
            "name": name, "label": label or name,
            "attribute_name": str(row.get("CriteriaAttributeName") or ""),
            "criterion_id": str(row.get("WebServiceCriteriaAttributeId") or row.get("CriteriaAttributeId") or ""),
            "picklist_uri": str(row.get("CriteriaAttributePicklistURI") or ""),
            "picklist_display_field": str(row.get("CriteriaAttributePicklistDisplayFieldName") or ""),
            "type": str(row.get("CriteriaAttributeTypeName") or ""),
            "order": str(row.get("WebServiceCriteriaDisplaySlNo") or ""),
            "rendered": match is not None, "data_cy": preferred,
            "selector_occurrence": occurrence,
            "data_cy_values": selectors,
            "clear_empty": bool(field.get("clear_empty")),
            "option_available": bool(field.get("option_available")),
            "picker_kind": str(field.get("picker_kind") or ""),
            "selection_worked": bool(field.get("selection_worked")),
            "apply_worked": bool(field.get("apply_worked")),
            "selected_option_text": (str(field.get("selected_option_text") or "")[:160]
                                     if field.get("selection_worked") and field.get("apply_worked") else ""),
        })
    result["criteria"] = criteria
    result["other_rendered_controls"] = [field for index, field in enumerate(rendered) if index not in used]
    return result


def usable(value: object) -> bool:
    return isinstance(value, dict) and value.get("available") is True and field_count(value) > 0


def field_count(value: object) -> int:
    if not isinstance(value, dict):
        return 0
    if value.get("criteria"):
        return sum(bool(item.get("rendered")) for item in value["criteria"] if isinstance(item, dict))
    return sum(len(item.get("fields") or []) for item in value.get("dialogs") or []
               if isinstance(item, dict))


def response_array_count(value: object) -> int:
    if not isinstance(value, dict):
        return 0
    if value.get("criteria"):
        return len(value["criteria"])
    rows = set()
    for candidate in value.get("response_candidates") or []:
        if isinstance(candidate, dict):
            for group in (candidate.get("arrays") or {}).values():
                for row in group or []:
                    if isinstance(row, dict) and row:
                        rows.add(json.dumps(row, sort_keys=True, ensure_ascii=False))
    return len(rows)
