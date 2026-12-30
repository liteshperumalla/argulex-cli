import os
import re
from pathlib import Path

from dotenv import load_dotenv

from backend.embeddings import LEGACY_MODEL, RELEASE_MODELS, read_index_manifest

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_DIR = BACKEND_DIR.parent


def corpus_config():
    load_dotenv(BACKEND_DIR / ".env")
    release = os.getenv("ARGULEX_CORPUS_RELEASE", "").strip()
    if release:
        root = Path(release).resolve()
        data_dir, index_dir = root / "opinions", root / "index"
        manifest = read_index_manifest(index_dir)
        if not manifest or manifest["embedding_model"] not in RELEASE_MODELS:
            raise ValueError(f"Corpus release {root} needs a verified Qwen or Azure embedding index manifest.")
        if not data_dir.is_dir():
            raise ValueError(f"Corpus release {root} is missing its opinions folder.")
        return [data_dir], index_dir, manifest

    data_env = os.getenv("ARGULEX_DATA_DIR", "").strip()
    directories = [Path(data_env)] if data_env else [
        PROJECT_DIR / "Final_data", BACKEND_DIR / "Final_data", PROJECT_DIR.parent / "Final_data",
    ]
    index_dir = Path(os.getenv("ARGULEX_INDEX_DIR") or PROJECT_DIR / "persisted_legal_index")
    manifest = read_index_manifest(index_dir) or {"embedding_model": LEGACY_MODEL}
    return directories, index_dir, manifest


def keyword_release(index_dir, manifest):
    """A migrated release can reuse the exact source corpus's keyword index."""
    name = manifest.get("keyword_release", index_dir.parent.name)
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9-]*", name):
        raise ValueError("Invalid keyword release name.")
    return name
