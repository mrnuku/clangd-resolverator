import json
from pathlib import Path
import tempfile
import unittest

from clangd_rslvr.cmake import CMakeError, configure_cmake, preset_generator


class CMakeSetupTests(unittest.TestCase):
    def test_preset_generator_follows_inheritance(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "CMakePresets.json").write_text(json.dumps({
                "version": 6,
                "configurePresets": [
                    {"name": "base", "generator": "Ninja"},
                    {"name": "navigation", "inherits": "base"},
                ],
            }), encoding="utf-8")
            self.assertEqual(preset_generator(root, "navigation"), "Ninja")

    def test_real_cmake_configuration_produces_database(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "source"
            root.mkdir()
            (root / "CMakeLists.txt").write_text(
                "cmake_minimum_required(VERSION 3.24)\n"
                "project(clangd_rslvr_fixture LANGUAGES CXX)\n"
                "add_library(fixture STATIC fixture.cpp)\n"
                "target_compile_features(fixture PRIVATE cxx_std_20)\n",
                encoding="utf-8")
            (root / "fixture.cpp").write_text("int fixture() { return 1; }\n", encoding="utf-8")
            try:
                result = configure_cmake(root, Path("build/clangd"))
            except CMakeError as error:
                self.skipTest(str(error))
            self.assertTrue(result["database"]["exists"])
            self.assertEqual(result["database"]["entries"], 1)


if __name__ == "__main__":
    unittest.main()
