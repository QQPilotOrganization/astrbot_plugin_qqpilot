"""Optional QQPilot helper programs: get_chat_name and UploadFiles.

The helpers live next to QQPilot's ``config.ini``. On Windows they are the
DLC executables placed in QQPilot's ``data`` directory; on Linux they are the
scripts from QQPilotLinux-Next. Both are optional. Callers treat a missing or
failing helper as "unavailable" and use their normal fallback path.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Optional, Sequence

_HELPER_FILES: dict[str, tuple[str, ...]] = {
    "get_chat_name": (
        "get_chat_name.exe",
        "get_chat_name2.exe",
        "get_chat_name",
        "get_chat_name2",
        "get_chat_name.sh",
        "scripts/get_chat_name.sh",
        "scripts/get_chat_name",
        "scripts/get_chat_name.exe",
    ),
    "upload_files": (
        "UploadFiles.exe",
        "UploadFiles",
        "UploadFiles.sh",
        "upload_files.sh",
        "upload_files",
        "scripts/UploadFiles.sh",
        "scripts/upload_files.sh",
        "scripts/UploadFiles",
        "scripts/UploadFiles.exe",
    ),
}

_UPLOAD_BATCH_SIZE = 8

_NON_NAME_MARKERS = (
    "不存在配置文件，自动生成",
    "截图后读取指定位置的群聊名称",
    "get_chat_name（远程 OCR）",
    "get_chat_name :",
)


def normalize_chat_name(raw: str) -> str:
    """Reduce noisy OCR output to one usable chat title line."""

    text = (raw or "").replace("\ufeff", "").strip()
    if not text:
        return ""
    if any(marker in text for marker in _NON_NAME_MARKERS):
        return ""
    for line in text.splitlines():
        candidate = " ".join(line.strip().strip("\"'“”").split())
        if candidate:
            return candidate[:200]
    return ""


def _candidate_paths(directory: Path, kind: str) -> list[Path]:
    """Return helper candidates in preference order for this platform."""

    names = list(_HELPER_FILES[kind])
    if os.name == "nt":
        # On Windows prefer executables, but still allow Git Bash scripts.
        names.sort(key=lambda name: (not name.lower().endswith(".exe"), name))
    else:
        # On POSIX prefer scripts/binaries without the Windows suffix.
        names.sort(key=lambda name: (name.lower().endswith(".exe"), name))

    paths: list[Path] = []
    for root in (directory, directory / "data", directory / "scripts"):
        for name in names:
            # Names such as scripts/get_chat_name.sh are relative to the
            # configured directory, not to each extra root.
            if "/" in name and root != directory:
                continue
            candidate = (root / name).resolve()
            if candidate not in paths:
                paths.append(candidate)
    return paths


def find_helper(directory: str | Path, kind: str) -> Optional[Path]:
    """Find one helper program under the configured QQPilot directory."""

    if kind not in _HELPER_FILES:
        raise ValueError(f"unknown helper kind: {kind}")
    text = str(directory or "").strip()
    if not text:
        return None
    try:
        base = Path(text).expanduser().resolve()
    except OSError:
        return None
    if not base.is_dir():
        return None
    for candidate in _candidate_paths(base, kind):
        try:
            if candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _is_script(path: Path) -> bool:
    return path.suffix.lower() in {".sh", ".bash"}


def _working_directory(path: Path) -> Path:
    if path.parent.name.lower() == "scripts":
        return path.parent.parent
    return path.parent


def _command_for(path: Path, args: Sequence[str]) -> Optional[list[str]]:
    if _is_script(path):
        bash = shutil.which("bash")
        if not bash:
            return None
        return [bash, str(path), *args]
    return [str(path), *args]


class HelperRunner:
    """Locate and invoke QQPilot's optional helper programs."""

    def __init__(
        self,
        directory: str = "",
        *,
        timeout_sec: float = 90.0,
        logger: Optional[logging.Logger] = None,
    ) -> None:
        self.directory = str(directory or "").strip()
        self.timeout_sec = max(float(timeout_sec), 1.0)
        self.logger = logger or logging.getLogger(__name__)
        self.get_chat_name_path: Optional[Path] = None
        self.upload_files_path: Optional[Path] = None
        self._chat_name_mode: Optional[str] = None
        self.refresh()

    def refresh(self) -> None:
        """Re-scan the configured directory for both helper programs."""

        self.get_chat_name_path = find_helper(self.directory, "get_chat_name")
        self.upload_files_path = find_helper(self.directory, "upload_files")
        self._chat_name_mode = None

    @property
    def has_get_chat_name(self) -> bool:
        """Whether the OCR chat-name helper is available."""

        return self.get_chat_name_path is not None

    @property
    def has_upload_files(self) -> bool:
        """Whether the file upload helper is available."""

        return self.upload_files_path is not None

    def describe(self) -> dict[str, object]:
        """Return non-secret helper status for the health endpoint."""

        return {
            "directory": self.directory,
            "get_chat_name": {
                "available": self.has_get_chat_name,
                "path": str(self.get_chat_name_path or ""),
            },
            "upload_files": {
                "available": self.has_upload_files,
                "path": str(self.upload_files_path or ""),
            },
        }

    def _run_sync(
        self, argv: Sequence[str], cwd: Path, timeout_sec: float
    ) -> tuple[int, str, str]:
        creationflags = 0
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result = subprocess.run(
            list(argv),
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_sec,
            check=False,
            creationflags=creationflags,
        )
        stdout = (result.stdout or b"").decode("utf-8", errors="replace")
        stderr = (result.stderr or b"").decode("utf-8", errors="replace")
        return int(result.returncode), stdout, stderr

    async def _run(
        self, path: Path, args: Sequence[str]
    ) -> tuple[int, str, str] | None:
        argv = _command_for(path, args)
        if argv is None:
            self.logger.warning(
                "Cannot run helper script %s: bash was not found on PATH", path
            )
            return None
        cwd = _working_directory(path)
        try:
            return await asyncio.to_thread(
                self._run_sync, argv, cwd, self.timeout_sec
            )
        except subprocess.TimeoutExpired:
            self.logger.warning(
                "Helper program timed out after %.0fs: %s",
                self.timeout_sec,
                path,
            )
        except OSError as exc:
            self.logger.warning("Failed to start helper program %s: %s", path, exc)
        return None

    async def get_chat_name(self) -> Optional[str]:
        """Read the current chat title with the OCR helper.

        The Windows helper writes its result to a file and prefers the Chinese
        OCR pack. The Linux-Next script prints JSON to stdout. Any failure
        returns ``None`` so the caller can fall back to history classification.
        """

        path = self.get_chat_name_path
        if path is None:
            return None

        if _is_script(path):
            result = await self._run(path, ["--json"])
            if result is None:
                return None
            code, stdout, stderr = result
            if code != 0:
                self.logger.warning(
                    "get_chat_name failed (exit %s): %s",
                    code,
                    (stderr or stdout).strip()[:500],
                )
                return None
            raw = _extract_linux_chat_name(stdout)
        else:
            if self._chat_name_mode is None:
                self._chat_name_mode = await self._detect_windows_chat_name_mode(path)
            if self._chat_name_mode == "v2":
                raw = await self._get_chat_name_v2(path)
            else:
                raw = await self._get_chat_name_windows(path)

        name = normalize_chat_name(raw or "")
        if not name:
            self.logger.warning(
                "get_chat_name returned no usable chat name; falling back to history classification"
            )
            return None
        return name

    async def _detect_windows_chat_name_mode(self, path: Path) -> str:
        """Tell the Windows helper variants apart from their ``-h`` text.

        ``get_chat_name`` v1 (Windows OCR) prints an option list containing
        ``-l`` and ``-o``. ``get_chat_name2`` only handles ``-h`` and prints
        one description line; it always writes the title to stdout.
        """

        result = await self._run(path, ["-h"])
        if result is None:
            return "unknown"
        _code, stdout, stderr = result
        text = f"{stdout}\n{stderr}"
        if "截图后读取指定位置的群聊名称" in text:
            return "v2"
        if ("-l" in text or "--language" in text) and (
            "-o" in text or "--output" in text
        ):
            return "v1"
        return "unknown"

    async def _get_chat_name_v2(self, path: Path) -> str:
        """Read get_chat_name2's stdout-only result."""

        result = await self._run(path, [])
        if result is None:
            return ""
        code, stdout, stderr = result
        if code != 0:
            self.logger.warning(
                "get_chat_name2 failed (exit %s): %s",
                code,
                (stderr or stdout).strip()[:500],
            )
            return ""
        return stdout

    async def _get_chat_name_windows(self, path: Path) -> str:
        temp_path = Path(tempfile.gettempdir()) / (
            f"astrbot-qqpilot-chat-name-{os.getpid()}-{uuid.uuid4().hex}.txt"
        )
        try:
            result = await self._run(
                path, ["-l", "zh-Hans-CN", "-o", str(temp_path)]
            )
            raw = _pick_windows_chat_name(result, temp_path)
            if raw:
                return raw

            # get_chat_name v2 ignores -l/-o and prints the title to stdout.
            # get_chat_name v1 supports -o, but its -o attempt can fail when the
            # requested Windows OCR language pack is unavailable. Running the
            # program with no arguments works for both variants: v1 uses the
            # system OCR language and prints to stdout, while v2 keeps printing
            # its title to stdout.
            if result is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                result = await self._run(path, [])
                raw = _pick_windows_chat_name(result, temp_path)
                if raw:
                    return raw

            if result is not None and result[0] != 0:
                self.logger.warning(
                    "get_chat_name failed (exit %s): %s",
                    result[0],
                    (result[2] or result[1]).strip()[:500],
                )
        finally:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                pass
        return raw

    async def upload_files(self, files: Sequence[str | Path]) -> tuple[bool, str]:
        """Send files to the current QQ chat using UploadFiles.

        Returns ``(ok, detail)``. A ``False`` result means the caller should
        keep the files in the ChatCompletion response as a fallback.
        """

        path = self.upload_files_path
        if path is None:
            return False, "UploadFiles helper is not configured"
        resolved: list[str] = []
        for item in files:
            candidate = Path(item).expanduser()
            try:
                if candidate.is_file():
                    resolved.append(str(candidate.resolve()))
            except OSError:
                continue
        if not resolved:
            return False, "no existing files to upload"

        details: list[str] = []
        for start in range(0, len(resolved), _UPLOAD_BATCH_SIZE):
            batch = resolved[start : start + _UPLOAD_BATCH_SIZE]
            result = await self._run(path, batch)
            if result is None:
                return False, "UploadFiles could not be started"
            code, stdout, stderr = result
            detail = (stdout or stderr).strip()[:500]
            if code != 0:
                return False, detail or f"UploadFiles exited with code {code}"
            if detail:
                details.append(detail)
        return True, "\n".join(details)[:500]


def _pick_windows_chat_name(
    result: tuple[int, str, str] | None, temp_path: Path
) -> str:
    """Read either the v1 output file or the v2 stdout output."""

    if result is None:
        return ""
    code, stdout, _stderr = result
    if code != 0:
        return ""
    file_text = _read_text_file(temp_path)
    if file_text.strip():
        return file_text
    return stdout


def _read_text_file(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return ""


def _extract_linux_chat_name(stdout: str) -> str:
    """Read the name from Linux-Next's JSON output, or its last text line."""

    text = (stdout or "").strip()
    if not text:
        return ""
    start = text.find("{")
    if start != -1:
        try:
            payload = json.loads(text[start:])
        except (ValueError, TypeError):
            payload = None
        if isinstance(payload, dict):
            name = payload.get("name")
            if isinstance(name, str):
                return name
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return lines[-1] if lines else ""
