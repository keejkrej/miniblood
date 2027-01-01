"""Check the inventory against upstream declarations and local evidence, without running a CLI."""

import argparse
import ast
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
import sys

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "parity"))
from run import ALL, SOURCE, load_golden, strict_json


def extract(repo):
    """Read only the named registries at the pin. Never evaluate upstream JavaScript."""
    def git(*args):
        return subprocess.check_output(
            ["git", "--no-optional-locks", "-C", repo, *args], text=True
        ).strip()

    if git("rev-parse", "HEAD") != SOURCE["sourceReference"] or git("status", "--porcelain", "-uno"):
        raise ValueError("expected the pinned checkout with no tracked changes")
    packages = repo / "packages"

    def read(name):
        return (packages / name).read_text(encoding="utf-8")

    def array(text, name):
        match = re.search(rf"\bconst {name}\b[^=]*=\s*\[(.*?)\](?: as const)?;", text, re.S)
        if not match:
            raise ValueError(f"unrecognized upstream array {name}")
        return re.sub(r"(?m)^\s*//.*", "", match[1])

    if strict_json(read("tui/package.json"))["version"] != SOURCE["package"].split("@")[-1]:
        raise ValueError("unexpected upstream TUI version")
    roots = re.findall(r"\bprogram\s*\.command\('([\w-]+)'\)", read("tui/src/cli/program.ts"))
    descriptors = dict(re.findall(r"(\w+): \{\s*name: '([\w-]+)'",
                                  read("tui/src/application/command-descriptors.ts")))
    catalog = read("tui/src/tui/commands/catalog.ts")
    public, internal = [], []
    for group in ("COMMAND_SOURCES", "ACTIVE_RUN_COMMAND_SOURCES"):
        for row in array(catalog, group).split("\n  {")[1:]:
            literal = re.search(r"\bname: '([\w-]+)'", row)
            descriptor = re.search(r"\.\.\.TUI_COMMAND_DESCRIPTORS\.(\w+)", row)
            if bool(literal) == bool(descriptor):
                raise ValueError("unrecognized TUI command descriptor")
            name = literal[1] if literal else descriptors[descriptor[1]]
            names = internal if "audience: 'internal'" in row else public
            names.append("/" + name)
            for aliases in re.findall(r"aliases: \[(.*?)\]", row):
                names.extend("/" + alias for alias in re.findall(r"'([\w-]+)'", aliases))
    bunny = []
    for path in git("ls-files", "packages/tui/src/tui/features/bunny/*.ts").splitlines():
        bunny.extend("/" + name for name in re.findall(
            r"id: 'bunny/command/[^']+',\s*source: \{\s*name: '([\w-]+)'",
            (repo / path).read_text(encoding="utf-8")))
    config = read("config/src/agent-capabilities.ts")
    namespaces = read("agent-tools/src/shared/builtin-tool-namespaces.ts")
    table = namespaces.split("export const BUILTIN_TOOL_NAMESPACES = {", 1)[1].split("} as const", 1)[0]
    groups = {
        "Root": roots, "Slash": public, "Internal": internal, "Bunny": bunny,
        "Native": re.findall(r"'(\w+)'", array(config, "AGENT_BUILTIN_TOOL_IDS")),
        "Matrix": re.findall(r"'(\w+)'", array(config, "AGENT_BUILTIN_MCP_TOOL_IDS")),
        "Namespace": re.findall(r"(?m)^  '?([\w.]+)'?: \{", table),
    }
    return {"sourceReference": SOURCE["sourceReference"],
            "groups": {key: sorted(names) for key, names in groups.items()}}


def inventory(snapshot, golden):
    if snapshot["sourceReference"] != SOURCE["sourceReference"]:
        raise ValueError("stale upstream inventory revision")
    groups = {}
    for key, names in snapshot["groups"].items():
        if not names or len(set(names)) != len(names):
            raise ValueError(f"empty or duplicate registry entries in {key}")
        groups[key] = set(names)
    groups["Root"].update(golden["help.root"][0]["stdout"]["commands"])
    catalog = set(golden["exec.json"][0]["calls"][0]["catalog"])
    # The fixture requests a tool only on the first response. load_golden has
    # already checked the expected result text. Bind each offer to its own
    # assistant call and returned ID before crediting the case as evidence.
    round_trips = {}
    for case, steps in golden.items():
        for step, observed in zip(ALL[case].steps, steps, strict=True):
            calls = observed["calls"]
            if not step.tool or len(calls) < 2 or calls[0].get("offered") is not True:
                continue
            messages = calls[1]["messages"]
            if len(messages) < 2:
                continue
            assistant, result = messages[-2:]
            if assistant["role"] != "assistant" or result["role"] != "tool":
                continue
            if any(tool["name"] == step.tool and tool["id"] == result["toolCallId"]
                   for tool in assistant.get("toolCalls", [])):
                round_trips.setdefault(step.tool, set()).add(case)
    invoked = set(round_trips)
    groups["Round trip"] = invoked
    groups["Catalog only"] = catalog - invoked
    groups["Native"] -= catalog | invoked
    return groups, round_trips


def check_tables(document, groups, round_trips, root=ROOT):
    """Each table header names its registry. Every entry needs a status and a traceable reference."""
    for target in re.findall(r"\]\(([^)]+)\)", document):
        if not target.startswith(("https://", "#")) and not (root / "docs" / target).exists():
            raise ValueError(f"broken inventory link {target}")
    sources = {p.name for p in root.glob("*.blood") if p.is_file()}
    sources.update(p.name for p in (root / "src").rglob("*.blood") if p.is_file())
    tests = set(ALL)
    for path in (root / "tests").glob("test_*.py"):
        tests.add(path.name)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        tests.update(f"{path.name}::{fn.name}" for cls in tree.body if isinstance(cls, ast.ClassDef)
                     for fn in cls.body if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                     and fn.name.startswith("test_"))
    seen = {key: set() for key in groups}
    group = None
    for number, line in enumerate(document.splitlines(), 1):
        where = f"docs/coverage.md:{number}"
        if not line.startswith("|"):
            group = None
            continue
        cells = [s.strip() for s in line.strip("|").split("|")]
        if len(cells) != 4 or not all(cells):
            raise ValueError(f"{where} expected four nonempty cells")
        names, status, evidence, _ = cells
        if status == "Status" and names in groups:
            group = names
            continue
        if cells == ["---"] * 4:
            continue
        if not group or status not in {"supported", "limited", "missing"}:
            raise ValueError(f"{where} unknown group or status")
        for field in (names, evidence):
            if not re.fullmatch(r"`[^`]+`(?: `[^`]+`)*", field):
                raise ValueError(f"{where} expected space-separated code spans")
        entries = re.findall(r"`([^`]+)`", names)
        for name in entries:
            if name not in groups[group] or name in seen[group]:
                raise ValueError(f"{where} unknown or duplicate {group} entry {name}")
            seen[group].add(name)
        refs = set(re.findall(r"`([^`]+)`", evidence))
        if unknown := refs - sources - tests:
            raise ValueError(f"{where} unknown evidence {sorted(unknown)}")
        if group == "Round trip":
            cases = refs & ALL.keys()
            for name in entries:
                if cases.isdisjoint(round_trips[name]):
                    raise ValueError(f"{where} no completed round trip for {name}")
            if unmatched := cases.difference(*(round_trips[name] for name in entries)):
                raise ValueError(f"{where} no matching round trip in {sorted(unmatched)}")
        if status == "supported" and not any(r in tests or r.endswith("_tests.blood") for r in refs):
            raise ValueError(f"{where} supported entries need a test")
    for key, expected in groups.items():
        if missing := expected - seen[key]:
            raise ValueError(f"unmapped {key} entries {sorted(missing)}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--upstream", type=Path, help="verify against the pinned checkout")
    parser.add_argument("--extract", action="store_true", help="print the checkout fixture and exit")
    args = parser.parse_args()
    if args.extract:
        if not args.upstream:
            parser.error("--extract requires --upstream")
        print(json.dumps(extract(args.upstream), indent=2))
        return
    fixture = strict_json((HERE / "upstream.json").read_text(encoding="utf-8"))
    if args.upstream and extract(args.upstream) != fixture:
        raise ValueError("upstream registry drift, compare --extract output with upstream.json")
    golden = load_golden(ROOT / "parity/golden.json")
    groups, round_trips = inventory(fixture, golden)
    check_tables((ROOT / "docs/coverage.md").read_text(encoding="utf-8"), groups, round_trips)
    commands = Counter(step.args[0] for case in ALL.values() for step in case.steps)
    print(f"Inventory checked against {'checkout and ' if args.upstream else ''}fixtures and references.")
    detail = ", ".join(f"{n} {name}" for name, n in commands.most_common())
    print(f"{len(ALL)} scenarios, {commands.total()} CLI invocations ({detail})")
    print("Tool round trips for " + ", ".join(sorted(groups["Round trip"])))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError, IndexError, SyntaxError,
            subprocess.CalledProcessError) as error:
        sys.exit(f"inventory error: {error}")
