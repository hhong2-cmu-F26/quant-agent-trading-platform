from pathlib import Path


def default_data_dir() -> Path:
    # Keep editable installs on the shared checkout's existing data directory.
    for parent in Path(__file__).resolve().parents:
        if (parent / "docker-compose.yml").is_file() and (
            parent / "apps" / "api"
        ).is_dir():
            return parent / "apps" / "data"
    return Path.cwd() / "data"
