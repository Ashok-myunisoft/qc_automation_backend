"""Action evidence must survive into the feature pass plan without invented CRUD."""
import unittest

from service import pass_planner, screen_facts, screen_spec


PRIMARY = "projects/app/screens/item/item.component.html"
SHARED = "features/gblayout/gbformaction/formactionbar/gbformaction.component.html"


def _plan(html: str, shared_html: str = ""):
    files = [{"path": PRIMARY, "content": html}]
    if shared_html:
        files.append({"path": SHARED, "content": shared_html})
    rendered = screen_spec.rendered_from_html(files, "projects/app/screens/item")
    spec = {
        "formname": "Item", "screen_name": "Item", "fields": [
            {"name": "ItemName", "label": "Item Name", "kind": "input", "candidate": True,
             "active": True, "required": True, "readonly": False},
        ],
        "buttons": rendered["buttons"], "action_buttons": rendered["action_buttons"],
        "save_control_updates": rendered["save_control_updates"],
        "messages": {},
    }
    analysis = screen_facts.build_analysis_from_spec(
        spec, {"source_files": files}, "Inventory", "Item",
    )
    facts = pass_planner.build_facts(spec, analysis)
    return analysis["modules"][0]["pages"][0]["business_actions"], [p.id for p in pass_planner.plan_passes(facts)]


class ScreenActionTests(unittest.TestCase):
    def test_save_only_screen(self):
        actions, passes = _plan('<input formControlName="ItemName" data-cy="ItemName-Input">'
                                '<button data-cy="SaveForm">Save</button>')
        self.assertEqual([a["action_name"] for a in actions], ["Save"])
        self.assertIn("form_core", passes)
        self.assertFalse(any(p.startswith("update_") or p == "delete" for p in passes))

    def test_verified_crud_buttons_in_shared_component(self):
        actions, passes = _plan(
            '<input formControlName="ItemName"><gb-formaction [FormDetails]="form"></gb-formaction>',
            '<span data-cy="AddNewForm" (click)="addNewData()">New</span>'
            '<span data-cy="SaveForm" (click)="saveForm()">Save</span>'
            '<span data-cy="UpdateForm" (click)="saveForm()">Update</span>'
            '<span data-cy="DeleteForm" (click)="deleteForm()">Delete</span>',
        )
        self.assertEqual([a["action_name"] for a in actions], ["Add New", "Save", "Update", "Delete"])
        self.assertTrue(any(p.startswith("update_") for p in passes))
        self.assertIn("delete", passes)

    def test_shared_delete_explicitly_disabled(self):
        actions, passes = _plan(
            '<input formControlName="ItemName">'
            '<gb-formaction [IsDeleteButtonRequired]="false"></gb-formaction>',
            '<span data-cy="SaveForm" (click)="saveForm()">Save</span>'
            '<span data-cy="DeleteForm" (click)="deleteForm()">Delete</span>',
        )
        self.assertEqual([a["action_name"] for a in actions], ["Save"])
        self.assertNotIn("delete", passes)

    def test_edit_without_update_button_does_not_plan_update(self):
        actions, passes = _plan(
            '<input formControlName="ItemName"><button data-cy="SaveForm">Save</button>'
            '<div data-cy="EditForm" (click)="editItem()">Edit</div>',
        )
        self.assertEqual([a["action_name"] for a in actions], ["Save", "Edit"])
        self.assertFalse(any(p.startswith("update_") for p in passes))

    def test_edit_opens_form_whose_save_control_becomes_update(self):
        actions, passes = _plan(
            '<input formControlName="ItemName">'
            '<span data-cy="SaveForm" (click)="Save()" '
            '[title]="isEditMode() ? \'Update\' : \'Save\'">Save</span>'
            '<button data-cy="EditForm" (click)="editItem()">Edit</button>',
        )
        self.assertEqual([a["action_name"] for a in actions], ["Save", "Edit", "Update"])
        self.assertEqual(actions[-1]["data_cy"], "SaveForm")
        self.assertTrue(any(p.startswith("update_") for p in passes))

    def test_list_and_visibility_do_not_imply_delete(self):
        actions, passes = _plan(
            '<input formControlName="ItemName"><input data-cy="DeleteForm" title="Delete reason" *ngIf="showReason">'
            '<button data-cy="SaveForm">Save</button><div class="list-container"></div>',
        )
        self.assertEqual([a["action_name"] for a in actions], ["Save"])
        self.assertIn("list_behavior", passes)
        self.assertNotIn("delete", passes)


if __name__ == "__main__":
    unittest.main()
