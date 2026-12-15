"""源码语法与声明依赖一致性验收。"""

from __future__ import annotations

import ast
import re
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
REQUIREMENT_TO_IMPORT = {"python-dotenv": "dotenv", "httpx": "httpx", "python-dateutil": "dateutil"}
PROJECT_PACKAGES = {"agent", "tools"}


def declared_requirements() -> set[str]:
    """读取 requirements.txt 中未注释的标准依赖名称。"""
    packages = set()
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        requirement = line.split("#", 1)[0].strip()
        if requirement:
            match = re.match(r"([A-Za-z0-9_.-]+)", requirement)
            if match:
                packages.add(match.group(1).lower().replace("_", "-"))
    return packages


class StructureTests(unittest.TestCase):
    def test_all_project_python_sources_compile(self) -> None:
        """覆盖规格 3.1.8 第 6 条：全部项目源码可通过 py_compile。"""
        files = sorted(
            path
            for path in ROOT.rglob("*.py")
            if ".git" not in path.parts and ".venv" not in path.parts and "venv" not in path.parts
        )
        self.assertTrue(files, "项目应包含 Python 源码")
        missing_packages = sorted(package for package in PROJECT_PACKAGES if not (ROOT / package).exists())
        if missing_packages:
            self.skipTest(f"应用源码尚未合并：{', '.join(missing_packages)}")
        completed = subprocess.run(
            [sys.executable, "-m", "py_compile", *(str(path) for path in files)],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

    def test_requirements_match_direct_third_party_imports(self) -> None:
        """覆盖规格 3.1.8 第 6 条：requirements 与源码直接导入一致。"""
        source_files = [
            path
            for path in ROOT.rglob("*.py")
            if "tests" not in path.parts
            and ".git" not in path.parts
            and ".venv" not in path.parts
            and "venv" not in path.parts
            and "node_modules" not in path.parts
            and "release" not in path.parts
            and "dist" not in path.parts
            and "build" not in path.parts
        ]
        if not any(path.parts[-2] in PROJECT_PACKAGES for path in source_files):
            self.skipTest("应用源码尚未合并，暂时没有可核对的第三方导入")

        local_roots = {
            path.stem
            for path in ROOT.glob("*.py")
        } | {
            path.name for path in ROOT.iterdir() if path.is_dir() and (path / "__init__.py").is_file()
        } | {
            path.stem for path in (ROOT / "scripts").glob("*.py")
        } | PROJECT_PACKAGES
        imported_roots: set[str] = set()
        for path in source_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    imported_roots.update(alias.name.split(".", 1)[0] for alias in node.names)
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    imported_roots.add(node.module.split(".", 1)[0])
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                    if (
                        isinstance(node.func.value, ast.Name)
                        and node.func.value.id == "importlib"
                        and node.func.attr == "import_module"
                        and node.args
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                    ):
                        imported_roots.add(node.args[0].value.split(".", 1)[0])

        external_roots = imported_roots - set(sys.stdlib_module_names) - local_roots
        if not external_roots:
            self.skipTest("应用源码尚未合并，暂时没有可核对的第三方导入")
        root_to_requirement = {
            module_name: requirement
            for requirement, module_name in REQUIREMENT_TO_IMPORT.items()
        }
        imported_packages = {
            root_to_requirement.get(root, root.lower().replace("_", "-"))
            for root in external_roots
        }
        self.assertEqual(imported_packages, declared_requirements())


if __name__ == "__main__":
    unittest.main()
