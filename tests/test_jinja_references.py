"""
Copyright 2026 Inmanta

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

import logging

import jinja2
import pytest
from pytest_inmanta.plugin import Project

import inmanta.ast
from inmanta.agent.handler import PythonLogger
from inmanta.plugins import allow_reference_values
from inmanta_plugins.std.jinja_references import TEMPLATE_MODE_SUPPORTED

LOGGER = logging.getLogger(__name__)

# A long-ish text, standing in for a document a resource would carry
TEXT = "\n".join(f"line {i}" for i in range(100))

MODEL = """
import std::testing

std::testing::NullResource(
    name="text",
    value={value},
)
"""

# The three attributes are only assigned in the implementation, so they are all unset
# when the jinja plugin is first evaluated.
CONFIG_MODEL = """
import std
{imports}

entity Config:
    string a
    string b
    string c
end
implement Config using compute

implementation compute for Config:
    self.a = "AAA"
    self.b = "BBB"
    self.c = "CCC"
end

config = Config()

rendered = std::jinja("unittest/{template}", config=config)
{assertion}
"""


def text_reference(resource: object) -> dict[str, object]:
    """
    Get the single serialized text reference of the given exported resource.
    """
    references: list[dict[str, object]] = resource.references  # type: ignore[attr-defined]
    [reference] = [
        reference
        for reference in references
        if reference["type"] == "std::TextReference"
    ]
    return reference


@pytest.fixture
def pass_sizes(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """
    The number of unset values the collector held each time one was collected during a
    discovery render.
    """
    import inmanta_plugins.std.jinja_references as jinja_references

    sizes: list[int] = []
    original_collect = jinja_references.collect_or_raise

    def spy_collect(exc: inmanta.ast.UnsetException) -> object:
        result = original_collect(exc)
        collector = jinja_references.JINJA_UNSET_COLLECTOR.get()
        if collector is not None:
            sizes.append(len(collector))
        return result

    monkeypatch.setattr(jinja_references, "collect_or_raise", spy_collect)
    return sizes


@pytest.mark.skipif(
    not TEMPLATE_MODE_SUPPORTED,
    reason="This inmanta-core version can't allow references during a render",
)
def test_basics(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    from inmanta_plugins.std import EnvironmentReference, FormatReference
    from inmanta_plugins.std.jinja_references import TextReference

    project.add_mock_file(
        "templates",
        "test.j2",
        'ENV={{ "TEST" | std.create_environment_reference() }}\n'
        "ENV2={% raw %}{{ raw value }}{% endraw %}\n"
        "ENV3={{ test | register_reference }}",
    )
    project.add_mock_file("templates", "plain.j2", "Hello {{ name }}!")

    project.compile(
        """
        import unittest
        import std::testing

        std::testing::NullResource(
            name="a",
            value=std::jinja(
                "unittest/test.j2",
                test=std::create_environment_reference("TEST"),
            ),
        )

        # Two renders of the same template give equal references
        v = std::jinja("unittest/test.j2", test="x")
        v = std::jinja("unittest/test.j2", test="x")

        # A template without reference renders to a string
        std::print(std::jinja("unittest/plain.j2", name="world"))
        """,
        no_dedent=False,
    )
    assert "Hello world!" in project.get_stdout()

    ref = allow_reference_values(
        project.get_instances("std::testing::NullResource")[0]
    ).value
    assert isinstance(ref, FormatReference)
    # The rendered template is shared via the file api, so it is not part of the
    # body of the resource using this reference.
    assert isinstance(ref.template, TextReference)
    assert ref.template.text == (
        "ENV={3ad25aea-bd44-30d8-8da3-f4c5e58e3d1e}"
        "\nENV2={{{{ raw value }}}}"
        "\nENV3={3ad25aea-bd44-30d8-8da3-f4c5e58e3d1e}"
    )
    assert ref.args == []
    assert ref.kwargs == {
        "3ad25aea-bd44-30d8-8da3-f4c5e58e3d1e": EnvironmentReference("TEST")
    }

    monkeypatch.setenv("TEST", "b")
    assert ref.resolve(PythonLogger(LOGGER)) == "ENV=b\nENV2={{ raw value }}\nENV3=b"


def test_output_is_escaped(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The text around a reference is inserted as is by the agent, even when it looks like the
    syntax of a template.
    """
    text = "{% endraw %}{{ 7 * 7 }}{% raw %} {0} {x.__class__} }{"
    project.add_mock_file("templates", "escape.j2", "{{ text }}={{ secret }}")
    project.compile(
        f"""
        import unittest
        import std::testing

        std::testing::NullResource(
            name="a",
            value=std::jinja(
                "unittest/escape.j2",
                text={text!r},
                secret=std::create_environment_reference("TEST"),
            ),
        )
        """,
        no_dedent=False,
    )
    ref = allow_reference_values(
        project.get_instances("std::testing::NullResource")[0]
    ).value
    monkeypatch.setenv("TEST", "b")
    assert ref.resolve(PythonLogger(LOGGER)) == text + "=b"


def test_changed_reference_is_rejected(project: Project) -> None:
    """
    A reference that a filter changes after it was printed can't be found back in the output.
    """
    project.add_mock_file(
        "templates",
        "changed.j2",
        "{% set printed %}{{ secret }}{% endset %}{{ printed | upper }}",
    )
    with pytest.raises(
        inmanta.ast.RuntimeException, match="changed a printed reference"
    ):
        project.compile(
            """
            import unittest

            std::print(
                std::jinja(
                    "unittest/changed.j2",
                    secret=std::create_environment_reference("TEST"),
                )
            )
            """,
            no_dedent=False,
        )


@pytest.mark.skipif(
    not TEMPLATE_MODE_SUPPORTED,
    reason="This inmanta-core version can't allow references during a render",
)
def test_reference_in_attribute(
    project: Project, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A template can read a reference from the attribute of an entity, and pass it to a filter
    that declares references.  A filter that reads the attribute itself still rejects it.
    """
    project.create_module(
        "jinja_attribute_test",
        initcf="",
        initpy="""
from inmanta.plugins import plugin


@plugin
def value(resource: "std::Entity") -> "string":
    return resource.value
""",
    )
    project.add_mock_file(
        "templates",
        "attribute.j2",
        "{{ secret.value }}/{{ secret.value | std.is_unknown }}",
    )
    project.add_mock_file(
        "templates", "filter.j2", "{{ secret | jinja_attribute_test.value }}"
    )

    model = """
        import unittest
        import jinja_attribute_test
        import std::testing

        secret = std::testing::NullResource(
            name="secret", value=std::create_environment_reference("TEST")
        )
        std::testing::NullResource(
            name="a", value=std::jinja("unittest/{template}", secret=secret)
        )
    """
    project.compile(model.format(template="attribute.j2"), no_dedent=False)
    [instance] = [
        i for i in project.get_instances("std::testing::NullResource") if i.name == "a"
    ]
    monkeypatch.setenv("TEST", "b")
    resolved = allow_reference_values(instance).value.resolve(PythonLogger(LOGGER))
    assert resolved == "b/False"

    with pytest.raises(inmanta.ast.RuntimeException) as exc_info:
        project.compile(model.format(template="filter.j2"), no_dedent=False)
    cause: BaseException | None = exc_info.value
    while cause is not None and not isinstance(cause, inmanta.ast.UnexpectedReference):
        cause = cause.__cause__
    assert cause is not None, exc_info.value


def test_template_cache(project: Project, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The compiled jinja template is cached by path, so rendering the same template several
    times within a compile only compiles it once.
    """
    import inmanta_plugins.std.jinja_references as jinja_references

    project.add_mock_file("templates", "test.j2", "Hello {{ name }}!")

    compile_count = 0
    original_get_template = jinja2.Environment.get_template

    def counting_get_template(
        self: jinja2.Environment, *args: object, **kwargs: object
    ) -> jinja2.Template:
        nonlocal compile_count
        compile_count += 1
        return original_get_template(self, *args, **kwargs)

    monkeypatch.setattr(jinja2.Environment, "get_template", counting_get_template)

    project.compile(
        """
        import unittest

        a = std::jinja("unittest/test.j2", name="world")
        b = std::jinja("unittest/test.j2", name="universe")
        """,
        no_dedent=False,
    )

    assert compile_count == 1
    assert "unittest/test.j2" in jinja_references.JINJA_TEMPLATE_CACHE


def test_one_pass_unset_discovery(
    project: Project, monkeypatch: pytest.MonkeyPatch, pass_sizes: list[int]
) -> None:
    """
    A template that reads several model values which are not frozen yet is
    rendered once in "discovery" mode: all the unset values are collected in a
    single pass and waited for at once, instead of rescheduling the whole render
    once per miss.
    """
    project.add_mock_file(
        "templates", "multi.j2", "{{ config.a }}-{{ config.b }}-{{ config.c }}"
    )

    render_count = 0
    original_render = jinja2.Template.render

    def counting_render(self: jinja2.Template, *args: object, **kwargs: object) -> str:
        nonlocal render_count
        render_count += 1
        return original_render(self, *args, **kwargs)

    monkeypatch.setattr(jinja2.Template, "render", counting_render)

    project.compile(
        CONFIG_MODEL.format(
            imports="import unittest",
            template="multi.j2",
            assertion='rendered = "AAA-BBB-CCC"',
        )
    )

    # A single discovery pass collected all three misses at once
    assert max(pass_sizes) == 3
    # One discovery render that collected the batch, then one clean render.
    assert render_count == 2


def test_discovery_continues_on_an_undefined_filter_result(
    project: Project, pass_sizes: list[int]
) -> None:
    """
    A filter that reads a value which is not set yet stops there. The discovery render goes on
    with an undefined result, so it still collects every other value the template reads.
    """
    project.create_module(
        "jinja_filter_test",
        initcf="",
        initpy="""
from inmanta.plugins import plugin

SEEN: list[str] = []


@plugin
def items(config: "std::Entity") -> "string[]":
    return [f"a={config.a}"]


@plugin
def mark(item: "string") -> "string":
    SEEN.append(item)
    return item
""",
    )
    project.add_mock_file(
        "templates",
        "filter.j2",
        "{% for item in config | jinja_filter_test.items %}"
        "{{ item | jinja_filter_test.mark }}"
        "{% endfor %}-{{ config.b }}-{{ config.c }}",
    )

    project.compile(
        CONFIG_MODEL.format(
            imports="import unittest\nimport jinja_filter_test",
            template="filter.j2",
            assertion='rendered = "a=AAA-BBB-CCC"',
        )
    )

    # One discovery pass collected the value the filter read and the two the template read after it.
    assert max(pass_sizes) == 3
    # The result of the filter was only walked in the final render.
    import inmanta_plugins.jinja_filter_test as jinja_filter_test

    assert jinja_filter_test.SEEN == ["a=AAA"]


def test_filter_only_sees_set_values(project: Project) -> None:
    """
    A filter that doesn't use collect_unset_values stops at the first value it reads before it
    is set, as a plugin called from the model does, and is not called with an undefined
    argument. It never runs on undefined values.
    """
    project.create_module(
        "jinja_set_values_test",
        initcf="",
        initpy="""
from inmanta.plugins import plugin

SEEN: list[object] = []


@plugin
def pair(config: "std::Entity") -> "string":
    SEEN.append((config.a, config.b))
    return "pair"


@plugin
def echo(value: "any") -> "any":
    SEEN.append(value)
    return value
""",
    )
    project.add_mock_file(
        "templates",
        "set_values.j2",
        "{{ config | jinja_set_values_test.pair }}-{{ config.c | jinja_set_values_test.echo }}",
    )

    project.compile(
        CONFIG_MODEL.format(
            imports="import unittest\nimport jinja_set_values_test",
            template="set_values.j2",
            assertion='rendered = "pair-CCC"',
        )
    )

    import inmanta_plugins.jinja_set_values_test as jinja_set_values_test

    assert jinja_set_values_test.SEEN == [("AAA", "BBB"), "CCC"]


def test_collect_unset_values_in_a_filter(
    project: Project, pass_sizes: list[int]
) -> None:
    """
    A filter that wraps its work in collect_unset_values raises for the values that work read
    before they were set, so it only ever keeps a result built from set values. The discovery
    render still collects every value in one pass, also when an undefined value made the work fail.
    """
    project.create_module(
        "jinja_collect_unset_test",
        initcf="",
        initpy="""
from inmanta_plugins.std.jinja_references import collect_unset_values
from inmanta.plugins import plugin

KEPT: list[str] = []


@plugin
def describe(config: "std::Entity") -> "string":
    with collect_unset_values("describe"):
        result = f"{config.a}/{config.b}"
    KEPT.append(result)
    return result


@plugin
def concat(config: "std::Entity") -> "string":
    with collect_unset_values("concat"):
        result = config.a + "/" + config.b
    KEPT.append(result)
    return result
""",
    )
    project.add_mock_file(
        "templates",
        "raise.j2",
        "{{ config | jinja_collect_unset_test.describe }}"
        "-{{ config | jinja_collect_unset_test.concat }}"
        "-{{ config.c }}",
    )

    project.compile(
        CONFIG_MODEL.format(
            imports="import unittest\nimport jinja_collect_unset_test",
            template="raise.j2",
            assertion='rendered = "AAA/BBB-AAA/BBB-CCC"',
        )
    )

    # One discovery pass collected the two values the filters read and the one the template read.
    assert max(pass_sizes) == 3
    import inmanta_plugins.jinja_collect_unset_test as jinja_collect_unset_test

    # Only the results built from set values were kept.
    assert jinja_collect_unset_test.KEPT == ["AAA/BBB", "AAA/BBB"]


def test_text_is_not_in_the_resource_body(project: Project) -> None:
    """
    The text of a text reference is replaced by its hash when the reference is
    serialized: the resource body carries the hash, never the text itself.
    """
    project.compile(MODEL.format(value=f"std::create_text_reference({TEXT!r})"))

    resource = project.get_resource("std::testing::NullResource", name="text")
    assert resource is not None

    arguments = {
        argument["name"]: argument["value"]
        for argument in text_reference(resource)["args"]  # type: ignore[attr-defined]
    }
    assert set(arguments) == {"hash"}
    assert TEXT not in str(resource.value)  # type: ignore[attr-defined]

    # The text was registered for upload, keyed by its hash
    assert project._exporter is not None
    assert project._exporter._file_store[arguments["hash"]] == TEXT.encode()


def test_resolve_from_snapshot(project: Project) -> None:
    """
    A serialized text reference resolves to the text that was snapshotted when
    it was serialized, without reaching the server: this test has no server
    fixture, any api call would fail.
    """
    project.compile(MODEL.format(value=f"std::create_text_reference({TEXT!r})"))

    reference = allow_reference_values(
        project.get_instances("std::testing::NullResource")[0]
    ).value
    assert reference.resolve(PythonLogger(LOGGER)) == TEXT


def test_reference_input_is_passed_through(project: Project) -> None:
    """
    A value that is already a reference is not wrapped: its content is resolved
    on the agent side, so it is not part of the resource body either, and
    wrapping it would force it to be resolved during the export.
    """
    from inmanta_plugins.std import EnvironmentReference

    project.compile(
        MODEL.format(
            value='std::create_text_reference(std::create_environment_reference("TEST"))'
        )
    )

    reference = allow_reference_values(
        project.get_instances("std::testing::NullResource")[0]
    ).value
    assert isinstance(reference, EnvironmentReference)


def test_serialized_value_is_content_based(project: Project) -> None:
    """
    Two references towards the same text serialize to the same value, so a text
    shared by many resources is only uploaded once.
    """
    from inmanta_plugins.std.jinja_references import TextReference

    text_a = TextReference(TEXT, None)
    text_b = TextReference(TEXT, None)
    assert text_a == text_b
    assert text_a.serialize() == text_b.serialize()
    assert text_a.serialize().id == text_b.serialize().id


def test_state_reset_between_compiles(project: Project) -> None:
    """
    The snapshots collected during a compile are dropped before the next one, so
    two compiles in the same process don't leak state into each other.
    """
    import inmanta_plugins.std.upload as upload

    project.compile(MODEL.format(value='std::create_text_reference("first")'))
    assert list(upload._snapshots.values()) == [b"first"]

    project.compile(MODEL.format(value='std::create_text_reference("second")'))
    assert list(upload._snapshots.values()) == [b"second"]
