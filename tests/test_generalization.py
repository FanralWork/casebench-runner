import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from input_structure import detect_tree_records
from contextlib import ExitStack
from main import (Budget, CandidateSources, IntegrationError, PythonResult, TaskRunner, collect_tasks, find_tasks,
                  load_tools, prepare_checkers, prepare_sources, write_archive)
from qwen_client import (QwenClient, QwenError, TaskReview, TaskTools, input_contract, input_validation_prompt,
                         parse_examples, parse_hack, parse_limits, parse_review)
from runner import Limits
from tests.independent_suite import create


class GeneralizationTests(unittest.TestCase):
    def test_reused_ids_do_not_reuse_online_settings_or_tools(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            create(root / "tasks")
            cases = {task["id"]: task for task in find_tasks(root / "tasks")}
            self.assertTrue(all(task["profile"].builtin_id is None for task in cases.values()))
            self.assertEqual(cases["3"]["profile"].comparison, "runtime-only")
            self.assertEqual(cases["7"]["profile"].comparison, "tokens")
            # Новые задачи запускаются как у жюри: PYTHONINTMAXSTRDIGITS=0, без лимита цифр.
            self.assertEqual(cases["9"]["profile"].python_max_digits, 0)
            old_tools = root / "work" / "7"
            old_tools.mkdir(parents=True)
            (old_tools / "gen.py").write_text("old generator")
            (old_tools / "validate.py").write_text("old validator")
            self.assertIsNone(load_tools(cases["7"], root / "work", None, prefer_qwen=False))

    def test_official_checker_file_and_explicit_comparison(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            create(root)
            task_dir = root / "3"
            custom = task_dir / "checker.py"
            custom.write_text("import sys\nsys.exit(0)\n")
            self.assertEqual(find_tasks(task_dir)[0]["profile"].checker, custom)
            (task_dir / "judge.json").write_text(json.dumps({"comparison": "runtime-only"}))
            profile = find_tasks(task_dir)[0]["profile"]
            self.assertIsNone(profile.checker)
            self.assertFalse(profile.automatic_comparison)

    def test_new_format_and_explicit_online_override(self):
        self.assertEqual(parse_limits("Time limit: 500 ms / Memory limit: 256 MiB"), (0.5, 256))
        self.assertEqual(parse_limits("Лимиты соревнования: 1,5 секунды CPU, 128 МиБ памяти."), (1.5, 128))
        self.assertEqual(parse_examples("### Sample Input 1\n```\n a \n```\n\n### Sample Output 1\n```\nb\n```"),
                         [(" a \n", "b\n")])
        known = find_tasks(Path("tasks/7"))[0]["profile"]
        generic = find_tasks(Path("tasks/7"), force_generic=True)[0]["profile"]
        self.assertEqual(known.comparison, "online-checker")
        self.assertIsNone(generic.builtin_id)

    def test_qwen_inputs_keep_whitespace_and_respect_explicit_labels(self):
        response = "```input\r\n\r\nimport data ...  \r\n\r\n```\n```output\nignored\n```"
        answer = parse_hack(response)
        self.assertEqual(answer.inputs, ["\nimport data ...  \n\n"])
        self.assertEqual(answer.generators, [])

    def test_incomplete_qwen_response_is_not_cached(self):
        with TemporaryDirectory() as directory:
            client = QwenClient(api_key="test", cache_dir=directory, log_path=None)
            content = "```input\n0\n```\n```python\nprint(123)"
            response = {"choices": [{"message": {"content": content}, "finish_reason": "length"}]}
            with patch.object(client, "_post_with_retries", return_value=response):
                with self.assertRaisesRegex(QwenError, "length"):
                    client.chat([])
                partial = parse_hack(client.chat([], allow_partial=True))
                self.assertEqual(partial.inputs, ["0\n"])
                self.assertEqual(partial.generators, [])
            self.assertEqual(list(Path(directory).iterdir()), [])
            response["choices"][0]["message"]["content"] = "complete response"
            response["choices"][0]["finish_reason"] = "stop"
            with patch.object(client, "_post_with_retries", return_value=response) as post:
                self.assertEqual(client.chat([]), "complete response")
                self.assertEqual(client.chat([]), "complete response")
                self.assertEqual(post.call_count, 1)

    def test_archive_checks_file_count_name_and_input_size(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            with self.assertRaisesRegex(IntegrationError, "128"):
                write_archive({f"1-{i}": "0\n" for i in range(1, 130)}, path)
            with self.assertRaisesRegex(IntegrationError, "ID"):
                write_archive({"../1-1": "0\n"}, path)
            with patch("main.MAX_TEST_INPUT_BYTES", 2):
                with self.assertRaisesRegex(IntegrationError, "больше"):
                    write_archive({"1-1": "я\n"}, path)
                archive, _ = write_archive({"1-1": "0\n"}, path)
            with ZipFile(archive) as bundle:
                self.assertEqual(bundle.namelist(), ["1-1.in"])
                self.assertEqual(bundle.read("1-1.in"), b"0\n")

    def test_independent_validator_repairs_an_overpermissive_validator(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            create(root)
            task, = find_tasks(root / "7", force_generic=True)
            qwen = Mock()
            qwen.task_tools.return_value = TaskTools("gen", "accept_everything", "original")
            qwen.task_review.return_value = TaskReview("review", ("1\n",), ("0\n", "2\n"), (), False)
            qwen.input_validator.return_value = "fixed"

            def run_python(source, *, stdin="", **_kwargs):
                return PythonResult("3\n", "", int(source in {"fixed", "review"} and stdin == "0\n"))

            sources = prepare_sources(task, SimpleNamespace(run_python=run_python),
                                      SimpleNamespace(work_dir=root, qwen_tools=False, include_tle=False),
                                      qwen, parse_examples(task["statement"]))
            self.assertEqual(sources.tools.validator, "fixed")
            self.assertEqual(sources.review.invalid_inputs, ("0\n",))
            self.assertIn("0\\n", qwen.input_validator.call_args.kwargs["feedback"])
            self.assertFalse(sources.validate("0\n"))
            self.assertTrue(sources.validate("2\n"))
            sources.tools = TaskTools("gen", "accept_everything")
            self.assertFalse(sources.validate("0\n"))

    def test_input_contract_contains_structural_guarantees_without_the_decision_property(self):
        text = (
            "# Tree check\nDecide whether this is a search tree with all equal path lengths.\n"
            "## Формат ввода\nRead n descriptions. Гарантируется, что граф является деревом.\n"
            "## Формат вывода\nPrint YES or NO.\n## Constraints\n1 <= n <= 1000.\n"
            "## Examples\n**Input**\n```\n2 1\n```\n**Output**\n```\nNO\n```\n"
        )
        contract = input_contract(text)
        self.assertIn("граф является деревом", contract)
        self.assertIn("1 <= n <= 1000", contract)
        self.assertNotIn("equal path lengths", contract)
        self.assertNotIn("Print YES", contract)
        self.assertIn('"2 1\\n"', input_validation_prompt(text, ["2 1\n"]))

    def test_bad_probe_metadata_preserves_the_validator_for_calibration(self):
        review = parse_review("```python\nimport sys\nsys.exit(1)\n```\n```json\n[bad metadata]\n```")
        self.assertIn("sys.exit(1)", review.validator)
        self.assertEqual(review.valid_inputs, ())
        self.assertEqual(review.invalid_inputs, ())

    def test_tree_records_reject_invalid_topology_even_with_a_parseable_record_layout(self):
        contract = ("The first line gives n and root. Records are `ID Key Left Right Flag`. "
                    "Missing children are `null`. It is guaranteed that the input is a binary tree.")
        shape_valid = "3 1\n1 2 2 3 B\n2 5 null null B\n3 1 null null R\n"
        schema = detect_tree_records(contract, (shape_valid,))
        self.assertIsNotNone(schema)
        self.assertIsNone(schema.error(shape_valid))
        self.assertIsNone(schema.error("0\n"))
        self.assertTrue(all(schema.error(test) for test in schema.invalid_probes((shape_valid,))))
        bad = "3 3\n1 1 3 3 B\n2 3 null 3 R\n3 2 null null B\n"
        self.assertIn("more than once", schema.error(bad))
        disconnected_cycle = "3 1\n1 0 null null B\n2 1 3 null R\n3 2 2 null B\n"
        self.assertIn("reachable", schema.error(disconnected_cycle))
        task = {"statement": contract, "profile": SimpleNamespace(builtin_id=None)}
        always_accept = Mock(return_value=PythonResult("", "", 0))
        sources = CandidateSources(task, TaskTools("gen", "first"), run_python=always_accept,
                                   include_max=False, review=TaskReview("second", (), (), (), False), structure=schema)
        self.assertFalse(sources.validate(bad))
        always_accept.assert_not_called()
        self.assertTrue(sources.validate(shape_valid))
        self.assertEqual(always_accept.call_count, 2)

    def test_validator_repair_preserves_positive_examples_and_generator_repair_preserves_validator(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            create(root)
            task, = find_tasks(root / "7", force_generic=True)
            qwen = Mock()
            qwen.task_tools.return_value = TaskTools("bad_gen", "primary", "original")
            qwen.repair_generator.return_value = "fixed_gen"
            qwen.task_review.return_value = TaskReview("bad_review", (), (), (), False)
            qwen.input_validator.return_value = "fixed_review"

            def run_python(source, *, stdin="", **_kwargs):
                if source in {"bad_gen", "fixed_gen"}:
                    return PythonResult("0\n" if source == "bad_gen" else "1\n", "", 0)
                return PythonResult("", "", int(source == "bad_review" or stdin == "0\n"))

            examples = parse_examples(task["statement"])
            sources = prepare_sources(task, SimpleNamespace(run_python=run_python),
                                      SimpleNamespace(work_dir=root, qwen_tools=False, include_tle=False), qwen, examples)
            self.assertEqual(sources.review.validator, "fixed_review")
            self.assertEqual(sources.tools.generator, "fixed_gen")
            self.assertEqual(sources.tools.validator, "primary")
            self.assertEqual(qwen.repair_generator.call_args.kwargs["previous"], "bad_gen")
            self.assertEqual(qwen.task_tools.call_count, 1)
            self.assertEqual(qwen.input_validator.call_args.kwargs["samples"], tuple(x for x, _ in examples))
            self.assertTrue(sources.validate("1\n"))
            self.assertFalse(sources.validate("0\n"))

    def test_semantic_checker_disagreement_does_not_report_wrong_answer(self):
        runner = TaskRunner.__new__(TaskRunner)
        runner.checker_program = object()
        runner.confirming_checker = object()
        runner.engine = Mock()
        runner.engine.check_files.side_effect = [False, True, False, False]
        limits = Limits(2, 256)
        self.assertIsNone(runner.compare_with_both(b"input", b"candidate", b"reference", limits=limits))
        self.assertIs(runner.compare_with_both(b"input", b"candidate", b"reference", limits=limits), False)

    def test_checker_repair_receives_the_failed_source_and_observed_result(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            create(root)
            task, = find_tasks(root / "3", force_generic=True)
            checker_error = "Checker returned None, expected accepted=False."
            runner = Mock()
            runner.install_generated_checker.side_effect = [checker_error, None, None]
            qwen = Mock()
            qwen.task_checker.side_effect = ["ambiguous_checker", "fixed_checker", "independent_checker"]
            search = SimpleNamespace(task=task, runner=runner, examples=parse_examples(task["statement"]),
                                     sources=SimpleNamespace(review=None))
            prepare_checkers(search, qwen)
            initial, repair, independent = qwen.task_checker.call_args_list
            self.assertEqual(initial.kwargs["previous"], "")
            self.assertEqual(repair.kwargs["previous"], "ambiguous_checker")
            self.assertEqual(repair.kwargs["feedback"], checker_error)
            self.assertEqual(independent.kwargs["previous"], "")
            self.assertTrue(independent.kwargs["confirming"])

    def test_network_budget_counts_attempts_but_allows_cache_hits(self):
        with TemporaryDirectory() as directory:
            client = QwenClient(api_key="test", cache_dir=directory, log_path=None, max_requests=1)
            response = {"choices": [{"message": {"content": "response"}, "finish_reason": "stop"}]}
            with patch.object(client, "_post", return_value=response) as post:
                self.assertEqual(client.chat([]), "response")
                self.assertEqual(client.chat([]), "response")
                with self.assertRaisesRegex(QwenError, "бюджет"):
                    client.chat([], cache_salt="new")
                self.assertEqual(post.call_count, 1)


class TaskInputTests(unittest.TestCase):
    def test_zip_with_top_folder_and_unsafe_paths(self):
        with TemporaryDirectory() as temp, ExitStack() as stack:
            archive = Path(temp) / "problems.zip"
            with ZipFile(archive, "w") as bundle:
                bundle.writestr("problems/2/statement.md", "Выведите число.")
                bundle.writestr("problems/2/2-correct.py", "print(1)")
                bundle.writestr("problems/2/2-1.py", "print(2)")
            tasks = collect_tasks([archive], stack)
            self.assertEqual([task["id"] for task in tasks], ["2"])
            self.assertEqual(sorted(tasks[0]["solutions"]), ["2-1"])
            with self.assertRaises(IntegrationError):
                collect_tasks([archive, archive], stack)
            unsafe = Path(temp) / "unsafe.zip"
            with ZipFile(unsafe, "w") as bundle:
                bundle.writestr("../1/statement.md", "x")
            with self.assertRaises(IntegrationError):
                collect_tasks([unsafe], stack)

    def test_budget_reserves_time_for_submission(self):
        budget = Budget(100, reserve=45)
        self.assertLessEqual(budget.left(), 55)
        self.assertGreater(budget.left(), 50)
        budget.soft_deadline = budget.deadline - 90
        self.assertLessEqual(budget.left(), 10)
        self.assertFalse(Budget().expired())


if __name__ == "__main__":
    unittest.main()
