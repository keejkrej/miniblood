"""Black-box scenarios. Each case starts with a new workspace, home and provider."""

from dataclasses import dataclass, field

# Deliberately fake. This value must never occur in command output or a golden.
KEY = "fixture-only-key"
CONFIG = """\
defaultModel: custom_provider:fixture/fixture-model
beta:
  ptc: false
custom_provider:
  fixture:
    name: Fixture
    kind: custom
    enabled: true
    api: openai-completions
    options:
      apiKey: {key}
      baseURL: {base}
    models:
      fixture-model:
        limit:
          context: 131072
          output: 2048
      secondary:
        limit:
          context: 65536
          output: 4096
"""

SCHEMA = '{"type":"object","properties":{"ok":{"type":"boolean"}},"required":["ok"]}'
ANSWER = "Parity reply ✓"
READ_CONTENT = "LOCAL_READ_MARKER\n"
WRITE_CONTENT = "LOCAL_WRITE_MARKER\n"
PASS = ('<review-candidates version="2" verdict="pass"><summary>Reviewed the changes.</summary>'
        '<findings/></review-candidates>')
FINDING = ('<review-candidates version="2" verdict="needs-changes"><summary>One issue.</summary>'
           '<findings><finding priority="P2"><target type="line-range" path="demo.txt" side="new" '
           'start-line="1" end-line="1"/><title>Review marker</title>'
           '<content>Describe the change.</content></finding></findings></review-candidates>')


@dataclass(frozen=True)
class Step:
    args: tuple
    stdin: str = ""
    answer: str = ANSWER
    tool: str = ""
    reject: bool = False
    # Guard the reference against broken setup, stale CLIs and misleading captures.
    exit: int = 0
    calls: int = 0
    status: str = ""


@dataclass(frozen=True)
class Case:
    name: str
    steps: tuple
    config: str = "default"  # default, explicit, override, compat or absent
    files: dict = field(default_factory=dict)
    git: bool = False


def local(name, *args, **kwargs):
    return Case(name, (Step(args, **kwargs),), config="absent")


def execute(name, *args, files=None, config="default", git=False, calls=1, **kwargs):
    return Case(name, (Step(("exec", *args), calls=calls, **kwargs),), config, files or {}, git)


def invalid(name, *args, code=2, stdin=""):
    return local("invalid." + name, "exec", *args, exit=code, stdin=stdin)


JSON = ("--output-format", "json")
STREAM = ("--output-format", "stream-json")
ADD = ("provider", "add", "--name", "Fixture", "--base-url", "{base}", "--api-format",
       "openai-completions", "--model", "fixture-model", "--model", "secondary",
       "--context-limit", "131072", "--output-limit", "2048", "--api-key-env",
       "MCODE_PROVIDER_API_KEY")
LIST = ("provider", "list", "--json")
WORKSPACE = {"AGENTS.md": "PROJECT_INSTRUCTIONS_MARKER\n"}

CASES = (
    local("version", "--version"),
    local("help.root", "--help"),
    local("help.exec", "exec", "-h"),
    local("help.review", "exec", "review", "--help"),
    local("help.provider", "provider", "--help"),
    invalid("no-prompt"),
    invalid("unknown-option", "--not-an-option", code=1),
    invalid("mode", "prompt", "--mode", "compact", code=1),
    invalid("input-source", "--input", "prompt.txt"),
    invalid("input-conflict", "prompt", "--input", "-", stdin="also stdin"),
    invalid("input-format", "--input-format", "toml", "prompt"),
    invalid("json-syntax", "--input-format", "json", "{"),
    invalid("json-shape", "--input-format", "json", '{"prompt":42}'),
    invalid("output-format", "prompt", "--output-format", "xml"),
    invalid("session-conflict", "prompt", "--session", "missing", "--continue"),
    invalid("lightweight-resume", "prompt", "--mode", "lightweight", "--continue"),
    invalid("permission-ask", "prompt", "--permission", "ask"),
    invalid("permission", "prompt", "--permission", "invalid"),
    invalid("steps", "prompt", "--max-steps", "0"),
    invalid("fractional-steps", "prompt", "--max-steps", "1.5"),
    invalid("timeout", "prompt", "--timeout", "5days"),
    invalid("zero-timeout", "prompt", "--timeout", "0s"),
    invalid("system-conflict", "prompt", "--system-prompt", "A", "--system-prompt-file", "a.md"),
    invalid("empty-prompt-file", "prompt", "--append-system-prompt-file", ""),
    invalid("schema-shape", "prompt", "--output-schema", "[]"),
    invalid("config-path", "prompt", "--config", "missing.yaml"),
    invalid("file", "--file", "missing.txt"),
    invalid("output-directory", "prompt", "-o", "."),
    execute("config.invalid", "Invalid config", "--config", "broken.yaml",
            files={"broken.yaml": "defaultModel: [truncated\n"}, calls=0, exit=3),
    Case("config.precedence", (
        Step(("exec", "Use the override", "--config", "alternate.yaml", *JSON),
             calls=1, status="succeeded"),
        Step(("exec", "Reopen the default", *JSON), calls=1, status="succeeded"),
    ), config="override"),
    execute("config.compat", "Use compatibility settings", *JSON,
            config="compat", status="succeeded"),
    execute("invalid.model", "prompt", "--model", "no-provider", calls=0, exit=2),
    execute("session.no-latest", "prompt", "--continue", calls=0, exit=4),
    execute("session.unknown", "prompt", "--session", "missing", calls=0, exit=4),
    Case("provider.save", (Step(ADD), Step(LIST)), config="absent"),
    Case("provider.activate", (
        Step((*ADD, "--use"), calls=1),
        Step(LIST),
        Step(("provider", "test", "custom_provider:fixture", "--model", "secondary"), calls=1),
        Step(("exec", "Use the saved default", "--no-ptc"), calls=1),
    ), config="absent"),
    Case("provider.rejected", (
        Step((*ADD, "--use"), calls=1, reject=True, exit=1),
        Step(LIST),
    ), config="absent"),
    execute("exec.text", "Count to three", "--timeout", "20s", "--max-steps", "2",
            "-o", "answer.txt", files={"answer.txt": "REPLACE_ME\n"}),
    execute("exec.stdin", "--input", "-", stdin="First line\nSecond line — café\n"),
    execute("exec.json", "--input", "-", "--input-format", "json", *JSON,
            stdin='{"prompt":"JSON \\\"quote\\\"\\nsecond line ☃"}', status="succeeded"),
    execute("exec.json-string", "--input-format", "json", '"JSON string prompt"', *JSON,
            status="succeeded"),
    execute("exec.stream", "Stream the answer", *STREAM, status="succeeded"),
    execute("exec.unauthorized", "Reject the request", *JSON, "-o", "failed.txt",
            reject=True, exit=4, status="failed"),
    execute("exec.lightweight", "No workspace please", "--mode", "lightweight", *JSON,
            files=WORKSPACE, status="succeeded"),
    execute("exec.explicit-config", "Override model", "--cwd", "project", "--config", "run.yaml",
            "--model", "custom_provider:fixture/secondary", *JSON, "-o", "answer.txt",
            files={"project/AGENTS.md": "PROJECT_INSTRUCTIONS_MARKER\n"},
            config="explicit", status="succeeded"),
    execute("exec.prompts", "Honor the custom prompts", "--system-prompt-file", "identity.md",
            "--append-system-prompt", "APPENDED_MARKER", *JSON, status="succeeded",
            files={**WORKSPACE, "identity.md": "REPLACEMENT_MARKER\n"}),
    execute("exec.standard", "Use workspace instructions", "--mode", "standard",
            "--system-prompt", "REPLACEMENT_MARKER", "--append-system-prompt-file", "tail.md",
            files={**WORKSPACE, "tail.md": "APPENDED_MARKER\n"}),
    execute("exec.literal", "--", "--this-is-a-prompt"),
    execute("exec.attachment", "Inspect my attachment", "--file", "notes.txt",
            files={"notes.txt": "ATTACHMENT_BODY_MARKER\n"}),
    Case("session.resume", (
        Step(("exec", "Remember FIRST_TURN_MARKER", *JSON), answer="FIRST_REPLY", calls=1,
             status="succeeded"),
        Step(("exec", "Remember SECOND_TURN_MARKER", "--continue", *STREAM),
             answer="SECOND_REPLY", calls=1, status="succeeded"),
        Step(("exec", "Repeat the markers", "--session", "{session}", *JSON), calls=1,
             status="succeeded"),
    )),
    execute("schema.inline", "Return an object", "--output-schema", SCHEMA, *JSON,
            "-o", "result.json", answer='{"ok":true}', status="succeeded"),
    execute("schema.file", "Return an object", "--output-schema", "schema.json", *JSON,
            files={"schema.json": SCHEMA}, answer='{"ok":false}', status="succeeded"),
    execute("schema.mismatch", "Return an object", "--output-schema", SCHEMA, *JSON,
            "-o", "result.json", answer='{"ok":7}', exit=4, status="failed"),
    execute("schema.malformed", "Return an object", "--output-schema", SCHEMA, *JSON,
            answer="malformed", exit=4, status="failed"),
    *(execute("tool." + name, "Use " + name, "--permission", "full", "--max-steps", "3",
              *JSON, files={"demo.txt": READ_CONTENT}, tool=name, calls=2, status="succeeded")
      for name in ("read", "write", "edit", "glob", "grep", "bash")),
    execute("tool.stream", "Read the file", "--max-steps", "3", *STREAM, tool="read", calls=2,
            files={"demo.txt": READ_CONTENT}, status="succeeded"),
    execute("tool.limit", "Read the file", "--max-steps", "1", *STREAM, tool="read", calls=2,
            files={"demo.txt": READ_CONTENT}, exit=7, status="limit_exceeded"),
    execute("tool.lightweight", "No tools", "--mode", "lightweight", *JSON, tool="write",
            status="succeeded"),
    execute("review.pass", "review", *JSON, "-o", "review.md", answer=PASS, git=True,
            status="succeeded"),
    execute("review.finding", "review", *JSON, "-o", "review.md", answer=FINDING, git=True,
            status="succeeded"),
    execute("review.ranges", "review", *JSON, answer=PASS, git=True, status="succeeded"),
)
