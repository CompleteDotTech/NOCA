#!/usr/bin/env python3
# SPDX-FileCopyrightText: 2026 CompleteDotTech
# SPDX-License-Identifier: Apache-2.0
"""Interactive desktop client of the standalone NOCA agent's JSON CLI."""
import argparse
from datetime import datetime
import json
import re
import secrets
import select
import subprocess
import sys
import termios
import time

import noca_ipc


def safe(text):
    return "".join(c for c in text if c.isprintable() or c in "\n\t")


def invoke(command, task, action, *args):
    argv = [*command(action), "--task-id", task, *args]
    process = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
    try:
        reply = json.loads(process.stdout)
    except json.JSONDecodeError:
        raise ValueError(f"No valid response from NOCA (exit {process.returncode}).") from None
    if not isinstance(reply, dict):
        raise ValueError("Unexpected response from NOCA.")
    if process.returncode or reply.get("ok") is not True:
        error = reply.get("error") or {}
        raise ValueError(safe(str(error.get("message") or error.get("code") or "Request failed.")))
    data = reply.get("data")
    if (not isinstance(data, dict) or reply.get("command") != action or reply.get("task_id") != task
            or (action in ("run", "result", "resume") and data.get("task_id") != task)):
        raise ValueError("Unexpected task response. No further action sent.")
    return data


def valid_id(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", value)


def describe_action(action):
    if isinstance(action, dict) and action.get("action") == "click":
        target = action.get("target")
        point = target.get("point") if isinstance(target, dict) else None
        if (isinstance(point, dict) and point.get("space") == "capture_px"
                and set(action) == {"action", "target"} and set(target) == {"point"}
                and set(point) == {"space", "x", "y"}
                and all(type(point[k]) in (int, float) for k in ("x", "y"))):
            return f'Click at ({point["x"]}, {point["y"]}) in the screenshot'
    return json.dumps(action, ensure_ascii=True)


def observed_states(data):
    """A later action can also use the state returned by an earlier action."""
    states = {}
    for step in data.get("steps", []):
        for obs in step.get("observations", []):
            result = obs.get("result") or {}
            # The optional screenshot parser wraps the controller response; the
            # parser's own output is not the source of state or expiry data.
            if isinstance(result, dict) and isinstance(result.get("observation"), dict):
                result = result["observation"]
            body = result.get("data") if isinstance(result, dict) else None
            if not isinstance(body, dict):
                continue
            state = body.get("state")
            header = state.get("header") if isinstance(state, dict) else None
            if isinstance(header, dict) and header.get("state_id"):
                states[header["state_id"]] = state.get("geometry"), header.get("expires_at")
            successor = body.get("final_successor")
            if (isinstance(successor, dict) and successor.get("state_id")
                    and successor["state_id"] == body.get("final_successor_state_id")):
                states[successor["state_id"]] = (successor.get("visual") or {}).get("geometry"), None
    return states


def describe_calls(data, calls):
    """Display all proposed arguments. Resolve only the matching saved screenshot."""
    states = observed_states(data)
    lines, expires = [], []
    for index, call in enumerate(calls, 1):
        if not isinstance(call.get("args"), dict) or not isinstance(call.get("tool"), str) or not call["tool"]:
            raise ValueError("Incomplete approval request. Task left waiting.")
        args = call["args"].copy()
        label = ""
        if call["tool"] == "computer_action":
            geometry, value = states.get(args.get("state_id"), (None, None))
            if geometry:
                args.pop("state_id")
                label = " on " + safe(str(geometry.get("display_id") or "combined desktop"))
            else:
                label = " (display unavailable)"
            if value:
                moment = datetime.fromisoformat(value)
                if moment.tzinfo is None:
                    raise ValueError("Cannot verify screenshot expiry.")
                expires.append(moment.timestamp())
            else:
                label += " · Expiry unavailable. The controller checks state on execution."
        if call["tool"] == "computer_action" and args.get("actions"):
            actions = args.pop("actions")
            if not isinstance(actions, list):
                raise ValueError("Cannot display the proposed actions.")
            lines.append(f"  {index}. Desktop input{label}")
            for action in actions:
                lines.append("     " + describe_action(action))
            if args:
                lines.append("     " + json.dumps(args))
        else:
            lines.append(f"  {index}. {json.dumps(call['tool'])}{label}  {json.dumps(args)}")
    return "\n".join(lines), min(expires, default=None)


def read_response(channel, approval):
    """Only the originating prompt submits a response, whichever UI answered first."""
    field = "decision" if approval else "answer"
    print("Decision > " if approval else "Answer > ", end="", flush=True)
    if channel is not None:
        ready, _, _ = select.select([sys.stdin, channel], [], [])
        if channel in ready:
            response = noca_ipc.receive(channel)
            if response is not None:
                print("Received a reply from the tray.")
                if not isinstance(response, dict) or set(response) != {field} or not isinstance(response[field], str):
                    raise ValueError("Invalid tray response. Task left waiting.")
                reply = response[field].strip()
                if sys.stdin in ready and sys.stdin.readline().strip() != reply:
                    print("Different replies arrived together. No response sent.")
                    return ""
                if sys.stdin.isatty():
                    termios.tcflush(sys.stdin, termios.TCIFLUSH)
                return reply
            # The tray exited. The same decision is still available in this terminal.
    return sys.stdin.readline().strip()


def expired(expires):
    return expires is not None and time.time() >= expires


def review(data, row, can_refresh):
    payload = row["payload"]
    calls = payload.get("approvals", [])
    if not isinstance(calls, list) or not isinstance(payload.get("question"), str):
        raise ValueError("Invalid request. Task left waiting.")
    question = safe(json.dumps(payload["question"], ensure_ascii=False))
    details, expires = describe_calls(data, calls)
    query = safe(json.dumps(data.get("query", data["task_id"]), ensure_ascii=False))
    request = dict(task=data["task_id"], question=f"Task  {query}\n\nNOCA asks  {question}",
                   details=details, approval=bool(calls),
                   expires=expires, refresh=bool(can_refresh and expires is not None))
    print("\nNOCA asks", question)
    if details:
        print(details)
    if sys.stdin.isatty():
        termios.tcflush(sys.stdin, termios.TCIFLUSH)
    channel = noca_ipc.open_review(request)
    try:
        if not calls:
            print("Enter an answer or leave blank to come back later.")
            answer = read_response(channel, False)
            return ("answer", answer) if answer else None
        while True:
            if expired(expires):
                print("The screenshot expired. The old action cannot be approved.")
                if can_refresh:
                    print("Use refresh to ask NOCA to look again and request a fresh decision.")
                choices = ["refresh", "deny"] if can_refresh else ["deny"]
            else:
                choices = ["approve", "deny"]
                if expires is not None:
                    print(f"Screenshot expires in {max(0, int(expires - time.time()))} seconds.")
            print("Choose " + " / ".join([*choices, "later"]) + " for this request. Enter leaves it pending.")
            choice = read_response(channel, True).lower()
            if choice in ("", "later"):
                return None
            if choice == "approve" and expired(expires):
                continue
            if choice in choices or (choice == "refresh" and can_refresh and expired(expires)):
                return "decision", choice
            print("No decision sent.")
    finally:
        if channel is not None:
            channel.close()


def answer_pending(command, data):
    task = data["task_id"]
    inputs = [r for r in data["requests"] if r["kind"] == "input" and r["status"] in ("pending", "answered")]
    pending = [r for r in inputs if r["status"] == "pending"]
    if not pending:
        raise ValueError("NOCA reported awaiting input without a pending request. Check the saved task.")
    for row in pending:
        if not valid_id(row.get("id")) or row["payload"].get("request_id") != row["id"]:
            raise ValueError("Cannot identify this request. Task left waiting.")
        response = review(data, row, len(inputs) == 1 and not (data.get("checkpoint") or {}).get("recovery"))
        if response is None:
            return False
        if response == ("decision", "refresh"):
            # Native replan replaces all outstanding inputs, including answered ones.
            current = invoke(command, task, "result")
            if (current.get("status") != "awaiting_input" or data.get("revision") is None
                    or current.get("revision") != data["revision"] or current.get("requests") != data["requests"]):
                raise ValueError(f"Task changed. No refresh sent. Check /resume {task}")
            receipt = invoke(command, task, "replan", "--message",
                             "The screenshot expired. Check current progress and take a fresh screenshot "
                             "before proposing any new input. Do not repeat completed actions.")
            if receipt.get("kind") != "replan" or receipt.get("status") != "pending":
                raise ValueError("Could not confirm the replan. No resume sent.")
        else:
            field, value = response
            receipt = invoke(command, task, "respond", "--request-id", row["id"], f"--{field}={value}")
            if (receipt.get("id") != row["id"] or receipt.get("status") != "answered"
                    or receipt.get("response") != {field: value}):
                raise ValueError("Could not confirm the response. No resume sent.")
    return True


def ready_to_resume(data):
    """A response or control can persist even when its subsequent resume failed."""
    if data["status"] in ("paused", "interrupted"):
        return True
    if data["status"] != "awaiting_input":
        return False
    rows = data["requests"]
    if any(r["kind"] == "replan" and r["status"] == "pending" for r in rows):
        return not (data.get("checkpoint") or {}).get("recovery")
    inputs = [r["status"] for r in rows if r["kind"] == "input"]
    return "answered" in inputs and "pending" not in inputs


def task_prompt(command, line, *, prefix="Use only computer_use. Discover the available displays before acting. "):
    """command(action) returns the configured argv up to and including the native subcommand."""
    if line == "/resume" or line.startswith("/resume "):
        task = line.partition(" ")[2].strip()
        if not valid_id(task):
            return "Use /resume followed by the NOCA task ID."
        data = invoke(command, task, "result")
        print("Saved task", safe(json.dumps(data.get("query", task), ensure_ascii=False)))
        if (data.get("checkpoint") or {}).get("approve_tools"):
            print("This saved task has tool pre-approval. NOCA applies any required recovery review.")
        if ready_to_resume(data):
            print("Resuming", task, flush=True)
            data = invoke(command, task, "resume")
    elif line.startswith("/") or line.lower() in ("approve", "deny", "later", "refresh"):
        return "Use /resume TASK_ID for a waiting task. Decisions belong at Decision >."
    else:
        task = f"desktop-{datetime.now():%Y%m%d-%H%M%S}-{secrets.token_hex(4)}"
        print("NOCA task", task, flush=True)
        options = []
        if noca_ipc.take_mode() in ("once", "session"):
            print("Tool execution pre-approved for this entire task, including normal resumes.", flush=True)
            options.append("--approve-tools")
        data = invoke(command, task, "run", "--mode", "sequential", "--query", prefix + line, *options)
    while data.get("status") == "awaiting_input":
        if not answer_pending(command, data):
            return f"Task left waiting. To return, type /resume {task}"
        print("Resuming", task, flush=True)
        data = invoke(command, task, "resume")
    final = data.get("final") or {}
    return safe(final.get("conclusion") or data.get("status") or "No answer returned.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--agent", default="noca-agent", help="path to the standalone agent launcher")
    args = parser.parse_args()
    print("NOCA   ·   Enter a desktop task, /resume TASK_ID, or /quit.")
    while True:
        try:
            line = input("\nNOCA > ").strip()
            if line == "/quit":
                return
            if line:
                print(task_prompt(lambda action: [args.agent, action], line))
        except EOFError:
            return
        except KeyboardInterrupt:
            print("\nInterrupted locally. Check the saved task before retrying.")
        except (OSError, ValueError, AttributeError, KeyError, TypeError, termios.error) as exc:
            print(safe(str(exc)) if isinstance(exc, ValueError) else "Cannot read NOCA's response.")


if __name__ == "__main__":
    main()
