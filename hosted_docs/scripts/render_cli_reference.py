#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
"""Render or check the command reference against a built NOCA binary."""

import argparse
import difflib
import pathlib
import re

from capture_cli_inventory import capture


NOTES = {
    "sandbox create": "Creation provisions an agent sandbox. Register and link its target separately. Native and Lite images use Cosign signature verification by default; `--skip-image-verification` explicitly bypasses it for this creation. Private images/signatures require registry credentials. `--codex` rejects `--lite`, `--base-tag`, and parser flags. A tagged or digest-qualified `--agent-image` rejects `--base-tag`.",
    "sandbox destroy": "Removes the sandbox and its filesystem, including task data and uploaded files. The registered target remains. Export required artifacts first.",
    "sandbox edit": "Specify `--parser` or `--no-parser`, not both. Codex rejects parser edits.",
    "sandbox log": "For managed sandboxes, both the viewer and `--tail` read persisted task events. `--tail` prints recent formatted event rows; it does not retrieve container stdout/stderr. See [Diagnostics](/docs/docs/diagnostics#empty-agent-logs).",
    "sandbox tools": "Supported for Lite controller-route discovery and the Codex tool catalog. Unsupported for autonomous native sandboxes.",
    "sandbox upload": "For directory uploads, destination is the parent; the source basename is appended. Existing destinations are rejected. Uploads do not merge directories.",
    "sandbox skill upload": "Native and Codex sandboxes only. The directory must contain `SKILL.md`. Start a separate task to load uploaded skills.",
    "gateway destroy": "Deletes every sandbox hosted by the managed gateway across workspaces and removes gateway state. The versioned binary cache remains. Confirm interactively or use `--yes`.",
    "gateway select": "Restores/selects the manifest's managed gateway. It does not adopt an arbitrary external gateway.",
    "vm add": "With no flags, opens interactive setup. Unattended registration requires name, user, password stdin, and host (BYOVM) or instance (Multipass). Multipass registration provisions desktop access only; BYOVM deploys controllers.",
    "vm add local": "Provisions controllers on the operator machine without SSH. Choose an advertised address reachable from the sandbox. This does not establish SSH/SFTP artifact transport.",
    "vm remove": "Unlinks associated sandboxes and removes registration and local controller trust/credential state. Leaves the target machine running.",
    "vm destroy": "Deletes a managed Multipass instance and removes its registration. External BYOVM and local machines are not deleted.",
    "task start": "`--query` creates a task with an unused ID; omit it to resume. Completed, failed, and stopped tasks cannot resume. Native `--approve-tools` affects creation only. Codex rejects any explicit `--approve-tools`. Lite uses sessions instead. Startup acknowledgement is asynchronous; inspect persisted status/results.",
    "task events": "Poll from the last returned `seq`; keep the cursor unchanged when `events` is empty. See [Polling](/docs/cua-task-management#poll-for-new-events).",
    "task feedback list": "Lists input requests. Pending tool approvals are inspected through `task status`.",
    "task respond": "Use `--message` for an input request or `--decision approve|deny` for an approval. Inspect the request ID before answering; resume the task when appropriate.",
    "task send": "Lite only. Requires a linked target and running Lite session. Select a route from `sandbox tools` and inspect the response's `status_code`; HTTP errors may be returned as data.",
    "task view": "Lite only. Requires a linked target and running session. Use the screenshot state ID for visual input. Accessibility actions require the state ID from the same retained snapshot as the element reference.",
    "task session status": "Lite only. This inspection does not require a target link.",
    "router probe": "Repairs the owned sandbox-router policy block and tests a built-in response. It does not validate an upstream model, key, quota, or parser deployment.",
    "router provider create": "Choose one credential source. Raw `--api-key` arguments are rejected. Stdin keys remain process-local; later independent router startup still needs the configured key environment or saved reference.",
    "router provider update": "Updating an owned running router can restart it with this command's process environment. Supply the required environment-based credentials for every provider.",
    "guardrail configure": "Requires the service to be stopped. Its endpoint is a direct API base including `/v1`; it is independent of task router aliases.",
    "guardrail stop": "Stops the service while router enforcement remains enabled. Protected requests fail closed until the service returns or checks are explicitly disabled.",
    "mcp relay": "Native autonomous sandboxes only. Ensures a managed worker when linked, or serves foreground discovery when unlinked. Uses the default registry.",
    "credentials": "These protected-backend commands target Linux. References do not contain secret values. See [Credentials](/docs/docs/credentials) for backend and migration requirements.",
    "credentials read": "Requires `--raw` and explicitly reveals secret bytes to stdout.",
    "credentials delete": "Verify consumers before retirement. `--force` bypasses local reference checks; external and remote consumers require separate verification.",
}

DESCRIPTIONS = {
    "task events": "Read persisted events in ascending `seq` order. Omit `--limit` for all matching events.",
    "sandbox create": "Create an agent sandbox. Register and link a target separately.",
    "sandbox destroy": "Destroy the selected sandbox and its filesystem.",
    "sandbox log": "Inspect persisted sandbox task events, interactively or as recent formatted rows.",
    "task logs": "Read persisted task log events. A positive --limit bounds the returned event list.",
    "task start": "Create a persisted task with --query, or resume it without --query.",
}

FLAG_DESCRIPTIONS = {
    ("task events", "--after"): "Return events strictly after SEQ. Must be non-negative; 0 starts at the beginning.",
    ("task events", "--limit"): "Return the first N matches with `--after`, or the latest N without it. Must be positive.",
    "task events": "Read persisted events in ascending `seq` order. Omit `--limit` for all matching events.",
    ("sandbox log", "--tail"): "Print the most recent N formatted persisted task-event rows without opening the viewer.",
}

# Exclude handlers that cannot execute for any supported runtime/package. Keep
# runtime-specific commands such as sandbox tools and document their scope.
OMITTED_COMMANDS = {
    "login", "logout", "status", "upgrade", "sandbox model",
    "task destroy", "task plan",
    "credentials retire-service-tokens",
}
OMITTED_FLAGS = {
    ("sandbox create", "--byovm"),
    ("sandbox edit", "--lite"),
    ("mcp relay", "--registry"),
    ("task send", "--action"),
    ("router provider create", "--api-key"),
    ("router provider update", "--api-key"),
}


def supported_command(command):
    return not any(command == prefix or command.startswith(prefix + " ")
                   for prefix in OMITTED_COMMANDS)


GLOBAL = {"--config", "--output", "--verbose", "--help"}


def prose(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("{", "&#123;").replace("}", "&#125;")


def flag_table(flags, command, include_global=False):
    rows = []
    home_prefix = str(pathlib.Path.home()).rstrip("/") + "/"
    for flag in flags:
        names = flag["names"]
        if any((command, name) in OMITTED_FLAGS for name in names):
            continue
        if "--help" in names or (not include_global and GLOBAL.intersection(names)):
            continue
        parts = re.split(r"\s{2,}", flag["help_line"], maxsplit=1)
        description = parts[1] if len(parts) > 1 else ""
        for name in names:
            description = FLAG_DESCRIPTIONS.get((command, name), description)
        description = description.replace('(default "' + home_prefix, '(default "~/')
        rows.append("| `" + flag["declaration"].replace("|", "\\|") + "` | " + prose(description).replace("|", "\\|") + " |")
    if not rows:
        return []
    return ["| Option | Meaning and default |", "| --- | --- |", *rows, ""]


def render(commands):
    lines = ["---", "title: CLI Reference", "description: Supported CLI commands, options, defaults, and runtime requirements.", "max-toc-depth: 2", "---", "", "{/* Generated by scripts/render_cli_reference.py; edit semantic notes in that script. */}", "", "This reference documents implemented commands and options using syntax from the built CLI. Runtime-specific requirements appear with the relevant command. Use `--help` on a command to inspect its local syntax.", "", "Angle-bracket values are positional placeholders; bracketed arguments are optional. Repeat `stringArray` options for multiple values. Boolean options default to false unless stated otherwise. Individual commands define their output schema; `--output json` does not make every output identical.", "", "## Global options", ""]
    root = next(c for c in commands if not c["path"])
    lines += flag_table(root["flags"]["Flags"], "", include_global=True)
    for item in sorted((c for c in commands if c["path"]), key=lambda c: c["path"]):
        command = " ".join(item["path"])
        if not supported_command(command):
            continue
        heading = "##" if len(item["path"]) == 1 else "###"
        lines += [f"{heading} {command}", ""]
        description = DESCRIPTIONS.get(command, item["description"])
        if description:
            lines += [prose(description), ""]
        lines += ["```text", *[line.strip() for line in item["usage"]], "```", ""]
        children = [c["name"] for c in item["children"]
                    if c["name"] != "help" and supported_command(command + " " + c["name"])]
        if children:
            lines += ["Subcommands: " + ", ".join(f"`{c}`" for c in children) + ".", ""]
        flags = item["flags"]["Flags"] + item["flags"]["Global Flags"]
        lines += flag_table(flags, command)
        if command in NOTES:
            lines += [NOTES[command], ""]
    return "\n".join(lines).rstrip() + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=pathlib.Path, required=True)
    parser.add_argument("--output", type=pathlib.Path, default=pathlib.Path(__file__).resolve().parents[1] / "docs/docs/cli-reference.mdx")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    commands = capture(args.binary.resolve(strict=True))
    text = render(commands)
    count = sum(bool(c["path"]) and supported_command(" ".join(c["path"])) for c in commands)
    if args.check:
        actual = args.output.read_text()
        if text != actual:
            print("".join(difflib.unified_diff(actual.splitlines(True), text.splitlines(True), fromfile=str(args.output), tofile="built CLI reference")))
            raise SystemExit("CLI documentation is out of date; regenerate it from the built binary.")
        print(f"CLI reference matches {count} supported command entries plus global options.")
    else:
        args.output.write_text(text)
        print(f"Rendered {count} supported command entries to {args.output}")


if __name__ == "__main__":
    main()
