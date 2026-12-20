from pathlib import Path
import ast
import os
from concurrent.futures import ProcessPoolExecutor
import unittest
from dcp_bench.problems import OBJECTIVES, derived_metadata, origin, problems, read_description, read_metadata, reference_body
from dcp_bench.reference import Reference, embedded_instance, load_reference, select_instances
from dcp_bench.results import canonical, EvaluationError, strict_json
from dcp_bench.reference import ReferenceSession

ROOT = Path(__file__).resolve().parents[1]
SOURCE = '''
# Data
n = 2
optimize = False
# End of data
import cpmpy as cp
import json
x = cp.intvar(0, n, name="x")
y = cp.intvar(0, n, name="y")
model = cp.Model(x + y >= n if optimize else x + y == n)
if optimize:
    model.minimize(x + y)
model.solve()
solution = {"x": int(x.value()), "y": y.value()}
print(json.dumps(solution))
'''


def dataset_entries():
    """Yield (problem, source, label, instance) for every listed instance, plus the
    embedded example of problems whose instance list is empty."""
    for path in sorted((ROOT / "dataset").rglob("*.cpmpy.py")):
        source = path.read_text(encoding="utf-8-sig")
        json_path = path.parent / f"{path.parent.name}.json"
        records = strict_json(json_path.read_text(encoding="utf-8-sig")) if json_path.is_file() else []
        if isinstance(records, list) and records:
            for i, instance in enumerate(records):
                if isinstance(instance, dict):
                    yield path.parent.name, source, f"json:{i}", instance
        else:
            yield path.parent.name, source, "embedded", embedded_instance(source)


def _bounded_sat(source, instance, timeout=15):
    model, _ = load_reference(source, instance)
    model.solve(solver="ortools", time_limit=timeout, num_search_workers=1)
    return model.status().exitstatus.name


def _audit_entry(entry):
    return _bounded_sat(entry[1], entry[3])


class ReferenceTests(unittest.TestCase):
    def setUp(self):
        self.ref = Reference(SOURCE, {"n": 2, "optimize": False}, 5)

    def test_valid_and_invalid(self):
        self.assertEqual(self.ref.check({"x": 0, "y": 2}), {"x": 0, "y": 2})
        for value in ({}, {"x": 0}, {"x": 0, "y": 2, "extra": 1}, {"x": True, "y": 2},
                      {"x": 0.0, "y": 2}, {"x": [], "y": 2}, {"x": None, "y": 2},
                      {"x": "0", "y": 2}, {"x": -1, "y": 3}, {"x": 0, "y": 0}):
            with self.subTest(value=value), self.assertRaises(EvaluationError):
                self.ref.check(value)

    def test_optimization_and_fresh_assignments(self):
        ref = Reference(SOURCE, {"n": 2, "optimize": True}, 5)
        self.assertEqual(ref.optimum, 2)
        ref.check({"x": 0, "y": 2})
        ref.check({"x": 2, "y": 0})
        with self.assertRaisesRegex(EvaluationError, "optimum"):
            ref.check({"x": 2, "y": 2})

    def test_boolean_shapes_and_objective_alias(self):
        source = '''
import cpmpy as cp
model = cp.Model()
x = cp.boolvar(shape=(2,2))
model += cp.sum(x) >= 1
model.minimize(cp.sum(x))
if model.solve():
    solution = {"matrix": x.value().astype(int).tolist(), "cost": int(model.objective_value())}
'''
        ref = Reference(source, {}, 5)
        self.assertEqual(ref.check({"matrix": [[0, True], [False, 0]], "cost": 1})["matrix"], [[False, True], [False, False]])
        for value in ([[1, 0]], [[2, 0], [0, 0]], [1, 0, 0, 0]):
            with self.assertRaises(EvaluationError):
                ref.check({"matrix": value, "cost": 1})

    def test_unsat_optimization(self):
        source = SOURCE.replace("model.solve()", "model += x < 0\nmodel.solve()")
        with self.assertRaises(EvaluationError) as caught:
            Reference(source, {"n": 2, "optimize": True}, 5)
        self.assertEqual(caught.exception.reason, "unsupported_unsat")

    def test_unsat_satisfaction(self):
        source = SOURCE.replace("model.solve()", "model += x < 0\nmodel.solve()")
        with self.assertRaises(EvaluationError) as caught:
            Reference(source, {"n": 2, "optimize": False}, 5)
        self.assertEqual(caught.exception.reason, "unsupported_unsat")

    def test_maximization(self):
        source = SOURCE.replace("model.minimize(x + y)", "model.maximize(x + y)")
        ref = Reference(source, {"n": 2, "optimize": True}, 5)
        self.assertEqual(ref.optimum, 4)
        ref.check({"x": 2, "y": 2})
        with self.assertRaises(EvaluationError): ref.check({"x": 0, "y": 2})

    def test_reference_timeout(self):
        source = SOURCE.replace("import cpmpy as cp", "import time\ntime.sleep(10)\nimport cpmpy as cp")
        with self.assertRaises(EvaluationError) as caught:
            ReferenceSession(source, {"n": 2, "optimize": False}, 0.2)
        self.assertEqual(caught.exception.reason, "reference_timeout")

    def test_real_abbots_and_golomb(self):
        path = ROOT / "dataset/abbots_puzzle/abbots_puzzle.cpmpy.py"
        ref = Reference(path.read_text(), {}, 5)
        ref.check({"men": 5, "women": 25, "children": 70})
        with self.assertRaises(EvaluationError): ref.check({"men": 5})
        path = ROOT / "dataset/csplib_006_golomb_rulers/csplib_006_golomb_rulers.cpmpy.py"
        ref = Reference(path.read_text(), {"size": 4}, 5)
        ref.check({"marks": [0, 1, 4, 6], "length": 6})
        with self.assertRaises(EvaluationError) as caught:
            ref.check({"marks": [0, 1, 4, 9], "length": 9})
        self.assertEqual(caught.exception.reason, "suboptimal_solution")

    def test_presolve_keeps_the_optimum(self):
        # Two landings at least one apart, in either order. With CP-SAT's default
        # dual presolve this reports OPTIMAL 3; the optimum is 1.
        source = '''
# Data
earliest = [1, 0]
latest = [4, 4]
target = [4, 4]
penalty_before = [3, 1]
penalty_after = [5, 5]
# End of data
import cpmpy as cp
t = cp.intvar(0, 4, shape=2, name="t")
early = cp.intvar(0, 4, shape=2, name="early")
late = cp.intvar(0, 4, shape=2, name="late")
model = cp.Model(t >= earliest, t <= latest, t - target == late - early, cp.Abs(t[1] - t[0]) >= 1)
model.minimize(cp.sum(penalty_before * early + penalty_after * late))
model.solve()
solution = {"t": t.value().tolist(), "cost": int(model.objective_value())}
'''
        ref = Reference(source, embedded_instance(source), 5)
        self.assertEqual(ref.optimum, 1)
        ref.check({"t": [4, 3], "cost": 1})
        with self.assertRaises(EvaluationError) as caught:
            ref.check({"t": [3, 4], "cost": 3})
        self.assertEqual(caught.exception.reason, "suboptimal_solution")

    def test_no_solve_or_print_executed(self):
        source = SOURCE.replace("model.solve()", "model.solve(unsupported_keyword=True)").replace("print(json.dumps(solution))", "raise RuntimeError('tail executed')")
        load_reference(source, {"n": 3, "optimize": False})
        with self.assertRaisesRegex(EvaluationError, "Cannot load embedded data"):
            embedded_instance(SOURCE.replace("n = 2", "n = missing_parameter"))

    def test_instances(self):
        instance, other = {"n": 2, "optimize": False}, {"n": 3, "optimize": False}
        self.assertEqual(select_instances(SOURCE, [instance, other], 2), [("example", instance), ("json:1", other)])
        self.assertEqual(select_instances(SOURCE, [], 1), [("example", instance)])
        # A count is a budget: more than exists checks everything that exists.
        self.assertEqual(select_instances(SOURCE, [instance, other], 9),
                         [("example", instance), ("json:1", other)])
        for count, ids in [(0, None), (1, ["json:0"]), (1, ["example", "example"])]:
            with self.assertRaises(EvaluationError):
                select_instances(SOURCE, [instance, other], count, ids)

    def test_instance_metadata_does_not_inflate_coverage(self):
        example = {"n": 2, "optimize": False}
        other = {"n": 3, "optimize": False, "name": "first"}
        records = [dict(example, name="example copy"), other,
                   dict(other, name="renamed", note="same inputs")]
        self.assertEqual(select_instances(SOURCE, records, 2),
                         [("example", example), ("json:1", other)])
        self.assertEqual(len(select_instances(SOURCE, records, 3)), 2)
        for kwargs in ({"ids": ["json:0"]}, {"ids": ["json:2"]}):
            with self.assertRaises(EvaluationError):
                select_instances(SOURCE, records, **kwargs)
        with self.assertRaisesRegex(EvaluationError, "missing fields"):
            select_instances(SOURCE, [{"name": "missing inputs"}])
        folder = ROOT / "dataset/csplib_002_template_design"
        source = (folder / "csplib_002_template_design.cpmpy.py").read_text()
        records = strict_json((folder / "csplib_002_template_design.json").read_text())
        selected = select_instances(source, records, 2)
        fields = embedded_instance(source)
        self.assertNotEqual(*[canonical({k: value[k] for k in fields})
                              for _, value in selected])

    def test_quasigroup_necessary_order_condition(self):
        path = ROOT / "dataset/csplib_003_quasigroup_existence/csplib_003_quasigroup_existence.json"
        for instance in strict_json(path.read_text()):
            with self.subTest(order=instance["m"]):
                self.assertIn(instance["m"] % 4, (0, 1))
                self.assertNotEqual(instance["m"], 5)

    def test_strict_json(self):
        for value in ('{"x": 1, "x": 2}', '{"x": NaN}', '{'):
            with self.assertRaises(ValueError): strict_json(value)

    def test_dataset_audit(self):
        unsupported = {}
        standard = {}
        files = list((ROOT / "dataset").rglob("*.cpmpy.py"))
        self.assertTrue(files)
        for path in files:
            source = path.read_text(encoding="utf-8-sig")
            try:
                expected = embedded_instance(source)
                load_reference(source, expected)
            except EvaluationError as e:
                unsupported[path.parent.name] = e.reason
                continue
            json_path = path.parent / f"{path.parent.name}.json"
            if not json_path.is_file():
                standard[path.parent.name] = "missing paired instance JSON"
                continue
            try:
                records = strict_json(json_path.read_text(encoding="utf-8-sig"))
            except ValueError as e:
                standard[path.parent.name] = f"unreadable instance file: {e}"
                continue
            if not isinstance(records, list) or any(not isinstance(x, dict) for x in records):
                standard[path.parent.name] = "instance file must be a list of objects"
                continue
            if not records:
                if expected:
                    standard[path.parent.name] = "empty instance list but nonempty data section"
                continue
            # Corpus convention: the first entry is exactly the embedded example instance.
            if canonical(records[0]) != canonical(expected):
                standard[path.parent.name] = "first instance must be exactly the embedded example"
                continue
            problems = []
            for i, instance in enumerate(records):
                if set(expected) - set(instance):
                    problems.append(f"instance {i} missing data fields")
                    continue
                try:
                    load_reference(source, instance)
                except Exception as e:
                    problems.append(f"instance {i} does not build: {type(e).__name__}: {e}")
            extra = sorted({k for x in records for k in x if k not in set(expected) | {"name", "note"}})
            if extra:
                problems.append(f"unexpected additional keys: {extra}")
            if problems:
                standard[path.parent.name] = "; ".join(problems)
        self.assertFalse(unsupported, unsupported)
        self.assertFalse(standard, standard)

    def test_descriptions_are_files(self):
        """The description lives in description.md alone, not in the reference."""
        problems_found = {}
        for path in sorted((ROOT / "dataset").rglob("*.cpmpy.py")):
            try:
                if not read_description(path.parent):
                    problems_found[path.parent.name] = "empty description.md"
            except OSError:
                problems_found[path.parent.name] = "missing description.md"
            if ast.get_docstring(ast.parse(path.read_text(encoding="utf-8-sig"))) is not None:
                problems_found[path.parent.name] = "description in the reference's docstring"
        self.assertFalse(problems_found, problems_found)

    def test_outputs_are_not_only_the_objective(self):
        """A solution must show how it is reached: printing only the objective value leaves nothing to check."""
        only_objective = []
        for path in sorted((ROOT / "dataset").rglob("*.cpmpy.py")):
            source = path.read_text(encoding="utf-8-sig")
            model, outputs = load_reference(source, embedded_instance(source))
            objective = getattr(model, "objective_", None)
            if objective is not None and len(outputs) == 1 and str(next(iter(outputs.values()))) == str(objective):
                only_objective.append(path.parent.name)
        self.assertFalse(only_objective, only_objective)

    def test_metadata_is_current(self):
        """metadata.json says what the reference says. Fix: python -m dcp_bench.problems sync PROBLEM"""
        stale = {}
        for path in sorted((ROOT / "dataset").rglob("*.cpmpy.py")):
            problem = path.parent.name
            try:
                metadata = read_metadata(path.parent)
            except (OSError, ValueError) as error:
                stale[problem] = str(error)
                continue
            derived = derived_metadata(path.parent)
            wrong = [key for key, value in derived.items() if metadata.get(key) != value]
            wrong += [key for key in ("name", "timeout") if key in metadata and key not in derived]
            if wrong:
                stale[problem] = wrong
            elif metadata["objective"] not in OBJECTIVES or not metadata.get("category"):
                stale[problem] = "objective or category"
        self.assertFalse(stale, stale)

    def test_origin_comments(self):
        source = ("#!/usr/bin/python3\n# Category: csplib\n# Source: https://example.org/a\n"
                  "# Source description: Winston, page 3\n# Source and problem instances: https://example.org/b\n"
                  "# Timeout: 120\n\n# Data\nn = 1\n# End of data\nimport cpmpy\n")
        self.assertEqual(origin(source), {
            "category": "csplib", "timeout": 120,
            "sources": [{"kind": "origin", "url": "https://example.org/a"},
                        {"kind": "description", "text": "Winston, page 3"},
                        {"kind": "origin", "url": "https://example.org/b"},
                        {"kind": "instances", "url": "https://example.org/b"}]})
        self.assertEqual(reference_body(source), "# Data\nn = 1\n# End of data\nimport cpmpy\n")
        self.assertEqual(reference_body("# Data\nn = 1\n# End of data\n"), "# Data\nn = 1\n# End of data\n")
        with self.assertRaisesRegex(ValueError, "Unknown origin comment"):
            origin("# Sauce: https://example.org\n")

    def test_filtering(self):
        everything = problems()
        self.assertEqual(len(everything), len(list((ROOT / "dataset").rglob("*.cpmpy.py"))))
        chosen = problems(category="csplib", objective="minimize")
        self.assertTrue(chosen)
        self.assertLess(len(chosen), len(everything))
        self.assertTrue(all(m["category"] == "csplib" and m["objective"] == "minimize" for m in chosen))

    def test_fixed_references(self):
        """The two previously unsupported references load, solve, and check."""
        cases = {"csplib_012_nonogram": "board", "curious_set_of_integers": "number"}
        for problem, key in cases.items():
            with self.subTest(problem=problem):
                path = ROOT / "dataset" / problem / f"{problem}.cpmpy.py"
                source = path.read_text(encoding="utf-8-sig")
                instance = embedded_instance(source)
                ref = Reference(source, instance, 30)
                model, outputs = load_reference(source, instance)
                self.assertTrue(model.solve(solver="ortools", num_search_workers=1))
                values = {}
                for name, expr in outputs.items():
                    value = expr.value()
                    values[name] = value.tolist() if hasattr(value, "tolist") else int(value)
                self.assertEqual(ref.check(values), values)
                if key == "board":
                    wrong = {"board": [list(row) for row in values["board"]]}
                    wrong["board"][0][0] = 1 - wrong["board"][0][0]
                else:
                    wrong = {key: values[key] + 1}
                with self.assertRaises(EvaluationError):
                    ref.check(wrong)

    def test_multiple_nonogram_instances(self):
        """Name-bearing csplib instances pass through the reference loader."""
        folder = ROOT / "dataset" / "csplib_012_nonogram"
        source = (folder / "csplib_012_nonogram.cpmpy.py").read_text(encoding="utf-8-sig")
        records = strict_json((folder / "csplib_012_nonogram.json").read_text(encoding="utf-8-sig"))
        named = [x for x in records if "name" in x]
        self.assertTrue(named)
        for instance in (named[0], named[4]):  # soccer_player, castle
            with self.subTest(instance=instance.get("name")):
                model, outputs = load_reference(source, instance)
                self.assertTrue(model.solve(solver="ortools", time_limit=30, num_search_workers=1))
                values = {name: expr.value().tolist() for name, expr in outputs.items()}
                ref = Reference(source, instance, 60)
                self.assertEqual(ref.check(values), values)


    @unittest.skipUnless(os.environ.get("DCP_UNSAT_AUDIT") == "1",
                         "Set DCP_UNSAT_AUDIT=1 for the bounded satisfiability audit")
    def test_no_unsat_instances(self):
        """No listed instance (or embedded example) may be provably UNSAT.

        Bounded 15-second OR-Tools search per instance; an instance left
        UNKNOWN is not a failure, only a provably UNSAT one is.
        """
        entries = list(dataset_entries())
        with ProcessPoolExecutor(max_workers=os.cpu_count() or 4) as pool:
            statuses = list(pool.map(_audit_entry, entries))
        unsat = [f"{entry[0]} {entry[2]}" for entry, status in zip(entries, statuses)
                 if status == "UNSATISFIABLE"]
        self.assertFalse(unsat, f"Provably UNSAT instances: {unsat}")

