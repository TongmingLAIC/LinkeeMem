"""Per-request visibility for documents and imported tables."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from linkeemem.auth import current_access, current_auth, current_project, visible_projects
from linkeemem.engine.core.errors import CapabilityError


@dataclass(frozen=True)
class Audience:
    person: str
    projects: tuple[str, ...] | None
    unrestricted: bool = False

    def allows(self, metadata: dict[str, Any]) -> bool:
        visibility = metadata.get("visibility", "team")
        if self.unrestricted or visibility == "team":
            return True
        if visibility == "private":
            return bool(self.person) and self.person == metadata.get("owner")
        return visibility == "project" and (
            self.projects is None or metadata.get("project", "") in self.projects
        )

    def chroma(self, filters: dict | None = None) -> dict | None:
        if self.unrestricted:
            return filters
        # Chroma's negative membership test also matches pre-ACL documents.
        clauses = [{"visibility": {"$nin": ["private", "project"]}}]
        if self.person:
            clauses.append({"$and": [{"visibility": "private"}, {"owner": self.person}]})
        project = {"visibility": "project"}
        if self.projects is not None:
            project = {"$and": [project, {"project": {"$in": list(self.projects)}}]}
        clauses.append(project)
        rule = {"$or": clauses}
        return {"$and": [rule, filters]} if filters else rule

    def sql(self, *, lance: bool = False) -> tuple[str, list[str]]:
        if self.unrestricted:
            return "", []
        values: list[str] = []

        def bind(value: str) -> str:
            if lance:
                return "'" + value.replace("'", "''") + "'"
            values.append(value)
            return "?"

        def field(name: str) -> str:
            if lance:
                return f"json_get_string(metadata, '{name}')"
            return f"json_extract(metadata, '$.{name}')"

        visibility = field("visibility")
        clauses = [f"COALESCE({visibility}, 'team') = 'team'"]
        if self.person:
            clauses.append(f"({visibility} = 'private' AND {field('owner')} = {bind(self.person)})")
        project = f"{visibility} = 'project'"
        if self.projects is not None:
            names = ", ".join(bind(name) for name in self.projects)
            project += f" AND {field('project')} IN ({names})"
        clauses.append(f"({project})")
        return "(" + " OR ".join(clauses) + ")", values


def audience() -> Audience:
    auth = current_auth.get()
    if auth is None or auth.role == "admin":
        return Audience("", None, unrestricted=True)
    projects = visible_projects(auth, current_access.get())
    return Audience(
        auth.person if auth.role != "team_bot" else "",
        None if projects is None else tuple(sorted(projects)),
    )


def material_labels(visibility: str) -> dict[str, str]:
    if visibility not in ("team", "private", "project"):
        raise CapabilityError("ingest", "visibility must be team, project or private")
    auth = current_auth.get()
    owner = auth.person if auth else ""
    project = current_project.get()
    if visibility == "project" and not project:
        raise CapabilityError("ingest", "project visibility requires a current project")
    if visibility == "private" and auth and not owner:
        raise CapabilityError("ingest", "private visibility requires an owner")
    return {"visibility": visibility, "owner": owner, "project": project}
