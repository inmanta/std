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

Render jinja templates whose output contains references.  A reference that ends up in the output
is not resolved during the compile: the render returns a JinjaReference instead, which finishes
the render on the agent, once the references it holds are resolved.
"""

import base64
import contextlib
import contextvars
import functools
import logging
import typing
import uuid
from collections.abc import Collection, Iterator, Mapping

import jinja2

import inmanta.ast
from inmanta.agent.handler import LoggerABC, PythonLogger
from inmanta.execute.proxy import DynamicProxy, ProxyContext
from inmanta.execute.runtime import ResultVariable
from inmanta.plugins import CheckedArgs, Context, Plugin
from inmanta.protocol.endpoints import SyncClient
from inmanta.references import ArgumentTypes, Reference, RefValue, reference
from inmanta_plugins.std import FactReference, JinjaDynamicProxy, upload

LOGGER = logging.getLogger(__name__)

JINJA_DEFERRED_CONTEXT: contextvars.ContextVar[dict[str, Reference]] = (
    contextvars.ContextVar("JINJA_DEFERRED_CONTEXT")
)
JINJA_FILE: contextvars.ContextVar[str] = contextvars.ContextVar("JINJA_FILE")
JINJA_ENV: jinja2.Environment | None = None
# Compiled templates of JINJA_ENV, by template path
JINJA_TEMPLATE_CACHE: dict[str, jinja2.Template] = {}
REFERENCE_CLASSES: list[type[Reference]] = []

# --- One-pass dependency discovery -------------------------------------------
#
# Rendering a template reads many model values.  When the first one that is not
# yet frozen raises UnsetException, the whole render aborts and the compiler
# reschedules and fully re-runs the template.  A template that reads K still-unset
# values is therefore rendered up to K+1 times.
#
# Instead we render once in "discovery" mode: each unset value encountered is
# collected and replaced by a chaining-undefined so the render keeps going and
# reaches the other (independent) unset values.  If anything was collected, the
# render output is discarded and a single MultiUnsetException is raised for the
# whole batch, so the compiler waits for all of them at once and re-invokes us.
# Only a pass that observes zero misses used real values throughout, so only its
# output is ever returned.
JINJA_UNSET_COLLECTOR: contextvars.ContextVar[set[ResultVariable[object]] | None] = (
    contextvars.ContextVar("std_jinja_unset_collector", default=None)
)
# Set while a plugin called from a template runs. Such a plugin runs without a collector, so
# it stops at the first value it reads before it is set, unless it uses collect_unset_values.
JINJA_IN_FILTER: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "std_jinja_in_filter", default=False
)


def inmanta_reset_state() -> None:
    """
    Reset the cached jinja environment between compiles.  The environment closes
    over Plugin instances from the compile in which it was built; reusing it
    across compiles leads to stale Plugin references whose resolved return type
    no longer matches the current compile's entity definitions.  The compiled
    template cache is bound to that environment, so it is cleared as well.
    """
    global JINJA_ENV
    JINJA_ENV = None
    JINJA_TEMPLATE_CACHE.clear()


@reference("std::TextReference")
class TextReference(Reference[str]):
    """
    Reference towards a (potentially long) text, which is shared with the agent
    via the file api instead of being embedded in the body of the resources that
    use it.

    The text is snapshotted and registered for upload when the reference is
    serialized, and only its hash ends up in the serialized reference.
    """

    def __init__(
        self,
        text: str | Reference[str] | None = None,
        hash: str | Reference[str] | None = None,
    ) -> None:
        super().__init__()
        self._text = text
        self.hash = hash

    @property
    def text(self) -> str | Reference[str] | None:
        # This text can be set in the compiler but should never be set in the
        # exported resource.  To ensure this while preserving equality check
        # in the compiler, we create this hidden attribute, which we use in
        # the compiler and ignore in the deserialized resource.
        return self._text

    def resolve(self, logger: LoggerABC) -> str:
        if self.hash is not None:
            hash = self.resolve_other(self.hash, logger)

            # Resolve from the snapshot collected during this compile, if the
            # text hasn't been uploaded to the server yet
            snapshot = upload.get_snapshot(hash)
            if snapshot is not None:
                return snapshot.decode()

            # Resolve from the file api
            return get_file(hash).decode()

        if self.text is not None:
            return self.resolve_other(self.text, logger)

        raise ValueError(
            "Invalid reference, either the text or the hash should be provided"
        )

    def serialize_arguments(self) -> tuple[uuid.UUID, list[ArgumentTypes]]:
        """
        Override parent implementation, to register the text for upload to the
        server and return a hash-based reference instead.
        """
        if self.hash is None:
            # Snapshot the text and register it for upload, then save its hash
            # into this reference attributes
            if self.text is None:
                raise ValueError("The text must be provided when the hash is not set")

            text = self.resolve_other(self.text, PythonLogger(LOGGER))

            # The text will be uploaded to the server when the resources are
            # exported, next time this reference is resolved, it should do it
            # using the hash
            self.hash = upload.collect_snapshot(text.encode())

        # Now that the text is registered for upload, delegate serialization
        # to the parent class
        return super().serialize_arguments()

    def __eq__(self, other: object) -> bool:
        if type(other) is not type(self):
            return False
        assert isinstance(other, TextReference)  # mypy

        # References are the same if the text is equal or the hash is equal,
        # only one needs to be True (both might not be set, depending on how
        # the reference is created).
        if self.hash is not None and other.hash is not None:
            return self.hash == other.hash

        if self.text is not None and other.text is not None:
            return self.text == other.text

        return False


@functools.lru_cache
def get_file(hash: str) -> bytes:
    """
    Get the file with the given hash from the api.  The result of the
    function is cached so that multiple calls with the same hash don't
    need to reach the server.

    :param hash: The hash of the file we want to retrieve
    """
    response = SyncClient("agent").get_file(hash)
    if response.code != 200 or not response.result:
        raise RuntimeError(
            f"Failed to get file from server ({response.code}): {response.result}"
        )

    return base64.b64decode(response.result["content"])


def create_text_reference(text: str | Reference[str]) -> Reference[str]:
    """
    Create a reference towards a text, see the std::create_text_reference plugin.
    """
    if isinstance(text, Reference):
        return text

    return TextReference(text, None)


@reference("std::JinjaReference")
class JinjaReference(Reference[str]):
    """
    Reference to resolve a basic jinja template on the handler side.  The template
    may only expect simple strings, which should all be provided in the context
    dict.  These strings may be references themselves.
    """

    def __init__(
        self,
        template: str | Reference[str],
        references: Mapping[str, str | Reference],
    ):
        super().__init__()
        self.template = template
        self.references = references

    def resolve(self, logger: LoggerABC) -> str:
        env = jinja2.Environment(undefined=jinja2.StrictUndefined)
        tmpl = env.from_string(self.resolve_other(self.template, logger))
        return tmpl.render(
            references={
                k: self.resolve_other(v, logger) for k, v in self.references.items()
            },
        )


@contextlib.contextmanager
def jinja_deferred_context(file: str) -> Iterator[dict[str, Reference]]:
    """
    Collect the references registered while rendering the given template file.
    """
    context: dict[str, Reference] = {}
    context_token = JINJA_DEFERRED_CONTEXT.set(context)
    file_token = JINJA_FILE.set(file)
    try:
        yield context
    finally:
        # Always restore the context vars, even when the template rendering
        # raises (e.g. when the compiler reschedules the plugin call because
        # of an unset value), so that they don't leak into later renders.
        JINJA_FILE.reset(file_token)
        JINJA_DEFERRED_CONTEXT.reset(context_token)


@typing.overload
def register_reference[T: RefValue](
    value: T | Reference[T], *, resolve: typing.Literal[True]
) -> T | str:
    pass


@typing.overload
def register_reference[T: RefValue](
    value: Reference[T], *, resolve: typing.Literal[False] = False
) -> str:
    pass


@typing.overload
def register_reference[T: RefValue](
    value: T, *, resolve: typing.Literal[False] = False
) -> T:
    pass


def register_reference[T: RefValue](
    value: T | Reference[T], *, resolve: bool = False
) -> T | str:
    """
    Jinja filter, available in the templates rendered by `render`, to insert a value that may be
    a reference in the output of the template.

    :param value: The value that may or may not be a reference.  If it is a reference, it
        is registered into the current context, otherwise it is returned directly.
    :param resolve: Whether we should try to resolve the reference directly, and return its
        value if the resolving succeeds.  If the resolving fails, return the reference.
    """
    if not isinstance(value, Reference):
        # Passthrough
        return value

    if resolve:
        with contextlib.suppress(Exception):
            # Try to resolve the reference now
            return value.resolve(PythonLogger(LOGGER))

    context = JINJA_DEFERRED_CONTEXT.get()
    ref_id, _ = value.serialize_arguments()
    context[str(ref_id)] = value

    # The rendered template is wrapped in a raw block, to make sure everything
    # that is rendered doesn't conflict with jinja.  We need to temporarily
    # escape the raw mode to insert our reference then enter it again.
    return f'{{% endraw %}}{{{{ references["{str(ref_id)}"] }}}}{{% raw %}}'


def auto_register_reference[R: Reference](ref_cls: type[R]) -> type[R]:
    """
    Decorate a reference class, to indicate that the presence of one of its instances
    in a template as a terminal value should automatically register said instance
    in the current jinja reference context.  Only needed for a reference class that
    overrides __str__.
    """
    REFERENCE_CLASSES.append(ref_cls)
    return ref_cls


auto_register_reference(Reference)  # type: ignore[type-abstract]

# Register FactReference explicitly because it has some custom __str__ implementation
auto_register_reference(FactReference)


@contextlib.contextmanager
def overwrite_reference_str(ref_cls: type[Reference]) -> Iterator[None]:
    """
    Overwrite the __str__ method of a reference class, to register the reference
    instead.  This way, the references which are about to be serialized by jinja
    are registered automatically in the jinja reference context.
    """
    original_str = ref_cls.__str__

    def __str__(self: object) -> str:
        if not isinstance(self, Reference):
            raise ValueError(f"Invalid type for {type(self)} it is not a Reference")

        return register_reference(self)

    setattr(ref_cls, "__str__", __str__)

    try:
        yield None
    finally:
        setattr(ref_cls, "__str__", original_str)


@contextlib.contextmanager
def allow_references_in_templates(
    ref_classes: Collection[type[Reference]],
) -> Iterator[None]:
    """
    Temporarily allow the usage of references in jinja templates.
    """
    original_jinja_dynamic_proxy_return_value = JinjaDynamicProxy.return_value
    original_dynamic_proxy_return_value = DynamicProxy._return_value

    def return_value(
        cls: type[JinjaDynamicProxy],
        value: object,
        *,
        context: ProxyContext | None = None,
    ) -> object:
        """
        Alternative implementation of JinjaDynamicProxy.return_value which doesn't
        block the usage of References in templates.
        """
        context = (
            context
            if context is not None
            else ProxyContext(path=object.__repr__(value), validated=False)
        )

        return cls.wrap(
            super(JinjaDynamicProxy, cls).return_value(value, context=context)
        )

    setattr(JinjaDynamicProxy, "return_value", classmethod(return_value))

    def _return_value(
        self: DynamicProxy, value: object, *, relative_path: str
    ) -> object:
        """
        Alternative implementation of DynamicProxy._return_value which doesn't
        block the usage of References in templates.
        """
        context: ProxyContext = self._get_context()
        value_context: ProxyContext = context.nested(relative_path=relative_path)

        return DynamicProxy.return_value(value, context=value_context)

    setattr(DynamicProxy, "_return_value", _return_value)

    with contextlib.ExitStack() as stack:
        # Patch known reference classes so they can be registered automatically
        for ref_cls in ref_classes:
            stack.enter_context(overwrite_reference_str(ref_cls))

        try:
            yield None
        finally:
            setattr(
                JinjaDynamicProxy,
                "return_value",
                original_jinja_dynamic_proxy_return_value,
            )
            setattr(DynamicProxy, "_return_value", original_dynamic_proxy_return_value)


def collect_or_raise(exc: inmanta.ast.UnsetException) -> object:
    """
    During a discovery render, record the unset value and return a
    chaining-undefined so rendering can continue.  Outside a discovery render
    (no active collector) propagate the exception, preserving the original
    per-miss rescheduling behaviour.
    """
    collector = JINJA_UNSET_COLLECTOR.get()
    variable = exc.get_result_variable()
    if collector is None or variable is None:
        raise exc
    # core types the variable of an UnsetException as an Instance, it is a ResultVariable
    collector.add(variable)  # type: ignore[arg-type]
    return jinja2.ChainableUndefined(hint=exc.msg)


@contextlib.contextmanager
def report_unset_reads() -> Iterator[None]:
    """
    Temporarily patch JinjaDynamicProxy.__getattr__ so that reading a model
    value which is not frozen yet is reported to collect_or_raise instead of
    aborting the render at the first miss.
    """
    original_getattr = JinjaDynamicProxy.__getattr__

    def __getattr__(self: JinjaDynamicProxy, name: str) -> object:
        try:
            return original_getattr(self, name)
        except inmanta.ast.UnsetException as e:
            return collect_or_raise(e)

    setattr(JinjaDynamicProxy, "__getattr__", __getattr__)

    try:
        yield None
    finally:
        setattr(JinjaDynamicProxy, "__getattr__", original_getattr)


@contextlib.contextmanager
def collect_unset_values(description: str) -> Iterator[None]:
    """
    Let a plugin called from a jinja template read all the values the block needs that are not
    set yet, and raise one MultiUnsetException for them, instead of stopping at the first one.
    The block reads those values as undefined, so it must not keep a result or have an effect
    based on them. No effect outside a jinja render.

    :param description: What the block computes, used in the message of the exception.
    """
    if not JINJA_IN_FILTER.get():
        yield
        return
    unset: set[ResultVariable[object]] = set()
    token = JINJA_UNSET_COLLECTOR.set(unset)
    try:
        yield
    except Exception:
        # An undefined value can make the block fail: wait for the values it read instead.
        if not unset:
            raise
    finally:
        JINJA_UNSET_COLLECTOR.reset(token)
    if unset:
        raise inmanta.ast.MultiUnsetException(
            f"{description} read values that are not set yet", list(unset)
        )


def get_jinja_env(ctx: Context) -> jinja2.Environment:
    """
    Get the jinja environment to render templates with `render`.  It loads the templates
    like std::template does, registers all the plugins as filters, and the register_reference
    filter.
    """
    global JINJA_ENV
    if JINJA_ENV is not None:
        return JINJA_ENV

    from inmanta_plugins.std import _get_template_loader

    env = jinja2.Environment(
        loader=_get_template_loader(), undefined=jinja2.StrictUndefined
    )

    def curywrapper(func: Plugin) -> typing.Callable:
        def safewrapper(*args: object, **kwargs: object) -> object:
            collector = JINJA_UNSET_COLLECTOR.get()
            if collector and any(
                isinstance(arg, jinja2.Undefined) for arg in (*args, *kwargs.values())
            ):
                # An argument is not set yet: this render is discarded, don't run the plugin on it.
                return jinja2.ChainableUndefined(
                    hint=f"{func.get_full_name()} got an argument that is not set yet"
                )

            # Make sure that a plugin with a Context argument can be called
            # inside a template
            if func._context != -1:
                new_args = list(args)
                new_args.insert(func._context, ctx)
                args = tuple(new_args)

            # Execute the plugin without a collector, so it stops at the first value it reads
            # before it is set, as it does when called from the model.
            collector_token = JINJA_UNSET_COLLECTOR.set(None)
            filter_token = JINJA_IN_FILTER.set(collector is not None)
            try:
                value = func.call_in_context(
                    processed_args=CheckedArgs(
                        args=list(args),
                        kwargs=kwargs,
                        unknowns=False,
                    ),
                    resolver=ctx.resolver,
                    queue=ctx.queue,
                    location=inmanta.ast.Range(JINJA_FILE.get(), 0, 0, 0, 0),
                )
            except inmanta.ast.UnsetException as e:
                if collector is None or e.get_result_variable() is None:
                    raise
                collector.add(e.get_result_variable())  # type: ignore[arg-type]
                return jinja2.ChainableUndefined(hint=e.msg)
            except inmanta.ast.MultiUnsetException as e:
                if collector is None:
                    raise
                collector.update(e.result_variables)
                return jinja2.ChainableUndefined(hint=e.msg)
            finally:
                JINJA_IN_FILTER.reset(filter_token)
                JINJA_UNSET_COLLECTOR.reset(collector_token)

            # If we get a dynamic proxy, make sure to wrap it in case it
            # contains unset attributes.
            return JinjaDynamicProxy.return_value(value)

        return safewrapper

    for name, cls in ctx.get_compiler().get_plugins().items():
        env.filters[name.replace("::", ".")] = curywrapper(cls)
    env.filters["register_reference"] = register_reference

    JINJA_ENV = env
    return env


def render(
    ctx: Context,
    template: jinja2.Template,
    variables: Mapping[str, object],
    *,
    file: str,
) -> str | JinjaReference:
    """
    Render a template of the environment returned by `get_jinja_env`.  If a reference
    ends up in the output, return a reference that finishes the render on the agent,
    where the reference can be resolved.

    :param template: The template to render.
    :param variables: The variables accessible to the template.  They may be references.
    :param file: The path of the template, to report errors.
    """
    # Wrap the variables so that optional inmanta relations behave as Jinja Undefined
    # rather than raising OptionalValueException at attribute access time.
    wrapped_variables = {
        key: (
            JinjaDynamicProxy.return_value(value)
            if not isinstance(value, Reference)
            else value
        )
        for key, value in variables.items()
    }

    # Render once in discovery mode: collect every unset model value instead of
    # aborting at the first one (see collect_or_raise).  If any were missing,
    # wait for the whole batch at once rather than rescheduling per miss.
    #
    # In order to use references in templates, we also need to monkeypatch core
    # and std.  This is done only for the duration of the render, so the patches
    # never leak to code running outside of a jinja render.
    collector: set[ResultVariable[object]] = set()
    token = JINJA_UNSET_COLLECTOR.set(collector)
    try:
        with allow_references_in_templates(REFERENCE_CLASSES):
            with report_unset_reads():
                with jinja_deferred_context(file) as context:
                    rendered = template.render(wrapped_variables)
    except (inmanta.ast.UnsetException, inmanta.ast.MultiUnsetException):
        # Raised by a nested template/plugin: propagate unchanged.
        raise
    except Exception as e:
        # A collected unset value can cascade into a downstream error during the
        # discovery render (e.g. a chaining-undefined reaching a filter).  If we
        # collected any misses, that error is presumed to be a consequence of
        # them: wait for the batch and retry.  A genuine error surfaces
        # unchanged on the final pass, where nothing is collected.
        if collector:
            raise inmanta.ast.MultiUnsetException(
                f"Template {file} accessed values that were not set yet",
                list(collector),
            ) from None
        if isinstance(e, jinja2.exceptions.UndefinedError):
            raise inmanta.ast.NotFoundException(ctx.owner, "", e.message)
        raise
    finally:
        JINJA_UNSET_COLLECTOR.reset(token)

    if collector:
        raise inmanta.ast.MultiUnsetException(
            f"Template {file} accessed values that were not set yet",
            list(collector),
        )

    if not context:
        # No reference to resolve later on
        return rendered

    return JinjaReference(
        # The rendered template can be arbitrarily long, keep it out of the
        # body of the resources using this reference.
        template=create_text_reference("{% raw %}" + rendered + "{% endraw %}"),
        references=context,
    )
