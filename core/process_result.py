"""Run an approved command and report its process outcome separately from functional verification."""
import subprocess
import time

from core.tool_result import ErrorKind, Status, ToolResult


def run_process(tool, argv, directory, timeout):
    start = time.monotonic()
    try:
        proc = subprocess.run(argv, cwd=str(directory), timeout=timeout, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        res = ToolResult.failure(tool, f"Executable not found: {argv[0]}.", ErrorKind.NOT_FOUND, changed_state=False)
    except subprocess.TimeoutExpired:
        res = ToolResult.failure(tool, f"Timed out after {timeout}s. Functionality is unverified.",
                                 ErrorKind.TIMEOUT, Status.TIMED_OUT)
    except (OSError, ValueError) as error:
        res = ToolResult.failure(tool, f"Execution error: {error}", ErrorKind.CRASH)
    else:
        ok = proc.returncode == 0
        detail = "\n".join(f"{label}:\n{value.strip()}" for label, value in
                           (("STDOUT", proc.stdout), ("STDERR", proc.stderr)) if value and value.strip())
        msg = f"Process exited with code {proc.returncode}." + ("\n" + detail if detail else " No output.")
        res = ToolResult(tool, Status.SUCCESS if ok else Status.FAILED, msg,
                         ErrorKind.NONE if ok else ErrorKind.CRASH, exit_code=proc.returncode,
                         data={"stdout": proc.stdout, "stderr": proc.stderr})
    res.duration = time.monotonic() - start
    return res.as_text()


def build_failed(tool, run, message):
    result = ToolResult.from_output(tool, run)
    return ToolResult.failure(tool, message, result.error_kind, exit_code=result.exit_code,
                              data=result.data, duration=result.duration, changed_state=True).as_text()


def build_outcome(tool, run, path):
    """Only a definite nonzero exit is eligible for the repair loop."""
    result = ToolResult.from_output(tool, run)
    if result.exit_code is not None and result.exit_code != 0:
        return None
    message = f"NOT VERIFIED: files saved to {path}. {run} Functional checks have not passed."
    return ToolResult(tool, result.status if not result.ok else Status.VERIFICATION_REQUIRED, message,
                      result.error_kind if not result.ok else ErrorKind.UNVERIFIED, duration=result.duration,
                      data=result.data, exit_code=result.exit_code, changed_state=True).as_text()
