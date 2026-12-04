import importlib.util
import json
import re
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "export_us", Path(__file__).resolve().parents[1] / "export" / "export_us.py"
)
export = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export)


class ExportTests(unittest.TestCase):
    def test_id_filters_use_batch_top_level_id_without_mutating_fields(self):
        item = {"id": 113334, "fields": {"System.WorkItemType": "User Story"}}
        for operator, value, expected in [("eq", 113334, True), ("eq", 1, False), ("in", [1, 113334], True)]:
            with self.subTest(operator=operator, value=value):
                rules = [dict(field="System.Id", operator=operator, value=value)]
                self.assertEqual(export.matches_field_filters(item, rules), expected)
        self.assertNotIn("System.Id", item["fields"])

    def test_type_selection_uses_only_generic_filters(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            config_path = Path(folder) / "config.json"
            config = dict(organization="org", project="project", output_file=str(Path(folder) / "report.md"))
            items = [
                {"id": index, "fields": {"System.WorkItemType": kind, "System.Title": kind}}
                for index, kind in enumerate(["User Story", "Task", "Bug"], start=1)
            ]
            for rules, expected in [
                ([], ["User Story", "Task", "Bug"]),
                ([dict(field="System.WorkItemType", operator="eq", value="Task")], ["Task"]),
                ([dict(field="System.WorkItemType", operator="in", value=["User Story", "Bug"])], ["User Story", "Bug"]),
            ]:
                with self.subTest(rules=rules):
                    config["filters"] = rules
                    config_path.write_text(json.dumps(config), encoding="utf-8")
                    loaded = export.load_config(config_path)
                    with patch.object(export, "load_config", return_value=loaded), \
                         patch.object(export, "get_az_command", return_value="az"), \
                         patch.object(export, "fetch_work_item_ids", return_value=[1, 2, 3]) as query, \
                         patch.object(export, "fetch_work_items", return_value=items), \
                         patch.object(export, "build_output_item", wraps=export.build_output_item) as build:
                        export.export_work_items(export.build_parser().parse_args([]))
                    query.assert_called_once_with("az", "https://dev.azure.com/org", "project")
                    self.assertEqual([call.args[2]["fields"]["System.WorkItemType"] for call in build.call_args_list], expected)

    def test_output_destination_respects_absolute_and_relative_paths(self):
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            for configured, expected in [
                ("report.md", root / "export" / "out" / "report.md"),
                ("nested/report.md", root / "export" / "out" / "nested" / "report.md"),
                (str(root / "external" / "report.md"), root / "external" / "report.md"),
            ]:
                with self.subTest(configured=configured):
                    config = dict(organization="org", project="project", output_file=configured)
                    with patch.object(export, "__file__", str(root / "export" / "export_us.py")), \
                         patch.object(export, "load_config", return_value=config), \
                         patch.object(export, "get_az_command", return_value="az"), \
                         patch.object(export, "fetch_work_item_ids", return_value=[]):
                        export.export_work_items(export.build_parser().parse_args([]))
                    self.assertEqual(expected.read_text(encoding="utf-8"), "# Azure DevOps Work Items\n")


    def test_main_writes_failure_to_file_and_console(self):
        import io
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            console = io.StringIO()
            with patch.object(export, "__file__", str(Path(folder) / "export_us.py")), \
                 patch.object(export.sys, "argv", ["export_us.py"]), \
                 patch.object(export.sys, "stdout", console), \
                 patch.object(export, "load_config", side_effect=ValueError("invalid config")):
                with self.assertRaisesRegex(ValueError, "invalid config"):
                    export.main()
            logs = list((Path(folder) / "out" / "logs").glob("*.log"))
            self.assertEqual(len(logs), 1)
            content = logs[0].read_text(encoding="utf-8")
            self.assertIn("invalid config", content)
            self.assertIn("invalid config", console.getvalue())
            self.assertIn("Leyendo configuracion", content)

    def test_azure_query_logs_operation_without_response_body(self):
        with patch.object(export.subprocess, "run") as run, self.assertLogs(export.LOGGER, level="INFO") as logs:
            run.return_value.returncode = 0
            run.return_value.stdout = '{"private": "sensitive content"}'
            result = export.run_az(["az", "devops", "invoke", "--resource", "wiql"])
        self.assertEqual(result, {"private": "sensitive content"})
        self.assertIn("wiql", "\n".join(logs.output))
        self.assertNotIn("sensitive content", "\n".join(logs.output))
        self.assertEqual(run.call_args.kwargs["stdin"], export.subprocess.DEVNULL)

    def test_azure_failure_explains_authentication_and_keeps_error(self):
        with patch.object(export.subprocess, "run") as run:
            run.return_value.returncode = 1
            run.return_value.stderr = "not authenticated"
            with self.assertRaisesRegex(RuntimeError, "(?s)not authenticated.*az login"):
                export.run_az(["az", "devops", "invoke", "--resource", "wiql"])

    def test_waiting_query_reports_progress(self):
        event_factory = export.threading.Event
        event = event_factory()
        original_wait = event.wait
        event.wait = lambda seconds=None: original_wait(0.001 if seconds == 15 else seconds)
        def respond(*args, **kwargs):
            export.time.sleep(0.03)
            return export.subprocess.CompletedProcess(args[0], 0, stdout="{}")
        with patch.object(export.threading, "Event", side_effect=[event, event_factory()]), \
             patch.object(export.subprocess, "run", side_effect=respond), \
             self.assertLogs(export.LOGGER, level="INFO") as logs:
            export.run_az(["az"])
        self.assertIn("Esperando respuesta", "\n".join(logs.output))
        self.assertTrue(event.is_set())

    def test_generic_field_filter_operators_and_types(self):
        fields = {"System.State": "Active", "Custom.Number": 0, "Custom.Flag": False,
                  "Custom.Empty": "  ", "Custom.Null": None,
                  "Custom.Analyst": {"uniqueName": "ana@example.com", "displayName": "Ana"},
                  "Custom.List": ["A"], "Custom.Object": {"name": "A"}}
        cases = [
            ("System.State", "eq", "active", True),
            ("System.State", "ne", "Closed", True),
            ("System.State", "in", ["New", "ACTIVE"], True),
            ("System.State", "not_in", ["Active"], False),
            ("System.State", "contains", "CTI", True),
            ("Custom.Analyst", "eq", "ANA@example.com", True),
            ("Custom.Analyst", "eq", "Ana", False),
            ("Custom.Number", "eq", 0.0, True),
            ("Custom.Number", "eq", "0", False),
            ("Custom.Flag", "eq", 0, False),
            ("Custom.Flag", "in", [0], False),
            ("Custom.Flag", "eq", False, True),
            ("Custom.Number", "contains", "0", False),
            ("Custom.Null", "eq", None, True),
            ("Custom.List", "ne", "A", False),
            ("Custom.Object", "not_in", ["B"], False),
        ]
        for name, operator, value, expected in cases:
            rule = dict(field=name, operator=operator, value=value)
            with self.subTest(rule=rule):
                export.validate_filters([rule])
                self.assertEqual(export.matches_field_filter(fields, rule), expected)
        self.assertFalse(export.matches_field_filter(fields, dict(
            field="System.State", operator="eq", value="active", case_sensitive=True)))
        for operator in ["eq", "ne", "in", "not_in", "contains"]:
            rule = dict(field="Missing", operator=operator,
                        value=["A"] if operator in ["in", "not_in"] else "A")
            self.assertFalse(export.matches_field_filter(fields, rule))
        for name, exists, empty in [("Missing", False, True), ("Custom.Empty", True, True),
                                    ("Custom.Null", True, True), ("Custom.Number", True, False),
                                    ("Custom.Flag", True, False)]:
            for operator, expected in [("exists", exists), ("not_exists", not exists),
                                       ("is_empty", empty)]:
                self.assertEqual(export.matches_field_filter(fields, dict(
                    field=name, operator=operator)), expected)

    def test_invalid_generic_filters_fail_before_azure_requests(self):
        invalid = [None, {}, [None], [{}], [dict(field=" ", operator="exists")],
                   [dict(field="X", operator="unknown")],
                   [dict(field="X", operator="eq")],
                   [dict(field="X", operator="in", value="A")],
                   [dict(field="X", operator="not_in", value=[])],
                   [dict(field="X", operator="contains", value=1)],
                   [dict(field="X", operator="eq", value={})],
                   [dict(field="X", operator="in", value=[{}])],
                   [dict(field="X", operator="exists", value=True)],
                   [dict(field="X", operator="exists", case_sensitive="false")],
                   [dict(field="X", operator="exists", typo=True)]]
        for filters in invalid:
            config = dict(organization="org", project="project",
                          output_file="test.md", filters=filters)
            with self.subTest(filters=filters), patch("sys.argv", ["export_us.py"]), \
                 patch.object(export, "load_config", return_value=config), \
                 patch.object(export, "get_az_command") as az, patch.object(Path, "mkdir") as mkdir:
                with self.assertRaisesRegex(ValueError, "filters"):
                    export.export_work_items(export.build_parser().parse_args())
                az.assert_not_called()
                mkdir.assert_not_called()

    def test_generic_filters_combine_with_title_and_sprints_before_discussions(self):
        config = dict(organization="org", project="project",
                      output_file="test.md", title_filter="Design", include_sprints="Sprint 1|Sprint 2",
                      exclude_sprints="Sprint 2", include_discussions=True,
                      filters=[dict(field="System.State", operator="in", value=["Active", "New"]),
                               dict(field="Custom.Analyst", operator="eq", value="ana@example.com")])
        items = [{"id": i, "fields": {"System.Title": "Design " + str(i),
                  "System.State": "Active", "Custom.Analyst": {"uniqueName": "ana@example.com"},
                  "System.IterationPath": "Project\\Sprint 1"}} for i in range(1, 7)]
        items[1]["fields"]["System.State"] = "Closed"
        items[2]["fields"].pop("Custom.Analyst")
        items[3]["fields"]["System.Title"] = "Other"
        items[4]["fields"]["System.IterationPath"] = "Project\\Sprint 2"
        items[5]["fields"]["System.IterationPath"] = "Project\\Sprint 3"
        with patch("sys.argv", ["export_us.py"]), \
             patch.object(export, "load_config", return_value=config), \
             patch.object(export, "get_az_command", return_value="az"), \
             patch.object(export, "fetch_work_item_ids", return_value=list(range(1, 7))), \
             patch.object(export, "fetch_work_items", return_value=items), \
             patch.object(export, "fetch_discussion", return_value=[]) as discussion, \
             patch.object(Path, "mkdir"), patch.object(Path, "write_text") as write, \
             patch("builtins.print"):
            export.export_work_items(export.build_parser().parse_args())
        markdown = write.call_args.args[0]
        self.assertEqual(re.findall(r"^## (\d+):", markdown, re.MULTILINE), ["1"])
        discussion.assert_called_once_with("az", "https://dev.azure.com/org", "project", 1)
        self.assertTrue(export.matches_field_filters({}, []))

    def test_optional_html_conversion_preserves_tables_strikes_and_links(self):
        html = (
            '<div style="color:red"><div><br></div><b>Design</b>'
            '<p>Oracle<span>&nbsp;</span>can consume data.</p>'
            '<ol><li>Parent</li><ol><li><table>'
            '<tr><td>Name</td><td>Type</td></tr>'
            '<tr><td><s>Created_By</s></td><td>varchar</td></tr>'
            '</table></li></ol><li>Next</li></ol>'
            '<p><a href="https://example.com/spec">Specification</a></p></div>'
        )
        item = dict(id=1, title="Task", description=html, acceptanceCriteria=html,
                    comments=html, discussion=[dict(addedBy="Ana", discussion=html)])
        original = json.loads(json.dumps(item))
        raw = export.build_markdown_output([item])
        self.assertEqual(raw.count(html), 4)
        self.assertEqual(export.build_markdown_output([item], False), raw)
        converted = export.build_markdown_output([item], True)
        for expected in ["**Design**", "Oracle can consume data.",
                         "| Name | Type |", "| --- | --- |", "~~Created\\_By~~",
                         "[Specification](https://example.com/spec)", "2. Next"]:
            self.assertEqual(converted.count(expected), 4)
        self.assertNotIn("<div", converted)
        self.assertNotIn("color:red", converted)
        self.assertNotIn("1. |", converted)
        self.assertEqual(item, original)

    def test_plain_text_and_code_spacing_survive_conversion(self):
        formatter = export.get_text_formatter(True)
        plain = "Existing **Markdown** and code `a_b`\n\n3 < 5 and 7 > 6"
        self.assertEqual(formatter(plain), plain)
        code = formatter('<pre>first\n\n\n    second</pre>')
        self.assertIn('first\n\n\n    second', code)
        self.assertEqual(formatter('<div><span>&nbsp;</span><br></div>'), '')

    def test_html_conversion_dependency_is_optional(self):
        with patch.dict("sys.modules", {"markdownify": None}):
            self.assertEqual(export.get_text_formatter(False)("<b>Text</b>"), "<b>Text</b>")
            with self.assertRaisesRegex(RuntimeError, "pip install -r"):
                export.get_text_formatter(True)

    def test_html_conversion_config_is_applied_and_validated_before_requests(self):
        for option in [None, False, True, "true", 1]:
            config = dict(organization="org", project="project",
                          output_file="test.md")
            if option is not None:
                config["convert_html_to_markdown"] = option
            item = {"id": 1, "fields": {"System.Description": "<b>Example</b>"}}
            with self.subTest(option=option), \
                 patch("sys.argv", ["export_us.py"]), \
                 patch.object(export, "load_config", return_value=config), \
                 patch.object(export, "get_az_command", return_value="az") as az, \
                 patch.object(export, "fetch_work_item_ids", return_value=[1]), \
                 patch.object(export, "fetch_work_items", return_value=[item]), \
                 patch.object(Path, "mkdir"), patch.object(Path, "write_text") as write, \
                 patch("builtins.print"):
                if option is not None and not isinstance(option, bool):
                    with self.assertRaisesRegex(ValueError, "convert_html_to_markdown"):
                        export.export_work_items(export.build_parser().parse_args())
                    az.assert_not_called()
                    write.assert_not_called()
                else:
                    export.export_work_items(export.build_parser().parse_args())
                    expected = "**Example**" if option else "<b>Example</b>"
                    self.assertIn(expected, write.call_args.args[0])

    def test_all_fields_are_always_requested_and_rendered_below_title(self):
        items = [
            {"id": 1, "fields": {
                "System.Title": "Task 1", "System.Description": "Unique description text",
                "System.History": "Latest discussion entry",
                "Custom.Analyst": {"uniqueName": "ana@example.com", "imageUrl": "avatar-url"},
                "Custom.ProgressPercentage": 0, "Custom.Enabled": False,
                "Custom.Empty": "", "Custom.Null": None,
            }},
            {"id": 2, "fields": {"System.Title": "Task 2", "Custom.Other": "Other value"}},
        ]
        # Old configurations cannot disable the new always-on behavior.
        for legacy_mode in [None, False, True]:
            config = dict(organization="org", project="project",
                          output_file="test.md")
            if legacy_mode is not None:
                config["include_all_fields"] = legacy_mode

            def respond(command):
                request = json.loads(Path(command[command.index("--in-file") + 1])
                                     .read_text(encoding="utf-8"))
                self.assertEqual(request["ids"], [1, 2])
                self.assertNotIn("fields", request)
                return {"value": items}

            with self.subTest(legacy_mode=legacy_mode), \
                 patch("sys.argv", ["export_us.py"]), \
                 patch.object(export, "load_config", return_value=config), \
                 patch.object(export, "get_az_command", return_value="az"), \
                 patch.object(export, "fetch_work_item_ids", return_value=[1, 2]), \
                 patch.object(export, "run_az", side_effect=respond), \
                 patch.object(export, "fetch_discussion") as discussion, \
                 patch.object(Path, "mkdir"), patch.object(Path, "write_text") as write, \
                 patch("builtins.print"):
                export.export_work_items(export.build_parser().parse_args())
            markdown = write.call_args.args[0]
            discussion.assert_not_called()
            self.assertIn("## 1: Task 1", markdown)
            self.assertIn("## 2: Task 2", markdown)
            for line in ["- **Custom.Analyst:** ana@example.com",
                         "- **Custom.ProgressPercentage:** 0", "- **Custom.Enabled:** false",
                         '- **Custom.Empty:** ""', "- **Custom.Null:** null",
                         "- **Custom.Other:** Other value"]:
                self.assertEqual(markdown.count(line), 1)
            self.assertLess(markdown.index("- **Custom.ProgressPercentage:**"),
                            markdown.index("### Description"))
            self.assertGreater(markdown.index("- **Custom.Other:**"), markdown.index("## 2:"))
            self.assertEqual(markdown.count("Unique description text"), 1)
            self.assertNotIn("System.Description", markdown)
            self.assertNotIn("System.History", markdown)
            self.assertNotIn("Latest discussion entry", markdown)
            self.assertNotIn("avatar-url", markdown)
            self.assertNotIn("### Additional fields", markdown)
            self.assertNotIn("```json", markdown)

    def test_multiline_values_remain_in_their_bullet(self):
        value = "First line\n# Heading\n```json\nLast line"
        rendered = export.build_field_lines({"Custom.Notes": value})[0]
        self.assertTrue(rendered.startswith("- **Custom.Notes:** First line"))
        self.assertTrue(all(line.startswith("  ") for line in rendered.splitlines()[1:]))
        self.assertNotIn("```", rendered)
        self.assertEqual(export.format_field_value({"count": 0}), '{"count": 0}')

    def test_additional_fields_preserve_other_objects_without_mutating_source(self):
        fields = {"System.Title": "Task", "Custom.Reviewers": [
            {"displayName": "Ana", "uniqueName": "ana@example.com"}],
            "Custom.Data": {"count": 0, "enabled": False},
            "Custom.UnknownIdentity": {"displayName": "Unknown", "id": "123"}}
        original = json.loads(json.dumps(fields))
        self.assertEqual(export.build_additional_fields(fields), {
            "Custom.Reviewers": ["ana@example.com"],
            "Custom.Data": {"count": 0, "enabled": False},
            "Custom.UnknownIdentity": {"displayName": "Unknown", "id": "123"}})
        self.assertEqual(fields, original)

    def test_no_additional_section_when_only_standard_fields_exist(self):
        item = export.build_output_item("org", "project", {
            "id": 1, "fields": {"System.Title": "Task", "System.Description": "Description text"}
        })
        markdown = export.build_markdown_output([item])
        self.assertNotIn("### Additional fields", markdown)
        self.assertEqual(markdown.count("Description text"), 1)

    def test_sprint_exclusions_use_exact_names(self):
        excluded = export.parse_excluded_sprints(" Sprint 1 | SPRINT 2 || ")
        for path, expected in [
            ("Project\\Release\\sprint 1", True),
            ("Project\\Sprint 2", True),
            ("Project\\Sprint 10", False),
            ("Project\\Sprint 1\\Child", False),
            (None, False),
        ]:
            with self.subTest(path=path):
                item = {"fields": {"System.IterationPath": path}}
                self.assertEqual(export.sprint_is_excluded(item, excluded), expected)
        self.assertEqual(export.parse_excluded_sprints(" | "), set())
        with self.assertRaisesRegex(ValueError, "exclude_sprints"):
            export.parse_excluded_sprints(["Sprint 1"])

    def test_excluded_sprints_are_not_exported_or_fetched_for_discussion(self):
        config = dict(organization="org", project="project",
                      output_file="test.md", exclude_sprints="Sprint 1|Sprint 2",
                      include_discussions=True)
        items = [
            {"id": i, "fields": {"System.Title": f"Task {i}",
                                  "System.IterationPath": f"Project\\Sprint {i}"}}
            for i in range(1, 4)
        ]
        with patch("sys.argv", ["export_us.py"]), \
             patch.object(export, "load_config", return_value=config), \
             patch.object(export, "get_az_command", return_value="az"), \
             patch.object(export, "fetch_work_item_ids", return_value=[1, 2, 3]), \
             patch.object(export, "fetch_work_items", return_value=items), \
             patch.object(export, "fetch_discussion", return_value=[]) as discussion, \
             patch.object(Path, "mkdir"), patch.object(Path, "write_text") as write, \
             patch("builtins.print"):
            export.export_work_items(export.build_parser().parse_args())
        markdown = write.call_args.args[0]
        self.assertNotIn("Task 1", markdown)
        self.assertNotIn("Task 2", markdown)
        self.assertIn("Task 3", markdown)
        discussion.assert_called_once_with("az", "https://dev.azure.com/org", "project", 3)

    def test_ten_thousand_items_and_temporary_file_cleanup(self):
        ids = list(range(2, 20001, 2))
        request_files = []

        def respond(command):
            self.assertIn("$top=1000", command)
            self.assertEqual(command[command.index("--resource") + 1], "wiql")
            request_file = Path(command[command.index("--in-file") + 1])
            request_files.append(request_file)
            query = json.loads(request_file.read_text(encoding="utf-8"))["query"]
            self.assertNotIn("[System.WorkItemType]", query)
            last_id = int(re.search(r"\[System.Id\] > (\d+)", query)[1])
            return {"workItems": [{"id": i} for i in ids if i > last_id][:1000]}

        with patch.object(export, "run_az", side_effect=respond) as az:
            self.assertEqual(export.fetch_work_item_ids("az", "org", "project"), ids)
        self.assertEqual(az.call_count, 11)
        self.assertTrue(all(not path.exists() for path in request_files))

    def test_query_file_removed_on_failure(self):
        request_files = []

        def fail(command):
            request_files.append(Path(command[command.index("--in-file") + 1]))
            raise RuntimeError("Request failed")

        with patch.object(export, "run_az", side_effect=fail):
            with self.assertRaisesRegex(RuntimeError, "Request failed"):
                export.fetch_work_item_ids("az", "org", "project")
        self.assertFalse(request_files[0].exists())

    def test_non_advancing_page_is_rejected(self):
        with patch.object(export, "run_az", return_value={"workItems": [{"id": 0}]}):
            with self.assertRaisesRegex(RuntimeError, "non-advancing"):
                export.fetch_work_item_ids("az", "org", "project")

    def test_discussion_paginates_over_updates_without_comments(self):
        comment = {"fields": {"System.History": {"newValue": "Later comment"}}}
        with patch.object(export, "run_az", side_effect=[
            {"value": [{"fields": {}}] * 200},
            {"value": [comment]},
            {"value": []},
        ]) as az:
            result = export.fetch_discussion("az", "org", "project", 1)
        self.assertEqual([entry["discussion"] for entry in result], ["Later comment"])
        for call, skip in zip(az.call_args_list, [0, 200, 201]):
            self.assertIn(f"$skip={skip}", call.args[0])
            self.assertIn("$top=200", call.args[0])

    def test_missing_work_items_fail_with_ids(self):
        with patch.object(export, "run_az", return_value={"value": [{"id": 1}]}):
            with self.assertRaisesRegex(RuntimeError, "omitted work item IDs: 2, 3"):
                export.fetch_work_items("az", "org", "project", [1, 2, 3])

    def test_complete_batch_succeeds(self):
        items = [{"id": 2}, {"id": 1}]
        with patch.object(export, "run_az", return_value={"value": items}):
            self.assertEqual(export.fetch_work_items("az", "org", "project", [1, 2]), items)

    def test_cli_filter_overrides_config_including_empty_string(self):
        config = dict(organization="org", project="project",
                      output_file="test.md", title_filter="Birdie")
        item = {"id": 1, "fields": {"System.Title": "Other task"}}
        for arguments, included in [([], False), (["--title-filter="], True),
                                    (["--title-filter=Other"], True)]:
            with self.subTest(arguments=arguments), \
                 patch("sys.argv", ["export_us.py"] + arguments), \
                 patch.object(export, "load_config", return_value=config), \
                 patch.object(export, "get_az_command", return_value="az"), \
                 patch.object(export, "fetch_work_item_ids", return_value=[1]), \
                 patch.object(export, "fetch_work_items", return_value=[item]), \
                 patch.object(Path, "mkdir"), patch.object(Path, "write_text") as write, \
                 patch("builtins.print"):
                export.export_work_items(export.build_parser().parse_args())
                self.assertEqual("Other task" in write.call_args.args[0], included)


if __name__ == "__main__":
    unittest.main()
