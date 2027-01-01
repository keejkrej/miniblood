"""Execute a batch in disposable directories, optionally inside a network namespace."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from cases import CASES, CONFIG, KEY
from observe import Output, file_changes, help_surface, workspace_tree
from provider import Provider


def environment(root):
    # Do not inherit profiles, API keys, proxies, Git hooks or runtime startup options.
    return {
        "PATH": os.environ["PATH"], "HOME": str(root / "home"), "TMPDIR": str(root / "tmp"),
        "USERPROFILE": str(root / "home"), "XDG_CONFIG_HOME": str(root / "home/config"),
        "XDG_CACHE_HOME": str(root / "home/cache"), "XDG_DATA_HOME": str(root / "home/data"),
        "MINIMAX_DATA_DIR": str(root / "data"), "MAVIS_DATA_DIR": str(root / "data"),
        "MCODE_OFFLINE": "1", "MCODE_DISABLE_TELEMETRY": "1", "DO_NOT_TRACK": "1",
        "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0", "GIT_CEILING_DIRECTORIES": str(root),
        "NO_COLOR": "1", "TERM": "dumb", "LANG": "C.UTF-8", "TZ": "UTC",
    }


def seed(case, root, base, env):
    work = root / "workspace"
    for path, content in case.files.items():
        dest = work / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(content, encoding="utf-8")
    if case.config != "absent":
        config = work / "project/run.yaml" if case.config == "explicit" else root / "data/config.yaml"
        rendered = CONFIG.format(key=KEY, base=base)
        if case.config == "override":
            alternate = work / "alternate.yaml"
            alternate.write_text(rendered.replace("fixture/fixture-model", "fixture/secondary"),
                                 encoding="utf-8")
            alternate.chmod(0o600)
        if case.config == "compat":
            rendered = rendered.replace("      fixture-model:\n", """      fixture-model:
        compat:
          supportsStore: false
          supportsUsageInStreaming: false
""")
        config.write_text(rendered, encoding="utf-8")
        config.chmod(0o600)
    if case.git:
        def git(*args):
            subprocess.run(["git", *args], env=env, cwd=work, capture_output=True,
                           check=True, timeout=10)
        git("init", "--quiet")
        ranges = case.name == "review.ranges"
        before = "first\nold two\ngap\nold four\nlast\n" if ranges else "Before\n"
        after = "first\nnew two\nextra\ngap\nlast\n" if ranges else "After\n"
        (work / "demo.txt").write_text(before, encoding="utf-8")
        git("add", "demo.txt")
        if ranges:
            (work / "removed.txt").write_text("gone\nalso gone\n", encoding="utf-8")
            git("add", "removed.txt")
        git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
            "commit", "--quiet", "-m", "Synthetic review base")
        if ranges:
            (work / "removed.txt").unlink()
        (work / "demo.txt").write_text(after, encoding="utf-8")
        (work / "staged.txt").write_text("Staged\n", encoding="utf-8")
        git("add", "staged.txt")
        untracked = "Untracked\nSecond\nThird\n" if ranges else "Untracked\n"
        (work / "untracked.txt").write_text(untracked, encoding="utf-8")


def signal_group(proc, signum):
    try:
        os.killpg(proc.pid, signum)
    except ProcessLookupError:
        pass


class ActiveCommands:
    """Track the independent CLI process groups owned by one batch."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = set()

    def launch(self, *args, **kwargs):
        # A timeout must not interrupt the gap between creating and tracking a CLI.
        with self.lock:
            proc = subprocess.Popen(*args, **kwargs)
            self.active.add(proc)
            return proc

    def forget(self, proc):
        with self.lock:
            self.active.remove(proc)

    def abort(self, signum, frame):
        # Only worker threads launch commands. The main thread handles SIGTERM
        # and prevents new launches until the process exits. The parent owns
        # the scratch directory and will discard the incomplete batch.
        with self.lock:
            for proc in self.active:
                signal_group(proc, signal.SIGKILL)
            deadline = time.monotonic() + 0.5
            for proc in self.active:
                try:
                    proc.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass
            os._exit(128 + signum)


def invoke(binary, args, stdin, env, work, timeout, *, commands=None, notify_batch=False):
    launch = commands.launch if commands is not None else subprocess.Popen
    proc = launch([binary, *args], cwd=work, env=env, start_new_session=True,
                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
    try:
        try:
            stdout, stderr = proc.communicate(stdin.encode(), timeout=timeout)
            return proc.returncode, stdout, stderr
        except subprocess.TimeoutExpired:
            if notify_batch:
                # The capture process needs time to stop its separately grouped
                # CLIs before the outer watchdog forcibly kills the batch.
                signal_group(proc, signal.SIGTERM)
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    pass
            signal_group(proc, signal.SIGKILL)
            try:
                stdout, stderr = proc.communicate(timeout=0.5)
            except subprocess.TimeoutExpired as pending:
                # A detached descendant may keep its inherited pipe open even after
                # the process group has died. Keep partial output and abandon the pipe.
                stdout, stderr = pending.output or b"", pending.stderr or b""
                proc.wait(timeout=0.5)
            return "timed_out", stdout, stderr
    finally:
        if commands is not None:
            commands.forget(proc)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            stream.close()


def scrub(value, root, base):
    if isinstance(value, str):
        return value.replace(str(root), "<scratch>").replace(base, "<provider>").replace(
            KEY, "<redacted-fixture-key>")
    if isinstance(value, dict):
        return {scrub(k, root, base): scrub(v, root, base) for k, v in value.items()}
    if isinstance(value, list):
        return [scrub(v, root, base) for v in value]
    return value


def run_case(case, binary, root, timeout, commands=None):
    for directory in ("home", "workspace", "tmp", "data"):
        (root / directory).mkdir()
    env = environment(root)
    work = root / "workspace"
    output = Output()
    result = {"steps": [], "observations": [], "errors": []}
    with Provider(case, work) as server:
        seed(case, root, server.base, env)
        for index, step in enumerate(case.steps):
            values = {"{base}": server.base, "{session}": output.first_session or "missing"}
            args = [values.get(a, a) for a in step.args]
            command_env = env.copy()
            if step.args[:2] == ("provider", "add"):
                command_env["MCODE_PROVIDER_API_KEY"] = KEY
            before = workspace_tree(work)
            with server.invocation(step) as state:
                code, out, err = invoke(binary, args, step.stdin, command_env, work, timeout,
                                        commands=commands)
            errors = state.errors
            if "{session}" in step.args and not output.first_session:
                errors.append("prior invocation did not return a session id")
            if code == "timed_out" or code < 0:
                errors.append(f"process did not finish normally ({code})")
            if KEY.encode() in out or KEY.encode() in err:
                errors.append("fixture API key exposed in command output")
            stdout, stderr = out.decode(errors="replace"), err.decode(errors="replace")
            try:
                stdout = output.parse(step, out.decode())
                stderr = err.decode()
                if "\n\nUsage: " in stderr:
                    diagnostic, _, usage = stderr.partition("\n\nUsage: ")
                    stderr = {"diagnostic": diagnostic, "help": help_surface("Usage: " + usage)}
            except (ValueError, KeyError, TypeError, AttributeError) as error:
                errors.append(f"malformed command output: {error}")
            result["steps"].append({
                "exit": code, "stdout": stdout, "stderr": stderr, "calls": state.calls,
                "files": file_changes(before, workspace_tree(work)),
            })
            result["observations"].append({"inputTokenEstimates": state.estimates,
                                           "requests": state.wire})
            result["errors"].extend(f"step {index}: {error}" for error in errors)
        return scrub(result, root, server.base)


def main(binary, scratch, jobs, timeout, *names):
    # Set once in this disposable process before starting any worker threads.
    # Both executables see the same private defaults, independent of the host.
    os.umask(0o077)
    cases = {case.name: case for case in CASES}
    commands = ActiveCommands()
    signal.signal(signal.SIGTERM, commands.abort)

    def capture(name):
        with tempfile.TemporaryDirectory(dir=scratch) as root:
            return run_case(cases[name], binary, Path(root), float(timeout), commands)

    with ThreadPoolExecutor(int(jobs)) as pool:
        for name, result in zip(names, pool.map(capture, names)):
            print(json.dumps([name, result], allow_nan=False), flush=True)


if __name__ == "__main__":
    main(*sys.argv[1:])
