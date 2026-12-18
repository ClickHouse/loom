"""The transcriber's settings, from `LOOM_EXTRACTOR_STT_*`. A value out of its bound
refuses the start with a message that names the variable and the bound."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from loom_extractor.stt.profiles import PROFILES

_MIN_MEDIA_SECONDS = 60
_MAX_BYTES = (1024 * 1024, 16 * 1024**3)


@dataclass(frozen=True)
class SttConfig:
    profile: Literal["cpu"] = "cpu"
    backend: Literal["local"] = "local"
    models_dir: Path = Path("/models")
    work_dir: Path = Path("/work")
    threads: int = 4  # the recognizer's threads in the model process
    max_media_seconds: int = 7_200
    max_bytes: int = 2 * 1024**3
    model_memory_mb: int = 6_144  # the model process's address space
    # An operator's qualification record, read in place of the image's (`qualify.load`).
    qualification_file: Path | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str]) -> SttConfig | None:
        """The settings, or None when `LOOM_EXTRACTOR_STT` is unset or `off`."""
        from loom_extractor.service import number

        mode = env.get("LOOM_EXTRACTOR_STT", "off")
        if mode not in ("on", "off"):
            raise SystemExit("LOOM_EXTRACTOR_STT must be on or off")
        if mode == "off":
            return None
        d = cls()
        profile = env.get("LOOM_EXTRACTOR_STT_PROFILE", d.profile)
        if profile not in PROFILES:
            raise SystemExit(f"LOOM_EXTRACTOR_STT_PROFILE must be one of: {', '.join(PROFILES)}")
        if env.get("LOOM_EXTRACTOR_STT_BACKEND", d.backend) != "local":
            raise SystemExit("LOOM_EXTRACTOR_STT_BACKEND must be local")
        models = env.get("LOOM_EXTRACTOR_STT_MODELS_DIR", str(d.models_dir))
        work = env.get("LOOM_EXTRACTOR_STT_WORK_DIR", str(d.work_dir))
        if not (os.path.isabs(models) and os.path.isabs(work)):
            raise SystemExit(
                "LOOM_EXTRACTOR_STT_MODELS_DIR and LOOM_EXTRACTOR_STT_WORK_DIR"
                " must be absolute paths"
            )
        record = env.get("LOOM_EXTRACTOR_STT_QUALIFICATION_FILE", "")
        if record and not os.path.isabs(record):
            raise SystemExit("LOOM_EXTRACTOR_STT_QUALIFICATION_FILE must be an absolute path")
        config = cls(
            profile=cast(Literal["cpu"], profile),
            models_dir=Path(models),
            work_dir=Path(work),
            threads=number(env, "LOOM_EXTRACTOR_STT_THREADS", d.threads, int),
            max_media_seconds=number(
                env, "LOOM_EXTRACTOR_STT_MAX_MEDIA_SECONDS", d.max_media_seconds, int
            ),
            max_bytes=number(env, "LOOM_EXTRACTOR_STT_MAX_BYTES", d.max_bytes, int),
            model_memory_mb=number(
                env, "LOOM_EXTRACTOR_STT_MODEL_MEMORY_MB", d.model_memory_mb, int
            ),
            qualification_file=Path(record) if record else None,
        )
        config.check()
        return config

    def check(self) -> None:
        """SystemExit naming the first setting out of its bound."""
        p = PROFILES[self.profile]
        if not 1 <= self.threads <= 64:
            raise SystemExit("LOOM_EXTRACTOR_STT_THREADS must be 1 to 64")
        if not _MIN_MEDIA_SECONDS <= self.max_media_seconds <= p.max_media_seconds:
            raise SystemExit(
                f"LOOM_EXTRACTOR_STT_MAX_MEDIA_SECONDS must be {_MIN_MEDIA_SECONDS} to "
                f"{p.max_media_seconds} on the {p.name} profile: speaker clustering memory "
                "grows with the square of the length"
            )
        if not _MAX_BYTES[0] <= self.max_bytes <= _MAX_BYTES[1]:
            raise SystemExit(
                f"LOOM_EXTRACTOR_STT_MAX_BYTES must be {_MAX_BYTES[0]} to {_MAX_BYTES[1]}"
            )
        needed = p.memory_mb_for(self.max_media_seconds)
        if self.model_memory_mb < needed:
            raise SystemExit(
                f"LOOM_EXTRACTOR_STT_MODEL_MEMORY_MB must be at least {needed} for "
                f"LOOM_EXTRACTOR_STT_MAX_MEDIA_SECONDS {self.max_media_seconds}"
            )
