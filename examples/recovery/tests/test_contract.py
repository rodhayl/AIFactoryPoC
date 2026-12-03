import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from dependency_ids import valid_dependencies
from terminal_report import NativeContractError, parse_native_report


class Contract(unittest.TestCase):
    def test_dependency_boundaries(self):
        self.assertTrue(valid_dependencies(["a"*200]))
        self.assertTrue(valid_dependencies(["a", "b"]))
        for deps in (None, {}, [[1]], ["a", "a"], ["a"*201], ["a", "b"]):
            self.assertFalse(valid_dependencies(deps, limit=1))

    def test_declaration_is_not_acceptance(self):
        row = {"id": 1, "met": True, "evidence": "tres"}
        report = {"outcome": "completed", "summary": "3", "criteria": [row]}
        item = {"id": "item-final", "type": "agentMessage", "phase": "final_answer", "text": json.dumps(report)}
        items = [{"turnId": "turn-original", "item": item}]
        parsed = parse_native_report("turn-original", "completed", items, ["Contar muestras"])
        self.assertEqual(parsed["verification"], "DECLARED_ONLY")
        self.assertEqual(parsed["acceptance"], "NOT_REVIEWED")
        self.assertFalse(parsed["dependency_satisfied"])
        for turn, entries in [("other", items), ("turn-original", items * 2)]:
            with self.assertRaises(NativeContractError):
                parse_native_report(turn, "completed", entries, ["Contar muestras"])
