from backend.core import entities as e
from backend.stdlib import dataclass
from ...asset_ingestion import ErrorCollector, Numap
from backend.core.engine_deps import UnsatisfiedFilesetSubjects

@dataclass
class FilesetValidator2:
    ec: ErrorCollector
    numap: Numap
    clank_doc_assets: e.AssetPack 
    pud_content_assets: e.AssetPack 

    def validate(self):
        items = self.numap.get_entities(e.FilesetItem)
        from_pud = [item for item in items if isinstance(item.ancestor, e.PudFileset)]
        from_clank = [item for item in items if isinstance(item.ancestor, e.SharedFileset)]

        pud_unsatisfied: list[e.FilesetItem] = []
        shared_unsatisfied: list[e.FilesetItem] = []

        pud_paths = self._usable_paths(self.pud_content_assets)
        if pud_paths is not None:
            for item in from_pud:
                if not any(p.startswith(item.value) for p in pud_paths):
                        pud_unsatisfied.append(item)

        clank_paths = self._usable_paths(self.clank_doc_assets)
        if clank_paths is not None:
            for item in from_clank:
                if not any(p.startswith(item.value) for p in clank_paths):
                        shared_unsatisfied.append(item)

        if pud_unsatisfied:
            self.ec.accept(UnsatisfiedFilesetSubjects(self.pud_content_assets, pud_unsatisfied))
            self.numap.prune(pud_unsatisfied)

        if shared_unsatisfied:
            self.ec.accept(UnsatisfiedFilesetSubjects(self.clank_doc_assets, shared_unsatisfied))
            self.numap.prune(shared_unsatisfied)

        if pud_paths is not None:
            for resolver in self.numap.get_entities(e.RepoContentResolver):
                if resolver.content_fileset:
                    resolver.user_selected_files = self._resolve_fileset_paths(
                        resolver.content_fileset, pud_paths
                    )
                if resolver.meta_fileset:
                    resolver.meta_files = self._resolve_fileset_paths(
                        resolver.meta_fileset, pud_paths
                    )

    @staticmethod
    def _usable_paths(pack: e.AssetPack | None) -> list[str] | None:
        """Pack paths as a list, or None when there is nothing to test against.

        Guard on the type, not on truthiness: a failed get_asset_pack returns
        d.Missing, which is truthy, and Missing built from roots=None carries
        paths=None, so `any(p for p in None)` would raise.
        """
        if not isinstance(pack, e.AssetPack):
            return None
        paths = getattr(pack, "paths", None)
        if not isinstance(paths, (list, tuple, set)):
            return None
        return list(paths)

    def _resolve_fileset_paths(self, fileset: e.Fileset, available_paths: list[str]) -> list[str]:
        resolved: set[str] = set()
        for inc in fileset.includes:
            for p in available_paths:
                if p.startswith(inc.value):
                    resolved.add(p)
        if fileset.excludes:
            for exc in fileset.excludes:
                for p in available_paths:
                    if p.startswith(exc.value):
                        resolved.discard(p)
        return sorted(resolved)