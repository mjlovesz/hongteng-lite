"""Markdown experience store and human-reviewed Git publication gate."""

from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from . import simpleyaml as yaml


class KnowledgeStore:
    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def save(self, experience: dict[str, Any]) -> None:
        path = self.root / f"{experience['experience_id']}.md"
        metadata = {key: value for key, value in experience.items() if key != "content"}
        text = f"---\n{yaml.safe_dump(metadata, allow_unicode=True, sort_keys=True)}---\n\n{experience['content']}\n"
        fd, temporary = tempfile.mkstemp(prefix=".experience-", suffix=".md", dir=self.root)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def get(self, experience_id: str) -> dict[str, Any]:
        text = (self.root / f"{experience_id}.md").read_text(encoding="utf-8")
        if not text.startswith("---\n") or "\n---\n" not in text[4:]:
            raise ValueError("invalid experience markdown front matter")
        _, front_matter, content = text.split("---", 2)
        experience = yaml.safe_load(front_matter) or {}
        experience["content"] = content.strip()
        return experience


class GitPublisher:
    """Publishes accepted experiences locally; never pushes implicitly."""

    def __init__(self, knowledge: KnowledgeStore, repository: str | Path) -> None:
        self.knowledge = knowledge
        self.repository = Path(repository)

    def publish(self, experience_id: str) -> Path:
        experience = self.knowledge.get(experience_id)
        if experience.get("status") != "accepted":
            raise PermissionError("only human-accepted experiences can enter Git")
        subprocess.run(
            ["git", "rev-parse", "--git-dir"], cwd=self.repository, check=True, capture_output=True, text=True
        )
        target = self.repository / "experiences" / experience["run_id"] / f"{experience_id}.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        source = self.knowledge.root / f"{experience_id}.md"
        target.write_bytes(source.read_bytes())
        relative = target.relative_to(self.repository).as_posix()
        subprocess.run(["git", "add", "--", relative], cwd=self.repository, check=True, capture_output=True)
        subprocess.run(
            ["git", "commit", "-m", f"Add reviewed RSI experience {experience_id}", "--", relative],
            cwd=self.repository,
            check=True,
            capture_output=True,
            text=True,
        )
        return target
