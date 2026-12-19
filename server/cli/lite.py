"""`loom lite`: Loom Lite, the server on embedded chDB for one user on this machine
(docs/architecture/loom-lite.md).

This process supervises two children: the server (`loom serve` on loopback with
`LOOM_STORAGE=chdb`) and, unless the settings name an extractor, the reference
extractor (`python -m loom_extractor`) on a free loopback port with a token made for
this start, restarted if it exits. It holds `LOCK_FILE` for its life, so one start at
a time runs on a data directory. Before it takes the lock, it writes the local-LLM
preset (`server.cli.local_llm_preset`) into the directory's `SETTINGS_FILE` when
`--local-llm ollama` asks; on the first start of a new directory with no LLM chosen,
when `LOOM_LOCAL_MODELS=ollama` asks or, on a terminal that finds Ollama answering, the
person says yes. Before the server starts, the data directory gets its secret
(`SECRET_FILE`) and the local embedding model is fetched once. While the server serves,
`RUNNING_FILE` names it, so a second `loom lite` or `loom.lite.start()` on the same
directory finds it.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import tempfile
import time
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from server.cli import local_llm_preset
from server.cli._client import server_shown
from server.cli._paths import write_private
from server.cli.up import _http_get_json, print_connect
from server.core.document_formats import serves_documents
from server.core.file_lock import lock_exclusive

# Under the data directory: the root secret the server signs with and seals the keys
# saved in the dashboard with (kept with the data it decrypts); the running server's
# {"pid" (this supervisor), "server_pid", "port", "url"}; and the lock a supervisor
# holds while it runs.
SECRET_FILE = "loom.key"
RUNNING_FILE = "lite.json"
LOCK_FILE = "lite.lock"
# The data directory's settings, read in place of a `.env` in the start directory.
SETTINGS_FILE = "loom.env"
LAUNCH_AGENT_LABEL = "com.clickhouse.loom-lite"
_WINDOWS = sys.platform == "win32"
_TERMINATION: tuple[signal.Signals, ...] = (signal.SIGTERM,)
if sys.platform != "win32":
    _TERMINATION += (signal.SIGHUP,)
_SECRET_MIN_BYTES = 32  # server.auth.keyring.MIN_HMAC_BYTES
_HEALTH_POLL_S = 0.25  # not a setting: a poll interval of this command
_PROGRESS_S = 10.0  # not a setting: how often this command says what it waits for
# The stop bound of Lite's children, above the server's stop at Lite's ready delay of 0.
_STOP_S = 30.0  # not a setting: this command's grace for the processes it started
_RESTART_MAX_S = 60.0  # not a setting: the ceiling of this command's restart pause
_EXTRACTOR_REFUSED = 78  # loom_extractor.__main__.EXIT_REFUSED_TO_START
# How long a start waits for another start on the same directory to serve it.
_OTHER_START_S = 600.0  # not a setting: a wait of one command-line run, not of serving


def _running(url: str) -> dict[str, Any] | None:
    """The health body of a Loom answering at `url`, or None."""
    _, body = _http_get_json(f"{url}/v1/health", timeout=2.0)
    return body if body is not None and "status" in body else None


def _readiness(url: str) -> tuple[bool, list[str]]:
    """Whether the server at `url` serves (`/v1/health/ready` answers 200, the
    criterion a load balancer reads), and the required checks it still fails."""
    status, body = _http_get_json(f"{url}/v1/health/ready", timeout=2.0)
    failing = (body or {}).get("failing")
    return status == 200, [str(f) for f in failing] if isinstance(failing, list) else []


def _is_process(body: dict[str, Any], pid: int) -> bool:
    """Whether a health body came from process `pid` (`instance` is hostname:pid)."""
    return str(body.get("instance", "")).rpartition(":")[2] == str(pid)


def secret(data: Path) -> str:
    """This data directory's root secret, made on its first start. It is published
    whole (written and synced, then linked into place), so a crash leaves no partial
    key, and a key that is there is never replaced: the keys saved in the dashboard
    are sealed with it."""
    path = data / SECRET_FILE
    if not path.exists():
        fd, tmp = tempfile.mkstemp(dir=data, prefix=f".{SECRET_FILE}.")  # 0600
        try:
            with os.fdopen(fd, "w") as f:
                f.write(secrets.token_hex(32))
                f.flush()
                os.fsync(f.fileno())
            try:
                os.link(tmp, path)
            except FileExistsError:
                pass  # another start made it first: its key is the one
        finally:
            os.unlink(tmp)
    value = path.read_text().strip()
    if len(value.encode()) < _SECRET_MIN_BYTES:
        raise SystemExit(
            f"✗ {path} is empty or damaged: restore it from your backup, as the keys saved "
            "in the dashboard need it; delete it only if this directory holds no data yet"
        )
    return value


def _check_private(data: Path) -> None:
    """Windows mode bits say nothing about who may read the store or its signing key."""
    if sys.platform != "win32":
        return
    import win32api
    import win32con
    import win32security as security

    token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
    user, _ = security.GetTokenInformation(token, security.TokenUser)
    trusted = (
        user,
        security.CreateWellKnownSid(security.WinLocalSystemSid),
        security.ConvertStringSidToSid("S-1-3-4"),  # OWNER RIGHTS in mkdir(0700)
        security.CreateWellKnownSid(security.WinBuiltinAdministratorsSid),
    )
    info = security.GetNamedSecurityInfo(
        str(data),
        security.SE_FILE_OBJECT,
        security.DACL_SECURITY_INFORMATION | security.OWNER_SECURITY_INFORMATION,
    )
    acl = info.GetSecurityDescriptorDacl()
    if acl is not None and info.GetSecurityDescriptorOwner() in trusted:
        for index in range(acl.GetAceCount()):
            ace = acl.GetAce(index)
            if ace[0][0] == security.ACCESS_DENIED_ACE_TYPE:
                continue
            if ace[0][0] != security.ACCESS_ALLOWED_ACE_TYPE or ace[-1] not in trusted:
                break
        else:
            return
    raise SystemExit(f"Use a private Loom Lite directory. Check who can access {data}.")


def _lock(data: Path, name: str = LOCK_FILE) -> int | None:
    """An open descriptor holding this directory's lock, or None while another
    `loom lite` holds it. Not inherited by the children (PEP 446)."""
    _check_private(data)
    fd = os.open(data / name, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        lock_exclusive(fd)
    except BlockingIOError:
        os.close(fd)
        return None
    except OSError:
        os.close(fd)
        raise
    return fd


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _local_alias(settings: Any) -> str | None:
    """The local model alias the server will embed with, or None for a hosted one."""
    from server.settings.catalog import DEFAULT_LOCAL_EMBEDDING_MODEL

    name = settings.embedding_model
    if name == "local" or name.startswith("local:"):
        return name.partition(":")[2].strip() or DEFAULT_LOCAL_EMBEDDING_MODEL
    return DEFAULT_LOCAL_EMBEDDING_MODEL if settings.embedding_provider == "local" else None


def _fetch_model(settings: Any, env: dict[str, str], service_stop: Path | None = None) -> bool:
    """Fetch the local model before the server starts, so the first write does not wait
    on it; False when the fetch failed. A model already on disk is not fetched again."""
    from server.embedding.local_models import PINNED

    alias = _local_alias(settings)
    if alias is None or alias not in PINNED:
        return True  # hosted, or an alias the server itself refuses with its own message
    where = Path(settings.local_embedding_model_dir).expanduser() / alias / PINNED[alias].revision
    if all((where / name).exists() for name in PINNED[alias].files):
        return True
    print(f"Fetching the local embedding model {alias} into {where} (once)…", flush=True)
    if service_stop is not None:
        # Reap the downloader before removing its own unfinished files. Keep
        # them on the model's volume so a verified file can land atomically.
        where.mkdir(parents=True, exist_ok=True)
        with (
            tempfile.TemporaryDirectory(dir=where) as staging,
            _child(
                "server.embedding.local_models",
                [staging, "fetch", alias],
                env,
                stdout=subprocess.DEVNULL,
                stderr=sys.stderr,
            ) as proc,
        ):
            while proc.poll() is None:
                if service_stop.is_file():
                    _stop([proc])
                    raise KeyboardInterrupt
                time.sleep(_HEALTH_POLL_S)
            return proc.returncode == 0
    fetch = [sys.executable, "-m", "server.embedding.local_models", "fetch", alias]
    return subprocess.run(fetch, env=env, stdout=subprocess.DEVNULL, check=False).returncode == 0


def _child(
    module: str, args: list[str], env: dict[str, str], **kwargs: Any
) -> subprocess.Popen[bytes]:
    """Isolate children from the terminal. Windows uses a pipe to request a clean stop."""
    command = [sys.executable, "-m"]
    if _WINDOWS:
        command.append("server.cli._lite_child")
        if Path(sys.executable).stem.lower() == "pythonw":
            # The login service has a log file but no inherited console handles.
            kwargs.setdefault("stdout", sys.stdout)
            kwargs.setdefault("stderr", sys.stderr)
        kwargs["stdin"] = subprocess.PIPE
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        env["PYTHONIOENCODING"] = "utf-8"
    else:
        # launchd reaps the job's process group if the supervisor dies before _stop.
        kwargs["start_new_session"] = not (
            sys.platform == "darwin" and os.environ.get("XPC_SERVICE_NAME") == LAUNCH_AGENT_LABEL
        )
    return subprocess.Popen([*command, module, *args], env=env, **kwargs)


class _Extractor:
    """The reference extractor on loopback, from an environment that holds its own
    settings and token alone: a parser it runs can read its environment
    (`loom_extractor.child.sandbox`). Its children may not read the data directory
    (`LOOM_EXTRACTOR_PRIVATE_DIR`)."""

    def __init__(self, log: Path, env_file: str | None = None) -> None:
        self.env_file = env_file
        self.port = _free_port()
        self.token = secrets.token_hex(32)
        self.url = f"http://127.0.0.1:{self.port}"
        self.log = log
        self.proc: subprocess.Popen[bytes] | None = None
        self.restarts = 0
        self.next_start = 0.0
        self.refused = False

    def start(self) -> None:
        from dotenv import dotenv_values

        # Its own settings from Lite's settings file, the shell's over them.
        read = dotenv_values(self.env_file) if self.env_file else {}
        env = {k: v for k, v in read.items() if k.startswith("LOOM_EXTRACTOR_") and v is not None}
        env |= {k: v for k, v in os.environ.items() if k.startswith("LOOM_EXTRACTOR_")}
        env |= {
            "PATH": os.defpath,
            "LOOM_EXTRACTOR_HOST": "127.0.0.1",
            "LOOM_EXTRACTOR_PORT": str(self.port),
            "LOOM_EXTRACTOR_TOKEN": self.token,
            "LOOM_EXTRACTOR_PRIVATE_DIR": str(self.log.parent),
        }
        if _WINDOWS:
            # Python locates packages installed with pip --user under APPDATA.
            env.update(
                {
                    k: os.environ[k]
                    for k in ("SYSTEMROOT", "APPDATA", "LOCALAPPDATA", "USERPROFILE", "TEMP", "TMP")
                    if k in os.environ
                }
            )
        with self.log.open("ab") as out:
            self.proc = _child(
                "loom_extractor",
                [],
                env,
                cwd=Path(sys.executable).anchor,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=out,
            )

    def keep_up(self) -> None:
        """Start it again once it has exited, waiting longer after each exit; one that
        refused to start (its privileges, the kernel, its settings) would refuse again,
        so it is said once and left stopped."""
        if self.proc is None or self.proc.poll() is None or self.refused:
            return
        if self.proc.returncode == _EXTRACTOR_REFUSED:
            self.refused = True
            print(
                f"! the extractor cannot run here, {self.log} says why: documents are stored "
                "but not extracted",
                flush=True,
            )
            return
        now = time.monotonic()
        if not self.next_start:
            self.restarts += 1
            self.next_start = now + min(_RESTART_MAX_S, 2.0**self.restarts)
            print(f"! the extractor exited ({self.proc.returncode}); see {self.log}", flush=True)
        elif now >= self.next_start:
            self.next_start = 0.0
            self.start()


def _stop(procs: list[subprocess.Popen[bytes] | None]) -> None:
    """Ask each child to stop (pipe EOF on Windows, SIGTERM elsewhere), then kill after
    `_STOP_S`, one deadline for all. A signal that comes meanwhile (a second Ctrl-C,
    a service manager's repeat) kills them at once rather than interrupting this, so
    no child is left running; its handlers go in before anything else here."""
    children = [p for p in procs if p is not None]

    def escalate(signum: int, frame: object) -> None:
        for p in children:
            if p.poll() is None:
                p.kill()

    for signum in (signal.SIGINT, *_TERMINATION):
        signal.signal(signum, escalate)
    live = [p for p in children if p.poll() is None]
    if live:
        print("\nStopping Loom Lite…", flush=True)
    for p in live:
        if _WINDOWS and p.stdin is not None:
            p.stdin.close()
        else:
            p.terminate()
    deadline = time.monotonic() + _STOP_S
    for p in live:
        try:
            p.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


def _interrupted(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


def _settings(args: argparse.Namespace) -> Any:
    """Lite's settings, or None once a refused one is reported."""
    from pydantic import ValidationError

    from server.settings import Settings

    data = _data(args)
    try:
        return Settings(_env_file=_env_file(data), storage="chdb", chdb_path=str(data))
    except ValidationError as e:
        print(f"✗ {e.errors()[0]['msg']}", file=sys.stderr)
        return None


def _data(args: argparse.Namespace) -> Path:
    """The data directory: `--path`, else LOOM_CHDB_PATH, else the default. Not read from
    a settings file, which lives in it."""
    from server.settings import Settings

    default = Settings.model_fields["chdb_path"].default
    return Path(args.path or os.environ.get("LOOM_CHDB_PATH") or default).expanduser().resolve()


def _env_file(data: Path) -> str | None:
    """The dotenv file Lite reads: LOOM_ENV_FILE when set (empty reads none), else the
    data directory's own, wherever Lite is started."""
    named = os.environ.get("LOOM_ENV_FILE")
    return (named or None) if named is not None else str(data / SETTINGS_FILE)


def _running_file(data: Path) -> dict[str, Any] | None:
    try:
        known = json.loads((data / RUNNING_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(known, dict) or not isinstance(known.get("server_pid"), int):
        return None
    return known


def _already_running(data: Path) -> str | None:
    """The URL of the Loom Lite serving `data`: the server `RUNNING_FILE` names,
    when the process answering at its URL is that server."""
    if (known := _running_file(data)) is None:
        return None
    url = str(known.get("url", ""))
    body = _running(url) if url else None
    return url if body is not None and _is_process(body, known["server_pid"]) else None


def _held_by_another_start(
    data: Path, service_stop: Path | None = None
) -> tuple[int | None, str | None]:
    """This directory's lock, or, while another `loom lite` holds it, the URL it
    serves once it does (None when it has not within `_OTHER_START_S`)."""
    if (fd := _lock(data)) is not None:
        return fd, None
    if known := _already_running(data):
        return None, known
    print(f"Loom Lite is starting on {data} in another process; waiting for it…", flush=True)
    deadline = time.monotonic() + _OTHER_START_S
    while time.monotonic() < deadline:
        if service_stop and service_stop.is_file():
            raise KeyboardInterrupt
        if known := _already_running(data):
            return None, known
        if (fd := _lock(data)) is not None:  # that start ended without serving
            return fd, None
        time.sleep(_HEALTH_POLL_S)
    return None, None


def _server_env(settings: Any, data: Path, port: int) -> dict[str, str]:
    env = {**os.environ, "LOOM_STORAGE": "chdb", "LOOM_CHDB_PATH": str(data)}
    if _WINDOWS:
        # The server and the restore commands must read identical UTF-8 migration bytes.
        env.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    env.setdefault("LOOM_ENV_FILE", str(data / SETTINGS_FILE))
    env.setdefault("LOOM_INSTANCE_LABEL", f"lite:{port}")
    if settings.jwt_secret_is_dev_default():
        env["LOOM_JWT_SECRET"] = secret(data)
    return env


def restore_cleanup(args: argparse.Namespace) -> int:
    """`loom lite --restore-cleanup`: on a stopped Lite's data directory, apply this
    release's migrations, then `loom restore-cleanup` (with `--apply` when given), each a
    child under the settings and key the server would get. The cleanup runs on the
    schema it was written for, so a dry run migrates the copy too, as its next start
    would. Nothing is served."""
    settings = _settings(args)
    if settings is None:
        return 2
    data = Path(settings.chdb_path).expanduser().resolve()
    # Every Lite start leaves metadata/; a directory without it would get a new, empty
    # store that the cleanup finds nothing in.
    if not (data / "metadata").is_dir():
        print(f"✗ {data} is not a Loom Lite data directory", file=sys.stderr)
        return 2
    lock = _lock(data)
    try:
        if lock is None or _already_running(data):
            print(f"✗ another loom lite holds {data}: stop it first", file=sys.stderr)
            return 1
        if settings.jwt_secret_is_dev_default() and not (data / SECRET_FILE).exists():
            # A new key would open none of the credentials the cleanup revokes.
            print(
                f"✗ {data} has no {SECRET_FILE}: restore it with the directory, or set the "
                "LOOM_JWT_SECRET it was written with",
                file=sys.stderr,
            )
            return 2
        env = _server_env(settings, data, args.port)
        cleanup = ["restore-cleanup", "--apply" if args.apply else "--dry-run"]
        for step in (["migrate"], cleanup):
            done = subprocess.run([sys.executable, "-m", "server.cli", *step], env=env, check=False)
            if done.returncode:
                return done.returncode
        return 0
    finally:
        if lock is not None:
            os.close(lock)


def _bundled_extractor(settings: Any, data: Path, env: dict[str, str]) -> _Extractor | None:
    """The reference extractor, named in the server's `env` with its token, unless the
    settings name a document extractor of their own or none is installed. A
    transcriber's route alone keeps it: audio and video never go to it."""
    routes = settings.document_extractor_routes()
    if settings.document_extractor_url or any(map(serves_documents, routes)):
        return None
    if find_spec("loom_extractor") is None:
        print("! no extractor is installed: documents are stored but not extracted", flush=True)
        return None
    extractor = _Extractor(data / "extractor.log", _env_file(data))
    env["LOOM_DOCUMENT_EXTRACTOR_URL"] = extractor.url
    # Its token by its URL: the shared token stays the operator's, which a transcriber's
    # route reads, and this start's token goes to no other service.
    tokens = settings.document_extractor_token_map() | {extractor.url: extractor.token}
    env["LOOM_DOCUMENT_EXTRACTOR_TOKENS_JSON"] = json.dumps(tokens)
    return extractor


def _prepare_data(data: Path) -> None:
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not _WINDOWS:
        os.chmod(data, 0o700)  # an existing directory too: it holds the data and its key


def _on_terminal() -> bool:
    """Whether a person at a terminal can answer: stdin and stdout are each a terminal,
    and on POSIX this process is in its foreground group, since a read from a background
    job (`clickhouse-loom-lite &`) stops it until `fg`. pythonw, which the Windows login
    service runs, starts with neither stream."""
    if not all(stream is not None and stream.isatty() for stream in (sys.stdin, sys.stdout)):
        return False
    if _WINDOWS:
        return True
    try:
        return os.tcgetpgrp(sys.stdin.fileno()) == os.getpgrp()
    except OSError:  # no controlling terminal: nobody to answer
        return False


def _llm_chosen(settings: Any, env_file: str | None) -> bool:
    """Whether Lite's settings choose an LLM: a provider or a model, or a provider's key
    in the environment or in `env_file`, the settings file whose keys the server reads
    and this process does not."""
    from dotenv import dotenv_values

    from server.core.llm_provider import DEFAULT_MODEL_BY_PROVIDER, KEY_ENV_BY_PROVIDER

    if settings.llm_provider_source() != "nothing set":
        return True
    # With nothing else set, an empty LOOM_LLM_MODEL loads as the fake provider's model,
    # so any other model is one the settings name.
    if settings.llm_model != DEFAULT_MODEL_BY_PROVIDER["fake"]:
        return True
    read = dotenv_values(env_file) if env_file and Path(env_file).is_file() else {}
    return any(read.get(key) for key in KEY_ENV_BY_PROVIDER.values())


def _environ(key: str) -> tuple[str, str] | None:
    """`key`'s spelling and value in Lite's environment, found as the server's settings
    find it: in any letter case, the last spelling winning. None when unset."""
    found = None
    for name, value in os.environ.items():
        if name.upper() == key:
            found = (name, value)
    return found


def _llm_shadowing() -> list[str]:
    """The spellings of LOOM_LLM_PROVIDER and LOOM_LLM_MODEL that Lite's environment, which
    wins over every settings file, sets to a value the server resolves to another LLM, so
    the preset would not choose the server's LLM. A value counts as the server resolves
    it: an empty provider is another LLM, while an empty model or `Local` is the preset's
    own. Empty when neither is set so."""
    from server.core.llm_provider import resolve_llm_provider

    values = local_llm_preset.preset(local_llm_preset.LITE_BASE_URL)

    def runs(over: dict[str, str]) -> tuple[str, str]:
        pair = {**values, **over}
        resolved = resolve_llm_provider(pair["LOOM_LLM_PROVIDER"], pair["LOOM_LLM_MODEL"])
        return resolved.provider, resolved.model

    return [
        found[0]
        for key in ("LOOM_LLM_PROVIDER", "LOOM_LLM_MODEL")
        if (found := _environ(key)) and runs({key: found[1]}) != runs({})
    ]


def _shadowed(names: list[str]) -> tuple[str, str]:
    """Why the preset would not choose the server's LLM, said of `names` (`_llm_shadowing`),
    and the pronoun of what to unset."""
    one = len(names) == 1
    why = (
        f"{' and '.join(names)} in Lite's environment {'wins' if one else 'win'} over every "
        "settings file, so the local-LLM preset would not choose the LLM"
    )
    return why, "it" if one else "them"


def _llm_kept(settings: Any, env_file: str | None, data: Path) -> str | None:
    """Why LOOM_LOCAL_MODELS=ollama and the question leave Lite's LLM as it is, said with
    the fix; None while they may write it. A directory Lite has served (every start
    leaves metadata/) can hold an LLM saved in Models & keys, which its store keeps and a
    start does not read."""
    if names := _llm_shadowing():
        why, them = _shadowed(names)  # the option refuses until it is unset
        return f"{why} (unset {them}, then start with the `--local-llm ollama` option)"
    if _llm_chosen(settings, env_file):
        return (
            f"the environment or {SETTINGS_FILE} chooses an LLM (the `--local-llm ollama` "
            "option writes the local-LLM preset over it)"
        )
    if (data / "metadata").is_dir():
        return (
            "Lite has served this directory, which can hold an LLM saved in Models & keys "
            "(the `--local-llm ollama` option writes the local-LLM preset)"
        )
    return None


def _offered_local_llm() -> bool:
    """Whether the person takes the local-LLM preset, asked only on a terminal while
    Ollama answers. Enter or an answer starting with y takes it, the blanks around it
    dropped as install.sh's `read` drops them; end of input declines."""
    if not _on_terminal() or not local_llm_preset.ollama_answers():
        return False
    try:
        answer = input(local_llm_preset.OFFER.format(model=local_llm_preset.model()))
    except EOFError:
        print()
        return False
    return answer.strip()[:1] in ("", "y", "Y")


def _write_local_llm(data: Path, target: Path) -> bool | None:
    """Set the preset's lines in `target` and keep every other line as it is, a symlink
    followed rather than replaced. Whether the file changed; None once a failure is
    said."""
    path = target.resolve()
    # The file can hold keys, and on Windows a rewrite takes the access list of the
    # directory it is written in, which a symlink can put outside the data directory.
    for directory in dict.fromkeys((data, path.parent)):
        _check_private(directory)
    values = local_llm_preset.preset(local_llm_preset.LITE_BASE_URL)
    try:
        with path.open(encoding="utf-8", newline="") as f:
            old = f.read()
    except FileNotFoundError:
        old = ""
    except (OSError, ValueError) as e:
        print(f"✗ cannot read {path}: {e}", file=sys.stderr)
        return None
    text, changed = local_llm_preset.updated(old, values)
    for key, value in values.items():
        if (found := _environ(key)) and found[1] != value:
            print(f"! {found[0]} in Lite's environment wins over {SETTINGS_FILE}")
    if text == old:
        return False
    try:
        write_private(path, text, newline="")
    except OSError as e:
        print(f"✗ cannot write {path}: {e}", file=sys.stderr)
        return None
    model = local_llm_preset.model()
    print(local_llm_preset.CHOSEN.format(model=model))
    # Key names alone: an old base URL can carry a credential.
    print(f"  Written to {path}" + (f", replacing {', '.join(changed)}" if changed else ""))
    print(local_llm_preset.JOBS_OFF)
    if (data / "metadata").is_dir():
        print(local_llm_preset.SAVED_WINS.format(file=SETTINGS_FILE))
    if model not in (local_llm_preset.served_models(local_llm_preset.LITE_BASE_URL) or ()):
        print(local_llm_preset.PULL.format(model=model))
    print(local_llm_preset.CONTEXT)
    return True


def _local_llm(args: argparse.Namespace, settings: Any, data: Path) -> bool | None:
    """Write the local-LLM preset into the directory's settings file: on `--local-llm
    ollama`, over any LLM the file or a provider key chooses, refused while Lite's
    environment chooses another; on LOOM_LOCAL_MODELS=ollama (which the SDK's
    `local_llm` sets at each start it makes) or the person's yes, only on the first
    start of a new directory with no LLM chosen, so a repeated start keeps the file's
    edits and the model it names. `off` never asks. Whether the file changed; None once
    a refusal is said."""
    flag = args.local_llm
    choice = flag or os.environ.get("LOOM_LOCAL_MODELS") or ""
    if choice not in ("", *local_llm_preset.CHOICES):
        print(f"✗ LOOM_LOCAL_MODELS takes ollama or off: {choice}", file=sys.stderr)
        return None
    if choice == "off":
        return False
    # Before LOOM_ENV_FILE's refusal: the environment wins over every settings file, so
    # the fix that refusal gives, the preset's lines in another file, would lose to it too.
    if flag and (names := _llm_shadowing()):
        why, them = _shadowed(names)
        print(f"✗ {why}: unset {them}, then start again", file=sys.stderr)
        return None
    target = data / SETTINGS_FILE
    named = _env_file(data)
    # Said when Lite's settings come from another file, or from no file.
    elsewhere = ""
    if named is None or Path(named).expanduser().resolve() != target.resolve():
        where = f"LOOM_ENV_FILE names {named}" if named else "LOOM_ENV_FILE is empty"
        elsewhere = f"{where}, and Lite writes the local-LLM preset only into {target}"
    if not flag and (kept := _llm_kept(settings, named, data)):
        # Quiet once a local LLM is chosen, as after the preset's own write.
        if choice and settings.llm_provider != "local":
            print(f"! LOOM_LOCAL_MODELS=ollama writes nothing: {elsewhere or kept}")
        return False
    if elsewhere:
        if not choice:
            return False  # its settings come from a file this command does not edit
        there = "in the file it names" if named else "in Lite's environment"
        # The option refuses here whatever that place holds; a start without it reads them.
        if flag:
            there += " and start without the `--local-llm` option"
        lines = local_llm_preset.preset(local_llm_preset.LITE_BASE_URL).items()
        print(
            f"✗ {elsewhere}: unset LOOM_ENV_FILE, or set these lines {there}:\n"
            + "\n".join(f"  {k}={v}" for k, v in lines),
            file=sys.stderr,
        )
        return None
    if not choice and not _offered_local_llm():
        return False
    return _write_local_llm(data, target)


def _restart_hint(changed: bool) -> None:
    """A Lite that already holds the directory read its settings file when it started.
    The hint names the subcommand alone: Lite starts as `loom lite`, `clickhouse-loom-lite`
    or `npx @clickhouse/loom-lite`, which runs a `clickhouse-loom-lite` off PATH, so no
    command name this process sees is sure to run."""
    if changed:
        print(
            f"{SETTINGS_FILE} changed: restart that Lite to read it (the `service restart` "
            "subcommand restarts the user service)"
        )


def _configure_output() -> None:
    if _WINDOWS:
        # Piped output from an SDK launch can have a legacy Windows encoding.
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def run(args: argparse.Namespace) -> int:
    _configure_output()
    settings = _settings(args)
    if settings is None:
        return 2
    url = f"http://127.0.0.1:{args.port}"
    data = Path(settings.chdb_path).expanduser().resolve()
    _prepare_data(data)
    service_stop = getattr(args, "service_stop", None)
    try:
        # Before the lock, so a Lite that holds the directory gets the preset too.
        changed = _local_llm(args, settings, data)
        if changed is None:
            return 2
        if changed and (settings := _settings(args)) is None:
            return 2
        lock, known = _held_by_another_start(data, service_stop)
    except KeyboardInterrupt:  # Ctrl-C at the question, or while another start held it
        return 130
    if lock is None:
        if known:
            print(f"Loom Lite on {data} is already running at {known}")
            _restart_hint(changed)
            return 0
        print(f"✗ another loom lite holds {data} and does not serve it", file=sys.stderr)
        _restart_hint(changed)
        return 1
    previous = {s: signal.getsignal(s) for s in (signal.SIGINT, *_TERMINATION)}
    try:
        # Its supervisor is gone, but the server it started may still serve.
        if known := _already_running(data):
            print(f"Loom Lite on {data} is already running at {known}")
            _restart_hint(changed)
            return 0
        if _running(url) is not None:
            print(
                f"✗ port {args.port} is held by another Loom, not Loom Lite on {data}: pass --port",
                file=sys.stderr,
            )
            return 1
        if _WINDOWS:
            (data / "lite.stop").unlink(missing_ok=True)
        env = _server_env(settings, data, args.port)
        _check_stop(data, service_stop)
        if not _fetch_model(settings, env, service_stop):
            print(
                "✗ could not fetch the local embedding model; see the error above", file=sys.stderr
            )
            return 1
        extractor = _bundled_extractor(settings, data, env)
        _check_stop(data, service_stop)
        for signum in _TERMINATION:
            signal.signal(signum, _interrupted)
        try:
            return _supervise(args, settings, data, env, extractor)
        except KeyboardInterrupt:
            return 0
    except KeyboardInterrupt:  # Ctrl-C before a child started (the model fetch, say)
        return 130
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)
        os.close(lock)


def _server_pid(server: subprocess.Popen[bytes], data: Path) -> int:
    # A Windows virtual environment may put a launcher between Popen and Python.
    if _WINDOWS:
        try:
            return int((data / "lite.pid").read_text())
        except (OSError, ValueError):
            return -1
    return server.pid


def _check_stop(data: Path, service_stop: Path | None = None) -> None:
    if _WINDOWS and ((data / "lite.stop").is_file() or (service_stop and service_stop.is_file())):
        raise KeyboardInterrupt  # Same shutdown path as a foreground Ctrl-C.


def _wait_until_serving(
    server: subprocess.Popen[bytes], url: str, data: Path, service_stop: Path | None = None
) -> dict[str, Any] | None:
    """The health body of `server` once it serves at `url`, or None when it exits
    first. Every `_PROGRESS_S` it says which required checks still fail."""
    started = said = time.monotonic()
    failing: list[str] = []
    while server.poll() is None:
        _check_stop(data, service_stop)
        body = _running(url)
        if body is not None and _is_process(body, _server_pid(server, data)):
            ready, failing = _readiness(url)
            if ready:
                return _running(url) or body
        if (now := time.monotonic()) >= said + _PROGRESS_S:
            state = f"waiting on {', '.join(failing)}" if failing else "starting"
            print(f"  … {state} ({now - started:.0f} s)", flush=True)
            said = now
        time.sleep(_HEALTH_POLL_S)
    return None


def _supervise(
    args: argparse.Namespace,
    settings: Any,
    data: Path,
    env: dict[str, str],
    extractor: _Extractor | None,
) -> int:
    """Run the children until the server exits, then stop them; the running file
    names the server while it serves."""
    url = f"http://127.0.0.1:{args.port}"
    running = data / RUNNING_FILE
    # A fresh process: the settings this one loaded name no chDB.
    serve = ["serve", "--host", "127.0.0.1", "--port", str(args.port)]
    server: subprocess.Popen[bytes] | None = None
    wrote = False
    try:
        if extractor is not None:
            extractor.start()
        service_stop = getattr(args, "service_stop", None)
        if _WINDOWS:
            (data / "lite.pid").unlink(missing_ok=True)
            if service_stop is not None:
                serve[:0] = ["--service-dir", str(service_stop.parent)]
        server = _child("server.cli", serve, env)
        body = _wait_until_serving(server, url, data, service_stop)
        if body is None:
            return server.returncode or 1
        known = {
            "pid": os.getpid(),
            "server_pid": _server_pid(server, data),
            "port": args.port,
            "url": url,
        }
        write_private(running, json.dumps(known))
        wrote = True
        _banner(settings, url, body)
        if args.open:
            import webbrowser

            webbrowser.open(f"{url}/")
        while server.poll() is None:
            _check_stop(data, service_stop)
            if extractor is not None:
                extractor.keep_up()
            time.sleep(1.0)
        return server.returncode
    finally:
        try:
            _stop([server, extractor.proc if extractor else None])
        finally:
            if wrote:
                running.unlink(missing_ok=True)
            if _WINDOWS:
                (data / "lite.pid").unlink(missing_ok=True)
                (data / "lite.stop").unlink(missing_ok=True)


def _banner(settings: Any, url: str, health: dict[str, Any]) -> None:
    build_commit = str(health.get("build_commit") or "unknown")
    if not settings.auth_actually_required():
        print_connect(
            base_url=url,
            mode="single-user",
            org=settings.self_signup_org,
            namespace=settings.default_namespace,
            token="",
            build_commit=build_commit,
        )
    else:
        print(f"\n✓ Loom is up at {url} (build {build_commit}); sign in or sign up at {url}/")
    for problem in health.get("problems") or []:
        if isinstance(problem, dict) and problem.get("severity") == "error":
            print(f"\n! {problem.get('message')}: {problem.get('fix')}")
    # A change in the dashboard outlives a restart in the server, not in this start's view.
    live = settings if settings.auth_actually_required() else _held_assistant(settings, url)
    for line in _local_models(live, health):
        print(line)
    named = _env_file(Path(settings.chdb_path))
    print(f"\n  Settings:   {named or 'no settings file'} (read at start)")
    print("\n  Press Ctrl-C to stop.", flush=True)


def _held_assistant(settings: Any, url: str) -> Any:
    """`settings` with Ask AI's live settings as the server at `url` holds them, which this
    process never reads; `settings` as they are when the server does not say."""
    import urllib.request

    held: dict[str, Any] = {}
    for prefix in ("assistant_", "local_llm_"):
        request = urllib.request.Request(
            f"{url}/v1/admin/settings.list",
            data=json.dumps({"prefix": prefix}).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                rows = json.loads(response.read()).get("settings", [])
        except (OSError, ValueError, AttributeError):
            return settings
        held |= {
            r["name"]: r["value"]
            for r in rows
            if isinstance(r, dict)
            and r.get("live")
            and r.get("name") in type(settings).model_fields
        }
    return settings.model_copy(update=held)


def _local_models(live: Any, health: dict[str, Any]) -> list[str]:
    """The banner's lines on the models a local model server runs: Ask AI's, from the
    live settings, and the model jobs', from the server's health, which a setup saved in
    Models & keys changes and this start's settings do not."""
    ask = live.assistant_enabled and live.assistant_provider == "local"
    jobs = str(health.get("llm_model") or "") if health.get("llm_provider") == "local" else ""
    if not (ask or jobs):
        return []
    root = live.local_llm_base_url.rstrip("/")
    listed = local_llm_preset.served_models(root)
    # Printed without its `user:password@`: a base URL can carry a credential.
    shown = server_shown(root)
    lines = [""]
    if ask:
        model = live.assistant_model
        lines.append(_served("Ask AI runs", model, shown, listed))
    if jobs:
        lines.append(_served("The model jobs run", jobs, shown, listed))
    return lines


def _served(runs: str, model: str, root: str, listed: set[str] | None) -> str:
    """Whether the model server at `root`, which lists `listed` (None when none answers),
    serves `model`: the line that says so, or the fix."""
    if listed is None:
        return (
            f"! {runs} {model} on a local model server, and none answers at {root}: "
            f"install Ollama (https://ollama.com), then run: ollama pull {model}"
        )
    if model not in listed:
        return f"! {runs} {model}, which {root} does not serve: ollama pull {model}"
    return f"  {runs} {model} at {root}"
