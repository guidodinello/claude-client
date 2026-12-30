"""The library's annotations only reach a program that installs it if the package says so."""

from importlib.resources import files


def test_package_tells_type_checkers_to_read_its_annotations():
    assert files("claude_client").joinpath("py.typed").is_file()
