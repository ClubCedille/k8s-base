#!/usr/bin/env python3
"""Helpers for the external-dns PR dry-run workflow.

Subcommands:

  chart-version <argoapp-yaml>
      Print the external-dns chart version pinned by the ApplicationSet.

  render <rendered-helm-yaml> --image-out <file> --args-out <file>
      Extract the external-dns image and container args from a `helm template`
      rendering of the PR's values.yaml, adding --dry-run and --once.

  comment <dryrun-log> --out <file>
      Parse logrus "Changing record." lines from external-dns --dry-run into a
      Markdown PR comment listing every planned DNS record operation.
"""

from __future__ import annotations

import argparse
import html
import re
import shlex
import sys
from collections import Counter
from pathlib import Path

import yaml

COMMENT_MARKER = "<!-- external-dns-dry-run -->"
CHANGE_MSG = "Changing record."
ACTIONS = ("CREATE", "UPDATE", "DELETE")


def chart_version(args: argparse.Namespace) -> int:
    with open(args.argoapp_yaml, encoding="utf-8") as fh:
        doc = yaml.safe_load(fh)
    sources = doc["spec"]["template"]["spec"]["sources"]
    chart = next((s for s in sources if s.get("chart") == "external-dns"), None)
    if not chart:
        print("no external-dns chart source found", file=sys.stderr)
        return 1
    print(chart["targetRevision"])
    return 0


def render(args: argparse.Namespace) -> int:
    docs = []
    with open(args.rendered_yaml, encoding="utf-8") as fh:
        for doc in yaml.safe_load_all(fh):
            if doc and doc.get("kind") == "Deployment":
                docs.append(doc)
    if len(docs) != 1:
        print(f"expected exactly one Deployment in rendered manifest, found {len(docs)}", file=sys.stderr)
        return 1

    container = docs[0]["spec"]["template"]["spec"]["containers"][0]
    cli_args = [a for a in container.get("args", []) if not a.startswith("--interval=")]
    # Force text logs so the comment parser can read them reliably.
    cli_args = [a for a in cli_args if not a.startswith("--log-format=")]
    cli_args += ["--log-format=text", "--dry-run", "--once"]

    Path(args.image_out).write_text(container["image"] + "\n", encoding="utf-8")
    Path(args.args_out).write_text("\n".join(cli_args) + "\n", encoding="utf-8")
    return 0


def parse_log(text: str) -> tuple[list[dict[str, str]], list[str]]:
    changes: list[dict[str, str]] = []
    errors: list[str] = []
    for line in text.splitlines():
        if "level=fatal" in line or "level=error" in line:
            match = re.search(r'msg="([^"]*)"', line)
            errors.append(match.group(1) if match else line.strip())
        if CHANGE_MSG not in line:
            continue
        fields: dict[str, str] = {}
        try:
            tokens = shlex.split(line)
        except ValueError:
            continue
        for token in tokens:
            if "=" not in token:
                continue
            key, value = token.split("=", 1)
            fields[key] = value
        if fields.get("action") in ACTIONS and fields.get("record"):
            changes.append(fields)
        else:
            errors.append(f"unparsed change line: {line.strip()}")
    return changes, errors


def flag_value(args: list[str], name: str, default: str = "") -> str:
    prefix = f"--{name}="
    for arg in args:
        if arg.startswith(prefix):
            return arg[len(prefix):]
    return default


def comment(args: argparse.Namespace) -> int:
    text = Path(args.dryrun_log).read_text(encoding="utf-8")
    changes, errors = parse_log(text)
    counts = Counter(c["action"] for c in changes)
    preview = [c for c in changes if ".preview.cedille.club" in c["record"]]

    lines = [COMMENT_MARKER, "## external-dns dry-run — proposed configuration", ""]
    lines.append(
        "Simulated with `external-dns` using **this PR's** `common/external-dns-cedille/values.yaml` "
        "against the live `k8s-shared` cluster and Cloudflare zone. **No DNS records were modified.**"
    )
    lines.append("")

    if args.args_file and Path(args.args_file).exists():
        cli_args = Path(args.args_file).read_text(encoding="utf-8").splitlines()
        details = []
        if policy := flag_value(cli_args, "policy"):
            details.append(f"**Policy:** `{policy}`")
        if owner := flag_value(cli_args, "txt-owner-id"):
            details.append(f"**Owner:** `{owner}`")
        if domain := flag_value(cli_args, "domain-filter"):
            details.append(f"**Domain filter:** `{domain}`")
        if details:
            lines.append(" | ".join(details))
            lines.append("")

    if errors:
        lines.append("### ❌ Dry-run failed")
        lines.append("")
        lines.append("```")
        lines.append("\n".join(html.escape(e) for e in errors[:10]))
        lines.append("```")
        lines.append("")
    elif not changes:
        lines.append("✅ **No DNS record changes** would be made with this PR's configuration.")
        lines.append("")
    else:
        summary = ", ".join(f"{action}: {counts[action]}" for action in ACTIONS)
        lines.append(f"**Planned changes: {len(changes)}** ({summary})")
        if preview:
            lines.append(f"- PR preview records (`*.preview.cedille.club`): {len(preview)}")
            lines.append(f"- Other records: {len(changes) - len(preview)}")
        lines.append("")
        lines.append(f"<details open><summary>All {len(changes)} planned DNS record operations</summary>")
        lines.append("")
        lines.append("| Action | Record | Type | TTL | Zone |")
        lines.append("|---|---|---|---|---|")
        for c in sorted(changes, key=lambda x: (x["action"], x["record"])):
            lines.append(
                f"| {c['action']} | `{html.escape(c['record'])}` | "
                f"{html.escape(c.get('type', ''))} | {html.escape(c.get('ttl', ''))} | "
                f"`{html.escape(c.get('zone', ''))}` |"
            )
        lines.append("")
        lines.append("</details>")
        lines.append("")

    Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
    return 1 if errors else 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_version = sub.add_parser("chart-version", help="print pinned chart version")
    p_version.add_argument("argoapp_yaml")
    p_version.set_defaults(func=chart_version)

    p_render = sub.add_parser("render", help="extract image and args from rendered Helm manifest")
    p_render.add_argument("rendered_yaml")
    p_render.add_argument("--image-out", required=True)
    p_render.add_argument("--args-out", required=True)
    p_render.set_defaults(func=render)

    p_comment = sub.add_parser("comment", help="render PR comment from external-dns dry-run log")
    p_comment.add_argument("dryrun_log")
    p_comment.add_argument("--args-file", default="")
    p_comment.add_argument("--out", required=True)
    p_comment.set_defaults(func=comment)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
