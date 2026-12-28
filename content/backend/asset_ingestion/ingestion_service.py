from importlib import import_module

from backend.stdlib import dataclass, StrEnum, Any
from backend.core import entities as e
from backend.core import engine_deps as d
from backend.render_pipeline.content_shaper import PromptContentShaper, SectionGeometryError

from . import ErrorCollector, ItemClassifier, Assembler, ClassificationResult
from .extractors.map_extractor2 import Numap


@dataclass
class IngestionServiceImpl(d.IngestionService):
    files: d.DiskPort
    cfg_ingestor: d.ConfigParserPort

    def __post_init__(self) -> None:
        self.shaper = PromptContentShaper()

    @staticmethod
    def _describe(token: str, roots: list[str] | None) -> str:
        if not roots:
            return token
        return f"{token}/" + "/".join(roots)

    def _get_asset_pack(self, token: str, roots: list[str] | None = None) -> e.AssetPack | d.Missing | d.UnreadableRepo:
        try: return e.AssetPack(token, self.files.get_dir_manifest(token, roots))
        except d.NoSuchFile: return d.Missing(token, roots)
        except d.FileAccessError as ex: return d.UnreadableRepo(token, self._describe(token, roots), str(ex))

    def _get_config(self, config: StrEnum) -> e.Config | d.Missing | d.Malformed | d.UnreadableRepo:
        try:
            raw_content = self.files.get_file_contents(config.value)
            return e.Config(config.name, config.value, self.cfg_ingestor.get_as_dict(raw_content))
        except d.NoSuchFile: return d.Missing(config.name, config.value)
        except d.ConfigParseError as ex: return d.Malformed(config.name, config.value, str(ex))
        except d.FileAccessError as ex: return d.UnreadableRepo(config.name, config.value, str(ex))

    def _get_file_req(self, filereq: StrEnum) -> e.Filereq | d.Missing | d.UnreadableRepo:
        try: return e.Filereq(filereq.name, filereq.value, self.files.get_file_contents(filereq.value))
        except IsADirectoryError: return e.Filereq(filereq.name, filereq.value, "")
        except d.NoSuchFile: return d.Missing(filereq.name, filereq.value)
        except d.FileAccessError as ex: return d.UnreadableRepo(filereq.name, filereq.value, str(ex))

    def _get_app_agent(self) -> e.Agent | None:
        ec = ErrorCollector()
        cfg = self._get_config(e.ClankerAssets.Configs.sys_cfg)
        if isinstance(cfg, d.Complaint):
            return None
        numap = Numap(ec, cfg)
        numap.extract_all()
        agents = numap.get_entities(e.Agent)
        return agents[0] if agents else None

    def get_runtime_config(self, repo_name: str) -> d.BootResult:
        ec = ErrorCollector()
        clank_classifier = ItemClassifier(ec)
        pud_classifier = ItemClassifier(ec)
        projects_base = f"{e.PathTokens.PROJECTS}/{repo_name}"

        for req in [*e.ClankerAssets.templates, *e.ClankerAssets.layouts]: clank_classifier.classify(self._get_file_req(req))
        
        for req in [*e.PudAssets.Directories, *e.PudAssets.Files, *e.PudAssets.Documentation]: 
            path = f"{projects_base}/{req.value}"
            try: 
                content = self.files.get_file_contents(path)
                r = e.Filereq(req.name, path, content)
            except IsADirectoryError: r = e.Filereq(req.name, path, "")
            except d.NoSuchFile: r = d.Missing(req.name, path)
            except d.FileAccessError as ex: r = d.UnreadableRepo(req.name, path, str(ex))
            pud_classifier.classify(r)

        def get_cfg(config, is_pud):
            if is_pud:
                path = f"{projects_base}/{config.value}"
                try:
                    raw_content = self.files.get_file_contents(path)
                    return e.Config(config.name, path, self.cfg_ingestor.get_as_dict(raw_content))
                except d.NoSuchFile: return d.Missing(config.name, path)
                except d.ConfigParseError as ex: return d.Malformed(config.name, path, str(ex))
                except d.FileAccessError as ex: return d.UnreadableRepo(config.name, path, str(ex))
            return self._get_config(config)
            
        def get_asset_pack(token, roots, is_pud):
            if is_pud:
                try: return e.AssetPack(projects_base, self.files.get_dir_manifest(projects_base, roots))
                except d.NoSuchFile: return d.Missing(token, roots)
                except d.FileAccessError as ex: return d.UnreadableRepo(token, self._describe(projects_base, roots), str(ex))
            return self._get_asset_pack(token, roots)

        assembler = Assembler(
            ec,
            clank_classifier.classify(get_cfg(e.ClankerAssets.Configs.shared_cfg, False)),
            clank_classifier.classify(get_cfg(e.ClankerAssets.Configs.sys_cfg, False)),
            clank_classifier.classify(self._get_asset_pack(e.PathTokens.ALIB, ["content/a_lib"])),
            pud_classifier.classify(get_cfg(e.PudAssets.Configs.configuration_file, True)),
            pud_classifier.classify(get_asset_pack(e.PathTokens.PROJECTS, [".clanker"], True)),
            pud_classifier.classify(get_asset_pack(e.PathTokens.PROJECTS, None, True)),
        )

        clank_classifier.complain()
        pud_result = pud_classifier.evaluate()
        pud_classifier.complain()

        shared_doms, pud_doms = assembler.assemble(pud_result)

        if ec.has_crits():
            return d.BootResult(type=d.BootResultType.TERMINATE, shared_domains=[], pud_domains=[], report=ec)
        if pud_result is ClassificationResult.NONE_PRESENT:
            return d.BootResult(type=d.BootResultType.CLANKERIZE, shared_domains=[], pud_domains=[], report=ec)
        return d.BootResult(type=d.BootResultType.START, shared_domains=shared_doms, pud_domains=pud_doms, report=ec)

    def get_projects_boot_map(self) -> dict[str, Any]:
        res = {
            dirname: self.get_runtime_config(dirname)
            for dirname in self.files.get_project_directories()
        }
        return {"agent": self._get_app_agent(), "projects": res}

    def initialize_workspace(self, repo_name: str) -> d.BootResult:
        projects_base = f"{e.PathTokens.PROJECTS}/{repo_name}"
        if self.files.is_target_clanker_path(projects_base):
            raise e.CorruptClanker("Clanker repository initialized is beyond scope of app.")
            
        for dir_path in e.RepoContract.DIRS_TO_CREATE:
            self.files.create_dir(f"{projects_base}/{dir_path}")

        for from_path, to_path in e.RepoContract.MAPPINGS:
            self.files.copy_file(from_path=from_path, to_path=f"{projects_base}/{to_path}")
        return self.get_runtime_config(repo_name)

    def process_message(self, body: dict) -> tuple[str | None, e.Domain | None, e.Prompt | None, Any, int]:
        if not isinstance(body, dict):
            raise ValueError("Expected a dict")
        if "content" not in body:
            raise ValueError("Missing 'content' key")

        repo_name = body.get("repo_name")

        raw_error_count = body.get("error_count", 0)
        try:
            error_count = int(raw_error_count)
        except (ValueError, TypeError):
            error_count = 0

        raw_domain = body.get("domain")
        raw_prompt = body.get("prompt")
        
        present = [x is not None for x in (repo_name, raw_domain, raw_prompt)]
        if any(present) and not all(present):
            raise ValueError("'repo_name', 'domain', and 'prompt' must be supplied together")

        domain: e.Domain | None = None
        prompt: e.Prompt | None = None
        if raw_domain is not None and raw_prompt is not None:
            repo_name, domain, prompt, _agent = self.deserialize_domain_prompt(body)

        mod = import_module("backend.asset_ingestion.assistant_message_parser")
        tree = mod.ParseResult.from_text(body["content"])

        return repo_name, domain, prompt, tree, error_count

    def deserialize_domain_prompt(self, data: dict) -> tuple[str | None, e.Domain, e.Prompt, e.Agent | None]:
        if not isinstance(data, dict):
            raise ValueError("Expected a dict")
        if "domain" not in data:
            raise ValueError("Missing 'domain' key")
        if "prompt" not in data:
            raise ValueError("Missing 'prompt' key")

        repo_name = data.get("repo_name")

        ec = ErrorCollector()
        numap = Numap(ec)

        domain = numap.get_parser(e.Domain).parse(None, data["domain"], numap)
        prompt = numap.get_parser(e.Prompt).parse(None, data["prompt"], numap)

        agent: e.Agent | None = None
        raw_agent = data.get("agent")
        if raw_agent is not None:
            agent = numap.get_parser(e.Agent).parse(None, raw_agent, numap)

        if domain is None or prompt is None:
            raise ValueError(f"Domain/prompt parse failed: {ec.get_all_complaints()}")

        return repo_name, domain, prompt, agent

    def deserialize_agent(self, data: dict) -> e.Agent | None:
        if not isinstance(data, dict):
            return None

        raw_agent = data.get("agent")
        if raw_agent is None:
            return None

        ec = ErrorCollector()
        numap = Numap(ec)

        return numap.get_parser(e.Agent).parse(None, raw_agent, numap)