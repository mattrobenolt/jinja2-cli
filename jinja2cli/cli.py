"""
jinja2-cli
==========

License: BSD, see LICENSE for more details.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.util
import os
import re
import sys
import traceback
from collections.abc import Iterable, Iterator, Sequence
from types import ModuleType
from typing import IO, Any, Callable, Tuple, Type, Union

UNDEFINED_CLASSES = (
    "ChainableUndefined",
    "DebugUndefined",
    "StrictUndefined",
    "Undefined",
)


class InvalidDataFormat(Exception):
    pass


class InvalidUsage(Exception):
    pass


class InvalidInputData(Exception):
    pass


class MalformedJSON(InvalidInputData):
    pass


class MalformedINI(InvalidInputData):
    pass


class MalformedYAML(InvalidInputData):
    pass


class MalformedQuerystring(InvalidInputData):
    pass


class MalformedToml(InvalidDataFormat):
    pass


class MalformedXML(InvalidDataFormat):
    pass


class MalformedEnv(InvalidDataFormat):
    pass


class MalformedHJSON(InvalidDataFormat):
    pass


class MalformedJSON5(InvalidDataFormat):
    pass


ParserFn = Callable[[str], Any]
FormatLoadResult = Tuple[ParserFn, Type[Exception], Type[Exception]]
ExtensionSpec = Union[str, ModuleType, Type[Any]]


def get_format(fmt: str) -> FormatLoadResult:
    loader = formats.get(fmt)
    if loader is None:
        raise InvalidDataFormat(fmt)
    try:
        return loader()
    except ModuleNotFoundError:
        raise InvalidDataFormat(fmt)


def has_format(fmt: str) -> bool:
    try:
        get_format(fmt)
        return True
    except InvalidDataFormat:
        return False


def get_available_formats() -> Iterator[str]:
    for fmt in formats:
        if has_format(fmt):
            yield fmt
    yield "auto"


def load_json() -> FormatLoadResult:
    import json

    return json.loads, json.JSONDecodeError, MalformedJSON


def load_ini() -> FormatLoadResult:
    import configparser

    def _parse_ini(data: str) -> dict:
        from io import StringIO

        class MyConfigParser(configparser.ConfigParser):
            def as_dict(self) -> dict:
                return {section: dict(self.items(section, raw=True)) for section in self.sections()}

        p = MyConfigParser()
        p.read_file(StringIO(data))
        return p.as_dict()

    return _parse_ini, configparser.Error, MalformedINI


def load_yaml() -> FormatLoadResult:
    from yaml import YAMLError, load

    try:
        from yaml import CSafeLoader as SafeLoader
    except ImportError:
        from yaml import SafeLoader

    def yaml_loader(stream: str) -> Any:
        return load(stream, Loader=SafeLoader)

    return yaml_loader, YAMLError, MalformedYAML


def load_querystring() -> FormatLoadResult:
    from urllib.parse import parse_qs

    def _parse_qs(data: str) -> dict:
        """Extend urlparse to allow objects in dot syntax.

        >>> _parse_qs('user.first_name=Matt&user.last_name=Robenolt')
        {'user': {'first_name': 'Matt', 'last_name': 'Robenolt'}}
        """
        dict_: dict[str, Any] = {}
        for k, v in parse_qs(data).items():
            v = [x.strip() for x in v]
            v = v[0] if len(v) == 1 else v
            if "." in k:
                pieces = k.split(".")
                cur = dict_
                for idx, piece in enumerate(pieces):
                    if piece not in cur:
                        cur[piece] = {}
                    if idx == len(pieces) - 1:
                        cur[piece] = v
                    cur = cur[piece]
            else:
                dict_[k] = v
        return dict_

    return _parse_qs, Exception, MalformedQuerystring


def load_toml() -> FormatLoadResult:
    from importlib import import_module

    if sys.version_info >= (3, 11):
        tomllib = import_module("tomllib")
    else:
        tomllib = import_module("tomli")

    return tomllib.loads, Exception, MalformedToml


def load_xml() -> FormatLoadResult:
    from xml.parsers import expat

    import xmltodict

    return xmltodict.parse, expat.ExpatError, MalformedXML


def _protect_env_backslashes(match: re.Match) -> str:
    backslashes = match[0]
    following = match.string[match.end() : match.end() + 1]
    # An unpaired backslash before literal Unicode must remain literal too.
    if len(backslashes) % 2 and following and not following.isascii():
        backslashes += "\\"
    return backslashes


def parse_env(data: str) -> dict:
    """
    Parse an envfile format of key=value pairs that are newline separated.
    Supports quoted values with escape sequences.
    """
    dict_ = {}
    for line in data.splitlines():
        line = line.lstrip()
        # ignore empty or commented lines
        if not line or line[:1] == "#":
            continue
        k, v = line.split("=", 1)

        # Handle quoted values
        if v and v[0] in ('"', "'"):
            quote = v[0]
            if len(v) > 1 and v[-1] == quote:
                # Remove surrounding quotes
                v = v[1:-1]
                # Decode escape sequences for double-quoted values
                if quote == '"':
                    # Escape literal Unicode, then decode the whole value once so
                    # malformed escapes retain precedence over escape warnings.
                    v = re.sub(r"\\+", _protect_env_backslashes, v)
                    v = v.encode("ascii", "backslashreplace").decode("unicode-escape")

        dict_[k] = v
    return dict_


def load_env() -> FormatLoadResult:
    return parse_env, Exception, MalformedEnv


def load_hjson() -> FormatLoadResult:
    import hjson

    return hjson.loads, Exception, MalformedHJSON


def load_json5() -> FormatLoadResult:
    import json5

    return json5.loads, Exception, MalformedJSON5


# Global list of available format parsers on your system
# mapped to the callable/Exception to parse a string into a dict
formats = {
    "json": load_json,
    "ini": load_ini,
    "yaml": load_yaml,
    "yml": load_yaml,
    "querystring": load_querystring,
    "toml": load_toml,
    "xml": load_xml,
    "env": load_env,
    "hjson": load_hjson,
    "json5": load_json5,
}


def discover_filters(filter_path: str, base_dir: str | None = None) -> dict[str, Callable]:
    import inspect

    discovered_filters: dict[str, Callable] = {}
    module = None
    object_name = None

    # Try importing the full path as a module first
    try:
        if importlib.util.find_spec(filter_path) is not None:
            module = importlib.import_module(filter_path)
    except (ModuleNotFoundError, ValueError):
        pass

    if module is None:
        # Not a module, try splitting into module.object
        module_name, object_name = split_extension_path(filter_path)
        try:
            if importlib.util.find_spec(module_name) is not None:
                module = importlib.import_module(module_name)
        except (ModuleNotFoundError, ValueError):
            pass

        if module is None and base_dir:
            module = load_local_module(module_name, base_dir)

    if module is None:
        raise ModuleNotFoundError(f"Cannot import filter module from {filter_path!r}")

    if object_name:
        # Import specific object from module
        try:
            filter_fn = getattr(module, object_name)
        except AttributeError as exc:
            raise ModuleNotFoundError(f"Cannot import {object_name!r} from module") from exc

        # Check if it's a class with a filters() method (e.g., Ansible FilterModule)
        if inspect.isclass(filter_fn):
            if hasattr(filter_fn, "filters"):
                instance = filter_fn()
                if callable(instance.filters):
                    result = instance.filters()
                    if isinstance(result, dict):
                        discovered_filters.update(result)
            return discovered_filters

        # If it's a callable, use it as a filter with its function name
        if callable(filter_fn):
            # If it returns a dict, merge all filters, otherwise use function name
            if object_name in ("filters", "get_filters", "load_filters") or object_name.startswith(
                "load_"
            ):
                # Convention: these return dict of filters
                result = filter_fn()
                if isinstance(result, dict):
                    discovered_filters.update(result)
                else:
                    discovered_filters[filter_fn.__name__] = filter_fn
            else:
                discovered_filters[filter_fn.__name__] = filter_fn
        elif isinstance(filter_fn, dict):
            # If it's already a dict, merge it
            discovered_filters.update(filter_fn)
    else:
        # No specific object, look for common patterns
        # Check for FilterModule class (Ansible pattern)
        if hasattr(module, "FilterModule") and inspect.isclass(module.FilterModule):
            if hasattr(module.FilterModule, "filters"):
                instance = module.FilterModule()
                if callable(instance.filters):
                    result = instance.filters()
                    if isinstance(result, dict):
                        discovered_filters.update(result)
        elif hasattr(module, "filters") and isinstance(module.filters, dict):
            discovered_filters.update(module.filters)
        elif hasattr(module, "filters") and callable(module.filters):
            result = module.filters()
            if isinstance(result, dict):
                discovered_filters.update(result)
        else:
            # Auto-discover all public callables in the module
            for name, obj in inspect.getmembers(module):
                if not name.startswith("_") and callable(obj) and inspect.isfunction(obj):
                    discovered_filters[name] = obj

    return discovered_filters


def render(
    template_path: str | None,
    data: dict,
    extensions: list[ExtensionSpec],
    filters: list[str] | None = None,
    strict: bool = False,
    undefined: str | None = None,
    trim_blocks: bool = False,
    lstrip_blocks: bool = False,
    autoescape: bool = False,
    variable_start_string: str | None = None,
    variable_end_string: str | None = None,
    block_start_string: str | None = None,
    block_end_string: str | None = None,
    comment_start_string: str | None = None,
    comment_end_string: str | None = None,
    line_statement_prefix: str | None = None,
    line_comment_prefix: str | None = None,
    newline_sequence: str | None = None,
    search_paths: list[str] | None = None,
    template_string: str | None = None,
    base_dir: str | None = None,
    check: bool = False,
) -> str:
    from jinja2 import (
        ChainableUndefined,
        DebugUndefined,
        Environment,
        FileSystemLoader,
        StrictUndefined,
        Undefined,
        UndefinedError,
    )

    env_kwargs: dict = {
        "extensions": extensions,
        "keep_trailing_newline": True,
        "trim_blocks": trim_blocks,
        "lstrip_blocks": lstrip_blocks,
    }

    paths = search_paths or []
    if template_path is not None:
        template_dir = os.path.dirname(template_path) or "."
        paths = [template_dir] + paths
    if paths:
        env_kwargs["loader"] = FileSystemLoader(paths)

    if autoescape:
        env_kwargs["autoescape"] = True
    if variable_start_string is not None:
        env_kwargs["variable_start_string"] = variable_start_string
    if variable_end_string is not None:
        env_kwargs["variable_end_string"] = variable_end_string
    if block_start_string is not None:
        env_kwargs["block_start_string"] = block_start_string
    if block_end_string is not None:
        env_kwargs["block_end_string"] = block_end_string
    if comment_start_string is not None:
        env_kwargs["comment_start_string"] = comment_start_string
    if comment_end_string is not None:
        env_kwargs["comment_end_string"] = comment_end_string
    if line_statement_prefix is not None:
        env_kwargs["line_statement_prefix"] = line_statement_prefix
    if line_comment_prefix is not None:
        env_kwargs["line_comment_prefix"] = line_comment_prefix
    if newline_sequence is not None:
        env_kwargs["newline_sequence"] = newline_sequence

    env = Environment(**env_kwargs)
    if strict:
        env.undefined = StrictUndefined
    elif undefined is not None:
        env.undefined = {
            "Undefined": Undefined,
            "ChainableUndefined": ChainableUndefined,
            "DebugUndefined": DebugUndefined,
            "StrictUndefined": StrictUndefined,
        }[undefined]

    # Load custom filters
    if filters:
        filter_base_dir = base_dir or os.getcwd()
        for filter_path in filters:
            discovered = discover_filters(filter_path, filter_base_dir)
            env.filters.update(discovered)

    # Add environ global
    def _environ(key: str):
        value = os.environ.get(key)
        if value is None and (strict or undefined == "StrictUndefined"):
            raise UndefinedError(f"environment variable '{key}' is not defined")
        return value

    env.globals["environ"] = _environ  # ty: ignore[invalid-assignment] - jinja2's globals dict is unannotated
    env.globals["get_context"] = lambda: data  # ty: ignore[invalid-assignment] - jinja2's globals dict is unannotated

    if check:
        if template_string is not None:
            env.parse(template_string)
        else:
            assert template_path is not None
            env.get_template(os.path.basename(template_path))
        return ""
    if template_string is not None:
        return env.from_string(template_string).render(data)
    assert template_path is not None
    return env.get_template(os.path.basename(template_path)).render(data)


def split_extension_path(extension: str) -> tuple[str, str | None]:
    if ":" in extension:
        module_name, object_name = extension.split(":", 1)
        return module_name, object_name or None
    module_name, _, object_name = extension.rpartition(".")
    if module_name:
        return module_name, object_name or None
    return extension, None


def load_local_module(module_name: str, base_dir: str) -> ModuleType | None:
    module_path = os.path.join(base_dir, *module_name.split("."))
    for candidate in (f"{module_path}.py", os.path.join(module_path, "__init__.py")):
        if not os.path.isfile(candidate):
            continue
        spec = importlib.util.spec_from_file_location(module_name, candidate)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        spec.loader.exec_module(module)
        return module
    return None


def resolve_extension(extension: ExtensionSpec, base_dir: str) -> ExtensionSpec:
    if not isinstance(extension, str):
        return extension
    if extension.startswith("jinja2.ext."):
        return extension
    module_name, object_name = split_extension_path(extension)
    if object_name:
        if importlib.util.find_spec(module_name) is not None:
            module = importlib.import_module(module_name)
        else:
            module = load_local_module(module_name, base_dir)
        if module is None:
            raise ModuleNotFoundError(f"Cannot import {module_name!r}")
        try:
            return getattr(module, object_name)
        except AttributeError as exc:
            raise ModuleNotFoundError(
                f"Cannot import {object_name!r} from {module_name!r}"
            ) from exc
    if importlib.util.find_spec(module_name) is not None:
        return extension
    module = load_local_module(module_name, base_dir)
    if module is None:
        return extension
    return module


def stdin_has_data() -> bool:
    if sys.stdin.isatty():
        return False
    if os.name == "nt":
        return True
    try:
        fd = sys.stdin.fileno()
    except (AttributeError, OSError):
        return True
    import select

    try:
        return bool(select.select([fd], [], [], 0)[0])
    except (OSError, ValueError):
        return False


def cli(opts: argparse.Namespace, args: Sequence[str]) -> int:
    template_string: str | None = None
    template_path: str | None = None

    if opts.strict and opts.undefined is not None:
        raise InvalidUsage(
            "cannot use --strict and --undefined together; use --undefined=StrictUndefined instead"
        )

    if opts.stream:
        # Stream mode: read template from stdin, all args are data files
        template_string = sys.stdin.read()
        data_files = args
    else:
        # Normal mode: first arg is template, rest are data files
        template_path_arg = args[0]
        data_files = args[1:]
        template_path = os.path.abspath(template_path_arg)

    data: dict = {}

    # Determine if we're reading from stdin or files
    if opts.check:
        data_files = []
    elif not data_files:
        # No data files specified
        if opts.stream:
            # In stream mode, stdin is used for template, so no data
            data_files = []
        else:
            # Normal mode, read data from stdin
            data_files = ["-"]

    # Check for invalid mixing of stdin and files
    has_stdin = any(f in ("-", "") for f in data_files)
    if has_stdin and len(data_files) > 1:
        raise InvalidUsage("cannot mix stdin (-) with file arguments")

    # Load and merge multiple data files
    for data_file in data_files:
        format = opts.format
        data_content = ""

        if data_file in ("-", ""):
            if data_file == "-" or (data_file == "" and stdin_has_data()):
                data_content = sys.stdin.read()
            if format == "auto":
                # default to yaml first if available since yaml
                # is a superset of json
                if has_format("yaml"):
                    format = "yaml"
                else:
                    format = "json"
        else:
            path = os.path.join(os.getcwd(), os.path.expanduser(data_file))
            if format == "auto":
                format = os.path.splitext(path)[1][1:].lower()
                if not format:
                    raise InvalidDataFormat(
                        f"no input format for {os.path.basename(path)!r}; use --format"
                    )
                if format not in formats:
                    raise InvalidDataFormat(format)

            # utf-8-sig skips the byte order mark that some Windows programs add
            with open(path, encoding="utf-8-sig") as fp:
                data_content = fp.read()

        if data_content:
            try:
                fn, except_exc, raise_exc = get_format(format)
            except InvalidDataFormat:
                if format in ("yml", "yaml"):
                    raise InvalidDataFormat(f"{format}: install pyyaml to fix")
                if format == "toml":
                    raise InvalidDataFormat("toml: install tomli to fix")
                if format == "xml":
                    raise InvalidDataFormat("xml: install xmltodict to fix")
                if format == "hjson":
                    raise InvalidDataFormat("hjson: install hjson to fix")
                if format == "json5":
                    raise InvalidDataFormat("json5: install json5 to fix")
                raise
            try:
                parsed = fn(data_content) or {}
                deep_merge(data, parsed)
            except except_exc:
                raise raise_exc(f"{data_content[:60]} ...")

    extensions = []
    for ext in opts.extensions:
        # Allow shorthand and assume if it's not a module
        # path, it's probably trying to use builtin from jinja2
        if "." not in ext and ":" not in ext:
            ext = f"jinja2.ext.{ext}"
        extensions.append(resolve_extension(ext, os.getcwd()))

    # Use only a specific section if needed
    if opts.section:
        section = opts.section
        if section in data:
            data = data[section]
        else:
            raise InvalidUsage(f"unknown section: {section}")

    deep_merge(data, parse_kv_string(opts.D or []))

    rendered = render(
        template_path,
        data,
        extensions,
        filters=opts.filters,
        strict=opts.strict,
        undefined=opts.undefined,
        trim_blocks=opts.trim_blocks,
        lstrip_blocks=opts.lstrip_blocks,
        autoescape=opts.autoescape,
        variable_start_string=opts.variable_start,
        variable_end_string=opts.variable_end,
        block_start_string=opts.block_start,
        block_end_string=opts.block_end,
        comment_start_string=opts.comment_start,
        comment_end_string=opts.comment_end,
        line_statement_prefix=opts.line_statement_prefix,
        line_comment_prefix=opts.line_comment_prefix,
        newline_sequence=opts.newline_sequence,
        search_paths=opts.search_paths,
        template_string=template_string,
        check=opts.check,
    )

    if opts.check:
        return 0
    if opts.outfile is None:
        sys.stdout.write(rendered)
        sys.stdout.flush()
    else:
        with open(opts.outfile, "w", encoding="utf-8") as out:
            out.write(rendered)
    return 0


def deep_merge(target: dict, source: dict) -> dict:
    for key, value in source.items():
        if key in target and isinstance(target[key], dict) and isinstance(value, dict):
            deep_merge(target[key], value)
        else:
            target[key] = value
    return target


def parse_kv_string(pairs: Iterable[str]) -> dict:
    dict_: dict[str, Any] = {}
    for pair in pairs:
        try:
            k, v = pair.split("=", 1)
        except ValueError:
            k, v = pair, None

        # Support dot notation for nested dicts
        if "." in k:
            keys = k.split(".")
            current = dict_
            for key in keys[:-1]:
                if key not in current:
                    current[key] = {}
                current = current[key]
            current[keys[-1]] = v
        else:
            dict_[k] = v
    return dict_


FORMAT_HELP_SENTINEL = "__JINJA2CLI_FORMAT_HELP__"


class ArgumentParser(argparse.ArgumentParser):
    def format_help(self) -> str:
        help_text = super().format_help()
        help_text = help_text.replace(
            FORMAT_HELP_SENTINEL,
            "format of input variables: " + ", ".join(sorted(get_available_formats())),
        )
        return help_text


class VersionAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        from jinja2 import __version__ as jinja_version

        from jinja2cli import __version__

        parser.exit(message=f"jinja2-cli v{__version__}\n - Jinja2 v{jinja_version}\n")


def run() -> int:
    parser = ArgumentParser(usage="%(prog)s [options] <input template> <input data>")
    parser.add_argument(
        "--version",
        action=VersionAction,
        nargs=0,
        help="show program's version number and exit",
    )
    parser.add_argument(
        "-f",
        "--format",
        help=FORMAT_HELP_SENTINEL,
        dest="format",
        default="auto",
    )
    parser.add_argument(
        "-e",
        "--extension",
        help="extra jinja2 extensions to load",
        dest="extensions",
        action="append",
        default=["do", "loopcontrols"],
    )
    parser.add_argument(
        "-F",
        "--filter",
        help="extra jinja2 filters to load (e.g., mymodule.myfilter)",
        dest="filters",
        action="append",
        default=[],
    )
    parser.add_argument(
        "-D",
        dest="D",
        help="Define template variable in the form of key=value",
        action="append",
        metavar="key=value",
    )
    parser.add_argument(
        "-I",
        "--include",
        help="Add directory to template search path",
        dest="search_paths",
        action="append",
        default=[],
        metavar="DIR",
    )
    parser.add_argument(
        "-s",
        "--section",
        help="Use only this section from the configuration",
        dest="section",
    )
    parser.add_argument(
        "--strict",
        help="Disallow undefined variables to be used within the template",
        dest="strict",
        action="store_true",
    )
    parser.add_argument(
        "--undefined",
        help=(
            "Undefined class to use for variables not found in the context. "
            "Choices: " + ", ".join(UNDEFINED_CLASSES)
        ),
        dest="undefined",
        choices=UNDEFINED_CLASSES,
        default=None,
        metavar="UNDEFINED",
    )
    parser.add_argument(
        "--check",
        help="Parse the template for syntax errors without rendering it",
        dest="check",
        action="store_true",
    )
    parser.add_argument(
        "-o",
        "--outfile",
        help="File to use for output. Default is stdout.",
        dest="outfile",
        metavar="FILE",
    )
    parser.add_argument(
        "--trim-blocks",
        help="Trim first newline after a block",
        dest="trim_blocks",
        action="store_true",
    )
    parser.add_argument(
        "--lstrip-blocks",
        help="Strip leading spaces and tabs from block start",
        dest="lstrip_blocks",
        action="store_true",
    )
    parser.add_argument(
        "--autoescape",
        help="Enable autoescape",
        dest="autoescape",
        action="store_true",
    )
    parser.add_argument(
        "--variable-start",
        help="Variable start string",
        dest="variable_start",
    )
    parser.add_argument(
        "--variable-end",
        help="Variable end string",
        dest="variable_end",
    )
    parser.add_argument(
        "--block-start",
        help="Block start string",
        dest="block_start",
    )
    parser.add_argument(
        "--block-end",
        help="Block end string",
        dest="block_end",
    )
    parser.add_argument(
        "--comment-start",
        help="Comment start string",
        dest="comment_start",
    )
    parser.add_argument(
        "--comment-end",
        help="Comment end string",
        dest="comment_end",
    )
    parser.add_argument(
        "--line-statement-prefix",
        help="Line statement prefix",
        dest="line_statement_prefix",
    )
    parser.add_argument(
        "--line-comment-prefix",
        help="Line comment prefix",
        dest="line_comment_prefix",
    )
    parser.add_argument(
        "--newline-sequence",
        help=r'Newline sequence (e.g., "\n" or "\r\n")',
        dest="newline_sequence",
    )
    parser.add_argument(
        "-S",
        "--stream",
        help="Read template from stdin (no template file argument)",
        action="store_true",
        dest="stream",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        help="Print a full stack trace on error",
        action="store_true",
        dest="verbose",
    )
    parser.add_argument("template", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("data", nargs="*", help=argparse.SUPPRESS)
    opts = parser.parse_args()
    args = [opts.template] + list(opts.data) if opts.template else []

    opts.extensions = set(opts.extensions)

    try:
        if not opts.stream:
            if len(args) == 0:
                parser.print_help()
                return 1

            # Without the second argv, assume they maybe want to read from stdin
            if len(args) == 1:
                args.append("")

        if opts.format not in formats and opts.format != "auto":
            raise InvalidDataFormat(opts.format)

        return cli(opts, args)
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as e:  # noqa: BLE001 - top-level handler renders any error nicely
        _print_error(e, verbose=opts.verbose)
        raise SystemExit(1)


# borrowed from https://github.com/python/cpython/blob/3.14/Lib/_colorize.py#L274
def can_colorize(*, file: IO[str] | IO[bytes] | None = None) -> bool:
    def _safe_getenv(k: str, fallback: str | None = None) -> str | None:
        """Exception-safe environment retrieval. See gh-128636."""
        try:
            return os.environ.get(k, fallback)
        except Exception:  # noqa: BLE001 - must never raise; see gh-128636
            return fallback

    if file is None:
        file = sys.stdout

    if not sys.flags.ignore_environment:
        if _safe_getenv("PYTHON_COLORS") == "0":
            return False
        if _safe_getenv("PYTHON_COLORS") == "1":
            return True
    if _safe_getenv("NO_COLOR"):
        return False
    if _safe_getenv("FORCE_COLOR"):
        return True
    if _safe_getenv("TERM") == "dumb":
        return False

    if not hasattr(file, "fileno"):
        return False

    if sys.platform == "win32":
        try:
            import nt

            if not nt._supports_virtual_terminal():
                return False
        except (ImportError, AttributeError):
            return False

    try:
        return os.isatty(file.fileno())
    except OSError:
        return hasattr(file, "isatty") and file.isatty()


def format_exception_message(exc: Exception) -> str:
    details = str(exc)
    filename = getattr(exc, "filename", None) or getattr(exc, "name", None)
    lineno = getattr(exc, "lineno", None)

    if filename and lineno is not None:
        return f"{details} ({filename}:{lineno})"
    if filename:
        return f"{details} ({filename})"
    if lineno is not None:
        return f"{details} (line {lineno})"
    return details


def _print_error(exc: Exception, *, verbose: bool) -> None:
    if verbose:
        traceback.print_exception(type(exc), exc, exc.__traceback__, file=sys.stderr)
        return
    file = sys.stderr
    message = format_exception_message(exc)
    if can_colorize(file=file):
        print(f"\x1b[1;35m{type(exc).__name__}\x1b[0m: \x1b[35m{message}\x1b[0m", file=file)
    else:
        print(f"{type(exc).__name__}: {message}", file=file)


def main() -> None:
    try:
        raise SystemExit(run())
    except KeyboardInterrupt:
        raise SystemExit(130)
    except Exception as e:  # noqa: BLE001 - top-level handler renders any error nicely
        _print_error(e, verbose=False)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
