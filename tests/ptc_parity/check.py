"""Compare the model-visible run_code contract against pinned MiniMax Code."""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.dont_write_bytecode = True
from probe import PROGRAMS, ROOT
from capture import invoke
from compare import differences, summarize
from observe import strict_json
from run import (SOURCE, artifact_digest, executable, isolation, observations_digest,
                 verify_official, write_json)


HERE = Path(__file__).resolve().parent
REFERENCE_SHA = "be2b6d8e46ccdb4a336bc9bfaf4d1f0d7429ce21929b871d6bad293a2728aa8e"
EXTRA_ARTIFACTS = {
    "quickjs-worker.js": "aa55b7cc46c4b17daf2e7f8bce7b3fd9e4ff50b3a21a496ddb9b86ab30ae031c",
    "emscripten-module.wasm": "0c031dd404df00f2d1ed9491a6590d014e88a50424996e5fd70feff1c931c045",
    "mcode-tools.js": "b7abc1c58e3010369deec3b991993401889d6b9b31148df500114564e7221d2c",
}


def metadata():
    return {"reference": SOURCE, "extraArtifacts": EXTRA_ARTIFACTS,
            "probeSha256": artifact_digest(HERE / "probe.py")}


def check_release(binary):
    verify_official(binary)
    for name, digest in EXTRA_ARTIFACTS.items():
        if artifact_digest(binary.parent / name) != digest:
            raise ValueError(f"unrecognized reference file {name}")


def snapshot(path):
    saved = strict_json(path.read_text(encoding="utf-8"))
    if saved["metadata"] != metadata() or observations_digest(saved) != REFERENCE_SHA:
        raise ValueError("unapproved fixture or reference, review two fresh live captures")
    return saved["observations"]


def observe(binary, worker=None):
    if worker is None:
        check_release(binary)
    with tempfile.TemporaryDirectory(prefix="miniblood-ptc-") as directory:
        root = str(Path(directory).resolve())
        argv = [sys.executable, "-B", str(HERE / "probe.py"), str(binary)]
        if worker:
            argv += ["--trusted-native", str(worker)]
        else:
            argv = [*isolation("required"), "--bind", root, root, "--chdir", root, *argv]
        # A native PsychoScript worker needs no inherited runtime tools. The
        # optional migration replay can still point at an earlier .mjs fixture.
        node = shutil.which("node") if worker is None or worker.suffix == ".mjs" else None
        env = {"HOME": root, "TMPDIR": root, "LANG": "C.UTF-8",
               "PATH": (str(Path(node).parent) + ":" if node else "") + os.defpath}
        code, stdout, stderr = invoke(argv[0], argv[1:], "", env, root, 150)
        if code or stderr:
            raise ValueError(f"probe exit={code}, stderr={stderr.decode(errors='replace')[-1200:]}")
    data = strict_json(stdout.decode())
    if set(data) != {*PROGRAMS, "catalog.host", "schema", "result"}:
        raise ValueError("incomplete observations")
    if worker is None:
        check_release(binary)
    return data


def compare(expected, observed, rules, strict=False):
    """Report each whole observation. A rule admits just one audited native value."""
    if set(expected) != set(observed) or set(rules) - set(expected):
        raise ValueError("observation names changed")
    results = {}
    for key, original in expected.items():
        value = observed[key]
        delta = list(differences(original, value))
        outcome = "regression" if delta else "match"
        rule = rules.get(key)
        if rule is not None:
            allowed = rule["native"]
            if not rule["reason"].strip() or not list(differences(original, allowed)):
                raise ValueError(f"invalid difference for {key}")
            if not delta:
                outcome = "improved"
            elif not list(differences(allowed, value)):
                outcome = "known_difference"
        results[key] = {"outcome": outcome, "differences": delta, "actual": value}
        if rule:
            results[key]["allowed"] = rule
    counts, code = summarize(results, strict)
    return {"summary": counts, "observations": results, "exitCode": code}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, help="Blood CLI (default repo mcode)")
    parser.add_argument("--worker", type=Path, help="installed MCODE_PTC_WORKER")
    parser.add_argument("--trusted-native", action="store_true",
                        help="run a trusted Blood CLI with Landlock and the worker sandbox")
    parser.add_argument("--reference", type=Path, help="also run the official CLI live")
    parser.add_argument("--record", type=Path, help="capture reference only, requires --reference")
    parser.add_argument("--strict", action="store_true", help="fail on every difference")
    parser.add_argument("--report", type=Path, help="write JSON observations, use - for stdout")
    args = parser.parse_args()
    try:
        return run(args, parser)
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError) as error:
        print(f"PTC comparison error: {error}", file=sys.stderr)
        if args.report:
            try:
                write_json(args.report, {"exitCode": 2, "error": str(error)})
            except OSError as write_error:
                print(f"Could not write report: {write_error}", file=sys.stderr)
        return 2


def run(args, parser):
    if args.record:
        if (not args.reference or args.report or args.candidate or args.worker
                or args.strict or args.trusted_native):
            parser.error("--record requires --reference only")
        data = {"metadata": metadata(), "observations": observe(executable(args.reference))}
        write_json(args.record, data)
        print(f"Reference SHA-256 {observations_digest(data)}", file=sys.stderr)
        return 0
    candidate = executable(args.candidate or ROOT / "mcode")
    worker = None
    if args.trusted_native:
        configured = args.worker or os.environ.get("MCODE_PTC_WORKER")
        if not configured:
            parser.error("--worker or MCODE_PTC_WORKER is required for a native candidate")
        worker = Path(configured)
        if not worker.is_absolute() or worker.resolve(strict=True) != worker or not worker.is_file():
            parser.error("use the absolute path to the installed worker without symlinks")
    elif args.worker or candidate.name != "cli.js":
        parser.error("add --trusted-native only for a trusted local build of mcode")
    expected = snapshot(HERE / "reference.json")
    if args.reference:
        live = observe(executable(args.reference))
        delta = list(differences(expected, live))
        if delta:
            raise ValueError(f"live reference differs from pinned snapshot at {delta[0]}")
        expected = live
    artifacts = {"candidate": candidate}
    if worker:
        artifacts["worker"] = worker
    hashes = {name: artifact_digest(path) for name, path in artifacts.items()}
    observed = observe(candidate, worker)
    if any(artifact_digest(path) != hashes[name] for name, path in artifacts.items()):
        raise ValueError("candidate or worker changed during the comparison")
    rules = strict_json((HERE / "differences.json").read_text(encoding="utf-8"))
    result = compare(expected, observed, rules, args.strict)
    result.update(metadata=metadata(), sha256=hashes, strict=args.strict,
                  candidateIsolation="landlock-tcp-and-proxy" if worker else "bubblewrap",
                  mode="live" if args.reference else "snapshot")
    if args.report:
        write_json(args.report, result)
    for name, observation in result["observations"].items():
        outcome = observation["outcome"]
        if outcome == "improved":
            print(f"{outcome:16} {name}  matches the reference", file=sys.stderr)
        elif outcome != "match":
            detail = (observation["differences"][0] if outcome == "regression"
                      else observation["allowed"]["reason"])
            print(f"{outcome:16} {name}  {detail}", file=sys.stderr)
    print(f"{len(PROGRAMS)} programs, {len(expected)} observations  {result['summary']}",
          file=sys.stderr)
    return result["exitCode"]


if __name__ == "__main__":
    sys.exit(main())
