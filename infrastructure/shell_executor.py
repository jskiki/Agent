"""Bounded, noninteractive local shell execution for a trusted workspace.

The working-directory boundary is an input contract, not a filesystem sandbox.
Windows commands start behind a gate so their whole process tree belongs to a
kill-on-close Job Object before any user command runs.
"""
from dataclasses import dataclass
import base64
import json
import math
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
from threading import Thread
from time import monotonic

from infrastructure.settings import PROJECT_ROOT


class ShellInputError(ValueError):
    """The requested command or working directory is invalid."""


class ShellUnavailableError(RuntimeError):
    """The configured shell is not installed."""


class ShellExecutionError(RuntimeError):
    """The process could not be started or supervised."""


@dataclass(frozen=True)
class ShellResult:
    shell: str
    working_directory: str
    exit_code: int
    stdout: str
    stderr: str
    timed_out: bool
    truncated: bool
    elapsed_seconds: float


# No profiles, sitecustomize, or command execution before the parent assigns the job.
_WINDOWS_GATE = """
import json, subprocess, sys
argv = json.loads(sys.stdin.buffer.readline())
try:
    child = subprocess.Popen(argv, stdin=subprocess.DEVNULL)
except OSError:
    sys.stderr.write('Unable to start configured shell.\\n')
    sys.exit(125)
code = child.wait()
# CPython sys.exit accepts a signed C int; preserve the Windows DWORD bits.
sys.exit(code - 0x100000000 if code >= 0x80000000 else code)
"""


class _WindowsJob:
    def __init__(self):
        import ctypes
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [("process_time", ctypes.c_longlong), ("job_time", ctypes.c_longlong),
                        ("flags", wintypes.DWORD), ("min_working_set", ctypes.c_size_t),
                        ("max_working_set", ctypes.c_size_t), ("active_processes", wintypes.DWORD),
                        ("affinity", ctypes.c_size_t), ("priority", wintypes.DWORD),
                        ("scheduling", wintypes.DWORD)]

        class IOCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in
                        ("read_ops", "write_ops", "other_ops", "read_bytes", "write_bytes", "other_bytes")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("basic", BasicLimits), ("io", IOCounters),
                        ("process_memory", ctypes.c_size_t), ("job_memory", ctypes.c_size_t),
                        ("peak_process_memory", ctypes.c_size_t), ("peak_job_memory", ctypes.c_size_t)]

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.api.CreateJobObjectW.restype = wintypes.HANDLE
        self.api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        self.api.SetInformationJobObject.restype = wintypes.BOOL
        self.api.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.api.OpenProcess.restype = wintypes.HANDLE
        self.api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.api.AssignProcessToJobObject.restype = wintypes.BOOL
        self.api.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        self.api.TerminateJobObject.restype = wintypes.BOOL
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.api.CloseHandle.restype = wintypes.BOOL
        self.handle = self.api.CreateJobObjectW(None, None)
        if not self.handle:
            raise ShellExecutionError("Unable to create process job.")
        limits = ExtendedLimits()
        limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not self.api.SetInformationJobObject(self.handle, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            self.close()
            raise ShellExecutionError("Unable to configure process job.")

    def assign(self, pid):
        process = self.api.OpenProcess(0x0100 | 0x0001, False, pid)  # SET_QUOTA | TERMINATE
        if not process:
            raise ShellExecutionError("Unable to open supervised process.")
        try:
            if not self.api.AssignProcessToJobObject(self.handle, process):
                raise ShellExecutionError("Unable to supervise process tree.")
        finally:
            self.api.CloseHandle(process)

    def terminate(self):
        if self.handle and not self.api.TerminateJobObject(self.handle, 1):
            raise ShellExecutionError("Unable to terminate process job.")

    def close(self):
        if self.handle:
            self.api.CloseHandle(self.handle)
            self.handle = None


class _Capture:
    """Drain pipes continuously but retain only a fixed byte prefix per stream."""
    def __init__(self, limit):
        self.limit = limit
        self.data = bytearray()
        self.truncated = False
        self.failed = False

    def read(self, pipe):
        try:
            while chunk := pipe.read(8192):
                available = self.limit - len(self.data)
                self.data.extend(chunk[:available])
                if len(chunk) > available:
                    self.truncated = True
        except OSError:
            self.failed = True
        finally:
            pipe.close()

    def text(self):
        return self.data.decode("utf-8", errors="replace")


class ShellExecutor:
    def __init__(self, workspace_root=PROJECT_ROOT, *, backend=None, executable=None,
                 max_timeout_seconds=60, max_output_bytes=8192):
        root = Path(workspace_root).expanduser()
        self.workspace_root = (root if root.is_absolute() else PROJECT_ROOT / root).resolve()
        if not self.workspace_root.is_dir():
            raise ValueError("Shell workspace must be an existing directory.")
        self.backend = backend if backend is not None else ("powershell" if os.name == "nt" else "bash")
        if self.backend not in ("powershell", "bash"):
            raise ValueError("Unsupported shell backend.")
        if (type(max_timeout_seconds) not in (int, float) or not math.isfinite(max_timeout_seconds)
                or not 0 < max_timeout_seconds <= 300):
            raise ValueError("Shell timeout limit must be between 0 and 300 seconds.")
        if type(max_output_bytes) is not int or not 2 <= max_output_bytes <= 1_048_576:
            raise ValueError("Shell output limit must be between 2 bytes and 1 MiB.")
        self.max_timeout_seconds = max_timeout_seconds
        self.max_output_bytes = max_output_bytes
        # Resolve once from trusted application configuration, never from model parameters.
        if executable is not None:
            path = Path(executable).expanduser()
            path = path if path.is_absolute() else PROJECT_ROOT / path
            self.executable = str(path.resolve())
        elif self.backend == "powershell" and os.name == "nt":
            self.executable = str(Path(os.environ.get("SystemRoot", r"C:\Windows")) /
                                  "System32/WindowsPowerShell/v1.0/powershell.exe")
        else:
            found = shutil.which("bash" if self.backend == "bash" else "pwsh")
            self.executable = str(Path(found).resolve()) if found else None

    def _directory(self, value):
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ShellInputError("working_directory must be a nonempty directory path.")
        try:
            path = Path(value)
            resolved = (path if path.is_absolute() else self.workspace_root / path).resolve()
            if not resolved.is_relative_to(self.workspace_root) or not resolved.is_dir():
                raise ShellInputError("working_directory must be an existing directory inside the workspace.")
            return resolved
        except (OSError, ValueError) as exc:
            raise ShellInputError("Invalid working_directory.") from exc

    def _argv(self, command):
        if not self.executable or not Path(self.executable).is_file():
            raise ShellUnavailableError("Configured shell is unavailable.")
        if self.backend == "bash":
            return [self.executable, "--noprofile", "--norc", "-c", command]
        script = (
            "$ProgressPreference = 'SilentlyContinue'\n$utf8 = [System.Text.UTF8Encoding]::new($false)\n"
            "[Console]::InputEncoding = $utf8\n[Console]::OutputEncoding = $utf8\n$OutputEncoding = $utf8\n"
            "$ErrorActionPreference = 'Stop'\n$LASTEXITCODE = $null\ntry {\n& {\n" + command +
            "\n}\n$success = $?\nif ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }\n"
            "if (-not $success) { exit 1 }\n} catch { [Console]::Error.WriteLine($_.ToString()); exit 1 }\n"
        )
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        return [self.executable, "-NoLogo", "-NoProfile", "-NonInteractive", "-OutputFormat", "Text",
                "-EncodedCommand", encoded]

    def _environment(self, directory):
        # Deliberately exclude API keys, PYTHONPATH, BASH_ENV and other startup hooks.
        permitted = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR",
                     "HOME", "USERPROFILE", "LANG", "LC_ALL", "LC_CTYPE"}
        env = {name: value for name, value in os.environ.items() if name.upper() in permitted}
        env.update({"PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1", "PAGER": "cat",
                    "GIT_TERMINAL_PROMPT": "0", "NO_COLOR": "1", "PWD": str(directory)})
        return env

    @staticmethod
    def _terminate(process, job):
        if job is not None:
            job.terminate()
        else:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def execute(self, command, working_directory=".", timeout_seconds=30):
        if not isinstance(command, str) or not command.strip() or "\x00" in command or len(command) > 8000:
            raise ShellInputError("command must contain 1 to 8000 characters without NUL.")
        if (type(timeout_seconds) not in (int, float) or not math.isfinite(timeout_seconds)
                or not 0 < timeout_seconds <= self.max_timeout_seconds):
            raise ShellInputError(f"timeout_seconds must be positive and at most {self.max_timeout_seconds}.")
        directory = self._directory(working_directory)
        argv = self._argv(command)
        started = monotonic()
        process, job = None, None
        captures = [_Capture(self.max_output_bytes // 2), _Capture(self.max_output_bytes // 2)]
        threads = []
        timed_out = False
        try:
            kwargs = dict(cwd=directory, env=self._environment(directory), stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
            if os.name == "nt":
                job = _WindowsJob()
                kwargs.update(stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW)
                process = subprocess.Popen([sys.executable, "-I", "-S", "-u", "-c", _WINDOWS_GATE], **kwargs)
                job.assign(process.pid)
            else:
                process = subprocess.Popen(argv, start_new_session=True, **kwargs)
            for capture, pipe in zip(captures, (process.stdout, process.stderr)):
                thread = Thread(target=capture.read, args=(pipe,), daemon=True)
                thread.start()
                threads.append(thread)
            if job is not None:
                process.stdin.write((json.dumps(argv) + "\n").encode("utf-8"))
                process.stdin.close()
            try:
                process.wait(timeout=max(0.001, timeout_seconds - (monotonic() - started)))
            except subprocess.TimeoutExpired:
                timed_out = True
            # Also reap descendants left behind by a shell that already exited.
            self._terminate(process, job)
            process.wait(timeout=5)
            for thread in threads:
                thread.join(timeout=5)
            if any(thread.is_alive() for thread in threads) or any(item.failed for item in captures):
                raise ShellExecutionError("Unable to collect command output.")
            return ShellResult(self.backend, str(directory), process.returncode,
                               captures[0].text(), captures[1].text(), timed_out,
                               any(item.truncated for item in captures), round(monotonic() - started, 3))
        except (OSError, subprocess.SubprocessError) as exc:
            raise ShellExecutionError("Unable to execute configured shell.") from exc
        finally:
            try:
                if process is not None:
                    if job is not None:
                        job.close()  # Also handles exceptions before the launch gate opens.
                    elif process.poll() is None:
                        self._terminate(process, None)
                    if process.poll() is None:
                        process.kill()
                    process.wait(timeout=5)
            finally:
                if job is not None:
                    job.close()
                if process is not None and process.stdin is not None and not process.stdin.closed:
                    process.stdin.close()
                for thread in threads:
                    thread.join(timeout=1)
                if process is not None and not threads:
                    # Assignment can fail before the pipe readers have started.
                    process.stdout.close()
                    process.stderr.close()
