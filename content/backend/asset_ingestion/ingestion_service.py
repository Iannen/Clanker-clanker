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

    def _get_asset_pack(self, token: str, roots: list[str] | None = None) -> e.AssetPack | d.Missing:
        try: return e.AssetPack(token, self.files.get_dir_manifest(token, roots))
        except d.NoSuchFile: return d.Missing(token, roots)

    def _get_config(self, config: StrEnum) -> e.Config | d.Missing | d.Malformed:
        try:
            raw_content = self.files.get_file_contents(config.value)
            return e.Config(config.name, config.value, self.cfg_ingestor.get_as_dict(raw_content))
        except d.NoSuchFile: return d.Missing(config.name, config.value)
        except d.ConfigParseError as ex: return d.Malformed(config.name, config.value, str(ex))

    def _get_file_req(self, filereq: StrEnum) -> e.Filereq | e.Missing | e.Filereq:
        try: return e.Filereq(filereq.name, filereq.value, self.files.get_file_contents(filereq.value))
        except IsADirectoryError: return e.Filereq(filereq.name, filereq.value, "")
        except d.NoSuchFile: return d.Missing(filereq.name, filereq.value)

    def get_runtime_config(self, base_token: str = e.PathTokens.PUD) -> d.BootResult:
        ec = ErrorCollector()
        clank_classifier = ItemClassifier(ec)
        pud_classifier = ItemClassifier(ec)

        for req in [*e.ClankerAssets.templates, *e.ClankerAssets.layouts]: clank_classifier.classify(self._get_file_req(req))
        
        for req in [*e.PudAssets.Directories, *e.PudAssets.Files, *e.PudAssets.Documentation]: 
            if base_token != e.PathTokens.PUD:
                path = req.value.replace(e.PathTokens.PUD, base_token)
                try: 
                    content = self.files.get_file_contents(path)
                    r = e.Filereq(req.name, path, content)
                except IsADirectoryError: r = e.Filereq(req.name, path, "")
                except d.NoSuchFile: r = d.Missing(req.name, path)
                pud_classifier.classify(r)
            else:
                pud_classifier.classify(self._get_file_req(req))

        def get_cfg(config, is_pud):
            if is_pud and base_token != e.PathTokens.PUD:
                path = config.value.replace(e.PathTokens.PUD, base_token)
                try:
                    raw_content = self.files.get_file_contents(path)
                    return e.Config(config.name, path, self.cfg_ingestor.get_as_dict(raw_content))
                except d.NoSuchFile: return d.Missing(config.name, path)
                except d.ConfigParseError as ex: return d.Malformed(config.name, path, str(ex))
            return self._get_config(config)
            
        def get_asset_pack(token, roots, is_pud):
            if is_pud and base_token != e.PathTokens.PUD:
                try: return e.AssetPack(base_token, self.files.get_dir_manifest(base_token, roots))
                except d.NoSuchFile: return d.Missing(token, roots)
            return self._get_asset_pack(token, roots)

        assembler = Assembler(
            ec,
            clank_classifier.classify(get_cfg(e.ClankerAssets.Configs.shared_cfg, False)),
            clank_classifier.classify(get_cfg(e.ClankerAssets.Configs.sys_cfg, False)),
            clank_classifier.classify(self._get_asset_pack(e.PathTokens.SHARED, ["content/a_lib"])),
            pud_classifier.classify(get_cfg(e.PudAssets.Configs.configuration_file, True)),
            pud_classifier.classify(get_asset_pack(e.PathTokens.PUD, [".clanker"], True)),
            pud_classifier.classify(get_asset_pack(e.PathTokens.PUD, None, True)),
        )
        clank_classifier.complain()
        pud_result = pud_classifier.evaluate()
        if pud_result is ClassificationResult.MIXED: pud_classifier.complain()
        shared_doms, pud_doms = assembler.assemble(pud_result)

        if ec.has_crits():
            return d.BootResult(type=d.BootResultType.TERMINATE, shared_domains=[], pud_domains=[], report=ec)
        if pud_result is ClassificationResult.ALL_PRESENT:
            return d.BootResult(type=d.BootResultType.START, shared_domains=shared_doms, pud_domains=pud_doms, report=ec)
        if pud_result is ClassificationResult.NONE_PRESENT:
            return d.BootResult(type=d.BootResultType.CLANKERIZE, shared_domains=[], pud_domains=[], report=ec)

    def get_projects_boot_map(self) -> dict[str, d.BootResult]:
        dirs = self.files.get_project_directories()
        res = {}
        for dirname in dirs:
            base_token = f"{e.PathTokens.PROJECTS}/{dirname}"
            res[dirname] = self.get_runtime_config(base_token)
        return res

    def initialize_workspace(self) -> d.BootResult:
        if self.files.is_cwd_script_dir():
            raise e.CorruptClanker("Clanker repository initialized is beyond scope of app.")
        for dir_path in e.RepoContract.DIRS_TO_CREATE:
            self.files.create_dir(dir_path)

        for from_path, to_path in e.RepoContract.MAPPINGS:
            self.files.copy_file(from_path=from_path, to_path=to_path)
        return self.get_runtime_config()

    def process_message(self, body: dict) -> tuple[str | None, e.Domain | None, e.Prompt | None, Any, int]:
        """Wire entry point: owns the flat {content, domain, prompt} contract.

        'content' is required; 'domain' and 'prompt' are supplied together or not
        at all. Deserialization happens here so nothing above this layer has to
        know the shape of the entities.
        """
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
        if (raw_domain is None) != (raw_prompt is None):
            raise ValueError("'domain' and 'prompt' must be supplied together")

        domain: e.Domain | None = None
        prompt: e.Prompt | None = None
        if raw_domain is not None and raw_prompt is not None:
            repo_name, domain, prompt = self.deserialize_domain_prompt(body)

        mod = import_module("backend.asset_ingestion.assistant_message_parser")
        tree = mod.ParseResult.from_text(body["content"])

        return repo_name, domain, prompt, tree, error_count

    def deserialize_domain_prompt(self, data: dict) -> tuple[str | None, e.Domain, e.Prompt]:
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

        if domain is None or prompt is None:
            raise ValueError(f"Domain/prompt parse failed: {ec.get_all_complaints()}")

        return repo_name, domain, prompt