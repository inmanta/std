"""
Copyright 2025 Inmanta

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.

Contact: code@inmanta.com
"""

import contextlib
import logging
import re
from collections.abc import Iterator
from typing import Optional

import pytest
from pytest_inmanta.plugin import Project

from inmanta import ast, const
from inmanta.agent.handler import PythonLogger

try:
    from inmanta.references import Reference, reference  # noqa: F401
except ImportError:
    pytestmark = pytest.skip(
        "Reference are not yet supported by this core version", allow_module_level=True
    )


# modified from inmanta-core/tests/test_references.py
@contextlib.contextmanager
def raises_wrapped(
    exc_tp: type[ast.RuntimeException], *, match: Optional[str] = None
) -> Iterator[None]:
    """
    Context manager wrapper around pytest.raises. Expects a WrappingRuntimeException to be raised, and asserts that it wraps
    the provided exception type and that its message matches the provided pattern.
    """
    with pytest.raises(ast.WrappingRuntimeException) as exc_info:
        yield
    assert isinstance(exc_info.value.__cause__, exc_tp)
    if match is not None:
        msg: str = exc_info.value.__cause__.format()
        assert re.search(match, msg) is not None, msg


def test_references_resource(project: Project, monkeypatch) -> None:

    project.compile("""
            import std::testing
            metavalue = std::create_environment_reference("METATESTENV")
            value = std::create_environment_reference(metavalue)
            std::testing::NullResource(agentname="test", name="aaa", value=value)

            # Test that identical references are the same value for the compiler
            value = std::create_environment_reference(metavalue)
        """)

    project.deploy_resource_v2(
        "std::testing::NullResource",
        name="aaa",
        expected_status=const.ResourceState.failed,
    )

    monkeypatch.setenv("METATESTENV", "TESTENV")
    monkeypatch.setenv("TESTENV", "testvalue")

    project.compile("""
            import std::testing
            metavalue = std::create_environment_reference("METATESTENV")
            value = std::create_environment_reference(metavalue)
            std::testing::NullResource(agentname="test", name="aaa", value=value)
        """)

    result = project.deploy_resource_v2("std::testing::NullResource", name="aaa")
    assert result.assert_has_logline("Observed value: testvalue")


def test_environment_reference_logs_resolved_name(
    project: Project, monkeypatch, caplog
) -> None:
    """When the name of the variable is a reference, the log message holds the name it resolves to"""
    project.compile("import std")
    from inmanta_plugins.std import EnvironmentReference

    monkeypatch.setenv("METATESTENV", "TESTENV")
    monkeypatch.setenv("TESTENV", "testvalue")
    ref = EnvironmentReference(name=EnvironmentReference(name="METATESTENV"))
    with caplog.at_level(logging.DEBUG):
        assert ref.resolve(PythonLogger(logging.getLogger("test"))) == "testvalue"
    assert "Resolving environment variable TESTENV" in caplog.text


def test_int_reference(project: Project, monkeypatch) -> None:

    project.compile("""
            import std
            import std::testing

            str_value = std::create_environment_reference("ENV_VALUE")
            value = std::create_int_reference(str_value)
            std::testing::NullResource(agentname="test", name="abc", int_value=value)

        """)
    monkeypatch.setenv("ENV_VALUE", "42")

    result = project.deploy_resource_v2("std::testing::NullResource", name="abc")
    assert result.assert_has_logline("Observed int value: 42")


@pytest.mark.parametrize(
    "reference_type, value, expected",
    [
        ("FloatReference", "1.5", 1.5),
        ("FloatReference", "2", 2.0),
        ("BoolReference", "True", True),
        ("BoolReference", "false", False),
    ],
)
def test_float_and_bool_references(
    project: Project,
    monkeypatch: pytest.MonkeyPatch,
    reference_type: str,
    value: str,
    expected: object,
) -> None:
    import inmanta_plugins.std

    monkeypatch.setenv("ENV_VALUE", value)
    ref = getattr(inmanta_plugins.std, reference_type)(
        inmanta_plugins.std.EnvironmentReference("ENV_VALUE")
    )
    resolved = ref.resolve(PythonLogger(logging.getLogger(__name__)))
    assert resolved == expected and type(resolved) is type(expected)


def test_bool_reference_invalid(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    from inmanta_plugins.std import BoolReference, EnvironmentReference

    monkeypatch.setenv("ENV_VALUE", "yes")
    ref = BoolReference(EnvironmentReference("ENV_VALUE"))
    with pytest.raises(
        ValueError, match="The value `yes` can not be converted to a bool"
    ):
        ref.resolve(PythonLogger(logging.getLogger(__name__)))


def test_format_reference(project: Project, monkeypatch) -> None:

    project.compile("""
            import std
            import std::testing

            value = std::create_format_reference(
                r"{{{0}}}:{user}@{host}",
                1,
                user=std::create_environment_reference("ENV_USER"),
                host="example.com",
            )
            std::testing::NullResource(agentname="test", name="abc", value=value)
        """)
    monkeypatch.setenv("ENV_USER", "admin")

    result = project.deploy_resource_v2("std::testing::NullResource", name="abc")
    assert result.assert_has_logline(re.escape("Observed value: {1}:admin@example.com"))


def test_fact_references(project: Project) -> None:

    model = """
            import unittest
            import std::testing
            resource_a = std::testing::NullResource(agentname="test", name="aaa", value="aaa")

            resource_b = std::testing::NullResource(
                agentname="test",
                name="bbb",
                value=std::create_fact_reference(
                    resource=resource_a,
                    fact_name="my_fact",
                )
            )
        """
    project.compile(model)

    project.deploy_resource_v2(
        "std::testing::NullResource",
        name="aaa",
        expected_status=const.ResourceState.deployed,
    )

    # The aaa resource doesn't have a fact "my_fact" => fail
    project.deploy_resource_v2(
        "std::testing::NullResource",
        name="bbb",
        expected_status=const.ResourceState.failed,
    )

    # We set the fact "my_fact" to the aaa resource
    a_resource = project.get_resource("std::testing::NullResource", name="aaa")
    project.add_fact(a_resource.id, "my_fact", value="my_value")
    project.compile(model)

    # Now the reference can be resolved
    result = project.deploy_resource_v2(
        "std::testing::NullResource",
        name="bbb",
        expected_status=const.ResourceState.deployed,
    )
    assert result.assert_has_logline("Observed value: my_value")


def test_references_in_plugins(project: Project) -> None:
    """
    Verify that plugins that allow references work as expected. Does not verify results since those should be tested by
    specific implementation tests. Only verifies that no validation errors are raised.
    """
    project.compile("""\
        ref = std::create_environment_reference("HELLO")

        entity A:
            string s
        end
        implement A using std::none


        std::print(ref)
        std::at([ref], 0)
        std::attr(A(s=ref), "s")
        std::count([ref])
        std::len([ref])
        std::getattr(A(s=ref), "s")
        std::getattr(A(s="Hello World!"), "doesnotexist", default_value=ref)
        std::is_unknown(ref)
        """)


def test_references_in_jinja(project: Project) -> None:
    """
    Verify behavior of Jinja template when it encounters reference values.
    """
    project.add_mock_file(
        "templates",
        "testtemplate.j2",
        "Hello {{ world }}",
    )

    with pytest.raises(
        ast.ExplicitPluginException,
        match="Encountered reference in Jinja template for variable world",
    ):
        project.compile("""\
            import unittest

            world = std::create_environment_reference("WORLD")

            std::template("unittest/testtemplate.j2")
            """)

    project.add_mock_file(
        "templates",
        "testtemplate.j2",
        "Hello {{ world.name }}",
    )
    with raises_wrapped(
        ast.UnexpectedReference,
        match="Encountered unexpected reference .* Encountered at world.name",
    ):
        project.compile("""\
            import unittest

            entity World:
                string name
            end
            implement World using std::none

            world = World(name=std::create_environment_reference("WORLD"))

            std::template("unittest/testtemplate.j2")
            """)

    project.add_mock_file(
        "templates",
        "testtemplate.j2",
        "Hello {{ world[0].name }}",
    )
    with raises_wrapped(
        ast.UnexpectedReference,
        match=r"Encountered unexpected reference .* Encountered at world\[0\].name",
    ):
        project.compile("""\
            import unittest

            entity World:
                string name
            end
            implement World using std::none

            world = [World(name=std::create_environment_reference("WORLD"))]

            std::template("unittest/testtemplate.j2")
            """)
