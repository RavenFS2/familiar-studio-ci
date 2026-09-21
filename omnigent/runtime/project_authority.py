"""Server-owned project authority shared by native hooks and relay tools."""

from __future__ import annotations

import json
import ntpath
import posixpath
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from omnigent.policies.builtins.orchestration import path_confined_writes
from omnigent.policies.builtins.safety import WRITE_TOOLS
from omnigent.runtime.capability_activation import (
    is_lifecycle_mutation_tool,
    is_read_only_command_call,
)
from omnigent.stores.project_governance_store import ProjectGovernanceStore

_SPAWN = frozenset(
    {
        "sys_session_send",
        "sys_session_create",
        "sys_call_async",
        "call_async",
        "spawn",
        "spawn_agent",
        "Agent",
        "Task",
        "send_message",
        "resume_agent",
    }
)
_COORDINATOR_TOOLS = frozenset(
    {
        "project_manage",
        "project_delegate",
        "task_declare",
        "task_check",
        "task_close",
        "task_list",
        "artifact_manifest",
        "delivery_receipt",
        "sys_os_read",
        "sys_os_view_image",
        "sys_os_list",
        "sys_os_glob",
        "sys_os_search",
        "sys_read_inbox",
        "sys_session_list",
        "sys_session_peek",
        "sys_session_history",
        "sys_session_get_history",
        "sys_session_get_info",
        "sys_list_models",
        "load_skill",
        "read_skill_file",
        "ToolSearch",
        "list_available_tools",
        "sys_task_result",
        "sys_task_list",
        "sys_list_agents",
        "sys_list_skills",
        "sys_read_skill",
        "sys_read_skill_file",
        "Read",
        "Glob",
        "Grep",
        "read",
        "read_file",
        "read_text_file",
        "list_directory",
        "search_files",
        "list_files",
        "view_image",
        "WebSearch",
        "WebFetch",
        "web_search",
        "sys_council_send",
        "sys_council_stage",
    }
)

_TRANSCRIPTS = frozenset(
    {"sys_session_get_history", "sys_session_history", "sys_session_peek", "sys_session_get_info"}
)
_BLIND_MESSAGES = frozenset(
    {"sys_read_inbox", "sys_task_result", "sys_council_send", "sys_council_stage"}
)
_PATH_KEYS = ("path", "file_path", "notebook_path", "filePath", "target")


def lexical_workspace_target(root: str, scope: str, path: str | None = None) -> str:
    """Resolve host-foreign ownership paths without claiming symlink attestation.

    Native host sandbox permissions remain the security boundary. The server can
    enforce lexical ownership for foreign paths; only local paths get realpath.
    """
    windows = PureWindowsPath(root).is_absolute()
    flavor = PureWindowsPath if windows else PurePosixPath
    normalize = ntpath.normpath if windows else posixpath.normpath
    base = flavor(normalize(root))
    if not base.is_absolute():
        raise ValueError("Project workspace must be absolute")
    owned = flavor(normalize(str(base / scope)))
    if not owned.is_relative_to(base):
        raise ValueError("Scope escapes project workspace")
    if path is None:
        return str(owned)
    if (
        not isinstance(path, str)
        or not path
        or path != path.strip()
        or any(ord(c) < 32 for c in path)
    ):
        raise ValueError("Invalid file path")
    candidate = flavor(path)
    if not windows and ("\\" in path or ":" in path):
        raise ValueError("File path uses another host syntax")
    resolved = flavor(normalize(str(candidate if candidate.is_absolute() else owned / candidate)))
    if not resolved.is_relative_to(owned):
        raise ValueError("File exceeds worker scope")
    return str(resolved)


def _patch_paths(arguments: dict[str, Any]) -> list[str]:
    """Extract every target and move destination, or refuse unknown formats."""
    changes = arguments.get("changes")
    if isinstance(changes, list) and changes:
        paths = []
        for change in changes:
            if not isinstance(change, dict) or not isinstance(change.get("path"), str):
                return []
            paths.append(change["path"])
            kind = change.get("kind")
            if isinstance(kind, dict) and kind.get("move_path") is not None:
                paths.append(kind["move_path"])
            if change.get("move_path") is not None:
                paths.append(change["move_path"])
        return paths
    patch = arguments.get("patch", arguments.get("input"))
    if not isinstance(patch, str):
        return []
    prefixes = ("*** Add File: ", "*** Update File: ", "*** Delete File: ", "*** Move to: ")
    return [
        line[len(prefix) :]
        for line in patch.splitlines()
        for prefix in prefixes
        if line.startswith(prefix)
    ]


def _disposable_delivery_check(
    state: dict, member: dict, conversation: Any, name: str, arguments: dict
) -> bool:
    """Permit only frozen check commands in a bound disposable delivery workspace.

    Other configured command policies and the host sandbox still apply. The
    runner also compares the candidate before/after every check; persistent
    artifact changes invalidate the check rather than granting writer authority.
    """
    from omnigent.orchestration.adaptive_delivery import packet_paths
    from omnigent.orchestration.project_work_queue import all_queue_nodes

    graph = state.get("work_queue")
    if (
        not graph
        or graph.get("version") != 2
        or name not in {"sys_os_shell", "Bash", "bash", "shell"}
    ):
        return False
    for node in all_queue_nodes(graph).values():
        if node.get("session_id") != member.get("session_id") or node["state"] not in {
            "bound",
            "running",
        }:
            continue
        reservation = state.get("reservations", {}).get(node.get("reservation_id"), {})
        if reservation.get("status") != "bound" or reservation.get("session_id") != member.get(
            "session_id"
        ):
            return False
        packet = node["packet"]
        if packet["role"] == "promoter":
            continue
        cwd = getattr(conversation, "workspace", None)
        if not isinstance(cwd, str) or lexical_workspace_target(
            cwd, "."
        ) != lexical_workspace_target(packet_paths(packet)["workspace"], "."):
            return False
        commands = [packet["acceptance"]["spec"].get("command")]
        commands.extend(p["check"]["spec"].get("command") for p in packet.get("quality_floor", []))
        return isinstance(arguments.get("command"), str) and arguments["command"] in commands
    return False


def _worker_denial(
    state: dict, member: dict, source: Any, conversation: Any, name: str, arguments: dict
) -> str | None:
    if name in _COORDINATOR_TOOLS:
        return None
    if is_read_only_command_call(name, arguments):
        return None
    if _disposable_delivery_check(state, member, conversation, name, arguments):
        return None
    delivery_packet = None
    if state.get("delivery_protocol") == 2 and (state.get("work_queue") or {}).get("version") != 2:
        return "New project writers require a frozen Outcome Contract and delivery Task Packet."
    if (state.get("work_queue") or {}).get("version") == 2:
        from omnigent.orchestration.project_work_queue import all_queue_nodes, queue_assignment

        assigned = [
            n
            for n in all_queue_nodes(state["work_queue"]).values()
            if n.get("session_id") == member.get("session_id")
            and n["state"] in {"bound", "running"}
        ]
        if len(assigned) != 1:
            return "One active delivery Task Packet is required for mutation."
        try:
            queue_assignment(assigned[0])
        except (KeyError, ValueError):
            return "Delivery Task Packet identity is invalid."
        delivery_packet = assigned[0]["packet"]
        if delivery_packet["role"] not in {"implementer", "integration_repair"}:
            return (
                "Delivery gate agents are read-only; integration effects belong to the platform."
            )
        if name not in WRITE_TOOLS and name != "apply_patch":
            return "Delivery writers require structured tools within the frozen packet scope."
    if member.get("scope") == "":
        return "This project role is read-only; return findings to the artifact owner."
    if member.get("specialization") is not None:
        from omnigent.orchestration.specializations import validate_snapshot

        if validate_snapshot(member["specialization"])["read_only"]:
            return "This specialization is read-only; return findings to the artifact owner."
    if not any(
        reservation.get("status") == "bound"
        and reservation.get("member_id") == member["id"]
        and reservation.get("session_id") == member["session_id"]
        for reservation in state.get("reservations", {}).values()
    ):
        return "Worker mutation requires an active bound dispatch; ask the supervisor to delegate."
    if name not in WRITE_TOOLS and name != "apply_patch":
        if member.get("scope") == "." and is_lifecycle_mutation_tool(name):
            return None
        return (
            "Scoped workers must use structured file tools; "
            "opaque commands require a project-wide worker."
        )
    root = source.get_conversation(state["root_session_id"])
    root_workspace = getattr(root, "workspace", None)
    cwd = getattr(conversation, "workspace", None)
    if not isinstance(root_workspace, str) or not isinstance(cwd, str):
        return "Project workspace binding is unavailable."
    if (state.get("work_queue") or {}).get("version") == 2:
        from omnigent.orchestration.adaptive_delivery import packet_paths
        from omnigent.orchestration.project_work_queue import all_queue_nodes, queue_assignment

        assigned = [
            node
            for node in all_queue_nodes(state["work_queue"]).values()
            if node.get("session_id") == member["session_id"]
            and node["state"] in {"bound", "running"}
        ]
        if len(assigned) != 1:
            return "One active delivery Task Packet is required for mutation."
        try:
            queue_assignment(assigned[0])
            root_workspace = packet_paths(assigned[0]["packet"])["root"]
        except (KeyError, ValueError):
            return "Delivery Task Packet identity is invalid."
    local = Path(root_workspace).is_absolute()
    policy = None
    owned_scope = delivery_packet["scope"] if delivery_packet is not None else member["scope"]
    try:
        lexical_allowed = lexical_workspace_target(root_workspace, owned_scope)
        if local:
            project_root = Path(root_workspace).resolve()
            allowed = (project_root / owned_scope).resolve()
            working = Path(cwd).resolve()
            if not allowed.is_relative_to(project_root) or working != allowed:
                return "Worker workspace no longer matches its project scope."
            policy = path_confined_writes(allowed_prefixes=[str(allowed)])
        elif lexical_workspace_target(cwd, ".") != lexical_allowed:
            return "Worker workspace no longer matches its project scope."
    except (OSError, ValueError):
        return "Project workspace binding is invalid."
    if name == "apply_patch":
        paths = _patch_paths(arguments)
        if not paths:
            return "Patch targets are unreadable; use structured file tools."
        calls = [{"path": path} for path in paths]
        checked_name = "sys_os_write"
    else:
        calls = [dict(arguments)]
        checked_name = name
    for call in calls:
        for key in _PATH_KEYS:
            if key in call:
                raw = call[key]
                if not isinstance(raw, str) or not raw or raw != raw.strip():
                    return "File target is invalid."
                try:
                    call[key] = lexical_workspace_target(root_workspace, owned_scope, raw)
                    if delivery_packet is not None:
                        from pathlib import PurePosixPath, PureWindowsPath

                        from omnigent.orchestration.adaptive_delivery import contains

                        flavor = (
                            PureWindowsPath
                            if PureWindowsPath(root_workspace).is_absolute()
                            else PurePosixPath
                        )
                        relative = flavor(call[key]).relative_to(flavor(root_workspace)).as_posix()
                        if not any(
                            contains(p, relative) for p in delivery_packet["write_scope"]
                        ) or any(contains(p, relative) for p in delivery_packet["exclusions"]):
                            return "File exceeds immutable Task Packet write scope."
                except ValueError as exc:
                    return str(exc)
        if not any(key in call for key in _PATH_KEYS):
            return "File target is unreadable."
        if local:
            assert policy is not None
            decision = policy(
                {"type": "tool_call", "data": {"name": checked_name, "arguments": call}}, {}
            )
            if decision["result"] != "ALLOW":
                return str(decision.get("reason", "File exceeds worker scope"))
    return None


def _unwrap(tool_name: str, args: Any) -> tuple[str, dict[str, Any]]:
    for _ in range(5):
        tool_name = tool_name.removeprefix("mcp__omnigent__")
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (TypeError, ValueError):
                args = {}
        if not isinstance(args, dict):
            args = {}
        if tool_name not in {"use_tool", "sys_use_tool"}:
            return tool_name, args
        nested = args.get("tool_name", args.get("name", args.get("tool")))
        if not isinstance(nested, str):
            return "invalid_nested_tool", {}
        tool_name, args = nested, args.get("arguments", args.get("args", {}))
    return "invalid_nested_tool", {}


def authorize_project_tool(
    conversation_store: Any,
    session_id: str,
    tool_name: str,
    args: Any,
    *,
    conversation: Any = None,
) -> str | None:
    """Return a denial reason, or None; session identity comes from server routing.

    A retired binding still resolves through the persistent membership index and
    fails closed. No policy labels, model-supplied roles or process singleton is
    used to decide authority. Store exceptions propagate rather than grant access.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str):
        # Non-SQL/custom deployments cannot create this SQL-backed organization.
        return None
    store = ProjectGovernanceStore(location)
    state = store.get_for_session(session_id)
    if state is None:
        root_id = getattr(conversation, "root_conversation_id", None)
        if isinstance(root_id, str) and root_id and root_id != session_id:
            state = store.get_for_session(root_id)
    if state is None:
        return None
    member = next((m for m in state["members"] if m.get("session_id") == session_id), None)
    if session_id != state["root_session_id"] and member is None:
        return "Project member binding retired; use the current bound session."
    name, arguments = _unwrap(tool_name, args)
    if name in _SPAWN or name.startswith("sys_spawn_"):
        return "Project hierarchy requires project_delegate; direct spawning is forbidden."
    if name == "invalid_nested_tool":
        return "Project tool wrapper could not be resolved."
    if member is not None and state.get("phase") == "blind":
        if name in _BLIND_MESSAGES:
            return (
                "Blind council proposals must remain independent; "
                "read project_manage for your phase."
            )
        if name in _TRANSCRIPTS:
            target = arguments.get("conversation_id", arguments.get("session_id"))
            if target != session_id:
                return "Peer transcripts are unavailable until the blind round completes."
    if member is not None and member["role"] == "worker":
        return _worker_denial(state, member, conversation_store, conversation, name, arguments)
    if name in _COORDINATOR_TOOLS:
        return None
    if is_lifecycle_mutation_tool(name) and is_read_only_command_call(name, arguments):
        return None
    return "Project coordinators are read-only; delegate implementation with project_delegate."
