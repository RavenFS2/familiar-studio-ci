"""Kiro-native tool-approval mirror (TUI ACP recorder -> web elicitation)."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from omnigent.kiro_native_bridge import acp_record_path, send_kiro_permission_verdict

_logger = logging.getLogger(__name__)

#: How many times to try handing a policy verdict to the kiro TUI before asking
#: a human instead.
#:
#: The delivery guard's readiness poll (30s) is not a verdict on the request --
#: it is a snapshot of a terminal that may simply be busy. Observed live on
#: 2026-08-31: the guard gave up on a large wrapped approval prompt, and minutes
#: later that same prompt was still on the pane, still focused on the
#: one-time-allow row, and every guard condition passed. The prompt was waiting
#: for an Enter that the old code was never going to send again.
#:
#: Retrying is safe because each attempt re-runs the WHOLE guard, including the
#: tool-line/title comparison: an attempt can only ever deliver to the exact
#: request the verdict was computed for. If kiro has moved on, the guard fails
#: again and the human card below is the backstop.
_VERDICT_DELIVERY_ATTEMPTS = 3

_POLL_INTERVAL_S = 0.4
_POST_TIMEOUT_S = 86400.0
_PREVIEW_MAX = 1024
#: How many tool-call announcements to remember while waiting for the
#: permission requests that refer to them.
_TOOL_CALL_CACHE_MAX = 64

#: The only Kiro tool with a VERIFIED mapping onto an Omnigent tool name:
#: its shell call carries the real command, so shell-command policies judge
#: what Kiro is actually about to run. Every other tool asks a human.
_POLICY_MAPPED_TOOL = "shell"

_SUPPORTED_ACCEPT_OPTION = "allow_once"
_SUPPORTED_DECLINE_OPTION = "reject_once"


@dataclass(frozen=True)
class KiroPermissionRequest:
    """A parsed Kiro ``session/request_permission`` request."""

    request_id: str
    tool_call_id: str
    title: str
    accept_option_id: str
    decline_option_id: str

    @property
    def preview(self) -> str:
        return self.title[:_PREVIEW_MAX]


@dataclass(frozen=True)
class KiroToolCall:
    """The tool call a permission request is asking about.

    Kiro announces the call in a ``session/update`` BEFORE asking permission
    for it, and only that announcement carries what a policy needs to judge:
    the tool's real name (``_meta.kiro.toolName``) and, for a shell call, the
    command itself. The permission request carries only a human title, so the
    two have to be correlated by ``toolCallId`` — which is why the mirror
    tracks announcements rather than reading the request alone.
    """

    tool_call_id: str
    tool_name: str
    command: str | None


#: Judges one tool call against the session's TOOL_CALL policies and returns
#: ``"allow"`` / ``"deny"`` / ``"ask"``. ``"ask"`` (and anything unrecognized)
#: keeps the human elicitation card, so a failing or absent evaluator can only
#: ever add a prompt, never remove one.
KiroPolicyEvaluator = Callable[[KiroToolCall], Awaitable[str]]


@dataclass(frozen=True)
class _PermissionEvent:
    """One parsed permission event from Kiro's ACP recorder."""

    kind: str
    request_id: str
    permission: KiroPermissionRequest | None = None


@dataclass(frozen=True)
class _PendingPermission:
    """One Kiro permission currently parked in the web UI."""

    elicitation_id: str
    task: asyncio.Task[None]


def kiro_permission_elicitation_id(session_id: str, request_id: str) -> str:
    """Return the deterministic Omnigent elicitation id for a Kiro request."""
    digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:16]
    return f"elicit_kiro_{session_id}_{digest}"


def _consume_task_result(task: asyncio.Task[None]) -> None:
    """Retrieve task exceptions so cancelled loser tasks do not warn."""
    with contextlib.suppress(asyncio.CancelledError):
        task.exception()


def parse_permission_request(message: dict[str, object]) -> KiroPermissionRequest | None:
    """Parse a Kiro ACP ``session/request_permission`` message."""
    if message.get("method") != "session/request_permission":
        return None
    request_id = message.get("id")
    if not isinstance(request_id, str) or not request_id:
        return None
    params = message.get("params")
    if not isinstance(params, dict):
        return None
    tool_call = params.get("toolCall")
    if not isinstance(tool_call, dict):
        return None
    tool_call_id = tool_call.get("toolCallId")
    if not isinstance(tool_call_id, str) or not tool_call_id:
        return None
    title = tool_call.get("title")
    if not isinstance(title, str) or not title.strip():
        return None
    options = params.get("options")
    if not isinstance(options, list):
        return None
    accept_option_id: str | None = None
    decline_option_id: str | None = None
    for option in options:
        if not isinstance(option, dict):
            continue
        option_id = option.get("optionId")
        kind = option.get("kind")
        if not isinstance(option_id, str) or not isinstance(kind, str):
            continue
        if kind == _SUPPORTED_ACCEPT_OPTION:
            accept_option_id = option_id
        elif kind == _SUPPORTED_DECLINE_OPTION:
            decline_option_id = option_id
    if not accept_option_id or not decline_option_id:
        return None
    return KiroPermissionRequest(
        request_id=request_id,
        tool_call_id=tool_call_id,
        title=title.strip(),
        accept_option_id=accept_option_id,
        decline_option_id=decline_option_id,
    )


def parse_tool_call_update(message: dict[str, object]) -> KiroToolCall | None:
    """Parse a Kiro ACP ``session/update`` that announces a tool call.

    Returns ``None`` for every other update kind, so the caller can feed it
    the same record stream it already reads for permission requests.

    :param message: One decoded ACP message from the recorder.
    :returns: The announced tool call, or ``None``.
    """
    if message.get("method") != "session/update":
        return None
    params = message.get("params")
    if not isinstance(params, dict):
        return None
    update = params.get("update")
    if not isinstance(update, dict) or update.get("sessionUpdate") != "tool_call":
        return None
    tool_call_id = update.get("toolCallId")
    if not isinstance(tool_call_id, str) or not tool_call_id:
        return None
    meta = update.get("_meta")
    meta = meta if isinstance(meta, dict) else {}
    kiro_meta = meta.get("kiro")
    kiro_meta = kiro_meta if isinstance(kiro_meta, dict) else {}
    tool_name = kiro_meta.get("toolName")
    if not isinstance(tool_name, str) or not tool_name:
        return None
    raw_input = update.get("rawInput")
    raw_input = raw_input if isinstance(raw_input, dict) else {}
    command = raw_input.get("command")
    command = command if isinstance(command, str) and command.strip() else None
    return KiroToolCall(tool_call_id=tool_call_id, tool_name=tool_name, command=command)


def _permission_result_request_id(message: dict[str, object]) -> str | None:
    """Return the request id for a Kiro permission response message."""
    request_id = message.get("id")
    if not isinstance(request_id, str) or not request_id:
        return None
    result = message.get("result")
    if not isinstance(result, dict):
        return None
    outcome = result.get("outcome")
    if not isinstance(outcome, dict):
        return None
    option_id = outcome.get("optionId")
    return request_id if isinstance(option_id, str) and option_id else None


def _decode_acp_message(record: object) -> dict[str, object] | None:
    """Decode the JSON-RPC message from one Kiro recorder line."""
    if not isinstance(record, dict):
        return None
    message = record.get("msg")
    if isinstance(message, str):
        try:
            message = json.loads(message)
        except ValueError:
            return None
    return message if isinstance(message, dict) else None


def _read_new_permission_events(
    record_file: Path, offset: int
) -> tuple[list[_PermissionEvent], int, dict[str, KiroToolCall]]:
    """Read complete Kiro ACP recorder lines after *offset*.

    :returns: The permission events, the new offset, and the tool-call
        announcements seen in this batch keyed by ``toolCallId`` — a
        permission request carries only a human title, so its subject has
        to be recovered from the announcement that preceded it.
    """
    try:
        size = record_file.stat().st_size
    except OSError:
        return [], offset, {}
    if size < offset:
        offset = 0
    if size == offset:
        return [], offset, {}
    try:
        with record_file.open("rb") as handle:
            handle.seek(offset)
            data = handle.read(size - offset)
    except OSError:
        return [], offset, {}
    last_nl = data.rfind(b"\n")
    if last_nl == -1:
        return [], offset, {}
    consumed = data[: last_nl + 1]
    new_offset = offset + len(consumed)
    events: list[_PermissionEvent] = []
    tool_calls: dict[str, KiroToolCall] = {}
    for raw in consumed.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            record = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            continue
        message = _decode_acp_message(record)
        if message is None:
            continue
        tool_call = parse_tool_call_update(message)
        if tool_call is not None:
            tool_calls[tool_call.tool_call_id] = tool_call
            continue
        permission = parse_permission_request(message)
        if permission is not None:
            events.append(_PermissionEvent("request", permission.request_id, permission))
            continue
        response_id = _permission_result_request_id(message)
        if response_id is not None:
            events.append(_PermissionEvent("response", response_id, None))
    return events, new_offset, tool_calls


async def supervise_kiro_permission_mirror(
    *,
    base_url: str,
    headers: dict[str, str],
    session_id: str,
    bridge_dir: Path,
    auth: httpx.Auth | None = None,
    poll_interval_s: float = _POLL_INTERVAL_S,
    evaluate_policy: KiroPolicyEvaluator | None = None,
) -> None:
    """Tail Kiro's TUI ACP recorder and mirror approvals to web elicitations.

    With *evaluate_policy* wired, a request whose subject the policy explicitly
    allows is answered straight away and never becomes a card. Kiro is the one
    native harness with no Omnigent policy hook of its own, so without this
    every tool call it makes — however routine — costs a human a click, which
    is not a safety property, just noise. Anything the policy does not
    explicitly allow or deny still goes to a human exactly as before.

    :param evaluate_policy: Judges the announced tool call; ``None`` keeps the
        original always-ask behaviour.
    """
    record_file = acp_record_path(bridge_dir)
    try:
        offset = record_file.stat().st_size
    except OSError:
        offset = 0
    pending: dict[str, _PendingPermission] = {}
    # Announcements arrive before the permission request that refers to them,
    # and a request only names a title, so keep the last few announcements
    # around to recover its subject. Bounded: a long session must not grow this
    # without limit, and an announcement older than the window is one whose
    # request already came and went.
    tool_calls: dict[str, KiroToolCall] = {}
    timeout = httpx.Timeout(_POST_TIMEOUT_S, connect=10.0)
    from omnigent.cli_auth import open_server_client

    async with open_server_client(base_url, headers=headers, auth=auth, timeout=timeout) as client:
        while True:
            try:
                events, offset, batch_tool_calls = await asyncio.to_thread(
                    _read_new_permission_events, record_file, offset
                )
                tool_calls.update(batch_tool_calls)
                if len(tool_calls) > _TOOL_CALL_CACHE_MAX:
                    for stale in list(tool_calls)[: len(tool_calls) - _TOOL_CALL_CACHE_MAX]:
                        tool_calls.pop(stale, None)
                # Reap finished delivery tasks so a completed or failed web verdict
                # frees the single-prompt slot. Without this, a keystroke-delivery
                # failure would leave the slot occupied forever and silently block
                # every later prompt from the web mirror. A late matching response
                # event then finds no pending entry and is safely ignored.
                for done_id in [rid for rid, entry in pending.items() if entry.task.done()]:
                    pending.pop(done_id, None)
                resolved_in_batch = {
                    event.request_id for event in events if event.kind == "response"
                }
                for event in events:
                    if event.kind == "request":
                        if (
                            pending
                            or event.permission is None
                            or event.request_id in resolved_in_batch
                        ):
                            continue
                        elicitation_id = kiro_permission_elicitation_id(
                            session_id, event.request_id
                        )
                        task = asyncio.create_task(
                            _run_one_permission(
                                client,
                                session_id=session_id,
                                bridge_dir=bridge_dir,
                                permission=event.permission,
                                elicitation_id=elicitation_id,
                                evaluate_policy=evaluate_policy,
                                tool_call=tool_calls.get(event.permission.tool_call_id),
                            ),
                            name=f"kiro-permission-{event.request_id}",
                        )
                        task.add_done_callback(_consume_task_result)
                        pending[event.request_id] = _PendingPermission(elicitation_id, task)
                    else:
                        entry = pending.pop(event.request_id, None)
                        if entry is None:
                            continue
                        if not entry.task.done():
                            await _post_external_elicitation_resolved(
                                client, session_id, entry.elicitation_id
                            )
                            entry.task.cancel()
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.exception(
                    "kiro permission mirror poll failed; session=%s bridge_dir=%s",
                    session_id,
                    bridge_dir,
                )
            await asyncio.sleep(poll_interval_s)


async def _policy_verdict(
    evaluate_policy: KiroPolicyEvaluator | None,
    tool_call: KiroToolCall | None,
    *,
    session_id: str,
) -> str:
    """Judge one permission request, failing back to asking a human.

    Returns ``"ask"`` — the pre-existing behaviour — whenever there is nothing
    trustworthy to judge: no evaluator wired, no announcement correlated to
    this request, a tool whose name has no verified mapping onto an Omnigent
    tool, a shell call with no command, or an evaluator that raised. Guessing a
    mapping would be worse than asking: an invented tool name can match no
    configured policy and then default to ALLOW server-side, turning an
    unreviewed action into a silent approval.

    :param evaluate_policy: The session's policy evaluator, or ``None``.
    :param tool_call: The announcement this request refers to, or ``None``.
    :param session_id: Owning session id, for log context.
    :returns: ``"allow"``, ``"deny"`` or ``"ask"``.
    """
    if evaluate_policy is None or tool_call is None:
        return "ask"
    if tool_call.tool_name != _POLICY_MAPPED_TOOL:
        _logger.info(
            "kiro tool %r has no verified policy mapping; asking instead of guessing (session=%s)",
            tool_call.tool_name,
            session_id,
        )
        return "ask"
    if not tool_call.command:
        # Evaluating an empty command would ask the policies to judge something
        # they never see; a name-only ALLOW rule could then approve anything.
        _logger.info(
            "kiro shell call carries no command; asking instead of evaluating nothing "
            "(session=%s)",
            session_id,
        )
        return "ask"
    try:
        verdict = await evaluate_policy(tool_call)
    except Exception:
        _logger.warning(
            "kiro policy evaluation failed; asking a human (session=%s)",
            session_id,
            exc_info=True,
        )
        return "ask"
    return verdict if verdict in {"allow", "deny"} else "ask"


async def _run_one_permission(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    bridge_dir: Path,
    permission: KiroPermissionRequest,
    elicitation_id: str,
    evaluate_policy: KiroPolicyEvaluator | None = None,
    tool_call: KiroToolCall | None = None,
) -> None:
    """Park one Kiro permission request on the server and deliver the verdict.

    A policy verdict of ``allow`` / ``deny`` is delivered straight to the TUI
    and never reaches a human; everything else parks a card as before.

    If that TUI delivery fails, the request FALLS BACK to the human card rather
    than ending here. The delivery guard is right to refuse to type into a
    prompt it cannot positively identify, but abandoning the request afterwards
    left kiro parked on its approval prompt with nothing on its way — no
    keystroke coming, and no card for anyone to answer. The worker then hung
    until the session was killed, silently: the only trace was one ERROR line in
    the runner log. Three separate sessions died that way (2026-08-29, -30, -31,
    the last one costing a benchmark task its whole deliverable) before the
    pattern was recognised. A verdict we cannot deliver is exactly the situation
    a human card exists for.
    """
    undelivered_verdict: str | None = None
    verdict = await _policy_verdict(evaluate_policy, tool_call, session_id=session_id)
    if verdict in {"allow", "deny"}:
        action = "accept" if verdict == "allow" else "decline"
        for attempt in range(1, _VERDICT_DELIVERY_ATTEMPTS + 1):
            try:
                await asyncio.to_thread(
                    send_kiro_permission_verdict,
                    bridge_dir,
                    action=action,
                    expected_title=permission.title,
                )
            except RuntimeError:
                last = attempt == _VERDICT_DELIVERY_ATTEMPTS
                _logger.warning(
                    "could not deliver policy %s verdict for kiro request %s on "
                    "attempt %d/%d; %s (session=%s)",
                    verdict,
                    permission.request_id,
                    attempt,
                    _VERDICT_DELIVERY_ATTEMPTS,
                    "asking a human instead" if last else "retrying",
                    session_id,
                    exc_info=last,
                )
                if last:
                    undelivered_verdict = verdict
                    break  # fall through to the elicitation path below
            else:
                return
    # Name the fallback on the card itself. Otherwise the human sees an ordinary
    # approval request and has no way to know that policy already decided this
    # one and only the keystroke failed — which is the difference between
    # "answer it" and "something is wrong with the kiro pane".
    if undelivered_verdict is None:
        message = f"Kiro wants approval for {permission.preview}"
    elif undelivered_verdict == "deny":
        # Say plainly that this card cannot widen the verdict, so the human
        # is not left thinking their Accept was ignored by a bug.
        message = (
            f"Policy DENIED this and the verdict could not be delivered to the "
            f"Kiro terminal. Answering here cannot allow it — the call is "
            f"declined either way: {permission.preview}"
        )
    else:
        message = (
            f"Policy already ALLOWed this, but the verdict could not be "
            f"delivered to the Kiro terminal — answer it here: "
            f"{permission.preview}"
        )
    payload = {
        "elicitation_id": elicitation_id,
        "agent": "Kiro",
        "policy_name": "kiro_native_permission",
        "operation_type": "tool",
        "message": message,
        "content_preview": permission.preview,
    }
    try:
        response = await client.post(
            f"/v1/sessions/{session_id}/hooks/native-permission-request",
            json=payload,
        )
    except httpx.HTTPError:
        _logger.exception("kiro permission hook POST failed; session=%s", session_id)
        return
    if response.status_code >= 400:
        _logger.warning(
            "kiro permission hook rejected: status=%s body=%s",
            response.status_code,
            response.text[:512],
        )
        return
    if not response.content:
        return
    try:
        result = response.json()
    except ValueError:
        _logger.warning("kiro permission hook returned non-JSON: %s", response.text[:512])
        return
    action = result.get("action") if isinstance(result, dict) else None
    if action not in {"accept", "decline", "cancel"}:
        return
    if undelivered_verdict == "deny" and action == "accept":
        # This card exists because a keystroke failed, not because the policy
        # became advisory. Before the fallback existed a denied call simply
        # never ran; letting the guard's failure widen the decision would make
        # a delivery fault the thing that grants permission.
        _logger.warning(
            "human accepted a kiro request policy denied; delivering decline "
            "instead (request=%s session=%s)",
            permission.request_id,
            session_id,
        )
        action = "decline"
    for attempt in range(1, _VERDICT_DELIVERY_ATTEMPTS + 1):
        try:
            await asyncio.to_thread(
                send_kiro_permission_verdict,
                bridge_dir,
                action=action,
                expected_title=permission.title,
            )
        except RuntimeError:
            # The same drop that stranded a policy verdict strands a human
            # one: kiro is parked on the prompt with nothing on its way.
            last = attempt == _VERDICT_DELIVERY_ATTEMPTS
            _logger.warning(
                "could not deliver the human %s verdict for kiro request %s on "
                "attempt %d/%d; %s (session=%s)",
                action,
                permission.request_id,
                attempt,
                _VERDICT_DELIVERY_ATTEMPTS,
                "giving up" if last else "retrying",
                session_id,
                exc_info=last,
            )
            if last:
                return
        else:
            return


async def _post_external_elicitation_resolved(
    client: httpx.AsyncClient, session_id: str, elicitation_id: str
) -> None:
    """Tell the server the native Kiro TUI answered a pending prompt."""
    try:
        response = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "external_elicitation_resolved",
                "data": {"elicitation_id": elicitation_id},
            },
            timeout=10.0,
        )
        if response.status_code >= 400:
            _logger.warning(
                "kiro external_elicitation_resolved rejected: status=%s body=%s",
                response.status_code,
                response.text[:512],
            )
    except httpx.HTTPError:
        _logger.exception("kiro external_elicitation_resolved POST failed")


__all__ = [
    "KiroPermissionRequest",
    "kiro_permission_elicitation_id",
    "parse_permission_request",
    "supervise_kiro_permission_mirror",
]
