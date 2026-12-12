from __future__ import annotations

import tomllib
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PackagingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.configuration = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))

    def test_uses_setuptools_build_backend(self) -> None:
        self.assertEqual(self.configuration["build-system"]["build-backend"], "setuptools.build_meta")
        self.assertIn("setuptools>=69", self.configuration["build-system"]["requires"])

    def test_declares_python_and_runtime_dependencies(self) -> None:
        project = self.configuration["project"]
        self.assertEqual(project["requires-python"], ">=3.12")
        self.assertTrue(any(dependency.startswith("openpyxl") for dependency in project["dependencies"]))
        self.assertTrue(any(dependency.startswith("scikit-learn") for dependency in project["dependencies"]))
        self.assertTrue(any(dependency.startswith("SQLAlchemy") for dependency in project["dependencies"]))
        self.assertTrue(any(dependency.startswith("tqdm") for dependency in project["dependencies"]))

    def test_declares_console_entry_point_and_modules(self) -> None:
        self.assertEqual(
            self.configuration["project"]["scripts"]["expense-collector"],
            "expense_collector.cli:main",
        )
        self.assertIn("expense_collector*", self.configuration["tool"]["setuptools"]["packages"]["find"]["include"])


if __name__ == "__main__":
    unittest.main()
