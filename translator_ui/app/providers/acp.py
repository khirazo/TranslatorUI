"""ACP translation provider using a restricted stdio session per request."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import anyio

from app.config import (
    ACP_DEFAULT_MODEL_ID,
    REPOSITORY_ROOT,
    ModelSettings,
    ProviderSettings,
    TranslationOptions,
)
from app.providers.base import TranslationProviderError
from app.providers.openai_compatible import (
    _BoundaryOutputFilter,
    build_generic_prompt,
    generate_translation_boundary,
)

_PROTOCOL_VERSION = 1
_POLL_SECONDS = 0.25
_STDERR_TAIL_CHARS = 2_000
ACP_WORKSPACE_DIR = REPOSITORY_ROOT / "acp-workspace"
# ACP agents are expensive local child processes.  Serializing them avoids
# accidental concurrent agent sessions from repeated browser submissions.
_ACP_SLOT = asyncio.Semaphore(1)
logger = logging.getLogger("uvicorn.error")


class AcpManager:
    """Own one initialized agent and serialize all of its operations."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._provider: AcpProvider | None = None
        self._key: tuple[Any, ...] | None = None

    async def _select(self, settings: ProviderSettings) -> AcpProvider:
        candidate = AcpProvider(settings)
        key = (
            settings,
            candidate._command(),
            str(candidate._workspace()),
            candidate._child_environment(),
        )
        if self._provider is None or self._key != key:
            if self._provider is not None:
                await self._provider.close()
            candidate._reuse = True
            self._provider, self._key = candidate, key
        return self._provider

    async def translate(self, settings: ProviderSettings, **kwargs: Any) -> AsyncIterator[str]:
        async with self._lock:
            provider = await self._select(settings)
            async with contextlib.aclosing(provider.translate(**kwargs)) as stream:
                async for chunk in stream:
                    yield chunk

    async def discover_models(self, settings: ProviderSettings) -> tuple[ModelSettings, ...]:
        async with self._lock:
            provider = await self._select(settings)
            return await provider.discover_models()

    async def close(self) -> None:
        async with self._lock:
            if self._provider is not None:
                await self._provider.close()
                self._provider = None
                self._key = None

    async def reconcile(self, settings: Any) -> None:
        async with self._lock:
            if self._provider is not None:
                current = next(
                    (
                        p
                        for p in settings.selectable_providers
                        if p.id == self._provider._settings.id and p.kind == "acp"
                    ),
                    None,
                )
                if current != self._provider._settings:
                    await self._provider.close()
                    self._provider, self._key = None, None


class ManagedAcpProvider:
    def __init__(self, settings: ProviderSettings, manager: AcpManager) -> None:
        self._settings = settings
        self._manager = manager

    def translate(self, **kwargs: Any) -> AsyncIterator[str]:
        return self._manager.translate(self._settings, **kwargs)


class AcpProvider:
    """Translate through an ACP agent without advertising filesystem or terminal tools."""

    def __init__(self, settings: ProviderSettings) -> None:
        self._settings = settings
        self._stderr_tasks: dict[asyncio.subprocess.Process, asyncio.Task[str]] = {}
        self._auth_methods: tuple[str, ...] = ()
        self._operation = "process startup"
        self._process: asyncio.subprocess.Process | None = None
        self._reuse = False
        self._next_id = 0

    def _request_id(self) -> int:
        self._next_id += 1
        return self._next_id

    async def close(self) -> None:
        process = self._process
        if process is not None:
            with anyio.CancelScope(shield=True):
                await self._stop_tree(process)
                self._process = None

    async def _connection(
        self, command: tuple[str, ...], workspace: Path
    ) -> asyncio.subprocess.Process:
        if self._process is not None and self._process.returncode is not None:
            await self.close()
        if self._process is None:
            process = await self._start(command, workspace)
            self._process = process
            try:
                logger.info("ACP provider %s: initializing agent.", self._settings.id)
                await self._initialize(process)
            except BaseException:
                await self.close()
                raise
        return self._process

    async def translate(
        self,
        *,
        text: str,
        source_lang: str,
        target_lang: str,
        options: TranslationOptions,
    ) -> AsyncIterator[str]:
        try:
            async with _ACP_SLOT:
                async with asyncio.timeout(self._settings.timeout_seconds):
                    async with contextlib.aclosing(
                        self._translate(
                            text=text,
                            source_lang=source_lang,
                            target_lang=target_lang,
                            options=options,
                        )
                    ) as stream:
                        async for chunk in stream:
                            yield chunk
        except TimeoutError as error:
            raise TranslationProviderError(
                f"ACP agent did not finish within {self._settings.timeout_seconds} seconds."
            ) from error

    async def discover_models(self) -> tuple[ModelSettings, ...]:
        """Read portable model/effort capabilities in a fresh restricted session."""
        try:
            async with _ACP_SLOT:
                async with asyncio.timeout(self._settings.timeout_seconds):
                    command = self._command()
                    workspace = self._workspace()
                    logger.info(
                        "ACP provider %s: starting capability discovery in the dedicated "
                        "workspace.",
                        self._settings.id,
                    )
                    process = await self._connection(command, workspace)
                    completed = False
                    try:
                        logger.info(
                            "ACP provider %s: creating capability session.", self._settings.id
                        )
                        created = await self._request(
                            process, 2, "session/new", {"cwd": str(workspace), "mcpServers": []}
                        )
                        session_id = created.get("sessionId")
                        if not isinstance(session_id, str) or not session_id:
                            raise TranslationProviderError(
                                "ACP agent did not create a translation session."
                            )
                            logger.info(
                                "ACP provider %s: reading model capabilities.", self._settings.id
                            )
                        await self._set_mode(process, session_id, created)
                        model_option = self._select_option(created.get("configOptions"), "model")
                        if model_option is None:
                            completed = True
                            return (ModelSettings(id=ACP_DEFAULT_MODEL_ID, name="Agent default"),)
                        discovered: list[ModelSettings] = []
                        for request_id, model_id in enumerate(
                            self._option_values(model_option), start=30
                        ):
                            result = await self._request(
                                process,
                                request_id,
                                "session/set_config_option",
                                {
                                    "sessionId": session_id,
                                    "configId": model_option["id"],
                                    "value": model_id,
                                },
                            )
                            effort_option = self._select_option(
                                result.get("configOptions"), "thought_level"
                            )
                            efforts = self._option_values(effort_option)
                            discovered.append(
                                ModelSettings(
                                    id=model_id,
                                    efforts=efforts,
                                    default_effort=efforts[0] if efforts else None,
                                    effort_request_field="effort" if efforts else None,
                                )
                            )
                        completed = True
                        return tuple(discovered) or (
                            ModelSettings(id=ACP_DEFAULT_MODEL_ID, name="Agent default"),
                        )
                    finally:
                        if not completed or not self._reuse:
                            await self.close()
        except TimeoutError as error:
            raise TranslationProviderError(
                "ACP agent did not finish capability discovery within "
                f"{self._settings.timeout_seconds} seconds."
            ) from error

    async def _translate(
        self, *, text: str, source_lang: str, target_lang: str, options: TranslationOptions
    ) -> AsyncIterator[str]:
        command = self._command()
        boundary = generate_translation_boundary(text)
        prompt = build_generic_prompt(
            text=text,
            source_lang=source_lang,
            target_lang=target_lang,
            form=options.japanese_style,
            boundary=boundary,
        )
        output_filter = _BoundaryOutputFilter(boundary)

        workspace = self._workspace()
        process = await self._connection(command, workspace)
        completed = False
        try:
            created = await self._request(
                process, 2, "session/new", {"cwd": str(workspace), "mcpServers": []}
            )
            session_id = created.get("sessionId")
            if not isinstance(session_id, str) or not session_id:
                raise TranslationProviderError("ACP agent did not create a translation session.")
            await self._set_mode(process, session_id, created)
            config_options = created.get("configOptions")
            request_id = 3
            request_id, config_options = await self._set_option(
                process, request_id, session_id, config_options, "model", options.model_id
            )
            request_id, _ = await self._set_option(
                process, request_id, session_id, config_options, "thought_level", options.effort
            )
            request_id = self._request_id()
            await self._send(
                process,
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "method": "session/prompt",
                    "params": {
                        "sessionId": session_id,
                        "prompt": [{"type": "text", "text": prompt}],
                    },
                },
            )
            async for chunk in self._stream_prompt(process, request_id, session_id):
                filtered = output_filter.feed(chunk)
                if filtered:
                    yield filtered
            final = output_filter.finish()
            if final:
                yield final
            completed = True
        finally:
            if not completed or not self._reuse:
                await self.close()

    @staticmethod
    def _workspace() -> Path:
        ACP_WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)
        return ACP_WORKSPACE_DIR.resolve()

    def _command(self) -> tuple[str, ...]:
        if not self._settings.command:
            raise TranslationProviderError("ACP provider has no configured command.")
        executable = shutil.which(self._settings.command[0])
        if executable is None:
            raise TranslationProviderError("Configured ACP command was not found on PATH.")
        return (executable, *self._settings.command[1:])

    async def _start(self, command: tuple[str, ...], cwd: Path) -> asyncio.subprocess.Process:
        kwargs: dict[str, Any] = {"cwd": str(cwd), "env": self._child_environment()}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            kwargs["start_new_session"] = True
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                **kwargs,
            )
            assert process.stderr is not None
            self._stderr_tasks[process] = asyncio.create_task(self._drain_stderr(process.stderr))
            return process
        except OSError as error:
            raise TranslationProviderError("Could not start the configured ACP command.") from error

    def _child_environment(self) -> dict[str, str]:
        """Pass runtime basics and explicitly allowed variables, never the whole app environment."""
        required = ("PATH", "Path", "SYSTEMROOT", "SystemRoot", "COMSPEC", "ComSpec", "TEMP", "TMP")
        names = (*required, *self._settings.environment)
        return {name: os.environ[name] for name in names if name in os.environ}

    @staticmethod
    async def _drain_stderr(stream: asyncio.StreamReader) -> str:
        """Prevent stderr backpressure while retaining only a bounded diagnostic tail."""
        tail = ""
        while chunk := await stream.read(1024):
            tail = (tail + chunk.decode(errors="replace"))[-_STDERR_TAIL_CHARS:]
        return tail

    async def _send(self, process: asyncio.subprocess.Process, message: dict[str, Any]) -> None:
        if process.stdin is None:
            raise TranslationProviderError("ACP agent exited before accepting a request.")
        process.stdin.write((json.dumps(message) + "\n").encode())
        try:
            await process.stdin.drain()
        except (BrokenPipeError, ConnectionResetError) as error:
            raise await self._unexpected_exit(process) from error

    async def _initialize(self, process: asyncio.subprocess.Process) -> None:
        result = await self._request(
            process,
            1,
            "initialize",
            {
                "protocolVersion": _PROTOCOL_VERSION,
                "clientCapabilities": {
                    "fs": {"readTextFile": False, "writeTextFile": False},
                    "terminal": False,
                },
                "clientInfo": {"name": "TranslatorUI", "version": "1.0"},
            },
        )
        if result.get("protocolVersion") != _PROTOCOL_VERSION:
            raise TranslationProviderError("ACP agent uses an unsupported protocol version.")
        methods = result.get("authMethods")
        self._auth_methods = (
            tuple(
                str(method.get("name") or method.get("id"))
                for method in methods
                if isinstance(method, dict)
            )
            if isinstance(methods, list)
            else ()
        )

    async def _read(self, process: asyncio.subprocess.Process) -> dict[str, Any]:
        if process.stdout is None:
            raise TranslationProviderError("ACP agent has no stdout stream.")
        while True:
            try:
                line = await asyncio.wait_for(process.stdout.readline(), timeout=_POLL_SECONDS)
            except TimeoutError as error:
                if process.returncode is not None:
                    raise await self._unexpected_exit(process) from error
                continue
            if not line:
                raise await self._unexpected_exit(process)
            try:
                message = json.loads(line)
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(message, dict):
                return message

    async def _unexpected_exit(
        self, process: asyncio.subprocess.Process
    ) -> TranslationProviderError:
        returncode = process.returncode
        if returncode is None:
            returncode = await process.wait()
        stderr_task = self._stderr_tasks.get(process)
        stderr_tail = await stderr_task if stderr_task is not None else ""
        if stderr_tail:
            logger.warning(
                "ACP provider %s exited during %s with code %s. Standard error tail "
                "(credentials redacted):\n%s",
                self._settings.id,
                self._operation,
                returncode,
                self._redact_diagnostic(stderr_tail),
            )
        else:
            logger.warning(
                "ACP provider %s exited during %s with code %s and no standard error output.",
                self._settings.id,
                self._operation,
                returncode,
            )
        return TranslationProviderError(
            f"ACP agent exited unexpectedly during {self._operation} (exit code {returncode})."
        )

    @staticmethod
    def _redact_diagnostic(value: str) -> str:
        redacted = re.sub(r"(?i)\b(bearer\s+)[^\s]+", r"\1[REDACTED]", value)
        return re.sub(
            r"(?i)([\"']?(?:api[_-]?key|token|secret|password)[\"']?\s*[:=]\s*[\"']?)[^\s,;\"'}]+",
            r"\1[REDACTED]",
            redacted,
        )

    async def _request(
        self,
        process: asyncio.subprocess.Process,
        request_id: int,
        method: str,
        params: dict[str, Any],
    ) -> dict[str, Any]:
        request_id = self._request_id()
        self._operation = method
        await self._send(
            process, {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        )
        while True:
            message = await self._read(process)
            if "method" in message:
                await self._handle_agent_request(process, message)
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message:
                raise self._rpc_error(method, message["error"])
            result = message.get("result")
            return result if isinstance(result, dict) else {}

    async def _handle_agent_request(
        self, process: asyncio.subprocess.Process, message: dict[str, Any]
    ) -> None:
        if "id" not in message:
            return
        if message.get("method") == "session/request_permission":
            response: dict[str, Any] = {"result": {"outcome": {"outcome": "cancelled"}}}
        else:
            response = {"error": {"code": -32601, "message": "Method not found"}}
        await self._send(process, {"jsonrpc": "2.0", "id": message["id"], **response})

    def _rpc_error(self, method: str, error: Any) -> TranslationProviderError:
        if not isinstance(error, dict):
            return TranslationProviderError(f"ACP {method} request was rejected.")
        message = str(error.get("message") or "request was rejected")[:500]
        detail = f"ACP {method} failed: {message}"
        lowered = message.lower()
        if "trust" in lowered:
            detail += " Use a different dedicated workspace or update the agent trust setting."
        elif "auth" in lowered or "login" in lowered or error.get("code") == -32000:
            methods = ", ".join(self._auth_methods) or "the agent's supported method"
            detail += f" Log in with the agent CLI first ({methods})."
        elif "licen" in lowered:
            detail += " Accept the agent license before retrying."
        return TranslationProviderError(detail)

    async def _set_mode(
        self, process: asyncio.subprocess.Process, session_id: str, created: dict[str, Any]
    ) -> None:
        if not self._settings.mode:
            return
        modes = created.get("modes")
        available = modes.get("availableModes", []) if isinstance(modes, dict) else []
        if self._settings.mode not in [
            item.get("id") for item in available if isinstance(item, dict)
        ]:
            raise TranslationProviderError("Configured ACP mode is unavailable.")
        await self._request(
            process,
            20,
            "session/set_mode",
            {"sessionId": session_id, "modeId": self._settings.mode},
        )

    async def _set_option(
        self,
        process: asyncio.subprocess.Process,
        request_id: int,
        session_id: str,
        config_options: Any,
        category: str,
        value: str | None,
    ) -> tuple[int, Any]:
        if not value or not isinstance(config_options, list):
            return request_id, config_options
        if category == "model" and value == ACP_DEFAULT_MODEL_ID:
            return request_id, config_options
        option = self._select_option(config_options, category)
        if option is None or not isinstance(option.get("id"), str):
            raise TranslationProviderError(
                f"ACP agent does not offer the requested {category} setting."
            )
        result = await self._request(
            process,
            request_id,
            "session/set_config_option",
            {"sessionId": session_id, "configId": option["id"], "value": value},
        )
        return request_id + 1, result.get("configOptions", config_options)

    @staticmethod
    def _select_option(config_options: Any, category: str) -> dict[str, Any] | None:
        if not isinstance(config_options, list):
            return None
        for option in config_options:
            if (
                isinstance(option, dict)
                and option.get("category") == category
                and option.get("type") == "select"
                and isinstance(option.get("id"), str)
                and AcpProvider._option_values(option)
            ):
                return option
        return None

    @staticmethod
    def _option_values(option: dict[str, Any] | None) -> tuple[str, ...]:
        if option is None:
            return ()
        values: list[str] = []
        for entry in option.get("options", []):
            if not isinstance(entry, dict):
                continue
            for candidate in entry.get("options", [entry]):
                value = candidate.get("value") if isinstance(candidate, dict) else None
                if isinstance(value, str) and value and value not in values:
                    values.append(value)
        return tuple(values)

    async def _stream_prompt(
        self, process: asyncio.subprocess.Process, request_id: int, session_id: str
    ) -> AsyncIterator[str]:
        while True:
            message = await self._read(process)
            if "method" in message:
                params = message.get("params")
                if (
                    message.get("method") == "session/update"
                    and isinstance(params, dict)
                    and params.get("sessionId") == session_id
                ):
                    update = (
                        message.get("params", {}).get("update", {})
                        if isinstance(message.get("params"), dict)
                        else {}
                    )
                    content = (
                        update.get("content")
                        if update.get("sessionUpdate") == "agent_message_chunk"
                        else None
                    )
                    if (
                        isinstance(content, dict)
                        and content.get("type") == "text"
                        and isinstance(content.get("text"), str)
                    ):
                        yield content["text"]
                await self._handle_agent_request(process, message)
                continue
            if message.get("id") != request_id:
                continue
            if "error" in message or message.get("result", {}).get("stopReason") != "end_turn":
                raise TranslationProviderError(
                    "ACP agent did not complete the translation normally."
                )
            return

    async def _stop_tree(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is None:
            if os.name == "nt":
                with contextlib.suppress(OSError):
                    killer = await asyncio.create_subprocess_exec(
                        "taskkill",
                        "/T",
                        "/F",
                        "/PID",
                        str(process.pid),
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await asyncio.wait_for(killer.wait(), timeout=5)
            else:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=2)
            if process.returncode is None:
                process.kill()
                await process.wait()
        if process.stdin is not None:
            process.stdin.close()
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                await process.stdin.wait_closed()
        stderr_task = self._stderr_tasks.pop(process, None)
        if stderr_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await stderr_task
