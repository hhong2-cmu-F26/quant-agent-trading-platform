import logging
from pathlib import Path

logger = logging.getLogger(__name__)
_warned: set[Path] = set()


def default_data_dir() -> Path:
    return data_dir_from(Path(__file__).resolve())


def data_dir_from(start: Path) -> Path:
    # In a checkout, state lives in data/ at the repository root.
    for parent in start.parents:
        if (parent / "docker-compose.yml").is_file() and (
            parent / "packages" / "api"
        ).is_dir():
            legacy = parent / "apps" / "data"
            if legacy.is_dir() and legacy not in _warned:
                _warned.add(legacy)
                logger.warning(
                    "%s is no longer read; state now lives in %s. Move the old "
                    "files there to keep them.",
                    legacy,
                    parent / "data",
                )
            return parent / "data"
    return Path.cwd() / "data"
