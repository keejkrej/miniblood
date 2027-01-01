"""One loopback model conversation, launched by check.py in its own network namespace."""

import copy
import ctypes
import errno
import json
import os
import platform
import re
import socket
import sys
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "parity"), str(ROOT / "tests/workflows")]

from capture import environment, invoke
from compare import differences
from model import KEY, Model
from observe import Output, strict_json, workspace_tree


# One tool per completion exercises result pairing, context replay and VM reset.
PROGRAMS = {
    "console": """console.warn('hey', inputs.nested); console.log('hello', inputs.marker);
        return {answer:inputs.marker, numbers:[1, 2], check:true}""",
    "read.grep": """return await Promise.all([
        tools.read({path: inputs.path}), tools.grep({pattern: 'needle', output_mode: 'content'})
    ])""",
    "page": """const page = await tools.read({path:inputs.path, limit:1});
        const next = await tools.read({path:inputs.path, offset:page.truncation.nextOffset});
        return [page, next]""",
    "search": """const children = await Promise.all([
        tools.glob({pattern:'*.txt'}), tools.grep({pattern:'needle',output_mode:'count'}),
        tools.grep({pattern:'needle'})]); return children.map(child => child.data)""",
    "globals": """globalThis.transient = 37;
        return [typeof process, typeof require, typeof fetch,
                Object.isFrozen(inputs), Object.isFrozen(inputs.nested)]""",
    "reset": "return typeof globalThis.transient",
    "empty": "console.log('log', 42)",
    "catalog.guest": """return ['read','glob','grep','ls','write','bash','run_code','absent']
        .filter(name => typeof tools[name] === 'function')""",
    "failed.read": "return await tools.read({path:'missing.txt'})",
    "thrown": "throw new Error('marker oops')",
    "missing.tool": "return await tools.does_not_exist({})",
    "syntax": "return 1 + ;",
}
INPUTS = {"marker": "fixture-✓", "nested": {"check": 1}, "path": "demo.txt"}
FILES = {"demo.txt": "first\nneedle Ω\n"}
ARGS = ["exec", "--ptc", "--permission", "smart", "--max-steps", str(len(PROGRAMS) + 2),
        "--timeout", "120s", "--output-format", "json", "Observe the fixture."]


def restrict_tcp(port):
    """Constrain this disposable process and descendants before starting the CLI."""
    if (sys.platform != "linux" or platform.machine() not in ("x86_64", "aarch64")
            or ctypes.sizeof(ctypes.c_void_p) != 8):
        raise ValueError("the trusted native check requires x86-64 or AArch64 Linux")
    # Linux UAPI landlock.h and the syscall numbers shared by these two targets.
    create_ruleset, add_rule, restrict_self = 444, 445, 446
    version, connect_tcp, net_port, no_new_privs = 1, 1 << 1, 2, 38
    libc = ctypes.CDLL(None, use_errno=True)
    libc.syscall.restype = ctypes.c_long

    def checked(value):
        if value < 0:
            code = ctypes.get_errno()
            raise OSError(code, f"Landlock guard failed: {os.strerror(code)}")
        return value

    if checked(libc.syscall(create_ruleset, None, 0, version)) < 4:
        raise ValueError("the trusted native check requires Landlock ABI 4 or newer")
    # ABI 4 ruleset {fs, net} and port rule {access, port} each hold two u64s.
    attr = ctypes.c_uint64 * 2
    fd = checked(libc.syscall(create_ruleset, attr(0, connect_tcp), ctypes.sizeof(attr), 0))
    try:
        checked(libc.syscall(add_rule, fd, net_port, attr(connect_tcp, port), 0))
        checked(libc.prctl(no_new_privs, 1, 0, 0, 0))
        checked(libc.syscall(restrict_self, fd, 0))
    finally:
        os.close(fd)
    with socket.socket() as test, socket.socket() as client:
        test.bind(("127.0.0.1", 0))
        test.listen()
        if client.connect_ex(test.getsockname()) != errno.EACCES:
            raise ValueError("unrelated loopback port was not blocked")


def call(name):
    args = {"description": "Observe contract", "code": PROGRAMS[name], "inputs": INPUTS}
    return {"id": f"ptc-{name}", "type": "function",
            "function": {"name": "run_code", "arguments": json.dumps(args)}}


def history(messages):
    """Require the exact scripted calls and immediate results, including replayed turns."""
    pairs = {}
    iterator = iter(messages)
    for message in iterator:
        if message["role"] == "tool":
            raise ValueError("unpaired tool result")
        if not message.get("tool_calls"):
            continue
        if message["role"] != "assistant" or len(message["tool_calls"]) != 1:
            raise ValueError("expected one assistant tool call")
        if len(pairs) == len(PROGRAMS):
            raise ValueError("unexpected extra tool call")
        name = list(PROGRAMS)[len(pairs)]
        expected = call(name)
        actual = copy.deepcopy(message["tool_calls"][0])
        for item in (expected, actual):
            function = item["function"]
            function["arguments"] = strict_json(function["arguments"])
        delta = list(differences(expected, actual))
        if delta:
            raise ValueError(f"{name} call differs at {delta[0]['path']}")
        result = next(iterator, {})
        if result.get("role") != "tool" or result.get("tool_call_id") != expected["id"]:
            raise ValueError(f"unpaired tool call {name}")
        content = result["content"]
        if not isinstance(content, str) or not content or KEY in content:
            raise ValueError(f"missing or unsafe result for {name}")
        pairs[name] = content
    return pairs


def observation(name, text, work):
    """Decode JSON data while preserving console text, notices, errors and ID references."""
    prefix = ""
    if name == "failed.read":
        # The reference includes one child UUID in both warnings and in the result.
        match = re.match(r"PTC child read \(([0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\)", text)
        if match:
            text = text.replace(match[1], "<child-id>").replace(str(work / "missing.txt"),
                                                                "<workspace>/missing.txt")
        if "\n" in text:
            prefix, _, text = text.rpartition("\n")
    if name == "console":
        prefix, _, text = text.rpartition("\n")
    if name in ("syntax", "missing.tool", "thrown", "empty"):
        return text
    try:
        data = strict_json(text)
    except ValueError:
        return {"invalidJson": text, "prefix": prefix}
    return {"prefix": prefix, "value": data} if prefix else data


def capture(binary, worker=None):
    if not worker and {name for _, name in socket.if_nameindex()} != {"lo"}:
        raise ValueError("use check.py to isolate the loopback provider")
    os.umask(0o077)
    root = Path.cwd()
    work = root / "project"
    for directory in (root / "home", root / "tmp", root / "data", work):
        directory.mkdir()
    for path, content in FILES.items():
        (work / path).write_text(content, encoding="utf-8")
    env = environment(root)
    model = Model(managed=True)
    recorded = {}

    def script(request):
        functions = [t["function"] for t in request["tools"] if t["type"] == "function"]
        names = [f["name"] for f in functions]
        if len(functions) != len(request["tools"]) or names.count("run_code") != 1:
            raise ValueError("expected run_code in the function catalog")
        schema = functions[names.index("run_code")]["parameters"]
        shape = copy.deepcopy(schema)
        for field in shape["properties"].values():
            field.pop("description", None)
        catalog = {"catalog.host": names, "schema": shape}
        pairs = history(request["messages"])
        if len(pairs) != model.calls:
            raise ValueError(f"expected {model.calls} prior calls, got {len(pairs)}")
        for key, value in {**catalog, **pairs}.items():
            if list(differences(recorded.setdefault(key, value), value)):
                raise ValueError(f"history or catalog changed for {key}")
        return call(list(PROGRAMS)[model.calls]) if model.calls < len(PROGRAMS) else "checked"

    try:
        if worker:
            # The worker requires its own user namespace and original host ownership.
            # Curl sends non-loopback HTTP or CONNECT requests to the rejecting model.
            restrict_tcp(model.server_port)
            env.update(MCODE_PTC_WORKER=worker, NO_PROXY="127.0.0.1",
                       ALL_PROXY=model.origin, HTTPS_PROXY=model.origin, http_proxy=model.origin)
        config = root / "data/config.yaml"
        config.write_text(model.config(), encoding="utf-8")
        config.chmod(0o600)
        model.script = script
        with model.invocation():
            code, stdout, stderr = invoke(binary, ARGS, "", env, work, 135)
    finally:
        model.close()
    if KEY.encode() in stdout + stderr:
        raise ValueError("synthetic credential appeared in CLI output")
    if code or stderr or model.calls != len(PROGRAMS) + 1:
        raise ValueError(f"exit={code}, calls={model.calls}, stderr={stderr[-400:]!r}")
    if workspace_tree(work) != FILES:
        raise ValueError("workspace was modified")
    observed = {k: observation(k, v, work) if k in PROGRAMS else v for k, v in recorded.items()}
    observed["result"] = Output().frame(strict_json(stdout.decode()))
    return observed


if __name__ == "__main__":
    if len(sys.argv) == 2:
        result = capture(sys.argv[1])
    elif len(sys.argv) == 4 and sys.argv[2] == "--trusted-native":
        result = capture(sys.argv[1], sys.argv[3])
    else:
        sys.exit("Use check.py")
    print(json.dumps(result, ensure_ascii=False))
