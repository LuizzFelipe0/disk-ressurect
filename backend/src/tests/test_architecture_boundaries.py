import ast
from pathlib import Path
import unittest


SRC_ROOT = Path(__file__).resolve().parents[1]
MODULES_ROOT = SRC_ROOT / "modules"
ALLOWED_MODULE_FILES = {
    "__init__.py", "entities.py", "dto.py", "mapper.py", "service.py", "repository.py", "exceptions.py",
}


class ArchitectureBoundaryTests(unittest.TestCase):
    def test_feature_modules_use_the_standard_file_layout(self):
        for feature in MODULES_ROOT.iterdir():
            if not feature.is_dir() or not (feature / "__init__.py").exists():
                continue
            unexpected = {
                path.name for path in feature.glob("*.py")
                if path.name not in ALLOWED_MODULE_FILES
            }
            with self.subTest(feature=feature.name):
                self.assertFalse(unexpected, f"Unexpected files: {sorted(unexpected)}")

    def test_feature_modules_do_not_import_infrastructure(self):
        violations = []
        for path in MODULES_ROOT.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                imported = node.module if isinstance(node, ast.ImportFrom) else None
                names = [item.name for item in node.names] if isinstance(node, ast.Import) else []
                if (imported and imported.startswith("infrastructure.")) or any(
                    name == "infrastructure" or name.startswith("infrastructure.")
                    for name in names
                ):
                    violations.append(f"{path.relative_to(SRC_ROOT)}:{node.lineno}")
        self.assertEqual([], violations)

    def test_feature_module_dependencies_are_acyclic(self):
        features = {
            path.name for path in MODULES_ROOT.iterdir()
            if path.is_dir() and (path / "__init__.py").exists()
        }
        graph = {feature: set() for feature in features}
        for path in MODULES_ROOT.rglob("*.py"):
            source_feature = path.relative_to(MODULES_ROOT).parts[0]
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                imported = node.module if isinstance(node, ast.ImportFrom) else None
                names = [item.name for item in node.names] if isinstance(node, ast.Import) else []
                targets = ([imported] if imported else []) + names
                for target in targets:
                    parts = target.split(".")
                    if len(parts) > 1 and parts[0] == "modules" and parts[1] in features:
                        if parts[1] != source_feature:
                            graph[source_feature].add(parts[1])

        visiting = set()
        visited = set()

        def visit(feature):
            if feature in visiting:
                return False
            if feature in visited:
                return True
            visiting.add(feature)
            if not all(visit(dependency) for dependency in graph[feature]):
                return False
            visiting.remove(feature)
            visited.add(feature)
            return True

        self.assertTrue(all(visit(feature) for feature in graph), graph)

    def test_catalog_and_signature_validator_share_the_supported_format_contract(self):
        from infrastructure.formats.signature import (
            FileSignatureValidator,
        )
        from modules.catalog.service import CatalogService

        self.assertEqual(
            FileSignatureValidator.supported_extensions(),
            CatalogService.supported_extensions(),
        )

    def test_static_format_registry_covers_catalog_aliases_and_reader_strategies(self):
        from infrastructure.formats.candidate_readers import READERS
        from infrastructure.formats.registry import (
            FORMAT_DEFINITIONS,
            FORMATS_BY_EXTENSION,
            format_for_extension,
        )
        from infrastructure.formats.signature import FileSignatureValidator
        from modules.catalog.entities import SUPPORTED_CATALOG_EXTENSIONS

        self.assertEqual(set(SUPPORTED_CATALOG_EXTENSIONS), set(FORMATS_BY_EXTENSION))
        self.assertEqual(format_for_extension(".jpg"), format_for_extension(".jpeg"))
        self.assertEqual(format_for_extension(".mp4"), format_for_extension(".mov"))
        self.assertEqual(set(FORMATS_BY_EXTENSION), set(FileSignatureValidator.SIGNATURES))
        self.assertTrue(all(item.reader_id in READERS for item in FORMAT_DEFINITIONS))
        self.assertFalse(FORMATS_BY_EXTENSION[".jpg"].reconstruction_opt_in)
        self.assertTrue(FORMATS_BY_EXTENSION[".png"].reconstruction_opt_in)
        self.assertIn("three_extent", FORMATS_BY_EXTENSION[".jpg"].reconstruction_strategies)

    def test_raw_carver_stays_a_coordinator_without_jpeg_reconstruction_dependency(self):
        carver_path = SRC_ROOT / "infrastructure" / "carving" / "content_carver.py"
        tree = ast.parse(carver_path.read_text(encoding="utf-8"), filename=str(carver_path))
        imports = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)
            elif isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
        self.assertFalse(any("jpeg_" in target and "reconstruct" in target for target in imports))
        self.assertNotIn("infrastructure.formats.additional", imports)

    def test_format_validators_do_not_import_discovery_or_filesystem_adapters(self):
        violations = []
        formats_root = SRC_ROOT / "infrastructure" / "formats"
        for path in formats_root.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                imported = node.module if isinstance(node, ast.ImportFrom) else None
                names = [item.name for item in node.names] if isinstance(node, ast.Import) else []
                targets = ([imported] if imported else []) + names
                if any(
                    target.startswith(("infrastructure.carving", "infrastructure.filesystems"))
                    for target in targets
                ):
                    violations.append(f"{path.relative_to(SRC_ROOT)}:{node.lineno}")
        self.assertEqual([], violations)

    def test_storage_and_catalog_features_remain_filesystem_neutral(self):
        violations = []
        for feature in ("storage", "catalog"):
            root = MODULES_ROOT / feature
            for path in root.rglob("*.py"):
                tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
                for node in ast.walk(tree):
                    imported = node.module if isinstance(node, ast.ImportFrom) else None
                    names = [item.name for item in node.names] if isinstance(node, ast.Import) else []
                    targets = ([imported] if imported else []) + names
                    if any(target.startswith((
                        "infrastructure.filesystems.ntfs", "modules.disk",
                        "modules.recovery",
                    )) for target in targets):
                        violations.append(f"{path.relative_to(SRC_ROOT)}:{node.lineno}")
        self.assertEqual([], violations)

    def test_jpeg_and_png_fragment_readers_share_a_format_neutral_reference_reader(self):
        jpeg_path = SRC_ROOT / "infrastructure" / "recovery" / "jpeg_fragment_content_reader.py"
        png_path = SRC_ROOT / "infrastructure" / "recovery" / "png_fragment_content_reader.py"
        jpeg_imports = {
            node.module for node in ast.walk(ast.parse(jpeg_path.read_text(encoding="utf-8")))
            if isinstance(node, ast.ImportFrom)
        }
        png_imports = {
            node.module for node in ast.walk(ast.parse(png_path.read_text(encoding="utf-8")))
            if isinstance(node, ast.ImportFrom)
        }
        shared = "infrastructure.recovery.fragment_content_reference_reader"

        self.assertIn(shared, jpeg_imports)
        self.assertIn(shared, png_imports)
        self.assertNotIn("infrastructure.recovery.png_fragment_content_reader", jpeg_imports)


if __name__ == "__main__":
    unittest.main()
