import unittest
import tomllib
from pathlib import Path

from sana_declaration_uploader import __version__


ROOT = Path(__file__).resolve().parents[1]


class PackagingConfigurationTests(unittest.TestCase):
    def test_package_metadata_matches_application_version(self):
        metadata = tomllib.loads(
            (ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )

        self.assertEqual(metadata["project"]["version"], __version__)
        self.assertEqual(__version__, "1.3")

    def test_spec_is_portable_and_rejects_codex_runtime_dlls(self):
        text = (ROOT / "SanaDeclarationUploader.spec").read_text(encoding="utf-8")

        self.assertIn("PROJECT_ROOT = Path(SPECPATH)", text)
        self.assertIn('"codex-runtimes"', text)
        self.assertNotIn(r"F:\sana-declaration-uploader", text)
        self.assertIn("sana-declaration-uploader.png", text)
        self.assertIn("sana-declaration-uploader.ico", text)

    def test_windows_build_uses_clean_path_and_staging_output(self):
        text = (ROOT / "tools" / "build_windows.ps1").read_text(encoding="utf-8")

        self.assertIn("$env:PATH = @(", text)
        self.assertIn("build\\dist-release", text)
        self.assertIn('"codex-runtimes"', text)
        self.assertNotIn("dist\\SanaDeclarationUploader", text)


if __name__ == "__main__":
    unittest.main()
