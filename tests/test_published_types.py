"""The library's annotations reach a program that installs it, and it can evaluate them."""

import importlib
import inspect
import pkgutil
from functools import cached_property
from importlib.resources import files
from typing import get_type_hints

import claude_client


def _annotated():
    """Yield every module, class, method and property the package defines, by dotted name."""
    submodules = pkgutil.walk_packages(claude_client.__path__, "claude_client.")
    for module_name in ["claude_client", *(info.name for info in submodules)]:
        module = importlib.import_module(module_name)
        yield module_name, module
        for name, value in vars(module).items():
            if getattr(value, "__module__", None) != module_name:
                continue
            yield f"{module_name}.{name}", value
            if not inspect.isclass(value):
                continue
            for member_name, member in vars(value).items():
                if isinstance(member, property):
                    member = member.fget
                elif isinstance(member, cached_property):
                    member = member.func
                elif isinstance(member, (classmethod, staticmethod)):
                    member = member.__func__
                if inspect.isfunction(member):
                    yield f"{module_name}.{name}.{member_name}", inspect.unwrap(member)


def test_package_tells_type_checkers_to_read_its_annotations():
    assert files("claude_client").joinpath("py.typed").is_file()


def test_every_annotation_can_be_evaluated():
    annotated = dict(_annotated())
    # A method named `list`, so the walk can't pass by finding nothing.
    assert "claude_client.resources.docs.DocsResource.list" in annotated

    broken = []
    for name, value in annotated.items():
        if not (inspect.ismodule(value) or inspect.isclass(value) or inspect.isfunction(value)):
            continue
        try:
            get_type_hints(value)
        except (AttributeError, NameError, TypeError) as error:
            broken.append(f"{name}: {error}")
    assert broken == []
