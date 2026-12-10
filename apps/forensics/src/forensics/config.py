"""Read ``forensics.toml``: the analyzer's settings.

The file has one table, ``[analyzer]``, whose keys are ``Settings`` fields. Paths in it are relative
to the file. An unknown key or a value of the wrong type is an error that names the file and the
key, so a typo cannot silently fall back to a default.
"""

import tomllib
from dataclasses import fields, replace
from pathlib import Path
from typing import Any

from forensics.model import Settings

# The app's own settings, beside src/ in apps/forensics/.
DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / "forensics.toml"

_TYPES: dict[str, tuple[type, ...]] = {
    "analyzer": (bool,),
    "provider": (str,),
    "model": (str,),
    "base_url": (str,),
    "reasoning": (bool,),
    "temperature": (int, float),
    "include_model_text": (bool,),
    "transfer_execution_untrusted": (bool,),
    "cache_dir": (str,),
}
_PROVIDERS = ("ollama", "anthropic", "openai")


class ConfigError(Exception):
    """``forensics.toml`` cannot be read; the message names the file and the key."""


def load_settings(path: Path | None = None) -> Settings:
    """Return the settings in ``path`` (default: the app's ``forensics.toml``).

    A missing default file gives the defaults; a missing file named explicitly is an error. An
    empty string for ``model`` or ``base_url`` means the provider's default.

    Raises:
        ConfigError: The file is missing (when named), is not TOML, or has an invalid key.
    """
    if path is None and not DEFAULT_CONFIG.exists():
        return Settings()
    path = path or DEFAULT_CONFIG
    try:
        document = tomllib.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise ConfigError(f"{path.name}: cannot read {path}: {error.strerror}") from error
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path.name}: not valid TOML: {error}") from error
    unknown_tables = set(document) - {"analyzer"}
    if unknown_tables:
        raise ConfigError(f"{path.name}: unknown table {sorted(unknown_tables)[0]!r}")
    return replace(Settings(), **_analyzer(path, document.get("analyzer", {})))


def _analyzer(path: Path, table: dict[str, Any]) -> dict[str, Any]:
    known = {f.name for f in fields(Settings)}
    values = {}
    for key, value in table.items():
        where = f"{path.name}: analyzer.{key}"
        if key not in _TYPES or key not in known:
            raise ConfigError(f"{where}: unknown key")
        if not isinstance(value, _TYPES[key]) or isinstance(value, bool) != (bool in _TYPES[key]):
            names = " or ".join(t.__name__ for t in _TYPES[key])
            raise ConfigError(f"{where}: must be {names}, got {type(value).__name__}")
        values[key] = value
    if values.get("provider", "ollama") not in _PROVIDERS:
        raise ConfigError(f"{path.name}: analyzer.provider: must be one of {list(_PROVIDERS)}")
    for key in ("model", "base_url"):
        if values.get(key) == "":
            values[key] = None
    if "cache_dir" in values:
        values["cache_dir"] = (path.parent / values["cache_dir"]).resolve()
    return values
