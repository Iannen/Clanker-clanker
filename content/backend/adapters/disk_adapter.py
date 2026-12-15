import os
from pathlib import Path
from backend.core.engine_deps import DiskPort, NoSuchFile, FileAccessError, InvalidPathToken
from backend.core import PathTokens

class LinuxDiskAdapter(DiskPort):
    def __init__(self) -> None:
        self.clanker_path = Path(os.path.realpath(__file__)).parent.parent.parent.parent
        self.pud_path = Path.cwd()
        self.project_dir = Path(os.path.realpath(__file__)).parent.parent.parent.parent.parent

    def _resolve_tokenized_path(self, tokenized_path: str) -> Path:
        str_path = str(tokenized_path)
        if str_path.startswith(PathTokens.PUD):
            rel_path = str_path[len(PathTokens.PUD):].lstrip("/")
            return self.pud_path / rel_path
        elif str_path.startswith(PathTokens.SHARED):
            rel_path = str_path[len(PathTokens.SHARED):].lstrip("/")
            return self.clanker_path / rel_path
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

    def delete_file(self, tokenized_path: str) -> None:
        target_path = self._resolve_tokenized_path(tokenized_path)
        if not target_path.exists() or not target_path.is_file():
            raise NoSuchFile from FileNotFoundError(f"File does not exist: {target_path}")
        try:
            target_path.unlink()
        except (PermissionError, OSError) as ex:
            raise FileAccessError from ex

        base = self.pud_path if target_path.is_relative_to(self.pud_path) else self.clanker_path
        parent = target_path.parent
        while parent != base and parent.is_relative_to(base):
            if not any(parent.iterdir()):
                parent.rmdir()
                parent = parent.parent
            else:
                break

    def is_cwd_script_dir(self) -> bool:
        return self.pud_path.resolve() == self.clanker_path.resolve()

    def get_file_paths(
        self,
        basepath_token: str,
        rel_roots: list[str],
        missing_ok: bool = False
    ) -> set[str]:
        if basepath_token == PathTokens.PUD:
            base_dir = self.pud_path
        elif basepath_token == PathTokens.SHARED:
            base_dir = self.clanker_path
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
        if basepath_token == PathTokens.PUD:
            base_dir = self.pud_path
        elif basepath_token == PathTokens.SHARED:
            base_dir = self.clanker_path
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