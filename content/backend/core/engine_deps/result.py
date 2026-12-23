from backend.stdlib import dataclass, ABC, abstractmethod, Any, Field, StrEnum
from dataclasses import field
from backend.core import entities as e

class Complaint(): pass
class Critical(Complaint): pass
class Soft(Complaint): pass


@dataclass
class Malformed(Critical):
    name: str; path: str; details: str

@dataclass
class Missing(Critical):
    name: str; paths: str | list[str]

# Distinct from Missing: the path was found but could not be read, so the repo
# exists and is merely unusable for this boot.
@dataclass
class UnreadableRepo(Critical):
    name: str; path: str; details: str

@dataclass
class FilenameCollision(Soft):
    filename: str
    paths: list[str]
    chosen_path: str

@dataclass
class UnsatisfiedFiles(Soft):
    files: list[e.File]

@dataclass
class UnsatisfiedFilesetSubjects(Soft):
    assetpack: Any
    subjects: list[str]

@dataclass
class MissingEntityFields(Soft):
    entity_cls: type
    missing_fields: list[Field]
    data: dict


@dataclass
class PromptRenderOutput:
    text: str
    lines: int
    chars: int


class Report(ABC):
    @abstractmethod
    def get_all_complaints(self) -> list[Soft]: ...
    @abstractmethod
    def get_critical_complaints(self) -> list[str]: ...


@dataclass
class BootResultType(StrEnum):
    START = "start"
    CLANKERIZE = "clankerize"
    TERMINATE = "terminate"


@dataclass
class BootResult:
    type: BootResultType
    shared_domains: list[e.SharedDomain]
    pud_domains: list[e.PudDomain]
    report: "Report"


# errors carries either complaint/node objects or bare reason strings; the
# harness reply renders both via its match arms.
@dataclass
class CallResult:
    errors: list[Any] = field(default_factory=list)
    valids: list[Any] = field(default_factory=list)
    no_ops: list[Any] = field(default_factory=list)
    run_tests: list[Any] = field(default_factory=list)


class IngestionService(ABC):
    @abstractmethod
    def get_runtime_config(self, repo_name: str) -> BootResult: ...
    @abstractmethod
    def initialize_workspace(self, repo_name: str) -> BootResult: ...
    @abstractmethod
    def process_message(self, body: dict) -> tuple[str | None, e.Domain | None, e.Prompt | None, Any, int]: ...
    @abstractmethod
    def get_projects_boot_map(self) -> dict[str, BootResult]: ...
    @abstractmethod
    def deserialize_domain_prompt(self, data: dict) -> tuple[str | None, e.Domain, e.Prompt]: ...


class ExecutorService(ABC):
    @abstractmethod
    def execute(self, repo_name: str, domain: e.Domain | None, prompt: e.Prompt | None, tree: Any, error_count: int) -> tuple[CallResult, int]: ...


class PromptService(ABC):
    @abstractmethod
    def render_from_entities(self, repo_name: str, domain: e.Domain, prompt: e.Prompt) -> PromptRenderOutput: ...
    @abstractmethod
    def generate_harness_reply(self, repo_name: str, res: CallResult) -> str | None: ...