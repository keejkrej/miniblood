"""Strict structural comparison. A documented difference describes one exact variant."""

import copy

MISSING = {"$absent": True}
CATEGORIES = ("capability_gap", "policy_change", "native_extension", "identity")


def differences(expected, actual, path=""):
    """Emit JSON Pointer paths. bool, int and float must not alias as in Python ==."""
    if type(expected) is type(actual):
        if isinstance(expected, (dict, list)):
            if isinstance(expected, dict):
                keys = sorted(expected.keys() | actual.keys())
                left, right = expected, actual
            else:
                keys = range(max(len(expected), len(actual)))
                left, right = dict(enumerate(expected)), dict(enumerate(actual))
            for key in keys:
                child = path + "/" + str(key).replace("~", "~0").replace("/", "~1")
                if key not in left or key not in right:
                    yield {"path": child, "expected": left.get(key, MISSING),
                           "actual": right.get(key, MISSING)}
                else:
                    yield from differences(left[key], right[key], child)
            return
        if expected == actual:
            return
    yield {"path": path, "expected": expected, "actual": actual}


def has_field(container, key):
    if isinstance(container, list):
        return type(key) is int and 0 <= key < len(container)
    return isinstance(container, dict) and isinstance(key, str) and key in container


def alternative(expected, rule):
    """Apply ordered, preconditioned edits to a copy. No glob, skip or fallback."""
    if (set(rule) != {"category", "reason", "changes"} or rule["category"] not in CATEGORIES
            or not rule["reason"].strip() or not isinstance(rule["changes"], list) or not rule["changes"]):
        raise ValueError("a difference needs a category, reason and explicit changes")
    variant = copy.deepcopy(expected)
    for change in rule["changes"]:
        if set(change) not in ({"path", "from", "to"}, {"path", "from", "remove"}):
            raise ValueError("a change requires a path, precondition and exactly one operation")
        path = change["path"]
        if (not isinstance(path, list) or len(path) < 2 or path[1] not in ("calls", "stdout", "stderr")
                or (len(path) == 2 and (path[1] == "calls" or not isinstance(change.get("to"), str)))):
            raise ValueError(f"invalid difference scope {path}")
        target = variant
        for key in path[:-1]:
            if not has_field(target, key):
                raise ValueError(f"stale difference precondition at {path}")
            target = target[key]
        key = path[-1]
        before = change["from"]
        if isinstance(before, dict) and set(before) == {"$absent"}:
            if (before["$absent"] is not True or "to" not in change or len(path) < 3
                    or not isinstance(target, dict) or not isinstance(key, str) or key in target):
                raise ValueError(f"stale or invalid absent-field precondition at {path}")
        elif not has_field(target, key) or list(differences(target[key], before)):
            raise ValueError(f"stale difference precondition at {path}")
        if len(path) == 2 and not isinstance(before, str):
            raise ValueError("whole structured outputs cannot be replaced")
        if "to" in change:
            target[key] = copy.deepcopy(change["to"])
        elif change.get("remove") is True:
            del target[key]
        else:
            raise ValueError(f"invalid difference at {path}")
    if not list(differences(expected, variant)):
        raise ValueError("no-op difference")
    return variant


def name_changes(actual, rule, *, baseline):
    """Explain shifted array indices. Only the full comparison decides the outcome."""
    changes = {}
    for edit in rule["changes"]:
        path, reference = edit["path"], edit.get(baseline)
        if path[-1] not in ("aliases", "options", "commands", "catalog", "offered"):
            continue
        observed = actual
        for key in path:
            if not has_field(observed, key):
                observed = None
                break
            observed = observed[key]
        if (not isinstance(observed, list) or not isinstance(reference, list)
                or not all(isinstance(item, str) for item in observed + reference)):
            continue
        missing, added = sorted(set(reference) - set(observed)), sorted(set(observed) - set(reference))
        if missing or added:
            changes["/" + "/".join(map(str, path))] = {"missing": missing, "added": added}
    return changes


def compare(expected, captured, rule=None):
    actual = captured["steps"]
    delta = list(differences(expected, actual))
    result = {"expected": expected, "actual": actual, "differences": delta,
              "errors": captured["errors"], "observations": captured["observations"]}
    outcome = "regression" if delta else "match"
    if rule is not None:
        variant = alternative(expected, rule)
        result["reason"] = rule["reason"]
        if not delta:
            outcome = "improved"
        else:
            result["unexpected"] = list(differences(variant, actual))
            names = name_changes(actual, rule, baseline="from")
            if names:
                result["nameChanges"] = names
            if result["unexpected"]:
                drift = name_changes(actual, rule, baseline="to")
                if drift:
                    result["unexpectedNameChanges"] = drift
            else:
                outcome = "known_difference"
    if captured["errors"]:
        outcome = "error"
    if outcome == "known_difference":
        result["category"] = rule["category"]
    result["outcome"] = outcome
    return result


def known_differences(results):
    """Group only exact matches to the declared alternatives, never regressions."""
    groups = {category: [] for category in CATEGORIES}
    for name, result in results.items():
        if result["outcome"] == "known_difference":
            groups[result["category"]].append(name)
    return {key: {"count": len(names), "cases": sorted(names)} for key, names in groups.items()}


def summarize(results, strict=False):
    counts = dict.fromkeys(("match", "improved", "known_difference", "regression", "error"), 0)
    for result in results.values():
        counts[result["outcome"]] += 1
    failed = counts["regression"] or counts["error"] or (strict and counts["known_difference"])
    return counts, int(bool(failed))
