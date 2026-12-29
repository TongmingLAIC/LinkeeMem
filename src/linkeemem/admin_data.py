"""管理平台读写记忆库。不经过 MCP 工具。"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

from linkeemem.auth import _profile_name
from linkeemem.experience_skills import version_text
from linkeemem.evolution.store import STALE_CLAIM_MS
from linkeemem.engine.capabilities.memory.search_text import content_key, index_terms
from linkeemem.paths import product_root


def library_root() -> Path:
    """所有库的根目录。每个库的索引在 storage/<库>/ 下，原始资料在 data/profiles/<库>/ 下。"""
    root = os.environ.get("LINKEE_DATA_ROOT", "").strip()
    return Path(root).expanduser() if root else product_root() / "data" / "memory"


def memory_database(workspace: str) -> Path:
    if not _profile_name(workspace):
        raise ValueError("团队名不正确")
    return library_root() / "storage" / workspace / "memory.db"


def _experience_fields(metadata: dict[str, Any]) -> dict[str, Any]:
    score = metadata.get("qualityScore")
    return {
        "version": version_text(metadata.get("version")),
        "qualityScore": score if type(score) is int and 0 <= score <= 10 else None,
        "draft": metadata.get("draft") is True,
    }


def private_reads(workspace: str) -> list[dict[str, Any]]:
    """只返回最近的管理员读取记录，不把底层工具参数带入管理平台。"""
    from collections import deque

    path = memory_database(workspace).with_name("audit.jsonl")
    if not path.is_file():
        return []
    rows: deque[dict[str, Any]] = deque(maxlen=200)
    with path.open("r", encoding="utf8") as source:
        for line in source:
            if "admin.read_private" not in line:
                continue
            row = _object(line)
            if row.get("action") != "admin.read_private":
                continue
            subjects = row.get("subjects") or {}
            counts = "、".join(f"{person} {count} 条" for person, count in subjects.items())
            rows.append({"operator": row["reader"], "detail": f"{row['tool']} 读取 {counts}",
                         "tool": row["tool"], "action": row["action"], "subjects": subjects,
                         "created_at": row["at"]})
    return list(reversed(rows))


def list_experiences(workspace: str) -> list[dict[str, Any]]:
    database = memory_database(workspace)
    if not database.exists():
        return []
    connection = sqlite3.connect(database)
    try:
        rows = connection.execute(
            """
            SELECT id, content, metadata, created_at
            FROM memory_v2
            WHERE status = 'active' AND kind = 'experience'
            ORDER BY created_at DESC
            """
        ).fetchall()
    finally:
        connection.close()
    items = []
    for item_id, content, raw_meta, created_at in rows:
        metadata = _object(raw_meta)
        items.append(
            {
                "id": item_id,
                **_experience_fields(metadata),
                "name": str(metadata.get("name") or "experience"),
                "person": str(metadata.get("person") or metadata.get("agent") or ""),
                "status": str(metadata.get("status") or "pending"),
                "layer": str(metadata.get("layer") or "member"),
                "excerpt": str(content or "").replace("\n", " ")[:180],
                "createdAt": created_at,
            }
        )
    items.sort(key=lambda item: -1 if item["qualityScore"] is None else item["qualityScore"], reverse=True)
    return items


def get_experience(workspace: str, item_id: str) -> dict[str, Any]:
    row = _load(workspace, item_id)
    if row["kind"] != "experience":
        raise ValueError("经验不存在")
    metadata = row["metadata"]
    predecessor = str(metadata.get("supersedes") or "")
    can_rollback = False
    if predecessor and row["status"] == "active":
        try:
            previous = _load(workspace, predecessor)
        except ValueError:
            pass
        else:
            can_rollback = (
                previous["kind"] == "experience" and previous["status"] == "archived"
                and previous["metadata"].get("status") == "approved" and previous["person"] == row["person"]
            )
    return {
        "id": row["id"],
        **_experience_fields(metadata),
        "canRollback": can_rollback,
        "qualityDetail": metadata.get("qualityDetail") if isinstance(metadata.get("qualityDetail"), dict) else {},
        "qualityNotes": str(metadata.get("qualityNotes") or ""),
        "changeSummary": str(metadata.get("changeSummary") or ""),
        "upgradeType": str(metadata.get("upgradeType") or ""),
        "name": str(metadata.get("name") or "experience"),
        "description": str(metadata.get("description") or ""),
        "person": str(metadata.get("person") or metadata.get("agent") or ""),
        "status": str(metadata.get("status") or "pending"),
        "layer": row["layer"],
        "content": row["content"],
        "unverified": metadata.get("unverified", []),
        "termIssues": metadata.get("termIssues", []),
        "redacted": metadata.get("redacted", 0),
        "scripts": metadata.get("scripts") if isinstance(metadata.get("scripts"), list) else [],
        "references": metadata.get("references") if isinstance(metadata.get("references"), list) else [],
        "recordStatus": row["status"],
        # 修订关系：这条替换了哪一条（supersedes），哪一条有效记录接着替换了它（replacedBy）。
        "supersedes": str(metadata.get("supersedes") or ""),
        "replacedBy": row["replaced_by"],
        "skillName": str(metadata.get("skillName") or ""),
        "createdAt": row["created_at"],
    }


def update_experience(
    workspace: str,
    item_id: str,
    content: str,
    name: str | None = None,
    description: str | None = None,
) -> dict[str, Any]:
    text = content.strip()
    if not text:
        raise ValueError("经验正文不能为空")
    if len(text) > 500_000:
        raise ValueError("经验正文太长")
    row = _require_pending(workspace, item_id)
    metadata = row["metadata"]
    if name is not None:
        metadata["name"] = name.strip() or "experience"
    if description is not None:
        metadata["description"] = description.strip()
    _write_content(workspace, item_id, text, metadata)
    return get_experience(workspace, item_id)


def approve_experience(workspace: str, item_id: str, publish_skill: bool = True, *, project: str | None = None) -> dict[str, Any]:
    """评测通过：经验升到团队层，全员可召回。

    默认同时把它写进团队的技能库（publish_skill）。写不写得成都在返回的 skill 里说明，不影响通过：
    发布是审批之外多做的事。
    """
    from linkeemem import experience_skills

    database = memory_database(workspace)
    if not item_id.strip() or not database.exists():
        raise ValueError("经验不存在")
    connection = sqlite3.connect(database)
    skill: dict[str, Any] = {"published": False, "skipped": True}
    planned = ""
    try:
        row = connection.execute(
            "SELECT content, metadata, kind, status FROM memory_v2 WHERE id = ?",
            (item_id,),
        ).fetchone()
        if not row or row[2] != "experience" or row[3] != "active":
            raise ValueError("经验不存在")
        content = str(row[0] or "")
        metadata_before = _object(row[1])
        metadata = dict(metadata_before)
        if str(metadata.get("status") or "pending") == "rejected":
            raise ValueError("已驳回的经验不能通过")
        from linkeemem.auth import PROJECT_RE

        if project is None:
            project = str(metadata.get("project") or "")
        if not isinstance(project, str) or project and not PROJECT_RE.fullmatch(project):
            raise ValueError("请填写合法项目名，或留空升到全团队")
        metadata["project"] = project
        metadata["status"] = "approved"
        metadata["layer"] = "team"
        if project:
            # 技能库尚无项目隔离，项目内的经验不得通过发布扩大可见范围。
            publish_skill = False
            skill = {"published": False, "skipped": True, "note": "项目经验保留在项目内"}
        if publish_skill:
            skill = {"published": False}
            # 再通过一次时沿用上次的技能名，不会另起一个。
            wanted = str(metadata.get("skillName") or metadata.get("name") or "experience")
            try:
                planned = experience_skills.free_name(workspace, experience_id=item_id, wanted=wanted)
            except Exception as exc:  # noqa: BLE001 - said in the answer, never raised past the approval
                skill["reason"] = _reason(exc)
        if planned:
            # 记下技能名：以后这条经验被修订时，靠它找回并撤下这个技能。
            metadata["skillName"] = planned
        # The engine filters by the layer column, so it has to move with the metadata.
        columns = _columns(connection)
        assignments = ["metadata = ?", "updated_at = ?"]
        params: list[Any] = [json.dumps(metadata, ensure_ascii=False), time.time()]
        if "layer" in columns:
            assignments.append("layer = 'team'")
        if "project" in columns:
            assignments.append("project = ?")
            params.append(project)
        connection.execute(
            f"UPDATE memory_v2 SET {', '.join(assignments)} WHERE id = ?",
            (*params, item_id),
        )
        connection.commit()
    finally:
        connection.close()
    if planned:
        try:
            experience_skills.write_skill(
                workspace, planned, experience_id=item_id,
                description=str(metadata.get("description") or ""), body=content,
                keywords=_shortcut_keywords(metadata), version=version_text(metadata.get("version")),
            )
            skill = {"published": True, "name": planned}
        except Exception as exc:  # noqa: BLE001 - the approval stands; only the skill is missing
            skill = {"published": False, "reason": _reason(exc)}
            if str(metadata_before.get("skillName") or "") != planned:
                # Nothing was written under this name, so do not leave it looking as if something was.
                metadata.pop("skillName", None)
                _write_metadata(workspace, item_id, metadata)
    return {"id": item_id, "status": "approved", "layer": "team", "skill": skill}


def rollback_experience(workspace: str, item_id: str) -> dict[str, Any]:
    """在同一个写事务内核验修订链和归属，恢复上次审批时的发布状态。"""
    from linkeemem.experience_skills import restore_publication

    database = memory_database(workspace)
    if not item_id.strip() or not database.exists():
        raise ValueError("经验不存在")
    connection = sqlite3.connect(database)
    try:
        connection.execute("BEGIN IMMEDIATE")
        columns = _columns(connection)

        def read(key: str, state: str) -> tuple[dict[str, Any], str, str]:
            found = connection.execute(
                f"SELECT metadata, content, {_person_expr(columns)} FROM memory_v2 "
                "WHERE id=? AND kind='experience' AND status=?",
                (key, state),
            ).fetchone()
            if not found:
                raise ValueError("当前经验或上一版不可用，请刷新经验列表")
            return _object(found[0]), str(found[1] or ""), str(found[2] or "")

        current, _, person = read(item_id, "active")
        previous_id = str(current.get("supersedes") or "")
        if not previous_id:
            raise ValueError("这条经验没有上一版")
        previous, content, owner = read(previous_id, "archived")
        if previous.get("status") != "approved" or owner != person:
            raise ValueError("只可恢复同一作者已通过审批的上一版")
        if connection.execute(
            "SELECT 1 FROM memory_v2 WHERE status='active' AND id<>? AND json_extract(metadata,'$.supersedes')=?",
            (item_id, previous_id),
        ).fetchone():
            raise ValueError("上一版已有其他有效修订，请刷新经验列表")
        version = version_text(previous.get("version"))
        old_name = str(previous.get("skillName") or "")
        previous.update(status="approved", layer="team", version=version)
        now = time.time()
        archive = ", archived_at=?" if "archived_at" in columns else ""
        connection.execute(
            f"UPDATE memory_v2 SET status='archived', updated_at=?{archive} WHERE id=?",
            (now, now, item_id) if archive else (now, item_id),
        )
        restore = (", archived_at=NULL" if archive else "") + (", layer='team'" if "layer" in columns else "")
        connection.execute(
            f"UPDATE memory_v2 SET status='active', updated_at=?, metadata=?{restore} WHERE id=?",
            (now, json.dumps(previous, ensure_ascii=False), previous_id),
        )
        with restore_publication(
            workspace, item_id, str(current.get("skillName") or ""), previous_id, old_name,
            body=content, description=str(previous.get("description") or ""),
            keywords=_shortcut_keywords(previous), version=version,
        ):
            connection.commit()
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("回滚失败，请检查库和技能目录是否可写") from exc
    finally:
        connection.close()
    skill = {"published": True, "name": old_name} if old_name else {"published": False, "skipped": True}
    return {"id": previous_id, "archivedId": item_id, "status": "approved", "version": version, "skill": skill}


def _reason(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _shortcut_keywords(metadata: dict[str, Any]) -> list[str]:
    """经验上记的触发说法，给技能当检索词；没有就不给，技能文件里再用正文 frontmatter 里的。"""
    shortcut = str(metadata.get("shortcut") or "").strip()
    return [shortcut] if shortcut else []


def _write_metadata(workspace: str, item_id: str, metadata: dict[str, Any]) -> None:
    connection = sqlite3.connect(memory_database(workspace))
    try:
        connection.execute(
            "UPDATE memory_v2 SET metadata = ?, updated_at = ? WHERE id = ?",
            (json.dumps(metadata, ensure_ascii=False), time.time(), item_id),
        )
        connection.commit()
    finally:
        connection.close()


def reject_experience(workspace: str, item_id: str) -> dict[str, Any]:
    """驳回后从待评测列表消失，正文仍留在库里，状态为 archived。"""
    row = _require_pending(workspace, item_id)
    metadata = row["metadata"]
    metadata["status"] = "rejected"
    _set_status(workspace, item_id, "archived", metadata)
    return {"id": item_id, "status": "rejected", "recordStatus": "archived"}


def list_team_proposals(workspace: str, state: str = "pending") -> list[dict[str, Any]]:
    """团队记忆：待审候选、待验证（provisional）或已通过条目。state 传 all 时列出全部带审核状态的条目。"""
    if state not in {"pending", "provisional", "approved", "rejected", "flagged", "all"}:
        raise ValueError("state 只能是 pending、provisional、approved、rejected、flagged 或 all")
    database = memory_database(workspace)
    if not database.exists():
        return []
    connection = sqlite3.connect(database)
    try:
        rows = connection.execute(
            """
            SELECT id, content, metadata, kind, created_at
            FROM memory_v2
            WHERE status = 'active' AND kind <> 'experience'
            ORDER BY created_at DESC
            """
        ).fetchall()
    finally:
        connection.close()
    items: list[dict[str, Any]] = []
    for item_id, content, raw_meta, kind, created_at in rows:
        metadata = _object(raw_meta)
        if str(metadata.get("layer") or "") != "team":
            continue
        review = str(metadata.get("reviewStatus") or "")
        flags = metadata.get("flags") if isinstance(metadata.get("flags"), list) else []
        if state == "flagged":
            if not flags:
                continue
        elif state == "all":
            if not review and not flags:
                continue
        elif review != state:
            continue
        people = [str(name).strip() for name in (metadata.get("people") if isinstance(metadata.get("people"), list) else []) if str(name).strip()]
        source_ids = metadata.get("sourceIds") if isinstance(metadata.get("sourceIds"), list) else []
        perspectives = [entry for entry in (metadata.get("perspectives") if isinstance(metadata.get("perspectives"), list) else []) if isinstance(entry, dict)]
        confirmations = [entry for entry in (metadata.get("confirmations") if isinstance(metadata.get("confirmations"), list) else []) if isinstance(entry, dict)]
        audience = _audience_of(metadata)
        items.append(
            {
                "id": item_id,
                "kind": str(kind or ""),
                "content": str(content or ""),
                "person": str(metadata.get("person") or metadata.get("agent") or ""),
                "layer": "team",
                "origin": str(metadata.get("origin") or ""),
                "reviewStatus": review or "approved",
                "unverified": review == "provisional",
                "provisional": review == "provisional",
                "people": people,
                "sourceIds": source_ids,
                # 只有一个人的依据：审核时提醒管理员，避免一条个人结论直接变成全团队记忆。
                "singleSource": len(set(people)) < 2,
                "audience": audience,
                "perspectives": perspectives,
                "confirmations": confirmations,
                "confirmCount": len({str(c.get("person") or "") for c in confirmations if str(c.get("person") or "")}),
                "conflicts": metadata.get("conflicts") if isinstance(metadata.get("conflicts"), list) else [],
                "suggestedSupersedes": str(metadata.get("suggestedSupersedes") or ""),
                "flags": metadata.get("flags") if isinstance(metadata.get("flags"), list) else [],
                "submittedBy": str(metadata.get("submittedBy") or ""),
                "approvedBy": str(metadata.get("approvedBy") or ""),
                "approvedAt": str(metadata.get("approvedAt") or ""),
                "rejectedReason": str(metadata.get("rejectedReason") or ""),
                "occurredAt": str(metadata.get("occurredAt") or ""),
                "createdAt": created_at,
            }
        )
    return items


def _audience_of(metadata: dict[str, Any]) -> dict[str, list[str]]:
    """团队记忆的受众范围，统一成 {persons, groups} 两个字符串数组；面向全团队时两个数组都为空。"""
    raw = metadata.get("audience")
    if not isinstance(raw, dict):
        return {"persons": [], "groups": []}
    out: dict[str, list[str]] = {}
    for key in ("persons", "groups"):
        values = raw.get(key)
        out[key] = [str(name).strip()[:80] for name in values if isinstance(name, str) and name.strip()][:100] if isinstance(values, list) else []
    return out


def _clean_audience(audience: Any) -> dict[str, list[str]]:
    if audience is None:
        return {"persons": [], "groups": []}
    if not isinstance(audience, dict):
        raise ValueError("audience 要是 {persons: [...], groups: [...]} 的对象")
    out = _audience_of({"audience": audience})
    return out


def approve_team_proposal(
    workspace: str,
    item_id: str,
    supersedes: str = "",
    approved_by: str = "admin",
    valid_from: str = "",
    valid_to: str = "",
    audience: dict[str, Any] | None = None,
    content: str = "",
) -> dict[str, Any]:
    """审核通过一条团队记忆候选：进入团队层。

    audience 给出这条记忆面向哪些人（persons）或哪些小组（groups）；不传或两组都为空表示面向全团队。
    候选带有 conflicts 时必须显式给出 supersedes 裁决（替换其中一条旧记忆），否则拒绝通过。
    supersedes 指向的旧团队记忆改为 archived，并记下 validTo；新条目记 supersedes 与 validFrom。
    """
    row = _load(workspace, item_id)
    metadata = dict(row["metadata"])
    if row["kind"] == "experience":
        raise ValueError("经验请在经验审核里处理")
    if str(metadata.get("layer") or "") != "team":
        raise ValueError("只有团队记忆候选可以审核")
    if str(metadata.get("reviewStatus") or "") not in {"pending", "provisional"}:
        raise ValueError("这条团队记忆不在待审核或待验证状态")
    old_id = supersedes.strip()
    conflicts = metadata.get("conflicts") if isinstance(metadata.get("conflicts"), list) else []
    if conflicts and not old_id:
        raise ValueError(f"候选与已有团队记忆冲突（{', '.join(str(c) for c in conflicts)}），请指定 supersedes 裁决后再通过")
    now = time.time()
    edited = content.strip()
    if edited and edited != str(row["content"] or "").strip() and len(edited) <= 200_000:
        # 审核前直接改正文：通过的就是管理员改过的版本。
        from linkeemem import admin_core

        if admin_core.is_core(workspace):
            admin_core.update_memory(workspace, item_id, edited)
        else:
            _write_content(workspace, item_id, edited, metadata)
        metadata["editedBy"] = approved_by or "admin"
        metadata["editedAt"] = _iso_now(now)
    old_row: dict[str, Any] | None = None
    if old_id:
        if old_id == item_id:
            raise ValueError("supersedes 不能指向候选自身")
        old_row = _load(workspace, old_id)
        old_meta = dict(old_row["metadata"])
        if old_row["status"] != "active" or str(old_meta.get("layer") or "") != "team":
            raise ValueError("supersedes 只能指向仍有效的团队记忆")
        if str(old_meta.get("reviewStatus") or "approved") != "approved":
            raise ValueError("supersedes 只能替换已通过的团队记忆")
        old_meta["validTo"] = _iso_now(now)
        old_meta["supersededBy"] = item_id
        _set_status(workspace, old_id, "archived", old_meta)
        metadata["supersedes"] = old_id
    from linkeemem.memory_port import event_time

    start = event_time(valid_from) if valid_from.strip() else ""
    end = event_time(valid_to) if valid_to.strip() else ""
    if start and end and end <= start:
        raise ValueError("validTo 必须晚于 validFrom")
    was_provisional = metadata.pop("provisional", False) or metadata.get("reviewStatus") == "provisional"
    metadata["reviewStatus"] = "approved"
    metadata["approvedBy"] = approved_by or "admin"
    metadata["approvedAt"] = _iso_now(now)
    if was_provisional and not end and not valid_to.strip():
        # 待验证条目的默认有效期在人工通过后解除，除非明确给了 validTo。
        metadata.pop("validTo", None)
    cleaned = _clean_audience(audience) if audience is not None else _audience_of(metadata)
    if cleaned["persons"] or cleaned["groups"]:
        metadata["audience"] = cleaned
    else:
        metadata.pop("audience", None)
    if start:
        metadata["validFrom"] = start
    else:
        metadata.setdefault("validFrom", _iso_now(now))
    if end:
        metadata["validTo"] = end
    _write_metadata(workspace, item_id, metadata)
    result: dict[str, Any] = {
        "id": item_id,
        "reviewStatus": "approved",
        "layer": "team",
        "approvedBy": metadata["approvedBy"],
        "approvedAt": metadata["approvedAt"],
    }
    if metadata.get("validFrom"):
        result["validFrom"] = metadata["validFrom"]
    if metadata.get("validTo"):
        result["validTo"] = metadata["validTo"]
    if metadata.get("audience"):
        result["audience"] = metadata["audience"]
    if old_row:
        result["superseded"] = old_row["id"]
    return result


def reject_team_proposal(workspace: str, item_id: str, reason: str = "") -> dict[str, Any]:
    """驳回一条团队记忆候选：保留记录供查阅，但不再进入召回。"""
    row = _load(workspace, item_id)
    metadata = dict(row["metadata"])
    if row["kind"] == "experience":
        raise ValueError("经验请在经验审核里处理")
    if str(metadata.get("layer") or "") != "team":
        raise ValueError("只有团队记忆候选可以审核")
    if str(metadata.get("reviewStatus") or "") not in {"pending", "provisional"}:
        raise ValueError("这条团队记忆不在待审核或待验证状态")
    metadata.pop("provisional", None)
    metadata["reviewStatus"] = "rejected"
    metadata["rejectedReason"] = reason.strip()[:500]
    metadata["rejectedAt"] = _iso_now(time.time())
    _write_metadata(workspace, item_id, metadata)
    return {"id": item_id, "reviewStatus": "rejected", "recordStatus": row["status"]}


def resolve_flag(workspace: str, item_id: str, action: str) -> dict[str, Any]:
    """管理员裁决成员对团队记忆的质疑：keep 保留并清掉标记，archive 归档这条记忆。"""
    if action not in {"keep", "archive"}:
        raise ValueError("action 只能是 keep 或 archive")
    row = _load(workspace, item_id)
    metadata = dict(row["metadata"])
    if str(metadata.get("layer") or "") != "team":
        raise ValueError("只有团队记忆可以裁决质疑")
    flags = metadata.get("flags") if isinstance(metadata.get("flags"), list) else []
    if not flags:
        raise ValueError("这条团队记忆没有被标记")
    metadata["flagsResolved"] = flags
    metadata.pop("flags", None)
    metadata["flagResolution"] = action
    metadata["flagResolvedAt"] = _iso_now(time.time())
    if action == "archive":
        _set_status(workspace, item_id, "archived", metadata)
        return {"id": item_id, "resolution": "archive", "recordStatus": "archived"}
    _write_metadata(workspace, item_id, metadata)
    return {"id": item_id, "resolution": "keep", "recordStatus": row["status"]}


def resolve_perspective(
    workspace: str,
    item_id: str,
    perspective_id: str,
    action: str,
    content: str = "",
    resolved_by: str = "admin",
) -> dict[str, Any]:
    """管理员处理成员对团队记忆写下的不同视角：merge 合并进正文，dismiss 忽略。

    merge 时如果给了 content，就用它改写这条团队记忆的正文；不给就保留原正文，只把视角记为已合并。
    无论哪种，视角都标成 resolved，之后不再出现在召回结果的 perspectives 里。
    """
    if action not in {"merge", "dismiss"}:
        raise ValueError("action 只能是 merge 或 dismiss")
    row = _load(workspace, item_id)
    metadata = dict(row["metadata"])
    if str(metadata.get("layer") or "") != "team":
        raise ValueError("只有团队记忆可以处理视角")
    if row["status"] != "active" or str(metadata.get("reviewStatus") or "approved") in {"pending", "rejected"}:
        raise ValueError("这条团队记忆不在可处理状态")
    perspectives = [p for p in (metadata.get("perspectives") if isinstance(metadata.get("perspectives"), list) else []) if isinstance(p, dict)]
    target = next((p for p in perspectives if str(p.get("id") or "") == perspective_id), None)
    if target is None:
        raise ValueError(f"没有这个视角：{perspective_id}")
    if str(target.get("status") or "open") != "open":
        raise ValueError("这个视角已经处理过了")
    now = _iso_now(time.time())
    target["status"] = "merged" if action == "merge" else "dismissed"
    target["resolvedBy"] = resolved_by or "admin"
    target["resolvedAt"] = now
    new_content = content.strip()
    if action == "merge" and new_content:
        new_content = new_content[:4000]
        metadata["contentMergedAt"] = now
        metadata["contentMergedFrom"] = perspective_id
    metadata["perspectives"] = perspectives
    _write_metadata(workspace, item_id, metadata)
    if action == "merge" and new_content:
        database = memory_database(workspace)
        connection = sqlite3.connect(database)
        try:
            connection.execute("UPDATE memory_v2 SET content = ?, updated_at = ? WHERE id = ?", (new_content, time.time(), item_id))
            connection.commit()
        finally:
            connection.close()
    return {
        "id": item_id,
        "perspectiveId": perspective_id,
        "status": target["status"],
        "contentUpdated": bool(action == "merge" and new_content),
    }


def _iso_now(seconds: float) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec="seconds")


def evolution_database() -> Path:
    """后台沉淀的库，素材队列在里面。团队模式只用默认的那一份。"""
    from linkeemem.evolution.config import load_settings

    return load_settings().data_dir / "evolution.sqlite"


def _material_source(workspace: str) -> str:
    if not _profile_name(workspace):
        raise ValueError("团队名不正确")
    return f"ws:{workspace}:"


def list_materials(workspace: str, limit: int = 200) -> list[dict[str, Any]]:
    """一个团队里交给后台抽事实的资料。正文不在这里，只有它是什么、处理到哪一步、抽出了几条记忆。"""
    prefix = _material_source(workspace)
    store = evolution_database()
    if not store.exists():
        return []
    wanted = max(1, min(int(limit), 1000))
    connection = sqlite3.connect(store)
    try:
        # 旧版本的库里还没有这三列，后台下次打开时才会补上。
        present = _material_columns(connection)
        label, chars, sha, error, attempt = (
            name if name in present else fallback
            for name, fallback in (("label", "''"), ("content_chars", "0"), ("content_sha256", "''"),
                                   ("last_error", "NULL"), ("last_attempt_at", "NULL"))
        )
        rows = connection.execute(
            f"""
            SELECT id, source, status, created_at, {label}, {chars}, {sha}, {error}, {attempt}
            FROM dream_materials
            WHERE substr(source, 1, ?) = ?
            ORDER BY created_at DESC, rowid DESC LIMIT ?
            """,
            (len(prefix), prefix, wanted),
        ).fetchall()
    finally:
        connection.close()
    derived = _derived_counts(workspace, [str(row[0]) for row in rows])
    items = []
    for material_id, source, status, created_at, shown, size, digest, last_error, attempted in rows:
        counts = derived.get(str(material_id), {"active": 0, "total": 0})
        items.append(
            {
                "id": str(material_id),
                "tool": str(source)[len(prefix):],
                "label": str(shown or ""),
                "status": str(status or ""),
                "chars": int(size or 0),
                "lastError": last_error,
                "lastAttemptAt": attempted,
                "sha256": str(digest or ""),
                "createdAt": created_at,
                "memories": counts["active"],
                "memoriesTotal": counts["total"],
            }
        )
    return items


def withdraw_material(workspace: str, material_id: str, hard: bool = False) -> dict[str, Any]:
    """撤回一份资料：它抽出的记忆默认归档，hard 为真时彻底删除（归档过的也删）；素材标为已撤回。

    还在排队的素材直接作废，不会被处理；正在处理的要等它处理完。memories 是这次动了几条。
    """
    if not material_id.strip():
        raise ValueError("缺少 id")
    prefix = _material_source(workspace)
    store = evolution_database()
    if not store.exists():
        raise ValueError("素材不存在")
    connection = sqlite3.connect(store)
    try:
        # 认定和修改在同一把写锁里：读出来是待处理，改的时候就不会已经被人认领走。
        connection.execute("BEGIN IMMEDIATE")
        claimed = "claimed_at" if "claimed_at" in _material_columns(connection) else "NULL"
        row = connection.execute(
            f"SELECT source, status, {claimed} FROM dream_materials WHERE id = ?",
            (material_id,),
        ).fetchone()
        if not row or not str(row[0] or "").startswith(prefix):
            raise ValueError("素材不存在")
        # 认领超过 30 分钟的，是处理到一半进程没了，和后台重新认领时用的同一条界线。
        busy = (
            row[1] == "running"
            and row[2] is not None
            and int(row[2]) >= int(time.time() * 1000) - STALE_CLAIM_MS
        )
        if busy:
            raise ValueError("这份资料正在处理，处理完再撤回")
        if row[1] != "withdrawn":
            connection.execute(
                "UPDATE dream_materials SET status = 'withdrawn', content = '' WHERE id = ?",
                (material_id,),
            )
            connection.commit()
    finally:
        connection.close()
    changed = 0
    if memory_database(workspace).exists():
        from .lifecycle import withdraw

        result = withdraw(workspace, "material", material_id, hard=hard)
        changed = result["deleted"] if hard else result["archived"]
    return {"id": material_id, "status": "withdrawn", "memories": changed, "hard": bool(hard)}


def _material_columns(connection: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in connection.execute("PRAGMA table_info(dream_materials)")}


def _derived_counts(workspace: str, material_ids: list[str]) -> dict[str, dict[str, int]]:
    """每份素材抽出了几条记忆：还在用的几条、一共几条。"""
    counts: dict[str, dict[str, int]] = {}
    database = memory_database(workspace)
    if not material_ids or not database.exists():
        return counts
    connection = sqlite3.connect(database)
    try:
        marks = ",".join("?" for _ in material_ids)
        rows = connection.execute(
            f"""
            SELECT json_extract(metadata, '$.dreamMaterialId'), SUM(status = 'active'), COUNT(*)
            FROM memory_v2
            WHERE json_extract(metadata, '$.dreamMaterialId') IN ({marks})
            GROUP BY 1
            """,
            material_ids,
        ).fetchall()
    finally:
        connection.close()
    for material_id, active, total in rows:
        counts[str(material_id)] = {"active": int(active or 0), "total": int(total)}
    return counts


SORTS = {"created": "created_at DESC", "updated": "updated_at DESC", "recall": "recalls DESC, created_at DESC"}


def list_memories(
    workspace: str,
    limit: int = 200,
    *,
    query: str = "",
    kind: str = "",
    person: str = "",
    layer: str = "",
    device: str = "",
    device_type: str = "",
    state: str = "active",
    since: float | None = None,
    until: float | None = None,
    sort: str = "created",
) -> list[dict[str, Any]]:
    """团队库里的记忆。state 取 active、archived 或 all；since、until 按创建时间（Unix 秒）筛；
    sort 取 created、updated 或 recall，认不出的按 created。"""
    from linkeemem import admin_core

    if admin_core.is_core(workspace):
        return admin_core.list_memories(workspace, limit, query=query, kind=kind, person=person, layer=layer,
                                        device=device, device_type=device_type, state=state, since=since,
                                        until=until, sort=sort)
    database = memory_database(workspace)
    if not database.exists():
        return []
    connection = sqlite3.connect(database)
    try:
        columns = _columns(connection)
        clauses: list[str] = []
        params: list[Any] = []
        chosen = state if state in {"active", "archived", "all"} else "active"
        if chosen != "all":
            clauses.append("status = ?")
            params.append(chosen)
        if kind.strip():
            clauses.append("kind = ?")
            params.append(kind.strip())
        if person.strip():
            clauses.append(f"{_person_expr(columns)} = ?")
            params.append(person.strip())
        if layer.strip():
            clauses.append(f"{_layer_expr(columns)} = ?")
            params.append(layer.strip())
        if device.strip():
            wanted_device = device.strip()
            if "device_id" in columns:
                clauses.append(
                    "(device_id = ? OR (device_id IS NULL AND (COALESCE(json_extract(metadata, '$.agent'), '') = ? OR "
                    f"{_person_expr(columns)} = ?)))"
                )
                params.extend([wanted_device, wanted_device, wanted_device])
            else:
                clauses.append(
                    "(COALESCE(json_extract(metadata, '$.device.id'), '') = ? OR "
                    "COALESCE(json_extract(metadata, '$.agent'), '') = ?)"
                )
                params.extend([wanted_device, wanted_device])
        if device_type.strip():
            from linkeemem.device import normalize_device_type

            wanted_type = normalize_device_type(device_type)
            if "device_type" in columns:
                clauses.append("device_type = ?")
            else:
                clauses.append("COALESCE(json_extract(metadata, '$.device.type'), '') = ?")
            params.append(wanted_type)
        if since is not None:
            clauses.append("created_at >= ?")
            params.append(since)
        if until is not None:
            clauses.append("created_at <= ?")
            params.append(until)
        if query.strip():
            clauses.append("content LIKE ? ESCAPE '\\'")
            params.append("%" + _like(query.strip()) + "%")
        where = " AND ".join(clauses) if clauses else "1 = 1"
        recall_expr = "COALESCE(recall_count, 0)" if "recall_count" in columns else "0"
        last_expr = "last_recalled_at" if "last_recalled_at" in columns else "NULL"
        updated_expr = "updated_at" if "updated_at" in columns else "created_at"
        order = SORTS.get(sort, SORTS["created"])
        if sort == "recall" and "recall_count" not in columns:
            order = SORTS["created"]
        rows = connection.execute(
            f"""
            SELECT id, kind, content, metadata, created_at, status,
                   {_person_expr(columns)} AS person_name,
                   {_layer_expr(columns)} AS layer_name,
                   {recall_expr} AS recalls,
                   {last_expr} AS last_recall,
                   {updated_expr} AS updated
            FROM memory_v2
            WHERE {where}
            ORDER BY {order}
            LIMIT ?
            """,
            (*params, max(1, min(int(limit), 1000))),
        ).fetchall()
    finally:
        connection.close()
    items = []
    for item_id, item_kind, content, raw_meta, created_at, row_status, person_name, layer_name, recalls, last_recall, updated in rows:
        metadata = _object(raw_meta)
        entry: dict[str, Any] = {
            "id": item_id,
            "kind": str(item_kind or "fact"),
            "layer": str(layer_name or "member"),
            "person": str(person_name or ""),
            "agent": str(metadata.get("agent") or ""),
            "status": str(metadata.get("status") or ""),
            "recordStatus": str(row_status or "active"),
            "pinned": metadata.get("pinned") is True,
            "project": str(metadata.get("project") or ""),
            "supersedes": str(metadata.get("supersedes") or ""),
            "origin": str(metadata.get("origin") or "agent"),
            "excerpt": str(content or "").replace("\n", " ")[:240],
            "createdAt": created_at,
            "occurredAt": str(metadata.get("occurredAt") or ""),
            "updatedAt": updated,
            "recallCount": int(recalls or 0),
            "lastRecalledAt": last_recall,
        }
        dev = _device_info(metadata)
        if dev is not None:
            entry["device"] = dev
        items.append(entry)
    return items


def get_memory(workspace: str, item_id: str) -> dict[str, Any]:
    from linkeemem import admin_core

    if admin_core.is_core(workspace):
        return admin_core.get_memory(workspace, item_id)
    row = _load(workspace, item_id)
    metadata = row["metadata"]
    body: dict[str, Any] = {
        "id": row["id"],
        "kind": row["kind"],
        "layer": row["layer"],
        "person": str(metadata.get("person") or metadata.get("agent") or row["person"] or ""),
        "agent": str(metadata.get("agent") or ""),
        "scope": row["scope"],
        "status": str(metadata.get("status") or ""),
        "unverified": metadata.get("unverified", []),
        "termIssues": metadata.get("termIssues", []),
        "redacted": metadata.get("redacted", 0),
        "recordStatus": row["status"],
        "pinned": metadata.get("pinned") is True,
        "project": str(metadata.get("project") or ""),
        "supersedes": str(metadata.get("supersedes") or ""),
        "replacedBy": row["replaced_by"],
        "origin": str(metadata.get("origin") or "agent"),
        "content": row["content"],
        "createdAt": row["created_at"],
        "updatedAt": row["updated_at"],
        "occurredAt": str(metadata.get("occurredAt") or ""),
        "recallCount": row["recall_count"],
        "lastRecalledAt": row["last_recalled_at"],
        "hasVector": row["has_vector"],
    }
    dev = _device_info(metadata)
    if dev is not None:
        body["device"] = dev
    return body


def _device_info(metadata: dict[str, Any]) -> dict[str, Any] | None:
    raw = metadata.get("device")
    if not isinstance(raw, dict) or not str(raw.get("id") or "").strip():
        return None
    dev: dict[str, Any] = {
        "id": str(raw.get("id") or ""),
        "type": str(raw.get("type") or "unknown"),
        "name": str(raw.get("name") or raw.get("id") or ""),
    }
    if str(raw.get("platform") or "").strip():
        dev["platform"] = str(raw["platform"])
    return dev


def pin_memory(workspace: str, item_id: str, pinned: bool) -> dict[str, Any]:
    """只更新置顶标记，保留并发写入的其他元数据。"""
    if not isinstance(pinned, bool):
        raise ValueError("请用布尔值 pinned 设置或取消置顶")
    from linkeemem import admin_core

    if admin_core.is_core(workspace):
        return admin_core.pin_memory(workspace, item_id, pinned)
    path = memory_database(workspace)
    if not path.is_file():
        raise ValueError("找不到库，请检查 workspace")
    db = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
    try:
        with db:
            changed = db.execute(
                """UPDATE memory_v2 SET metadata=json_set(COALESCE(metadata,'{}'),'$.pinned',json(?)),
                       updated_at=? WHERE id=? AND status='active'""",
                (json.dumps(pinned), time.time(), item_id),
            )
            if changed.rowcount != 1:
                raise ValueError("找不到可置顶的有效记忆，请先刷新列表")
    finally:
        db.close()
    return {"workspace": workspace, "id": item_id, "pinned": pinned}


def update_memory(workspace: str, item_id: str, content: str) -> dict[str, Any]:
    text = content.strip()
    if not text:
        raise ValueError("记忆正文不能为空")
    if len(text) > 200_000:
        raise ValueError("记忆正文太长")
    from linkeemem import admin_core

    if admin_core.is_core(workspace):
        return admin_core.update_memory(workspace, item_id, content)
    row = _load(workspace, item_id)
    _write_content(workspace, item_id, text, row["metadata"])
    return get_memory(workspace, item_id)


def set_memory_status(workspace: str, item_id: str, status: str) -> dict[str, Any]:
    if status not in {"active", "archived"}:
        raise ValueError("状态只能是 active 或 archived")
    from linkeemem import admin_core

    if admin_core.is_core(workspace):
        return admin_core.set_memory_status(workspace, item_id, status)
    row = _load(workspace, item_id)
    _set_status(workspace, item_id, status, row["metadata"])
    _follow_experience_skill(workspace, row, active=status == "active")
    return get_memory(workspace, item_id)


def delete_memory(workspace: str, item_id: str) -> dict[str, Any]:
    from linkeemem import admin_core

    if admin_core.is_core(workspace):
        return admin_core.delete_memory(workspace, item_id)
    row = _load(workspace, item_id)
    _follow_experience_skill(workspace, row, active=False)
    connection = sqlite3.connect(memory_database(workspace))
    try:
        connection.execute("DELETE FROM memory_v2 WHERE id = ?", (row["id"],))
        if _has_table(connection, "memory_vec"):
            connection.execute("DELETE FROM memory_vec WHERE id = ?", (row["id"],))
        if _has_table(connection, "withdrawn_sources"):
            from .lifecycle import settle_withdrawals
            connection.row_factory = sqlite3.Row
            settle_withdrawals(connection, time.time())
        connection.commit()
    finally:
        connection.close()
    return {"id": row["id"], "deleted": True, "hard": True}


def _follow_experience_skill(workspace: str, row: dict[str, Any], *, active: bool) -> None:
    """技能跟着通过的经验走：归档或删除时撤下，恢复时再写回去。做不到也不影响这一步。"""
    from linkeemem import experience_skills

    metadata = row["metadata"]
    skill = str(metadata.get("skillName") or "")
    if row["kind"] != "experience" or str(metadata.get("status") or "") != "approved" or not skill:
        return
    try:
        if active:
            experience_skills.write_skill(
                workspace, skill, experience_id=row["id"],
                description=str(metadata.get("description") or ""), body=row["content"],
                keywords=_shortcut_keywords(metadata), version=version_text(metadata.get("version")),
            )
        else:
            experience_skills.unpublish(workspace, skill, experience_id=row["id"])
    except Exception:  # noqa: BLE001 - the memory is what was asked for; the skill is kept in step on a good day
        pass


def _require_pending(workspace: str, item_id: str) -> dict[str, Any]:
    row = _load(workspace, item_id)
    review = str(row["metadata"].get("status") or "pending")
    if row["kind"] != "experience" or row["status"] != "active" or review != "pending":
        raise ValueError("只有待评测的经验可以修改或驳回")
    return row


def _load(workspace: str, item_id: str) -> dict[str, Any]:
    if not item_id.strip():
        raise ValueError("缺少 id")
    database = memory_database(workspace)
    if not database.exists():
        raise ValueError("记忆不存在")
    connection = sqlite3.connect(database)
    try:
        columns = _columns(connection)
        recall_expr = "COALESCE(recall_count, 0)" if "recall_count" in columns else "0"
        last_expr = "last_recalled_at" if "last_recalled_at" in columns else "NULL"
        # 旧库和测试里手建的表可能没有这几列，缺的按空值取。
        scope_expr = "scope" if "scope" in columns else "NULL"
        updated_expr = "updated_at" if "updated_at" in columns else "created_at"
        row = connection.execute(
            f"""
            SELECT id, kind, status, content, metadata, created_at,
                   {_person_expr(columns)} AS person_name,
                   {_layer_expr(columns)} AS layer_name,
                   {recall_expr} AS recalls,
                   {last_expr} AS last_recall,
                   {scope_expr} AS scope_name,
                   {updated_expr} AS updated
            FROM memory_v2 WHERE id = ?
            """,
            (item_id,),
        ).fetchone()
        replaced_by = ""
        if row is not None:
            successor = connection.execute(
                "SELECT id FROM memory_v2 WHERE status = 'active' AND json_extract(metadata, '$.supersedes') = ? LIMIT 1",
                (row[0],),
            ).fetchone()
            replaced_by = str(successor[0]) if successor else ""
        has_vector = bool(
            row is not None
            and _has_table(connection, "memory_vec")
            and connection.execute("SELECT 1 FROM memory_vec WHERE id = ?", (row[0],)).fetchone()
        )
    finally:
        connection.close()
    if not row:
        raise ValueError("记忆不存在")
    return {
        "id": row[0],
        "kind": str(row[1] or "fact"),
        "status": str(row[2] or "active"),
        "content": str(row[3] or ""),
        "metadata": _object(row[4]),
        "created_at": row[5],
        "person": str(row[6] or ""),
        "layer": str(row[7] or "member"),
        "recall_count": int(row[8] or 0),
        "last_recalled_at": row[9],
        "scope": str(row[10] or ""),
        "updated_at": row[11],
        "replaced_by": replaced_by,
        "has_vector": has_vector,
    }


def _write_content(workspace: str, item_id: str, content: str, metadata: dict[str, Any]) -> None:
    connection = sqlite3.connect(memory_database(workspace))
    try:
        columns = _columns(connection)
        assignments = ["content = ?", "metadata = ?", "updated_at = ?"]
        params: list[Any] = [content, json.dumps(metadata, ensure_ascii=False), time.time()]
        if "content_key" in columns:
            assignments.append("content_key = ?")
            params.append(content_key(content))
        if "terms" in columns:
            assignments.append("terms = ?")
            from linkeemem.terms import vocabulary

            params.append(index_terms(content, vocabulary(memory_database(workspace), str(metadata.get("project") or ""))))
        connection.execute(
            f"UPDATE memory_v2 SET {', '.join(assignments)} WHERE id = ?",
            (*params, item_id),
        )
        # 正文变了，旧向量不再对应这段话；清掉后下次向量化会按新正文重算。
        if _has_table(connection, "memory_vec"):
            connection.execute("DELETE FROM memory_vec WHERE id = ?", (item_id,))
        connection.commit()
    finally:
        connection.close()


def _set_status(workspace: str, item_id: str, status: str, metadata: dict[str, Any]) -> None:
    now = time.time()
    # 人工恢复或重新归档后，不再按上一次自动归档的路径清除。
    metadata = dict(metadata)
    metadata.pop("archivedBy", None)
    connection = sqlite3.connect(memory_database(workspace))
    try:
        columns = _columns(connection)
        assignments = ["status = ?", "metadata = ?", "updated_at = ?"]
        params: list[Any] = [status, json.dumps(metadata, ensure_ascii=False), now]
        if "archived_at" in columns:
            assignments.append("archived_at = ?")
            params.append(now if status == "archived" else None)
        connection.execute(
            f"UPDATE memory_v2 SET {', '.join(assignments)} WHERE id = ?",
            (*params, item_id),
        )
        if status == "archived" and _has_table(connection, "withdrawn_sources"):
            from .lifecycle import settle_withdrawals
            connection.row_factory = sqlite3.Row
            settle_withdrawals(connection, now)
        connection.commit()
    finally:
        connection.close()


def _columns(connection: sqlite3.Connection) -> set[str]:
    return {str(row[1]) for row in connection.execute("PRAGMA table_info(memory_v2)")}


def _has_table(connection: sqlite3.Connection, name: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (name,),
    ).fetchone()
    return row is not None


def _person_expr(columns: set[str]) -> str:
    meta = "COALESCE(json_extract(metadata, '$.person'), json_extract(metadata, '$.agent'), '')"
    if "person" not in columns:
        return meta
    return f"COALESCE(NULLIF(person, ''), {meta})"


def _layer_expr(columns: set[str]) -> str:
    meta = "COALESCE(json_extract(metadata, '$.layer'), 'member')"
    if "layer" not in columns:
        return meta
    return f"COALESCE(NULLIF(layer, ''), {meta})"


def _like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}
