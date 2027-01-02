"""Static command checks for instruction files. Only judge names the pinned tree settles."""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from collections.abc import Iterator
from dataclasses import dataclass

from server.code.app.index import gitrepo
from server.settings import settings

# A bare name can be a package manager command rather than a script.
_BUILTINS = frozenset(
    """
    access add approve-builds audit autoclean bin cache check ci completion config constraints
    create dedupe deploy dlx doctor env exec explain fetch focus global help import info init
    install install-test licenses link list login logout ls node npm outdated owner pack patch
    patch-commit plugin policies prune publish rebuild recursive remove root run self-update
    server set setup store tag team unlink unplug up update upgrade upgrade-interactive version
    versions view whoami why workspace workspaces i rm un
""".split()
)
_MAKEFILES = ("GNUmakefile", "makefile", "Makefile")
# Common implicit Make rules can build an executable from a same-stem source.
_MAKE_SOURCES = ".o .c .cc .C .cpp .p .f .F .m .r .s .S .mod .sh".split()
_NAME = re.compile(r"[\w@][\w@.:/+%-]*")


@dataclass(frozen=True)
class Command:
    text: str
    line: int
    fenced: bool
    directory: str
    names: tuple[str, ...]
    tool: str
    shorthand: bool = False


def _relative(base: str, path: str) -> str | None:
    if not re.fullmatch(r"[\w./@ +:-]+", path) or path.startswith("/"):
        return None
    result = posixpath.normpath(posixpath.join(base, path))
    if result == ".." or result.startswith("../"):
        return None
    return "" if result == "." else result


def _command(code: str, words: list[str], line: int, fenced: bool, base: str) -> Command | None:
    if len(words) < 2 or words[0] not in ("npm", "pnpm", "yarn", "make"):
        return None
    tool, *args = words
    if any(
        arg.split("=")[0] in {"--filter", "--workspace", "--workspaces", "-w", "-F", "--if-present"}
        for arg in args
    ):
        return None
    directory_flags = {"--dir", "--prefix", "-C", "--directory"}
    for i, arg in enumerate(args):
        if arg.partition("=")[0] not in directory_flags:
            continue
        if i and tool != "make":
            return None
        _, sep, folder = args.pop(i).partition("=")
        if not sep and i < len(args):
            folder = args.pop(i)
        directory = _relative(base, folder)
        if directory is None:
            return None
        base = directory
        break
    if tool == "make":
        names = []
        for index, arg in enumerate(args):
            if index and args[index - 1] in ("-j", "--jobs") and arg.isdecimal():
                continue
            if re.fullmatch(r"-[jksnB]+\d*|--jobs(?:=\d+)?|\w+=.*", arg):
                continue
            if not _NAME.fullmatch(arg):
                return None
            names.append(arg)
        return Command(code, line, fenced, base, tuple(names), tool) if names else None
    explicit = args[:1] == ["run"]
    if explicit:
        args.pop(0)
    if not args or not _NAME.fullmatch(args[0]):
        return None
    if not explicit and (tool == "npm" or args[0] in _BUILTINS):
        return None
    return Command(code, line, fenced, base, (args[0],), tool, not explicit)


def commands(path: str, text: str) -> Iterator[Command]:
    fence = ""
    here = posixpath.dirname(path)
    directory: str | None = here
    for line, raw in enumerate(text.splitlines(), 1):
        mark = re.match(r"`{3,}|~{3,}", raw.strip())
        if mark:
            fence = "" if fence and mark[0].startswith(fence) else fence or mark[0]
            directory = here
            continue
        for code in [raw] if fence else re.findall(r"`([^`]+)`", raw):
            # Inline examples are independent. A cd in a shell block also applies
            # to later lines, even when followed by a command on the same line.
            if not fence:
                directory = here
            if "&&" not in code and not code.lstrip().removeprefix("$ ").startswith(
                ("cd ", "make ", "npm ", "yarn ", "pnpm ")
            ):
                continue
            for part in code.split("&&"):
                if directory is None:
                    break
                part = part.strip().removeprefix("$ ")
                try:
                    words = shlex.split(part, comments=True)
                except ValueError:
                    # The separator may be inside a quote or escaped.
                    if part.startswith("cd "):
                        directory = None
                    break
                if words[:1] == ["cd"]:
                    directory = _relative(directory, words[1]) if len(words) == 2 else None
                else:
                    command = _command(part, words, line, bool(fence), directory)
                    if command:
                        yield command
                if "#" in part:
                    break


def _scripts(text: str) -> tuple[set[str], bool] | None:
    try:
        package = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(package, dict) or not isinstance(package.get("scripts", {}), dict):
        return None
    # Dependencies can install binaries with names unrelated to their package names.
    binaries = any(
        package.get(k)
        for k in (
            "dependencies",
            "devDependencies",
            "optionalDependencies",
            "peerDependencies",
            "workspaces",
            "bin",
        )
    )
    return set(package.get("scripts", {})), binaries


class CommandChecks:
    """Share manifest and Makefile reads across all instruction files at one head."""

    def __init__(self, git_dir: str, head: str, tree: set[str], links: set[str]) -> None:
        self.git_dir = git_dir
        self.head = head
        self.tree = tree
        self.directories: set[str] | None = None
        self.links = links
        self.packages: dict[str, tuple[set[str], bool] | None] = {}
        self.rules: dict[str, set[str] | None] = {}

    def _is_directory(self, directory: str) -> bool:
        if self.directories is None:
            self.directories = set()
            for path in self.tree:
                parent = posixpath.dirname(path)
                while parent and parent not in self.directories:
                    self.directories.add(parent)
                    parent = posixpath.dirname(parent)
        return directory in self.directories

    def _nearest(self, cmd: Command) -> str | None:
        directory = cmd.directory
        while True:
            for name in _MAKEFILES if cmd.tool == "make" else ("package.json",):
                path = posixpath.join(directory, name)
                if path in self.tree:
                    return path
            if not directory:
                return None
            # Never fall back to the root for a missing or linked working directory.
            if not self._is_directory(directory):
                return None
            directory = posixpath.dirname(directory)

    async def _read(self, path: str) -> str | None:
        if path not in self.tree or path in self.links:
            return None
        try:
            raw = await gitrepo.show_file(
                self.git_dir, self.head, path, max_bytes=settings.code_ingest_max_file_bytes
            )
            return raw.decode("utf-8-sig") if raw is not None else None
        except (gitrepo.BlobTooLarge, UnicodeDecodeError):
            return None

    async def _targets(self, path: str) -> set[str] | None:
        # Make interprets included names relative to its working directory.
        base = posixpath.dirname(path)
        pending = {path}
        seen: set[str] = set()
        targets: set[str] = set()
        while pending:
            # Bound a fan-out of includes even when each individual file fits the cap.
            source = pending.pop()
            seen.add(source)
            text = await self._read(source)
            if text is None:
                return None
            for line in text.replace("\\\n", " ").splitlines():
                if "$(eval" in line or "${eval" in line:
                    return None
                if line.startswith("\t"):
                    continue
                line = line.partition("#")[0].strip()
                if not line:
                    continue
                if line.split()[0] in ("include", "-include", "sinclude"):
                    for name in line.split()[1:]:
                        include = _relative(base, name)
                        if not include:
                            return None
                        if include not in seen:
                            pending.add(include)
                        if len(pending) + len(seen) > 128:
                            return None
                    continue
                lhs, colon, rhs = line.partition(":")
                if "=" in lhs or rhs.startswith("="):
                    continue
                if not colon or "$" in lhs:
                    return None
                if lhs.strip() == ".DEFAULT":
                    return None  # A fallback recipe may accept any missing name.
                targets.update(name.removeprefix("./") for name in lhs.split())
                if lhs.strip() == ".PHONY":
                    targets.update(name.removeprefix("./") for name in rhs.split())
        return targets

    def _has_parent_package(self, path: str) -> bool:
        directory = posixpath.dirname(path)
        while directory:
            directory = posixpath.dirname(directory)
            if posixpath.join(directory, "package.json") in self.tree:
                return True
        return False

    async def missing(self, cmd: Command) -> bool | None:
        """None means the command could not be checked."""
        path = self._nearest(cmd)
        if not path:
            return None
        if cmd.tool != "make":
            if path not in self.packages:
                text = await self._read(path)
                self.packages[path] = _scripts(text) if text else None
            package = self.packages[path]
            if package is None:
                return None
            scripts, binaries = package
            name = cmd.names[0]
            if name in scripts:
                return False
            # npm supplies these scripts even when the manifest omits them.
            if cmd.tool == "npm" and (
                name in {"env", "restart"}
                or (
                    name == "start"
                    and posixpath.join(posixpath.dirname(path), "server.js") in self.tree
                )
            ):
                return False
            if cmd.shorthand and (binaries or self._has_parent_package(path)):
                return None
            return True
        if path not in self.rules:
            self.rules[path] = await self._targets(path)
        targets = self.rules[path]
        if targets is None:
            return None
        result: bool | None = False
        for name in cmd.names:
            missing = self._missing_goal(name.removeprefix("./"), targets, cmd.directory, path)
            if missing:
                return True
            if missing is None:
                result = None
        return result

    def _missing_goal(
        self, name: str, targets: set[str], directory: str, makefile: str
    ) -> bool | None:
        if name in targets or any(_matches(p, name) for p in targets if "%" in p):
            return False
        # A nested command can name a local file even if the nearest Makefile
        # is in a parent directory. An implicit source is weaker evidence.
        implicit = False
        for base in (directory, posixpath.dirname(makefile)):
            target = _relative(base, name)
            if target is None:
                return None
            if not target or target in self.tree or self._is_directory(target):
                return False
            if any(target.removesuffix(".o") + ext in self.tree for ext in _MAKE_SOURCES):
                implicit = True
        return None if implicit else True


def _matches(pattern: str, name: str) -> bool:
    before, _, after = pattern.partition("%")
    if "/" not in pattern:
        name = posixpath.basename(name)
    return name.startswith(before) and name.endswith(after) and len(name) > len(before) + len(after)
