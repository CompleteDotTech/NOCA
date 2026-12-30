"""
Terminal service for handling terminal operations.
"""

import asyncio
import base64
import codecs
import io
import logging
import os
import shlex
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, Optional, Union

from models.schemas import OUTPUT_LIMIT, TAIL_LIMIT, TerminalResponse, utf8_size
from service_child_env import host_child_environment

logger = logging.getLogger(__name__)

PathLike = Union[str, Path]
READ_BYTES = 64 * 1024


class _CommandOutput:
    """Scan pipe reads for completion and keep both ends of oversized output."""

    def __init__(self, marker: str):
        self.marker = marker.encode("ascii")
        self.pending = b""
        self.data = bytearray()
        self.tail = None
        self.trailing_cr = False
        self.decoder = None

    def _append(self, chunk: bytes, *, final: bool = False) -> None:
        # A command may emit arbitrary bytes. Count replacement characters in
        # the output budget and carry incomplete UTF-8 sequences across reads.
        if self.decoder is None and not chunk.isascii():
            self.decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        if self.decoder is not None:
            chunk = self.decoder.decode(chunk, final=final).encode("utf-8")
        if not chunk:
            return
        if self.trailing_cr and chunk.startswith(b"\n"):
            chunk = chunk[1:]
        self.trailing_cr = chunk.endswith(b"\r")
        if b"\r" in chunk:
            chunk = chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        if self.tail is None:
            # One extra byte may be a terminal newline, stripped at completion.
            room = OUTPUT_LIMIT + 1 - len(self.data)
            self.data.extend(chunk[:room])
            if len(chunk) <= room:
                return
            self.tail = self.data[-(TAIL_LIMIT + 1):]
            chunk = chunk[room:]
        self.tail.extend(chunk[-(TAIL_LIMIT + 1):])
        del self.tail[:-(TAIL_LIMIT + 1)]

    def feed(self, chunk: bytes) -> Optional[tuple[int, str]]:
        data = self.pending + chunk
        self.pending = b""
        offset = 0
        while (start := data.find(self.marker, offset)) >= 0:
            offset = start + len(self.marker)
            newline = data.find(b"\n", offset)
            if newline < 0:
                if len(data) - offset > READ_BYTES:
                    raise ValueError("Terminal completion line exceeds the size limit")
                self._append(data[:start])
                self.pending = data[start:]
                return None
            code, _, directory = data[offset:newline].removesuffix(b"\r").partition(b" ")
            try:
                return_code = int(code)
            except ValueError:
                # A shell trace (set -x or set -v) can echo the marker command
                # before the actual status. Keep the trace as regular output.
                continue
            self._append(data[:start])
            return return_code, directory.decode("utf-8")

        # The marker may start anywhere, even on an unterminated line.
        keep = len(self.marker) - 1
        self._append(data[:-keep])
        self.pending = data[-keep:]
        return None

    def finish(self) -> tuple[str, Optional[str]]:
        self._append(self.pending, final=True)  # Flush incomplete UTF-8 even after a marker.
        end = self.tail if self.tail is not None else self.data
        if end.endswith(b"\n"):
            end.pop()
        if self.tail is None and len(self.data) <= OUTPUT_LIMIT:
            return self.data.decode("utf-8"), None

        # Save final diagnostics without joining two non-contiguous fragments.
        start = len(end) - min(TAIL_LIMIT, OUTPUT_LIMIT // 2)
        while start < len(end) and end[start] & 0xC0 == 0x80:
            start += 1
        tail = end[start:].decode("utf-8")
        del self.data[OUTPUT_LIMIT - (len(end) - start):]
        # A non-final decode leaves an incomplete last character out of the prefix.
        return codecs.utf_8_decode(self.data, "strict", False)[0], tail


class _OutputReader(threading.Thread):
    """Drain one shell continuously. Notify the event loop once per command."""

    def __init__(self, process):
        super().__init__(daemon=True)
        self.process = process
        self.lock = threading.Lock()
        self.active = None
        self.closed = False

    def begin(self, marker):
        output = _CommandOutput(marker)
        done = asyncio.get_running_loop().create_future()
        with self.lock:
            if self.closed:
                raise RuntimeError("Terminal reader has stopped")
            self.active = (output, done)
        return output, done

    def _complete(self, result=None, *, closed=False, error=None):
        with self.lock:
            self.closed = closed
            active, self.active = self.active, None
        if active is None:
            return
        _, done = active

        def notify():
            if not done.done():
                if error is None:
                    done.set_result(result)
                else:
                    done.set_exception(error)

        done.get_loop().call_soon_threadsafe(notify)

    def run(self):
        try:
            # Popen uses bufsize=0. A raw read returns available bytes without
            # waiting to fill the block or waiting for a line terminator.
            while chunk := self.process.stdout.buffer.read(READ_BYTES):
                with self.lock:
                    active = self.active
                if active is not None:
                    result = active[0].feed(chunk)
                    if result is not None:
                        del active  # Do not pin the completed buffer during the next read.
                        self._complete(result)
            self._complete((self.process.wait(), ""), closed=True)
        except Exception as exc:
            self._complete(closed=True, error=exc)


class AsyncOperation:
    """Represents an asynchronous terminal operation."""

    def __init__(
        self,
        operation_id: str,
        command: str,
        working_directory: str,
        timeout: Optional[float] = None,
    ):
        self.operation_id = operation_id
        self.command = command
        self.status = "pending"
        self.submitted = False
        self.started_at = time.time()
        self.completed_at = None
        self.timeout = timeout
        self.result = None
        self.working_directory = working_directory


class TerminalService:
    """Service for handling terminal operations with persistent session."""

    def __init__(self):
        self.encoding = "utf-8"
        self._last_output = ""
        self._last_output_tail = None
        self._working_directory = os.getcwd()
        # set_working_directory records a directory; the shell moves there before its next command.
        self._shell_directory_stale = False
        self._operation_count = 0
        self._active_operations: Dict[str, AsyncOperation] = {}
        self._background_tasks: Dict[str, asyncio.Task] = {}
        self._process = None
        self._command_lock = asyncio.Lock()
        self._reader_thread = None
        self._initialize_session()
        logger.info(
            f"TerminalService initialized with working directory: {self._working_directory}"
        )

    def _initialize_session(self):
        """Initialize a persistent terminal session."""
        if not os.path.isdir(self._working_directory):
            # The directory was removed after it was chosen; a shell cannot start there.
            fallback = os.path.expanduser("~")
            logger.warning(
                "Working directory %s no longer exists; starting the session in %s",
                self._working_directory, fallback,
            )
            self._working_directory = fallback
        self._shell_directory_stale = False
        try:
            if sys.platform == "win32":
                # Windows: Use PowerShell with better configuration
                self._process = subprocess.Popen(
                    ["powershell", "-NoExit", "-NoProfile", "-Command", "-"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,  # Combine stderr with stdout
                    text=True,
                    encoding="utf-8",
                    bufsize=0,
                    cwd=self._working_directory,
                    shell=False,
                    creationflags=subprocess.CREATE_NO_WINDOW
                    if hasattr(subprocess, "CREATE_NO_WINDOW")
                    else 0,
                )
                logger.info("Initialized PowerShell session for Windows")
                self._process.stdin.write(
                    "[Console]::InputEncoding = [Console]::OutputEncoding = "
                    "$OutputEncoding = New-Object System.Text.UTF8Encoding($false)\n"
                )
                self._process.stdin.flush()
            else:
                # A persistent non-interactive shell must not emit prompts or
                # source user startup files into the command output protocol.
                self._process = subprocess.Popen(
                    ["/bin/bash", "--noprofile", "--norc"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,  # Combine stderr with stdout
                    text=True,
                    encoding="utf-8",
                    bufsize=0,
                    cwd=self._working_directory,
                    shell=False,
                    # Commands run host programs, so they get the host's library path, not the bundle's.
                    env=host_child_environment(drop=("BASH_ENV", "ENV")),
                )
                logger.info("Initialized bash session for Unix/Linux/Mac")

            # Start output reader thread for non-blocking reads
            self._reader_thread = _OutputReader(self._process)
            self._reader_thread.start()

        except Exception as e:
            logger.error(f"Failed to initialize terminal session: {e}")
            raise

    def _ensure_session(self):
        """Ensure the terminal session is alive."""
        if not self._process or self._process.poll() is not None or not self._reader_thread.is_alive():
            logger.warning("Terminal session died, reinitializing...")
            self._close_session()
            self._initialize_session()

    async def read_file(
        self, path: PathLike, encoding: Optional[str] = None
    ) -> TerminalResponse:
        """Read file contents without shell interpolation or newline conversion."""
        try:
            self._operation_count += 1

            with self._resolve_filesystem_path(path).open("rb") as stream:
                raw = stream.read(OUTPUT_LIMIT + 1)
            # UTF-8 (the default) needs no transcoding or second size check.
            encoding = encoding or self.encoding
            if len(raw) > OUTPUT_LIMIT:
                content = None
            elif encoding == "utf-8":
                content = raw.decode("utf-8")
            else:
                # Preserve text-mode BOM checks, locale handling and newline sequences.
                with io.TextIOWrapper(io.BytesIO(raw), encoding=encoding, newline="") as text:
                    content = text.read()
                if utf8_size(content) > OUTPUT_LIMIT:
                    content = None
            if content is None:
                return TerminalResponse(
                    success=False, output_truncated=True,
                    error=f"File exceeds the {OUTPUT_LIMIT}-byte read limit",
                    working_directory=self._working_directory, return_code=1,
                )
            return TerminalResponse(
                success=True, output=content,
                working_directory=self._working_directory, return_code=0,
            )
        except Exception as e:
            return TerminalResponse(
                success=False,
                error=f"Error reading file: {str(e)}",
                working_directory=self._working_directory,
                return_code=1,
            )

    async def write_file(
        self, path: PathLike, content: str, encoding: Optional[str] = None
    ) -> TerminalResponse:
        """Write exactly the requested text and encoding, without a shell."""
        try:
            self._operation_count += 1

            # Encode before opening: invalid text/encoding must not truncate a file.
            content_bytes = content.encode(encoding or self.encoding)
            self._resolve_filesystem_path(path).write_bytes(content_bytes)
            return TerminalResponse(
                success=True, output=f"File written successfully: {path}",
                working_directory=self._working_directory, return_code=0,
            )
        except Exception as e:
            return TerminalResponse(
                success=False,
                error=f"Error writing file: {str(e)}",
                working_directory=self._working_directory,
                return_code=1,
            )

    async def is_directory(self, path: PathLike) -> TerminalResponse:
        """Check if path is a directory."""
        try:
            is_dir = self._resolve_filesystem_path(path).is_dir()
            return TerminalResponse(
                success=True,
                output=str(is_dir),
                working_directory=self._working_directory,
                return_code=0,
            )
        except Exception as e:
            return TerminalResponse(
                success=False,
                error=f"Error checking directory: {str(e)}",
                working_directory=self._working_directory,
                return_code=1,
            )

    async def exists(self, path: PathLike) -> TerminalResponse:
        """Check if path exists."""
        try:
            exists = self._resolve_filesystem_path(path).exists()
            return TerminalResponse(
                success=True,
                output=str(exists),
                working_directory=self._working_directory,
                return_code=0,
            )
        except Exception as e:
            return TerminalResponse(
                success=False,
                error=f"Error checking path: {str(e)}",
                working_directory=self._working_directory,
                return_code=1,
            )

    def _resolve_filesystem_path(self, path: PathLike) -> Path:
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = Path(self._working_directory) / candidate
        return candidate

    async def run_command(
        self,
        cmd: str,
        timeout: Optional[float] = None,
        working_directory: Optional[str] = None,
        *, operation: Optional[AsyncOperation] = None,
    ) -> TerminalResponse:
        """Serialize access to the persistent shell and its output markers."""
        async with self._command_lock:
            return await self._run_command(cmd, timeout, working_directory, operation)

    async def _run_command(self, cmd, timeout=None, working_directory=None, operation=None):
        try:
            self._operation_count += 1
            self._ensure_session()

            # Change directory if specified
            target = None
            if working_directory and working_directory != self._working_directory:
                # Relative paths are relative to the session, not to this process.
                resolved = os.path.abspath(os.path.join(
                    self._working_directory, os.path.expanduser(working_directory)))
                if not os.path.isdir(resolved):
                    # Recording a missing directory would also break every later session restart.
                    return TerminalResponse(
                        success=False,
                        error=f"Working directory does not exist: {working_directory}",
                        working_directory=self._working_directory,
                        return_code=1,
                    )
                if not os.access(resolved, os.X_OK):
                    # A failed cd would leave the command running in the previous directory.
                    return TerminalResponse(
                        success=False,
                        error=f"Working directory is not accessible: {working_directory}",
                        working_directory=self._working_directory,
                        return_code=1,
                    )
                target = resolved
            elif self._shell_directory_stale:
                target = self._working_directory
            if target:
                cd_cmd = (
                    f"cd {shlex.quote(target)}"
                    if sys.platform != "win32"
                    else "Set-Location -LiteralPath '{}'".format(target.replace("'", "''"))
                )
                self._process.stdin.write(cd_cmd + "\n")
                self._process.stdin.flush()
                self._working_directory = target
                self._shell_directory_stale = False
                await asyncio.sleep(0.2)  # Give time for directory change

            logger.info(
                f"Running command: {cmd} in directory: {self._working_directory}"
            )

            # Add command termination marker
            marker = f"___COMMAND_DONE_{uuid.uuid4().hex}___"

            if sys.platform == "win32":
                marker_cmd = (
                    "$nocaCommandOK=$?; "
                    "$nocaCommandCode=if ($LASTEXITCODE -ne 0) { $LASTEXITCODE } "
                    "elseif ($nocaCommandOK) { 0 } else { 1 }; "
                    f"Write-Output ('{marker}' + $nocaCommandCode)"
                )
                # PowerShell's redirected command reader chooses its encoding
                # before InputEncoding can be set. Send ASCII transport only.
                encoded = base64.b64encode((cmd + "\n" + marker_cmd).encode("utf-8")).decode("ascii")
                cmd = (
                    "$global:LASTEXITCODE=0\ntry { Invoke-Expression "
                    "([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('"
                    + encoded + "'))) } catch { Write-Output $_; "
                    + f"Write-Output '{marker}1'" + " }"
                )
                marker_cmd = ""
            else:
                # The marker also reports the shell's directory, which commands may change with cd.
                marker_cmd = f"printf '%s%s %s\\n' '{marker}' $? \"$PWD\""

            # Register the reader before submission. It drains stdout even while
            # the shell is still accepting a large script on stdin.
            script = f"{cmd}\n{marker_cmd}\n"
            effective_timeout = timeout or 30
            if operation is not None:
                operation.submitted = True
            try:
                async with asyncio.timeout(effective_timeout):
                    output, done = self._reader_thread.begin(marker)
                    stdin = self._process.stdin
                    if len(script) > 1024:
                        await asyncio.to_thread(stdin.write, script)
                    else:
                        stdin.write(script)
                    stdin.flush()
                    return_code, shell_directory = await done
            except TimeoutError:
                await asyncio.to_thread(self._close_session)
                return TerminalResponse(
                    success=False,
                    error=f"Command timed out after {effective_timeout} seconds",
                    working_directory=self._working_directory,
                    return_code=1,
                )
            except (asyncio.CancelledError, Exception):
                # If the caller disappears or the pipe fails mid-command, its
                # unread output must never be assigned to a subsequent command.
                await asyncio.to_thread(self._close_session)
                raise

            if shell_directory:
                self._working_directory = shell_directory
            if operation is not None and operation.status == "cancelled":
                return operation.result
            output_str, tail = output.finish()
            self._last_output = output_str
            self._last_output_tail = tail

            return TerminalResponse(
                success=return_code == 0,
                output=output_str,
                output_truncated=tail is not None,
                output_tail=tail,
                error=None if return_code == 0 else f"Command exited with status {return_code}",
                return_code=return_code,
                working_directory=self._working_directory,
            )

        except Exception as e:
            import traceback

            error_details = f"Exception: {type(e).__name__}: {str(e)}"
            logger.error(f"Command execution failed: {error_details}")
            logger.error(f"Traceback: {traceback.format_exc()}")

            return TerminalResponse(
                success=False,
                error=f"Error running command: {error_details}",
                working_directory=self._working_directory,
                return_code=1,
            )

    async def start_async_command(
        self, cmd: str, timeout: Optional[float] = None
    ) -> str:
        """Start an asynchronous command and return operation ID."""
        operation_id = str(uuid.uuid4())
        operation = AsyncOperation(operation_id, cmd, self._working_directory, timeout)
        self._active_operations[operation_id] = operation

        # Create background task
        task = asyncio.create_task(self._run_async_command(operation))
        self._background_tasks[operation_id] = task

        logger.info(f"Started async operation {operation_id}: {cmd}")
        return operation_id

    async def _run_async_command(self, operation: AsyncOperation):
        """Run command asynchronously and update operation status."""
        try:
            operation.status = "running"
            result = await self.run_command(operation.command, operation.timeout, operation=operation)
            if operation.status == "cancelled":
                return
            operation.result = result
            operation.status = "completed" if result.success else "failed"
        except Exception as e:
            operation.result = TerminalResponse(
                success=False,
                error=str(e),
                working_directory=operation.working_directory,
                return_code=1,
            )
            operation.status = "failed"
        finally:
            if operation.completed_at is None:
                operation.completed_at = time.time()
            # Remove from background tasks
            if operation.operation_id in self._background_tasks:
                del self._background_tasks[operation.operation_id]

    def get_operation_status(self, operation_id: str) -> Optional[AsyncOperation]:
        """Get status of an async operation."""
        return self._active_operations.get(operation_id)

    def get_active_operations(self) -> Dict[str, AsyncOperation]:
        """Get all active operations."""
        return self._active_operations.copy()

    def cancel_operation(self, operation_id: str) -> bool:
        """Cancel an async operation."""
        task = self._background_tasks.get(operation_id)
        operation = self._active_operations.get(operation_id)
        if task is None or operation is None or operation.completed_at is not None:
            return False

        # A submitted command still owns the shell through its marker or timeout.
        # Keep draining it under the command lock even after the caller cancels.
        if not operation.submitted:
            task.cancel()
            self._background_tasks.pop(operation_id, None)
        operation.status = "cancelled"
        operation.completed_at = time.time()
        operation.result = TerminalResponse(
            success=False, error="Operation cancelled",
            working_directory=operation.working_directory, return_code=1,
        )
        return True

    def get_working_directory(self) -> str:
        """Get current working directory."""
        return self._working_directory

    def set_working_directory(self, path: str) -> bool:
        """Set working directory."""
        try:
            if os.path.isdir(path):
                self._working_directory = os.path.abspath(path)
                self._shell_directory_stale = True
                return True
            return False
        except Exception:
            return False

    def cleanup_completed_operations(self, max_age_seconds: float = 3600):
        """Clean up completed operations older than max_age_seconds."""
        current_time = time.time()
        to_remove = []

        for op_id, operation in self._active_operations.items():
            if (
                operation.completed_at
                and (current_time - operation.completed_at) > max_age_seconds
            ):
                to_remove.append(op_id)

        for op_id in to_remove:
            del self._active_operations[op_id]
            logger.info(f"Cleaned up operation {op_id}")

        return len(to_remove)

    def _close_session(self):
        """Release the shell and its pipes before replacing or destroying it."""
        process = getattr(self, "_process", None)
        if process:
            try:
                if process.poll() is None:
                    process.terminate()
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)
            reader = getattr(self, "_reader_thread", None)
            if reader:
                reader.join(timeout=2)
            for stream in (process.stdin, process.stdout):
                if stream:
                    stream.close()
            self._process = None

    def __del__(self):
        """Cleanup when service is destroyed."""
        self._close_session()
