import json
import pathlib
import tomllib

PYPROJECT = tomllib.loads(pathlib.Path("pyproject.toml").read_text())


def test_a_firelink_command_is_declared():
    """Homebrew builds the formula's executables from console scripts. Without
    this entry point the formula would need a shim written by hand."""
    assert PYPROJECT["project"]["scripts"]["firelink"] == "firelink.__main__:main"


def test_the_licence_is_declared():
    assert PYPROJECT["project"]["license"] == "MIT"
    assert pathlib.Path("LICENSE").exists()


def test_setuptools_is_new_enough_for_pep_639():
    """license-files in [project] is PEP 639, understood from setuptools 77."""
    assert PYPROJECT["build-system"]["requires"] == ["setuptools>=77"]


def test_browser_extension_assets_are_packaged_and_version_matches():
    package_data = PYPROJECT["tool"]["setuptools"]["package-data"]["firelink"]
    assert "browser_extension/*" in package_data
    ext_dir = pathlib.Path("firelink/browser_extension")
    manifest_path = ext_dir / "manifest.json"
    assert manifest_path.is_file()
    assert (ext_dir / "background.js").is_file()
    assert (ext_dir / "popup.html").is_file()
    assert (ext_dir / "popup.js").is_file()
    manifest = json.loads(manifest_path.read_text())
    assert manifest["version"] == PYPROJECT["project"]["version"]
