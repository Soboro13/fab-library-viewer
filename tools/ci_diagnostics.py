"""Run a Python command and publish bounded, redacted Actions failure annotations."""

import locale
import os
import re
import subprocess
import sys
from uuid import uuid4


# Leave one of the runner's 10 error annotations for its own exit-code message.
MAX_TEST_ERRORS = 8
# The Actions runner truncates issue messages at 4096 characters.
MESSAGE_BYTES = 3500
UNITTEST_FAILURE = re.compile(
    r"^={70}\n((?:FAIL|ERROR): [^\n]+)\n-{70}\n(.*?)(?=^={70}\n|^-{70}\n|\Z)",
    re.MULTILINE | re.DOTALL,
)
SECRET_NAME = re.compile(r"token|secret|password|passwd|credential|private_key|api_key|access_key", re.I)


def redact(output):
    secrets = {value for name, value in os.environ.items() if value and SECRET_NAME.search(name)}
    for secret in sorted(secrets, key=len, reverse=True):
        output = output.replace(secret, "[redacted]")
    output = re.sub(r"\b(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]+\b", "[redacted]", output)

    for name in ("USERPROFILE", "HOME"):
        home = os.environ.get(name, "").rstrip("/\\")
        if home:
            # A traceback can use forward slashes or doubled backslashes inside repr().
            pattern = r"[/\\]+".join(map(re.escape, re.split(r"[/\\]+", home)))
            output = re.sub(pattern + r"(?=[/\\\s\"']|$)", "%USERPROFILE%", output, flags=re.I)
    # Cover Windows short names such as RUNNER~1 even when USERPROFILE uses the long name.
    return re.sub(r"[A-Z]:[/\\]+Users[/\\]+[^/\\\r\n\"'<>:]+(?=[/\\\"']|$)",
                  "%USERPROFILE%", output, flags=re.I)


def decode_output(raw):
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        encoding = os.environ.get("PYTHONIOENCODING", "").split(":", 1)[0] or locale.getpreferredencoding(False)
        lines = []
        for line in raw.splitlines(keepends=True):
            try:
                lines.append(line.decode("utf-8"))
            except UnicodeDecodeError:
                lines.append(line.decode(encoding, errors="replace"))
        return "".join(lines)


def annotate(heading, detail):
    head = heading.encode("utf-8")[:700].decode("utf-8", errors="ignore") + "\n"
    available = MESSAGE_BYTES - len(head.encode("utf-8"))
    tail = detail.strip().encode("utf-8")
    if len(tail) > available:
        tail = b"[earlier output omitted]\n" + tail[-(available - 30):]
    message = (head + tail.decode("utf-8", errors="ignore")).rstrip()
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::error::{escaped}", flush=True)


def run(args):
    command = subprocess.run([sys.executable, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    output = redact(decode_output(command.stdout)).replace("\r\n", "\n")
    if output:
        # Replay subprocess text as logs, even if a line looks like a workflow command.
        marker = uuid4().hex
        print(f"::stop-commands::{marker}")
        print(output, end="" if output.endswith("\n") else "\n")
        print(f"::{marker}::", flush=True)
    if command.returncode:
        failures = list(UNITTEST_FAILURE.finditer(output))
        for failure in failures[:MAX_TEST_ERRORS]:
            annotate(*failure.groups())
        rest = output[failures[-1].end():] if failures else output
        omitted = max(0, len(failures) - MAX_TEST_ERRORS)
        heading = f"Python command exited with status {command.returncode}"
        if omitted:
            heading += f" ({omitted} additional unittest failures in the step log)"
        annotate(heading, "".join(rest.splitlines(keepends=True)[-30:]))
    return command.returncode


if __name__ == "__main__":
    for output in (sys.stdout, sys.stderr):
        output.reconfigure(encoding="utf-8", errors="backslashreplace")
    raise SystemExit(run(sys.argv[1:]))
