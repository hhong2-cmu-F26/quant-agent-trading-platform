from pathlib import Path


def default_data_dir() -> Path:
    # In a checkout, state lives in data/ at the repository root.
    for parent in Path(__file__).resolve().parents:
        if (parent / "docker-compose.yml").is_file() and (
            parent / "packages" / "api"
        ).is_dir():
            return parent / "data"
    return Path.cwd() / "data"
