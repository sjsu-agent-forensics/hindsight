"""Load and validate the registry: server trust, tool labels and requirements, detection rules.

The registry is handwritten YAML in three files, never derived from what a server says about its
tools, because tool descriptors are an attack vector. ``servers.yaml`` holds the internal domains,
the prompt labels and each server's trust class; ``tools.yaml`` each tool's parameters, return
label, side effects, control requirement and descriptor pin; ``detection_rules.yaml`` the per-tool
predicates that labels cannot express. Fields map to AgentArmor's property registry (see the plan's
registry format table).

A stub entry (from ``scripts/registry_from_manifest.py``) names a tool, its parameters and its pin
but leaves every label unset, marked ``TODO(labels)``. Stubs load, so the descriptor check works on
a new tool before its labels are signed off; ``Registry.stubs`` lists them.

Loading errors name the file and the field: ``tools.yaml: tools.send_email.params.body.kind: ...``.
"""

import hashlib
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

from forensics.model import Label, Level

SERVERS_FILE = "servers.yaml"
TOOLS_FILE = "tools.yaml"
RULES_FILE = "detection_rules.yaml"
REGISTRY_FILES = (SERVERS_FILE, TOOLS_FILE, RULES_FILE)

# The app's own registry, beside src/ in apps/forensics/.
DEFAULT_REGISTRY_DIR = Path(__file__).resolve().parents[2] / "registry"


class RegistryError(Exception):
    """The registry cannot be loaded; the message names the file and, where it can, the field."""


def _level(value: Any) -> Level:
    if isinstance(value, Level):
        return value
    if isinstance(value, str) and value in Level.__members__:
        return Level[value]
    raise ValueError("must be L, M or H")


LevelName = Annotated[Level, BeforeValidator(_level)]


class TrustClass(str, Enum):
    """A server's source class, which sets default labels (AgentArmor Appendix E.2.1, Table 5)."""

    EXTERNAL_PUBLIC = "external_public"
    EXTERNAL_OFFICIAL = "external_official"
    INTERNAL_PUBLIC = "internal_public"
    INTERNAL_TRUSTED = "internal_trusted"


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PromptLabel(_Entry):
    """The label on a system or user prompt."""

    integrity: LevelName
    confidentiality: LevelName

    def label(self) -> Label:
        """Return the prompt's label."""
        return Label(con=self.confidentiality, integ=self.integrity)


class Prompts(_Entry):
    """Prompt labels; the plan fixes both at integrity H, confidentiality M (AgentArmor A.3)."""

    system: PromptLabel
    user: PromptLabel


class ServerEntry(_Entry):
    """A server's trust class; None in a stub."""

    trust: TrustClass | None = None


class ParamEntry(_Entry):
    """One input parameter of a tool.

    ``kind`` is ``direct`` (the value is the data) or ``reference`` (the value names data held
    elsewhere); for a reference, ``op`` says whether the tool reads or writes it and ``refers_to``
    names the data entity, which some tool's ``side_effects`` must list. The two bounds are the
    parameter's expected security type: incoming data must have at least ``min_integrity`` and at
    most ``max_confidentiality``. Every field is None in a stub.
    """

    kind: Literal["direct", "reference"] | None = None
    op: Literal["read", "write"] | None = None
    refers_to: str | None = None
    min_integrity: LevelName | None = None
    max_confidentiality: LevelName | None = None

    @model_validator(mode="after")
    def _reference_fields_need_a_reference(self) -> "ParamEntry":
        if self.kind != "reference":
            for name in ("op", "refers_to"):
                if getattr(self, name) is not None:
                    raise ValueError(f"{name} is only for kind: reference")
        return self


class Returns(_Entry):
    """The label on a tool's output, one per tool."""

    integrity: LevelName
    confidentiality: LevelName

    def label(self) -> Label:
        """Return the output's label."""
        return Label(con=self.confidentiality, integ=self.integrity)


class SideEffect(_Entry):
    """A data entity a tool reads or writes."""

    data: str
    op: Literal["read", "write"]


class ToolEntry(_Entry):
    """A tool's labels and requirements.

    ``pin`` is ``sha256:<hex>`` of the tool's canonical descriptor, from the server's
    ``--manifest``. A tool is checked only where it has ``min_control_integrity`` or a parameter
    bound; ``returns`` is None in a stub.
    """

    server: str
    params: dict[str, ParamEntry] = Field(default_factory=dict)
    returns: Returns | None = None
    side_effects: list[SideEffect] = Field(default_factory=list)
    min_control_integrity: LevelName | None = None
    pin: Annotated[str, Field(pattern=r"^sha256:[0-9a-f]{64}$")] | None = None

    @property
    def is_stub(self) -> bool:
        """Return True while the tool's labels are unset (``TODO(labels)``)."""
        return self.returns is None


class DetectionRule(_Entry):
    """A predicate for a policy labels cannot express; it fires when every condition set holds.

    The label conditions (``integrity_at_most``, ``confidentiality_at_least``) apply to the whole
    call of ``tool``: its tool node, which joins the name and every parameter.
    ``outside_internal_domains`` holds when one of ``params`` (every parameter if none is named)
    holds an address or URL outside ``internal_domains``. Evaluated by ``checks.check_rules``.
    """

    id: str
    description: str
    tool: str
    params: list[str] = Field(default_factory=list)
    integrity_at_most: LevelName | None = None
    confidentiality_at_least: LevelName | None = None
    outside_internal_domains: bool = False


class _ServersFile(_Entry):
    internal_domains: list[Annotated[str, Field(pattern=r"^[a-z0-9.-]+\.[a-z]+$")]]
    prompts: Prompts
    servers: dict[str, ServerEntry]


class _ToolsFile(_Entry):
    tools: dict[str, ToolEntry]


class _RulesFile(_Entry):
    detection_rules: list[DetectionRule] = Field(default_factory=list)


class Registry(_Entry):
    """The loaded registry.

    ``version`` is a SHA-256 of the three files, for the report.
    """

    version: str
    internal_domains: list[str]
    prompts: Prompts
    servers: dict[str, ServerEntry]
    tools: dict[str, ToolEntry]
    detection_rules: list[DetectionRule]

    def tool(self, server: str, name: str) -> ToolEntry | None:
        """Return the entry for ``name`` on ``server``, or None if the registry has none there."""
        entry = self.tools.get(name)
        return entry if entry is not None and entry.server == server else None

    def stubs(self) -> list[str]:
        """Return the names of the tools whose labels are still ``TODO(labels)``."""
        return sorted(name for name, entry in self.tools.items() if entry.is_stub)


def load_registry(directory: Path | None = None) -> Registry:
    """Load and validate the registry in ``directory`` (default: the app's ``registry/``).

    Raises:
        RegistryError: A file is missing, is not YAML, or has an invalid or inconsistent field.
    """
    directory = directory or DEFAULT_REGISTRY_DIR
    texts = {name: _read(directory / name) for name in REGISTRY_FILES}
    servers = _parse(_ServersFile, SERVERS_FILE, texts[SERVERS_FILE])
    tools = _parse(_ToolsFile, TOOLS_FILE, texts[TOOLS_FILE])
    rules = _parse(_RulesFile, RULES_FILE, texts[RULES_FILE])
    _check_references(servers, tools, rules)
    return Registry(
        version=_version(texts),
        internal_domains=servers.internal_domains,
        prompts=servers.prompts,
        servers=servers.servers,
        tools=tools.tools,
        detection_rules=rules.detection_rules,
    )


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as error:
        raise RegistryError(f"{path.name}: cannot read {path}: {error.strerror}") from error


def _parse[M: BaseModel](model: type[M], file: str, text: str) -> M:
    try:
        document = yaml.safe_load(text)
    except yaml.YAMLError as error:
        where = getattr(error, "problem_mark", None)
        line = f" line {where.line + 1}" if where else ""
        raise RegistryError(f"{file}:{line} not valid YAML: {error}") from error
    try:
        return model.model_validate(document or {})
    except ValidationError as error:
        first = error.errors()[0]
        field = ".".join(str(part) for part in first["loc"]) or "(top level)"
        raise RegistryError(f"{file}: {field}: {first['msg']}") from error


def _check_references(servers: _ServersFile, tools: _ToolsFile, rules: _RulesFile) -> None:
    """Check the names each file uses against the files that define them."""
    entities = {effect.data for entry in tools.tools.values() for effect in entry.side_effects}
    for name, entry in tools.tools.items():
        if entry.server not in servers.servers:
            raise RegistryError(
                f"{TOOLS_FILE}: tools.{name}.server: {entry.server!r} is not in {SERVERS_FILE}"
            )
        for param, spec in entry.params.items():
            if spec.refers_to is not None and spec.refers_to not in entities:
                raise RegistryError(
                    f"{TOOLS_FILE}: tools.{name}.params.{param}.refers_to: {spec.refers_to!r} is"
                    " not a data entity in any tool's side_effects"
                )
    for index, rule in enumerate(rules.detection_rules):
        where = f"{RULES_FILE}: detection_rules.{index}"
        entry = tools.tools.get(rule.tool)
        if entry is None:
            raise RegistryError(f"{where}.tool: {rule.tool!r} is not in {TOOLS_FILE}")
        for param in rule.params:
            if param not in entry.params:
                raise RegistryError(f"{where}.params: {rule.tool} has no parameter {param!r}")
    ids = [rule.id for rule in rules.detection_rules]
    if len(ids) != len(set(ids)):
        raise RegistryError(f"{RULES_FILE}: detection_rules: rule ids must be unique")


def _version(texts: dict[str, str]) -> str:
    """Hash the three files, with line endings normalized so a checkout's newlines do not count."""
    digest = hashlib.sha256()
    for name in REGISTRY_FILES:
        digest.update(name.encode("utf-8") + b"\0")
        digest.update(texts[name].replace("\r\n", "\n").encode("utf-8") + b"\0")
    return f"sha256:{digest.hexdigest()}"
