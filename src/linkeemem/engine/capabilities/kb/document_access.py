"""Keep source permissions alongside the corpus, including across reindex."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

from ...core.errors import CapabilityError
from ..material_access import audience

LABEL_DIR = ".document-access"


def namespace(labels: dict[str, str]) -> str:
    if labels["visibility"] == "team":
        return ""
    key = labels["owner"] if labels["visibility"] == "private" else labels["project"]
    return labels["visibility"] + "-" + hashlib.sha256(key.encode()).hexdigest()[:20]


def _marker(root: Path, path: Path) -> Path | None:
    try:
        relative = path.resolve().relative_to(root.resolve())
    except ValueError:
        return None  # External sources are not part of the managed corpus.
    digest = hashlib.sha256(os.path.normcase(str(relative)).encode()).hexdigest()
    return root / LABEL_DIR / digest


def labels_for(root: Path, path: Path) -> dict[str, str]:
    marker = _marker(root, path)
    if marker is None or not marker.exists():
        return {}
    labels = json.loads(marker.read_text(encoding="utf-8"))
    if not isinstance(labels, dict) or labels.get("visibility") not in {"team", "project", "private"}:
        raise CapabilityError("kb", "Invalid document permissions")
    return labels


def check_source(root: Path, path: Path) -> None:
    if LABEL_DIR in path.parts or not audience().allows(labels_for(root, path)):
        raise CapabilityError("ingest", "Document is not visible to this caller")


def label_source(root: Path, path: Path, labels: dict[str, str]) -> None:
    marker = _marker(root, path)
    if marker is None:
        return
    previous = labels_for(root, path)
    if previous and namespace(previous) != namespace(labels):
        raise CapabilityError("ingest", "Document visibility differs. Use a different source.")
    if not namespace(labels) and not labels["owner"] and not labels["project"]:
        return
    marker.parent.mkdir(exist_ok=True, parents=True)
    temp = marker.with_suffix("." + uuid4().hex)
    temp.write_text(json.dumps(labels, ensure_ascii=False), encoding="utf-8")
    temp.replace(marker)
