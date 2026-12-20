from pathlib import Path
from backend.core.engine_deps import DiskPort, NoSuchFile, FileAccessError, InvalidPathToken
from backend.core import PathTokens

class LinuxDiskAdapter(DiskPort):
    def __init__(self, asset_root: Path, projects_root: Path) -> None:
        self.asset_root = asset_root
        self.project_dir = projects_root

    def _resolve_tokenized_path(self, tokenized_path: str) -> Path:
        str_path = str(tokenized_path)
        if str_path.startswith(PathTokens.ALIB):
            rel_path = str_path[len(PathTokens.ALIB):].lstrip("/")
            return self.asset_root / rel_path
        elif str_path.startswith(PathTokens.PROJECTS):
            rel_path = str_path[len(PathTokens.PROJECTS):].lstrip("/")
            return self.project_dir / rel_path
        raise InvalidPathToken from ValueError(f"Path does not start with a recognized BasePathToken: {tokenized_path}")

    def _read_path_as_string(self, target_path: Path) -> str:
        try:
            return target_path.read_text(encoding="utf-8")
        except FileNotFoundError as ex:
            raise NoSuchFile from ex
        except (PermissionError, UnicodeDecodeError) as ex:
            raise FileAccessError from ex

    def get_file_contents(self, tokenized_path: str) -> str:
        target_path = self._resolve_tokenized_path(tokenized_path)
        return self._read_path_as_string(target_path)

    def create_dir(self, tokenized_path: str) -> None:
        target_path = self._resolve_tokenized_path(tokenized_path)
        try:
            target_path.mkdir(parents=True, exist_ok=True)
        except (PermissionError, UnicodeDecodeError) as ex:
            raise FileAccessError from ex

    def copy_file(
        self, from_path: str, to_path: str
    ) -> None:
        src_path = self._resolve_tokenized_path(from_path)
        dest_path = self._resolve_tokenized_path(to_path)
        if not src_path.exists() or not src_path.is_file():
            raise NoSuchFile from FileNotFoundError(f"Source file does not exist: {src_path}")

        try:
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            content = src_path.read_text(encoding="utf-8")
            dest_path.write_text(content, encoding="utf-8")
        except (PermissionError, UnicodeDecodeError) as ex:
            raise FileAccessError from ex

    def write_file(self, tokenized_path: str, content: str) -> None:
        target_path = self._resolve_tokenized_path(tokenized_path)
        try:
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(content, encoding="utf-8")
        except (PermissionError, UnicodeDecodeError) as ex:
            raise FileAccessError from ex

    def _prune_base(self, target_path: Path, tokenized_path: str) -> Path | None:
        """The boundary a prune may not cross, or None to prune nothing.

        For a project path the boundary is the repository directory — the first
        component beneath the projects root — so deleting a repo's last file must
        not remove the repo itself. A path outside the projects root has no repo
        to bound at and prunes nothing here.

        A file sitting directly under the projects root has no repository
        directory beneath it either. Its single relative part is the filename,
        not a directory, so there is no repo to name as a boundary.
        """
        if not tokenized_path.startswith(PathTokens.PROJECTS):
            return self.asset_root
        try:
            rel = target_path.relative_to(self.project_dir)
        except ValueError:
            return None
        if len(rel.parts) < 2:
            return None
        return self.project_dir / rel.parts[0]

    def _prune_empty_dirs(self, target_path: Path, base: Path) -> None:
        parent = target_path.parent
        while parent != base and parent.is_relative_to(base):
            if not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
            else:
                break

    def delete_file(self, tokenized_path: str) -> None:
        target_path = self._resolve_tokenized_path(tokenized_path)
        if not target_path.exists() or not target_path.is_file():
            raise NoSuchFile from FileNotFoundError(f"File does not exist: {target_path}")
        try:
            target_path.unlink()
        except (PermissionError, OSError) as ex:
            raise FileAccessError from ex

        base = self._prune_base(target_path, tokenized_path)
        if base is None:
            return
        self._prune_empty_dirs(target_path, base)

    def is_target_clanker_path(self, target_token: str) -> bool:
        try:
            target_path = self._resolve_tokenized_path(target_token)
            return target_path.resolve() == self.asset_root.resolve()
        except InvalidPathToken:
            return False

    def get_file_paths(
        self,
        basepath_token: str,
        rel_roots: list[str],
        missing_ok: bool = False
    ) -> set[str]:
        if basepath_token == PathTokens.ALIB:
            base_dir = self.asset_root
        elif basepath_token.startswith(PathTokens.PROJECTS):
            base_dir = self._resolve_tokenized_path(basepath_token)
        else:
            raise InvalidPathToken from ValueError(f"Unrecognized basepath token: {basepath_token}")

        resolved_files: set[str] = set()
        try:
            for root_str in rel_roots:
                rel_path = Path(root_str)
                full_path = base_dir / rel_path
                if not full_path.exists():
                    if missing_ok:
                        continue
                    raise NoSuchFile from FileNotFoundError(f"Path does not exist: {full_path}")

                if full_path.is_file():
                    resolved_files.add(str(rel_path))
                elif full_path.is_dir():
                    for file_path in full_path.rglob("*"):
                        if file_path.is_file():
                            resolved_files.add(str(file_path.relative_to(base_dir)))
        except (PermissionError, UnicodeDecodeError) as ex:
            raise FileAccessError from ex
        return resolved_files

    def get_dir_manifest(
        self,
        basepath_token: str,
        rel_roots: list[str] | None = None
    ) -> set[str]:
        if basepath_token == PathTokens.ALIB:
            base_dir = self.asset_root
        elif basepath_token.startswith(PathTokens.PROJECTS):
            base_dir = self._resolve_tokenized_path(basepath_token)
        else:
            raise InvalidPathToken from ValueError(f"Unrecognized basepath token: {basepath_token}")

        resolved_files: set[str] = set()
        try:
            if rel_roots is None:
                if not base_dir.exists():
                    raise NoSuchFile from FileNotFoundError(f"Path does not exist: {base_dir}")
                for sub_path in base_dir.rglob("*"):
                    if sub_path.is_file():
                        resolved_files.add(str(sub_path.relative_to(base_dir)))
            else:
                for root_str in rel_roots:
                    rel_path = Path(root_str)
                    full_path = base_dir / rel_path
                    if not full_path.exists():
                        raise NoSuchFile from FileNotFoundError(f"Path does not exist: {full_path}")

                    if full_path.is_file():
                        resolved_files.add(str(rel_path))
                    elif full_path.is_dir():
                        for sub_path in full_path.rglob("*"):
                            if sub_path.is_file():
                                resolved_files.add(str(sub_path.relative_to(base_dir)))
        except (PermissionError, UnicodeDecodeError) as ex:
            raise FileAccessError from ex
        return resolved_files

    def get_project_directories(self) -> list[str]:
        if not self.project_dir.exists():
            return []
        try:
            return [d.name for d in self.project_dir.iterdir() if d.is_dir()]
        except OSError as ex:
            raise FileAccessError from ex

    def get_project_root(self, repo_name: str) -> str:
        # Membership is the guard: the valid set is the same set get_project_directories()
        # enumerates, so it cannot drift from what the UI offers as selectable. Names come
        # from Path.name, which strips parent components, so the joined path can carry no
        # separator and cannot escape the projects root by construction.
        if repo_name not in self.get_project_directories():
            raise NoSuchFile from FileNotFoundError(f"Repository is not a project directory: {repo_name}")
        return str(self.project_dir / repo_name)