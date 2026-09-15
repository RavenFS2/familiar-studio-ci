"""Chat tools for a durable project council and its specialist team."""

from typing import Any

from omnigent.tools.base import Tool


class ProjectManageTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "project_manage"

    @classmethod
    def description(cls) -> str:
        return (
            "Prepare and govern a project in the existing chat. Read/catalog, then preflight "
            "the selected routes before accepting a roster. preflight payload {routes:[name]} "
            "checks this host; unknown auth is not proof of readiness. On provider failure, "
            "catalog also lists global specializations and their required tools. For worker "
            "members, set task_kind to a catalog specialization id and route to auto to let "
            "the server select a compatible declared worker, or pin a compatible route. "
            "The server persists the versioned specialization; do not supply its snapshot. "
            "Select task kinds autonomously from the project goal and accepted artifacts. "
            "the chair may revise to an available allowed route preserving independent families. "
            "start/revise payload: passport {goal,outcome,scope_in,scope_out,acceptance,tools,"
            "environment,first_milestone}, members [{id,role,route,supervisor_id,charter,scope}], "
            "limits {max_active,max_dispatches,max_per_account,time_budget_seconds?}. "
            "Roles: product,technical,delivery "
            "(exactly one each, distinct configured model families), manager,worker. "
            "Council supervisors are null; other members name their superior. Scope is a relative "
            "directory within the project workspace. Use catalog routes, not invented models. "
            "read returns a bounded overview by default; read payload section may be proposals, "
            "discussion, decision, members, reservations, passport, or memory. Read large "
            "sections separately; use payload key to retrieve one truncated proposal, "
            "discussion, or passport field. Never inspect internal MCP cache files. "
            "propose {text} is a blind council submission of at most 6000 characters; "
            "discuss {text,objection} follows all "
            "three proposals; decide {summary,resolutions:{discussion_id:text}} follows three "
            "discussions; resolutions contains ONLY objection=true discussion ids, or {} "
            "when there are no objections. remember {text} preserves your project-local memory. "
            "release {reservation_id} frees a dispatch with persisted completion output. "
            "abandon {reservation_id,reason} explicitly frees a terminal bound dispatch that "
            "cannot produce completion output and preserves the reason for audit; never use it "
            "for an active child. Mutations require expected_revision from read. Independent "
            "release/abandon calls may share that snapshot; changed targets or authority require "
            "a fresh read. Explain proposals and decisions to the user as chat, "
            "never ask the user to author JSON. Use project_delegate to assign accepted members."
            " After the decision, use queue_schema to inspect the adaptive contract, then "
            "queue_publish payload {contract,nodes}; the server atomically creates/starts its "
            "parent Task. Do not start another parent beforehand. Assign at least one writer "
            "and an independent read-only reviewer/QA, disjoint scopes and vertical milestones. "
            "Legacy payload {nodes} retains queue v1 behavior for compatibility. "
            "The server creates each Task before dispatch, rejects cycles, and unlocks "
            "dependencies only from platform-observed acceptance. queue_run starts ready "
            "independent work without waiting for completion; Jarvis automatically refills "
            "on metadata observation, including after restart. queue_read shows progress; "
            "queue_pause payload {paused:true} stops new launches; false resumes. "
            "queue_read pages 10 nodes with {offset:10}, or returns exact {node_id:...}; "
            "add queue_id to read a retired graph. After active work is reconciled, queue_retire "
            "cancels unstarted tasks and preserves the graph, allowing explicit replanning "
            "and queue_publish (up to 16 retained graphs per project). Never retry "
            "an uncertain launch; inspect its existing reservation and Task."
            " queue_reconcile {node_id} creates a read-only canonical inspection Task after "
            "the original dispatch is fenced. queue_propose {contract,nodes} records a visible "
            "diff at a paused checkpoint before queue_retire/queue_publish of a revision. "
            "queue_reject_proposal rejects that diff without changing active Tasks. "
            "Reconciliation runs only after "
            "the original dispatch is fenced and terminal; it never replays or accepts it. "
            " queue_integration_repair {node_id} creates an owner repair Task with fresh review. "
            " queue_repair {node_id,instruction} proposes a bounded repair only while paused "
            "at an idle checkpoint; it preserves old Tasks, evidence and the two-repair bound."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "action": {
                            "type": "string",
                            "enum": [
                                "catalog",
                                "preflight",
                                "read",
                                "start",
                                "revise",
                                "propose",
                                "discuss",
                                "decide",
                                "remember",
                                "release",
                                "abandon",
                                "queue_publish",
                                "queue_read",
                                "queue_run",
                                "queue_pause",
                                "queue_retire",
                                "queue_review_submit",
                                "queue_repair",
                                "queue_integration_repair",
                                "queue_reconcile",
                                "queue_propose",
                                "queue_reject_proposal",
                                "queue_review_read",
                                "queue_schema",
                            ],
                        },
                        "payload": {"type": "object", "additionalProperties": True},
                        "expected_revision": {
                            "type": "integer",
                            "minimum": 0,
                            "description": (
                                "Required for every mutation; start uses 0. "
                                "Read first for other actions."
                            ),
                        },
                    },
                    "required": ["action"],
                    "additionalProperties": False,
                },
            },
        }


class ProjectDelegateTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "project_delegate"

    @classmethod
    def description(cls) -> str:
        return (
            "Launch or continue one assigned project member through the existing worker harness. "
            "Council can run during preparation; development waits for a decision. Only the "
            "assigned superior or project chair can dispatch. Preserves member identity and "
            "memory, enforces accepted concurrency/account budgets. Returns a normal child "
            "session handle and reservation id without waiting for completion. Launch all "
            "ready independent members within accepted capacity before waiting; independent "
            "delegations may share the read revision. Do not serialize a wave by awaiting "
            "each member immediately after launch. Give each member its own bounded task, "
            "scope and acceptance; wait for required dependency evidence before assigning "
            "dependent work. As a member finishes, collect its result and free its reservation, "
            "then fill the available slot with ready work without waiting for unrelated members. "
            "Await sys_task_result with task_id, work_id "
            "and wait_seconds=60; do not repeatedly poll result/inbox. Release the reservation "
            "via project_manage once the session is idle. If the terminal child has no persisted "
            "completion output, use project_manage abandon with a factual reason. "
            "Overlapping worker scopes must serialize. "
            "An uncertain launch must be reconciled by session history, never blindly retried."
        )

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "member_id": {"type": "string"},
                        "input": {"type": "string", "maxLength": 16000},
                        "expected_revision": {"type": "integer", "minimum": 0},
                    },
                    "required": ["member_id", "input", "expected_revision"],
                    "additionalProperties": False,
                },
            },
        }
