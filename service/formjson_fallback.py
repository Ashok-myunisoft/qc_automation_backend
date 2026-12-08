"""Focused checks for the verified FormJSON fallback path."""
import json
import unittest

from service import screen_spec


class _Source:
    def __init__(self, files):
        self.files = files

    def fetch_file(self, path):
        return self.files.get(path)


class FormJsonFallbackTests(unittest.TestCase):
    def setUp(self):
        self.moved_path = "apps/demo/config/forms/renamed-skill.json"
        self.tree = [
            "projects/demo/src/skill/skill.component.ts",
            self.moved_path,
            "apps/demo/other/not-a-form.json",
        ]
        self.source_files = [
            {
                "path": "projects/demo/src/skill/skill.component.ts",
                "content": "new GBBaseFormGroup(this.injector, 'skilldomain', this.MenuId, 'demo');",
            },
            {
                "path": "projects/demo/src/skill/skill.component.html",
                "content": '<input formControlName="Code" data-cy="Code-Input">',
            },
        ]
        self.src = _Source({
            self.moved_path: json.dumps([
                {"Name": "Code", "Label": "Code", "Type": "string", "Required": True},
            ]),
            "apps/demo/other/not-a-form.json": json.dumps({"hello": "world"}),
        })

    def test_context_offers_moved_json_path_to_locator(self):
        context = screen_spec.formjson_locator_context(
            self.source_files, "projects/demo/src/skill", self.tree,
        )
        self.assertIn(self.moved_path, context["repository_paths"])
        self.assertIn("skilldomain", context["likely_form_names"])

    def test_agent_path_must_be_an_existing_tree_formjson(self):
        self.assertIsNone(screen_spec.load_formjson_at_path(self.src, self.tree, "../secret.json"))
        self.assertIsNone(screen_spec.load_formjson_at_path(self.src, self.tree, "made/up.json"))
        self.assertIsNone(screen_spec.load_formjson_at_path(self.src, self.tree, "apps/demo/other/not-a-form.json"))
        loaded = screen_spec.load_formjson_at_path(self.src, self.tree, self.moved_path)
        self.assertEqual(loaded[0], self.moved_path)
        self.assertEqual(loaded[1][0]["Name"], "Code")

    def test_verified_moved_path_builds_a_screen_spec(self):
        spec = screen_spec.build_screen_spec(
            self.src, "projects/demo/src/skill", self.source_files, self.tree,
            formjson_path=self.moved_path,
        )
        self.assertEqual(spec["formjson_path"], self.moved_path)
        self.assertEqual(spec["formname"], "renamed-skill")
        self.assertEqual(spec["fields"][0]["name"], "Code")


if __name__ == "__main__":
    unittest.main()
