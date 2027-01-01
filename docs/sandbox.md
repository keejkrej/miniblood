# Linux shell isolation

Use `--sandbox read-only` to inspect a project or `--sandbox workspace-write` to allow changes inside it. The CLI starts with isolation off unless you select a mode or enable it in your profile. An explicit `--sandbox off` runs approved shell commands on the host.

```sh
mcode exec --cwd ./project --permission full --sandbox read-only 'Inspect the test setup'
mcode exec --cwd ./project --permission full --sandbox workspace-write 'Run the tests and fix the failing case'
```

Shell permission and isolation are independent. These examples intentionally permit Bash. A read-only permission policy still prevents Bash, and the sandbox never grants an extra tool. Read-only isolation also blocks native workspace writes and edits. When either mode is on, the runtime suppresses external MCP tools, command hooks and delegated agents.

## Profile settings

The CLI accepts the MiniMax filesystem policy structure in the active configuration. Explicit CLI selection takes precedence.

```yaml
sandbox:
  enabled: true
  filesystem:
    policy:
      mode: workspace_write
```

Use `read_only` for inspection. The profile only activates isolation when `sandbox.enabled` is `true`. Omitting the switch or setting it to `false` keeps isolation off even if a filesystem mode is saved. Enabling the sandbox without a filesystem policy defaults to read-only. Requested deletion guards, conflicting enabled/full-access settings and nonempty custom `denyRead` or `denyWrite` rules produce a configuration error. Both supported modes isolate networking and mask existing Git metadata even if a profile requests more access.

## What a Bash command can see

- The selected project appears at `/workspace`. Use relative paths. Existing protected paths such as `.git`, `.env`, private key files, the selected configuration and the active data directory are masked. Names may still be visible.
- Bash receives an empty temporary home at `/home/mcode`, a private `/tmp` and fixed environment variables. Host home directories, session credentials and user shell initialization files are excluded.
- Programs under `/usr/bin` and system libraries under `/usr/lib` and `/usr/lib64` are mounted read-only. User-installed tools and system data outside those directories may be unavailable.
- A separate network namespace isolates the process from the host network, including host loopback services. The CLI itself still contacts the selected model provider.
- The foreground command shares the usual timeout, cancellation and output limits. Time spent checking the workspace counts toward the timeout.

## Requirements and limits

A working non-setuid [Bubblewrap](https://github.com/containers/bubblewrap) executable at `/usr/bin/bwrap`, a merged `/usr` layout, Linux user namespaces, `/proc` and Linux `statx` mount IDs are required. The wrapper was tested with Bubblewrap 0.11.1. It requires descriptor-based bind mounts and disabling nested user namespaces. A missing executable, unsupported option, restricted kernel or failed workspace check produces a tool error. There is no automatic retry on the host.

Choose a dedicated project directory. Preflight rejects system roots, the host home or its ancestors, the active profile itself, protected symlinks, hard-linked files, sockets, devices, FIFOs, nested mounts, non-UTF-8 names, excessive masking or a tree exceeding 64 directory levels or 300,000 scanned entries.

This feature isolates Bash commands. The CLI still reads its configuration, sends tool results to the model, maintains sessions and handles explicit output paths on the host. A workspace can contain secrets under arbitrary names. Review its contents before granting access. Use a disposable checkout for untrusted projects, avoid concurrent changes during execution and review generated files before running them on the host. Filesystem masking assumes other host processes are not racing the preflight checks. The wrapper does not impose memory, CPU or disk quotas.

## Verify locally

After `blood build`, run `python3 tests/test_sandbox.py`. The tests use a synthetic loopback model server, isolated profiles and a temporary project. They check read-only and writable behavior, network and environment isolation, protected files, timeout cleanup, permission handling and explicit opt-out. On machines without usable Bubblewrap the suite checks that requested isolation prevents host execution.
