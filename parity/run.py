#!/usr/bin/env python3
"""Compare a native mcode with a pinned snapshot or a live official CLI."""

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True

from capture import invoke
from cases import CASES
from compare import compare, known_differences, summarize
from observe import strict_json
from oracle import validate_reference

HERE = Path(__file__).resolve().parent
ALL = {case.name: case for case in CASES}
# Reviewed independently of golden.json. --record never changes this trust anchor.
APPROVED_CASES_SHA256 = "95d148702a5f37898aa519ec9b6a9ce87c415d757178583cf3d59dc1a260dbcf"
SOURCE = {
    "repository": "https://github.com/MiniMax-AI/minimax-code",
    "sourceReference": "17405ed74dc78f592f16e0e486ec6330f31879fc",
    "package": "@minimax-ai/code@0.9.4",
    "npmIntegrity": "sha512-ASwKem3krSEiuPq9wKhhZObj88pC8tm8Hj/IRC4YwXruG3v9pdgh2ieeX4AxqX40W7R/BGfJFrmyA8jLSN6EDg==",
    "bundleSha256": "e9d5977b58e776d3c26745bc3312360cea7ecb835e786608d3ba9c49ae20f419",
}


def fingerprint(paths, root):
    digest = hashlib.sha256()
    for path in sorted(paths):
        digest.update(path.relative_to(root).as_posix().encode() + b"\0")
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def metadata():
    fixtures = ("cases.py", "provider.py", "capture.py", "observe.py")
    return {"format": 2, "reference": SOURCE,
            "fixtureSha256": fingerprint([HERE / name for name in fixtures], HERE)}


def verify_official(binary):
    # The npm entry point is tiny. Pin its dynamically imported chunks as well.
    bundle = fingerprint([binary, *binary.parent.glob("chunks/*.js")], binary.parent)
    if bundle != SOURCE["bundleSha256"]:
        raise ValueError("unrecognized reference bundle, use the pinned npm release in docs/parity.md")


def observations_digest(cases):
    encoded = json.dumps(cases, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                         allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def load_golden(path):
    golden = strict_json(path.read_text(encoding="utf-8"))
    if golden["metadata"] != metadata() or set(golden["cases"]) != set(ALL):
        raise ValueError("stale snapshot, review fixture changes and re-record with --reference")
    for name, steps in golden["cases"].items():
        validate_reference(ALL[name], steps)
    if observations_digest(golden["cases"]) != APPROVED_CASES_SHA256:
        raise ValueError("unapproved snapshot observations, review against two official captures")
    return golden["cases"]


def isolation(mode):
    if mode == "environment":
        return []
    bwrap = shutil.which("bwrap")
    if bwrap:
        flags = [bwrap, "--die-with-parent", "--unshare-net", "--unshare-pid",
                 "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc"]
        probe = subprocess.run([*flags, "/bin/true"], capture_output=True, timeout=10)
        if not probe.returncode:
            return flags
    if mode == "required":
        raise ValueError("a working bwrap with network namespaces is required")
    print("bwrap unavailable, using isolated environment only. Run trusted binaries only.",
          file=sys.stderr)
    return []


def executable(path):
    binary = path.resolve(strict=True)
    if not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError(f"expected an executable file: {path}")
    return binary


def artifact_digest(binary):
    digest = hashlib.sha256()
    with binary.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def batch_budget(names, args):
    if args.batch_timeout is not None:
        return args.batch_timeout
    # Bound an entire batch even if a fixture or detached subprocess hangs.
    # Include process cleanup, handler drain and up to five Git setup commands.
    costs = [len(ALL[n].steps) * (args.timeout + 3) + (50 if ALL[n].git else 0) for n in names]
    jobs = min(args.jobs, len(names))
    return 5 + sum(costs) / jobs + max(costs) * (1 - 1 / jobs)


def capture(binary, names, flags, args):
    with tempfile.TemporaryDirectory(prefix="miniblood-parity-") as directory:
        root = str(Path(directory).resolve())
        command = [sys.executable, "-B", str(HERE / "capture.py"), str(binary), root,
                   str(args.jobs), str(args.timeout), *names]
        if flags:
            command = [*flags, "--bind", root, root, "--chdir", root, *command]
        # Include the directory containing Node for the official CLI's env shebang.
        paths = [str(Path(shutil.which(exe)).parent) for exe in ("node", "git", "curl", "rg")
                 if shutil.which(exe)]
        env = {"PATH": os.pathsep.join(dict.fromkeys(paths + ["/usr/local/bin", "/usr/bin", "/bin"])),
               "HOME": root, "TMPDIR": root, "LANG": "C.UTF-8"}
        budget = batch_budget(names, args)
        # Bubblewrap tears down its private PID namespace. In portable mode
        # the capture worker must first terminate its independent CLI groups.
        code, out, err = invoke(command[0], command[1:], "", env, root, budget,
                                notify_batch=not flags)
        if code == "timed_out":
            raise ValueError(f"capture batch exceeded its {budget:g}s watchdog")
        if code:
            raise ValueError("capture failed: " + err.decode(errors="replace")[-2000:])
        records = dict(strict_json(line) for line in out.decode().splitlines())
        if set(records) != set(names):
            raise ValueError("incomplete capture")
        return records


def write_json(path, value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    if str(path) == "-":
        sys.stdout.write(text)
        return
    # A full filesystem during a refresh must leave the previous golden intact.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as output:
        temporary = Path(output.name)
    try:
        temporary.write_text(text, encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def catalog_diagnostics(results, *, live):
    """Compare additional tool names per Chat request without changing the gate."""
    def catalogs(steps):
        return [[request["tools"] for request in step["requests"]] for step in steps]

    with_chat = 0
    differing = []
    for name, result in results.items():
        if result["outcome"] != "match":
            continue
        observed = catalogs(result["observations"])
        if not any(observed):
            continue
        with_chat += 1
        if live and observed != catalogs(result["referenceObservations"]):
            differing.append(name)
    return {"available": live, "matchesWithChat": with_chat,
            "differingMatches": len(differing) if live else None,
            "cases": sorted(differing) if live else None}


def run(args):
    names = list(dict.fromkeys(args.case or ALL))
    rules = strict_json((HERE / "differences.json").read_text(encoding="utf-8"))
    if set(rules) - set(ALL):
        raise ValueError("unknown case in differences.json")
    flags = isolation(args.isolation)
    if args.reference:
        reference = executable(args.reference)
        verify_official(reference)
        reference_runs = capture(reference, names, flags, args)
        expected = {}
        for name, record in reference_runs.items():
            if record["errors"]:
                raise ValueError(f"reference error in {name}: {record['errors']}")
            validate_reference(ALL[name], record["steps"])
            expected[name] = record["steps"]
        if args.record:
            write_json(args.record, {"metadata": metadata(), "cases": expected})
            print(f"Recorded {len(names)} scenarios from {SOURCE['package']}", file=sys.stderr)
            print(f"Observed cases SHA-256 {observations_digest(expected)}", file=sys.stderr)
            return 0
    else:
        expected = load_golden(args.golden)
    candidate = executable(args.candidate or HERE.parent / "mcode")
    candidate_digest = artifact_digest(candidate)
    captures = capture(candidate, names, flags, args)
    if artifact_digest(candidate) != candidate_digest:
        raise ValueError("candidate executable changed while the suite was running")
    results = {}
    for name in names:
        result = compare(expected[name], captures[name], rules.get(name))
        result["commands"] = [{"args": step.args, "stdin": step.stdin} for step in ALL[name].steps]
        if args.reference:
            result["referenceObservations"] = reference_runs[name]["observations"]
        results[name] = result
        if result["outcome"] not in ("match", "improved"):
            problems = result.get("unexpected", result["differences"])
            paths = [d["path"] for d in problems[:4]]
            hint = ", ".join(result["errors"][:1] or paths) or result.get("reason", "")
            if result["outcome"] == "known_difference":
                hint = f"[{result['category']}] {result['reason']}"
            print(f"{result['outcome']:16} {name}  {hint}", file=sys.stderr)
            for field, label in (("nameChanges", "upstream"), ("unexpectedNameChanges", "reviewed")):
                for path, changes in result.get(field, {}).items():
                    details = "  ".join(f"{k} {json.dumps(v)}" for k, v in changes.items() if v)
                    print(f"  {path} vs {label}  {details}", file=sys.stderr)
        elif result["outcome"] == "improved":
            print(f"improved         {name}  matches upstream, revisit allowance", file=sys.stderr)
    counts, code = summarize(results, args.strict)
    groups = known_differences(results)
    diagnostics = catalog_diagnostics(results, live=bool(args.reference))
    report = {"metadata": metadata(), "mode": "live" if args.reference else "snapshot",
              "candidateSha256": candidate_digest,
              "observationsSha256": observations_digest({n: expected[n] for n in names}),
              "isolation": "bubblewrap" if flags else "environment", "strict": args.strict,
              "knownDifferencesByCategory": groups,
              "catalogDiagnostics": diagnostics,
              "summary": counts, "notRun": sorted(set(ALL) - set(names)),
              "cases": results, "exitCode": code}
    if args.report:
        write_json(args.report, report)
    if counts["known_difference"]:
        print("Declared differences  " +
              "  ".join(f"{key}={value['count']}" for key, value in groups.items()), file=sys.stderr)
    if diagnostics["matchesWithChat"]:
        if diagnostics["available"]:
            print(f"Tool catalog diagnostics  {diagnostics['differingMatches']} of "
                  f"{diagnostics['matchesWithChat']} matches with Chat requests advertised different names",
                  file=sys.stderr)
        else:
            print("Tool catalog diagnostics require a live --reference comparison.", file=sys.stderr)
    print(f"{len(results)}/{len(ALL)} scenarios  " +
          "  ".join(f"{key}={value}" for key, value in counts.items()), file=sys.stderr)
    return code


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, help="native executable (default: repo mcode)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--reference", type=Path, help="run the pinned official executable live")
    source.add_argument("--golden", type=Path, default=HERE / "golden.json",
                        help="offline reference snapshot (default: parity/golden.json)")
    parser.add_argument("--record", type=Path, help="record all reference cases and stop")
    parser.add_argument("--report", type=Path, help="write comparison JSON, use - for stdout")
    parser.add_argument("--case", action="append", choices=ALL, metavar="NAME",
                        help="only run this scenario (repeatable)")
    parser.add_argument("--list", action="store_true", help="print scenario names")
    parser.add_argument("--strict", action="store_true", help="also fail on known differences")
    parser.add_argument("--jobs", type=int, default=3, help="concurrent scenarios (default: 3)")
    parser.add_argument("--timeout", type=float, default=25, help="seconds per process (default: 25)")
    parser.add_argument("--batch-timeout", type=float, help="override watchdog seconds per executable")
    parser.add_argument("--isolation", choices=("auto", "required", "environment"), default="auto",
                        help="use bwrap when available, require it, or use isolated env only")
    args = parser.parse_args()
    if args.list:
        print("\n".join(ALL))
        return 0
    if args.record and (not args.reference or args.case or args.candidate or args.report):
        parser.error("--record requires --reference and no --case, --candidate or --report")
    if args.jobs < 1 or any(n is not None and (not math.isfinite(n) or n <= 0)
                            for n in (args.timeout, args.batch_timeout)):
        parser.error("timeouts and jobs must be positive")
    try:
        return run(args)
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError,
            subprocess.SubprocessError) as error:
        print(f"parity infrastructure error: {error}", file=sys.stderr)
        if args.report:
            try:
                write_json(args.report, {"exitCode": 2, "error": str(error)})
            except OSError as write_error:
                print(f"could not write report: {write_error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
