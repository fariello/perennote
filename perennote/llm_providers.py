"""Multi-backend LLM provider adapters, prompt assembly, sandboxing, and redaction.

Supports:
- Five sandboxed local Command-Line Interface (CLI) drivers permitted **only**
  when ``PERENNOTE_MODE == "solo"`` (fail closed otherwise):
  ``agy``, ``opencode``, ``kiro-cli``, ``claude``, and ``codex``.
- Two lean ``httpx`` direct HTTP API drivers routed through
  ``perennote.net_guard`` (zero vendor SDK dependencies):
  ``openai_compatible`` and ``anthropic``.

All providers enforce strict JSON schema validation returning 2 to 3 editable
card draft variants and never trigger email delivery or social posting.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import signal
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from .auth import resolve_perennote_mode
from .jobs import MAX_ERROR_LENGTH, redact_job_error
from .net_guard import (
    NetGuardError,
    RedirectBlockedError,
    SSRFBlockedError,
    create_pinned_async_client,
)

LOCAL_CLI_DRIVERS: frozenset[str] = frozenset(
    {"agy", "opencode", "kiro-cli", "claude", "codex"}
)
HTTP_API_DRIVERS: frozenset[str] = frozenset({"openai_compatible", "anthropic"})
ALL_DRIVER_TYPES: frozenset[str] = LOCAL_CLI_DRIVERS | HTTP_API_DRIVERS

DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
DEFAULT_ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_TIMEOUT_SECONDS = 60.0
DEFAULT_MAX_STDOUT_BYTES = 256 * 1024
DEFAULT_MAX_STDERR_BYTES = 64 * 1024

MIN_VARIANTS = 2
MAX_VARIANTS = 3
MAX_LABEL_CHARS = 80
MAX_SUBJECT_CHARS = 200
MAX_SALUTATION_CHARS = 160
MAX_PARAGRAPH_CHARS = 2000
MAX_PARAGRAPHS = 12
MAX_CLOSING_CHARS = 120

_CLI_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TERM",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "NODE_EXTRA_CA_CERTS",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "ANTHROPIC_API_KEY",
        "OPENAI_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "OPENROUTER_API_KEY",
        "CODEX_HOME",
        "CLAUDE_CONFIG_DIR",
        "AWS_PROFILE",
        "AWS_REGION",
        "AWS_DEFAULT_REGION",
    }
)

_FORBIDDEN_CLI_ENV_KEYS: frozenset[str] = frozenset(
    {
        "PERENNOTE_MASTER_KEY",
        "PERENNOTE_MASTER_KEYS",
        "PERENNOTE_MASTER_KEY_FILE",
        "PERENNOTE_MASTER_KEY_VERSION",
        "PERENNOTE_DATABASE_URL",
        "PERENNOTE_PROXY_SECRET",
        "PERENNOTE_SMTP_ENV",
        "GMAIL_APP_PASSWORD",
    }
)

_CODE_FENCE_RE = re.compile(
    r"^\s*```(?:json|JSON)?\s*\n(.*?)\n```\s*$",
    re.DOTALL,
)

_REQUIRED_VARIANT_KEYS: frozenset[str] = frozenset(
    {"label", "subject", "salutation", "paragraphs", "closing"}
)


class LLMProviderError(RuntimeError):
    """Base error for LLM provider configuration, execution, and output validation."""


class LocalCLIDisallowedError(LLMProviderError):
    """Raised when a local CLI driver is invoked outside ``PERENNOTE_MODE == 'solo'``."""


class LLMConfigError(LLMProviderError):
    """Raised when an LLM backend configuration (driver, model, or URL) is invalid."""


class LLMTimeoutError(LLMProviderError, TimeoutError):
    """Raised when an LLM CLI subprocess or HTTP request exceeds its wall-clock timeout."""


class LLMOutputLimitError(LLMProviderError):
    """Raised when CLI stdout exceeds the configured byte cap."""


class LLMOutputValidationError(LLMProviderError):
    """Raised when LLM output violates the strict 2-to-3 variant JSON schema."""


class LLMExecutionError(LLMProviderError):
    """Raised when a CLI or HTTP provider fails during generation."""


def is_local_cli_allowed(
    *,
    mode: str | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True strictly when ``PERENNOTE_MODE == 'solo'`` (fail closed otherwise)."""
    return resolve_perennote_mode(mode, env=env) == "solo"


def require_local_cli_allowed(
    *,
    mode: str | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Refuse local CLI execution unless ``PERENNOTE_MODE == 'solo'``."""
    if not is_local_cli_allowed(mode=mode, env=env):
        resolved = resolve_perennote_mode(mode, env=env) or "unset/invalid"
        raise LocalCLIDisallowedError(
            f"Local CLI LLM drivers are permitted only when PERENNOTE_MODE=solo "
            f"(current mode: {resolved})."
        )


def validate_driver_type(driver_type: str) -> str:
    """Validate and normalize a configured LLM driver type."""
    normalized = str(driver_type or "").strip().lower()
    if normalized not in ALL_DRIVER_TYPES:
        allowed = ", ".join(sorted(ALL_DRIVER_TYPES))
        raise LLMConfigError(f"Unsupported LLM driver_type {driver_type!r}; expected one of: {allowed}.")
    return normalized


def validate_model_name(model: str, *, required: bool = False) -> str:
    """Validate a model name against option injection, whitespace, and control characters."""
    if not isinstance(model, str):
        raise LLMConfigError("Model name must be a string.")
    cleaned = model.strip()
    if not cleaned:
        if required:
            raise LLMConfigError("Model name is required for this backend driver.")
        return ""
    if len(cleaned) > 255:
        raise LLMConfigError("Model name must be 255 characters or fewer.")
    if cleaned.startswith("-"):
        raise LLMConfigError("Model name must not start with '-' (option injection refused).")
    for ch in cleaned:
        code = ord(ch)
        if code < 32 or code == 127 or ch.isspace():
            raise LLMConfigError("Model name must not contain whitespace or control characters.")
    return cleaned


def _encode_secret_variants(secret: str) -> list[str]:
    """Return raw plus standard/urlsafe base64 encodings of a secret for thorough scrubbing."""
    raw = str(secret or "")
    if not raw:
        return []
    raw_bytes = raw.encode("utf-8", errors="ignore")
    b64_std = base64.b64encode(raw_bytes).decode("ascii")
    b64_url = base64.urlsafe_b64encode(raw_bytes).decode("ascii")
    candidates = [
        raw,
        b64_std,
        b64_std.rstrip("="),
        b64_url,
        b64_url.rstrip("="),
    ]
    out: list[str] = []
    for item in candidates:
        if item and item not in out:
            out.append(item)
    return out


def redact_llm_text(
    text: str,
    *,
    secrets: Sequence[str] = (),
    prompt_snippets: Sequence[str] = (),
    max_length: int = MAX_ERROR_LENGTH,
) -> str:
    """Redact raw/base64 API keys, auth headers, and prompt content from errors, SSE, and logs."""
    if not text:
        return ""
    cleaned = str(text)

    expanded_secrets: list[str] = []
    for secret in secrets:
        expanded_secrets.extend(_encode_secret_variants(secret))
    # Sort longest first so partial matches do not leave fragments behind.
    for token in sorted(set(expanded_secrets), key=len, reverse=True):
        if token:
            cleaned = cleaned.replace(token, "[REDACTED]")

    # Redact full prompt snippets and significant lines inside them.
    prompt_candidates: set[str] = set()
    for snippet in prompt_snippets:
        if not snippet:
            continue
        stripped = str(snippet).strip()
        if stripped:
            prompt_candidates.add(stripped)
        for line in stripped.splitlines():
            line_clean = line.strip()
            if len(line_clean) >= 8:
                prompt_candidates.add(line_clean)

    for candidate in sorted(prompt_candidates, key=len, reverse=True):
        cleaned = cleaned.replace(candidate, "[REDACTED_PROMPT]")

    return redact_job_error(cleaned, extra_secrets=expanded_secrets, max_length=max_length)


@dataclass(frozen=True)
class GenerationPromptContext:
    """Structured prompt inputs for occasion-aware card draft generation."""

    recipient_name: str
    recipient_salutation: str = ""
    occasion_type: str = "personal"
    approved_context: str = ""
    private_context: str = ""
    prior_correspondence: tuple[str, ...] = ()
    signer_group_name: str = ""
    signer_names: tuple[str, ...] = ()
    non_signing_names: tuple[str, ...] = ()
    closing_default: str = "Warmly,"
    include_writing_style: bool = True
    writing_style_md: str = ""
    style_notes_md: str = ""
    user_guidance: str = ""

    def prompt_redaction_snippets(self) -> tuple[str, ...]:
        """Return sensitive/personal prompt fields to scrub from errors and logs."""
        items: list[str] = []
        for val in (
            self.approved_context,
            self.private_context,
            self.writing_style_md,
            self.style_notes_md,
            self.user_guidance,
        ):
            if val and val.strip():
                items.append(val.strip())
        for summary in self.prior_correspondence:
            if summary and summary.strip():
                items.append(summary.strip())
        return tuple(items)

    @property
    def voice_mode(self) -> str:
        """Return ``plural`` when 2+ signers or non-signing co-family names are present, else ``singular``."""
        total_people = len([n for n in self.signer_names if n.strip()]) + len(
            [n for n in self.non_signing_names if n.strip()]
        )
        return "plural" if total_people >= 2 else "singular"


def build_generation_prompts(ctx: GenerationPromptContext) -> tuple[str, str]:
    """Build ``(system_prompt, user_prompt)`` separating approved facts from private tone context."""
    voice_instruction = (
        'Use plural first-person voice ("We", "us", "our") because multiple signers or family members are signing this card.'
        if ctx.voice_mode == "plural"
        else 'Use singular first-person voice ("I", "me", "my") because a single signer is sending this card.'
    )

    system_prompt = (
        "You are an editorial assistant helping draft warm, personal correspondence cards.\n"
        "Strict rules:\n"
        "1. Return ONLY a single valid JSON object with top-level key \"variants\" containing 2 or 3 draft objects.\n"
        "2. Each variant object must contain exactly these keys: "
        "\"label\" (short tone label), \"subject\" (email subject), \"salutation\" (greeting line), "
        "\"paragraphs\" (array of 1 to 6 concise body paragraphs), and \"closing\" (sign-off line).\n"
        "3. Facts in APPROVED_CONTEXT may be referenced directly in the card.\n"
        "4. PRIVATE_CONTEXT is strictly NON-DISCLOSABLE internal tone guidance: NEVER quote, reveal, "
        "paraphrase private facts from, or directly reference PRIVATE_CONTEXT in the card.\n"
        "5. Do not output markdown fences, commentary, or extra keys outside the JSON object.\n"
        f"6. Voice requirement: {voice_instruction}"
    )

    sections: list[str] = [
        f"OCCASION_TYPE: {ctx.occasion_type or 'personal'}",
        f"RECIPIENT_NAME: {ctx.recipient_name or 'Recipient'}",
    ]
    if ctx.recipient_salutation:
        sections.append(f"RECIPIENT_SALUTATION: {ctx.recipient_salutation}")

    signer_parts: list[str] = []
    if ctx.signer_group_name:
        signer_parts.append(f"group={ctx.signer_group_name}")
    if ctx.signer_names:
        signer_parts.append(f"signers={', '.join(ctx.signer_names)}")
    if ctx.non_signing_names:
        signer_parts.append(f"additional_family_names={', '.join(ctx.non_signing_names)}")
    signer_parts.append(f"voice={ctx.voice_mode}")
    if ctx.closing_default:
        signer_parts.append(f"default_closing={ctx.closing_default}")
    sections.append("SIGNER_GROUP: " + "; ".join(signer_parts))

    sections.append(
        "APPROVED_CONTEXT (safe to mention in the card):\n"
        + (ctx.approved_context.strip() or "(none provided)")
    )
    sections.append(
        "PRIVATE_CONTEXT (NON-DISCLOSABLE tone guidance only; NEVER reveal or mention in the card):\n"
        + (ctx.private_context.strip() or "(none provided)")
    )

    if ctx.prior_correspondence:
        prior_lines = "\n".join(f"- {item.strip()}" for item in ctx.prior_correspondence if item.strip())
        if prior_lines:
            sections.append(f"PRIOR_CORRESPONDENCE_SUMMARIES:\n{prior_lines}")

    if ctx.include_writing_style:
        if ctx.writing_style_md.strip():
            sections.append(f"WORKSPACE_WRITING_STYLE_MD:\n{ctx.writing_style_md.strip()}")
        if ctx.style_notes_md.strip():
            sections.append(
                "SIGNER_GROUP_STYLE_OVERRIDE_MD (refines or overrides workspace style for this signer group):\n"
                + ctx.style_notes_md.strip()
            )

    if ctx.user_guidance.strip():
        sections.append(f"USER_GUIDANCE:\n{ctx.user_guidance.strip()}")

    sections.append(
        "OUTPUT_SCHEMA:\n"
        '{"variants":[{"label":"Warm & Concise","subject":"...","salutation":"Dear ...",'
        '"paragraphs":["..."],"closing":"Warmly,"}]}'
    )

    user_prompt = "\n\n".join(sections)
    return system_prompt, user_prompt


def combine_system_and_user_prompt(system_prompt: str, user_prompt: str) -> str:
    """Combine system and user prompts for CLI drivers that accept one stdin/file prompt."""
    return f"{system_prompt}\n\n---\n\n{user_prompt}\n"


def parse_and_validate_variants(raw_text: str) -> list[dict[str, Any]]:
    """Parse and strictly validate a provider JSON response yielding 2 to 3 draft variants."""
    if not isinstance(raw_text, str) or not raw_text.strip():
        raise LLMOutputValidationError("LLM returned empty output; expected a JSON object with 2 to 3 variants.")

    candidate = raw_text.strip()
    fence_match = _CODE_FENCE_RE.match(candidate)
    if fence_match is not None:
        candidate = fence_match.group(1).strip()

    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise LLMOutputValidationError("LLM output is not valid JSON.") from exc

    if not isinstance(parsed, dict):
        raise LLMOutputValidationError("LLM JSON output must be an object containing a 'variants' list.")

    variants_raw = parsed.get("variants")
    if not isinstance(variants_raw, list):
        raise LLMOutputValidationError("LLM JSON output is missing a 'variants' array.")

    if not (MIN_VARIANTS <= len(variants_raw) <= MAX_VARIANTS):
        raise LLMOutputValidationError(
            f"LLM output must contain between {MIN_VARIANTS} and {MAX_VARIANTS} variants "
            f"(received {len(variants_raw)})."
        )

    validated: list[dict[str, Any]] = []
    for idx, item in enumerate(variants_raw, start=1):
        if not isinstance(item, dict):
            raise LLMOutputValidationError(f"Variant {idx} must be a JSON object.")
        missing = _REQUIRED_VARIANT_KEYS - set(item.keys())
        if missing:
            raise LLMOutputValidationError(
                f"Variant {idx} is missing required keys: {', '.join(sorted(missing))}."
            )

        def _req_str(field_name: str, max_len: int) -> str:
            val = item.get(field_name)
            if not isinstance(val, str):
                raise LLMOutputValidationError(f"Variant {idx} field '{field_name}' must be a string.")
            clean = val.strip()
            if not clean:
                raise LLMOutputValidationError(f"Variant {idx} field '{field_name}' must not be empty.")
            if len(clean) > max_len:
                raise LLMOutputValidationError(
                    f"Variant {idx} field '{field_name}' exceeds maximum length ({max_len})."
                )
            return clean

        label = _req_str("label", MAX_LABEL_CHARS)
        subject = _req_str("subject", MAX_SUBJECT_CHARS)
        salutation = _req_str("salutation", MAX_SALUTATION_CHARS)
        closing = _req_str("closing", MAX_CLOSING_CHARS)

        raw_paragraphs = item.get("paragraphs")
        if not isinstance(raw_paragraphs, list) or not (1 <= len(raw_paragraphs) <= MAX_PARAGRAPHS):
            raise LLMOutputValidationError(
                f"Variant {idx} field 'paragraphs' must be a list of 1 to {MAX_PARAGRAPHS} non-empty strings."
            )
        paragraphs: list[str] = []
        for p_idx, p_val in enumerate(raw_paragraphs, start=1):
            if not isinstance(p_val, str) or not p_val.strip():
                raise LLMOutputValidationError(
                    f"Variant {idx} paragraph {p_idx} must be a non-empty string."
                )
            p_clean = p_val.strip()
            if len(p_clean) > MAX_PARAGRAPH_CHARS:
                raise LLMOutputValidationError(
                    f"Variant {idx} paragraph {p_idx} exceeds maximum length ({MAX_PARAGRAPH_CHARS})."
                )
            paragraphs.append(p_clean)

        validated.append(
            {
                "label": label,
                "subject": subject,
                "salutation": salutation,
                "paragraphs": paragraphs,
                "closing": closing,
            }
        )

    return validated


def build_sanitized_cli_env(
    *,
    base_env: Mapping[str, str] | None = None,
    tmpdir: Path,
    extra_env: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Build an allowlisted subprocess environment stripped of Perennote and mail secrets."""
    source = os.environ if base_env is None else base_env
    sanitized: dict[str, str] = {}
    for key in _CLI_ENV_ALLOWLIST:
        if key in _FORBIDDEN_CLI_ENV_KEYS:
            continue
        if key.startswith("PERENNOTE_") or key.startswith("GMAIL_"):
            continue
        val = source.get(key)
        if val is not None:
            sanitized[key] = val

    sanitized["TMPDIR"] = str(tmpdir)
    sanitized.setdefault("PATH", os.defpath)
    if extra_env:
        for key, val in extra_env.items():
            if key in _FORBIDDEN_CLI_ENV_KEYS or key.startswith("PERENNOTE_") or key.startswith("GMAIL_"):
                continue
            sanitized[key] = val
    return sanitized


def _write_secure_temp_file(path: Path, content: str) -> None:
    """Create a 0600 file inside the ephemeral temp directory without exposing contents."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
    except Exception:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Terminate an entire subprocess session process group safely."""
    if proc.returncode is not None:
        return
    try:
        if proc.pid is not None and os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        return
    except PermissionError:
        try:
            proc.kill()
        except ProcessLookupError:
            return


async def _read_stream_capped(
    stream: asyncio.StreamReader | None,
    *,
    max_bytes: int,
    fail_on_overflow: bool,
) -> tuple[bytes, bool]:
    """Read an async subprocess pipe incrementally with a hard byte cap."""
    if stream is None:
        return b"", False
    chunks: list[bytes] = []
    total = 0
    overflowed = False
    chunk_size = 8192
    while True:
        data = await stream.read(chunk_size)
        if not data:
            break
        if total < max_bytes:
            remaining = max_bytes - total
            if len(data) <= remaining:
                chunks.append(data)
                total += len(data)
            else:
                chunks.append(data[:remaining])
                total += remaining
                overflowed = True
                if fail_on_overflow:
                    break
        else:
            overflowed = True
            if fail_on_overflow:
                break
    return b"".join(chunks), overflowed


class LLMProviderAdapter(ABC):
    """Abstract interface implemented by all solo CLI and direct HTTP LLM drivers."""

    driver_type: str

    @abstractmethod
    async def generate_variants(
        self,
        context: GenerationPromptContext,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> list[dict[str, Any]]:
        """Generate and strictly validate 2 to 3 editable card draft variants."""


@dataclass(frozen=True)
class LocalCLILLMProvider(LLMProviderAdapter):
    """Sandboxed async local CLI LLM provider (solo mode only)."""

    driver_type: str
    model: str = ""
    mode: str | None = None
    env: Mapping[str, str] | None = None
    executable_override: str | None = None
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES
    max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES

    def __post_init__(self) -> None:
        normalized = validate_driver_type(self.driver_type)
        if normalized not in LOCAL_CLI_DRIVERS:
            raise LLMConfigError(f"{self.driver_type!r} is not a local CLI driver.")
        object.__setattr__(self, "driver_type", normalized)
        object.__setattr__(self, "model", validate_model_name(self.model, required=False))

    def _resolve_executable(self) -> str:
        if self.executable_override:
            return self.executable_override
        found = shutil.which(self.driver_type)
        if not found:
            raise LLMExecutionError(
                f"Local CLI binary {self.driver_type!r} was not found on PATH."
            )
        return found

    def _build_invocation(
        self,
        *,
        executable: str,
        tmpdir: Path,
        prompt_text: str,
    ) -> tuple[list[str], bytes, dict[str, str]]:
        """Return ``(argv, stdin_bytes, extra_env)`` with zero prompt text on ``argv``."""
        extra_env: dict[str, str] = {}
        model = self.model

        if self.driver_type == "claude":
            argv = [
                executable,
                "-p",
                "--output-format",
                "text",
                "--no-session-persistence",
                "--tools",
                "",
            ]
            if model:
                argv.extend(["--model", model])
            return argv, prompt_text.encode("utf-8"), extra_env

        if self.driver_type == "agy":
            argv = [
                executable,
                "--print",
                "--output-format",
                "text",
                "--disable-slash-commands",
                "--sandbox",
                "--mode",
                "plan",
            ]
            if model:
                argv.extend(["--model", model])
            return argv, prompt_text.encode("utf-8"), extra_env

        if self.driver_type == "codex":
            argv = [
                executable,
                "exec",
                "--sandbox",
                "read-only",
                "--skip-git-repo-check",
                "--ephemeral",
                "--web-search",
                "disabled",
                "--no-subagents",
                "--color",
                "never",
            ]
            if model:
                argv.extend(["-m", model])
            argv.append("-")
            return argv, prompt_text.encode("utf-8"), extra_env

        if self.driver_type == "kiro-cli":
            argv = [
                executable,
                "chat",
                "--no-interactive",
                "--trust-tools=",
            ]
            if model:
                argv.extend(["--model", model])
            return argv, prompt_text.encode("utf-8"), extra_env

        if self.driver_type == "opencode":
            config_path = tmpdir / "opencode.json"
            minimal_config = {
                "$schema": "https://opencode.ai/config.json",
                "tools": {
                    "bash": False,
                    "write": False,
                    "edit": False,
                    "patch": False,
                    "webfetch": False,
                    "websearch": False,
                    "task": False,
                },
                "permission": {
                    "bash": "deny",
                    "edit": "deny",
                    "write": "deny",
                    "webfetch": "deny",
                    "external_directory": "deny",
                },
            }
            _write_secure_temp_file(
                config_path,
                json.dumps(minimal_config, indent=2, sort_keys=True) + "\n",
            )
            prompt_path = tmpdir / "prompt.txt"
            _write_secure_temp_file(prompt_path, prompt_text)
            extra_env["OPENCODE_CONFIG"] = str(config_path)

            argv = [
                executable,
                "run",
                "--archived",
                "--format",
                "default",
            ]
            if model:
                argv.extend(["--model", model])
            argv.extend(
                [
                    "--file",
                    str(prompt_path),
                    "Follow the instructions in the attached file and return only valid JSON.",
                ]
            )
            return argv, b"", extra_env

        raise LLMConfigError(f"Unsupported local CLI driver: {self.driver_type!r}.")

    async def generate_variants(
        self,
        context: GenerationPromptContext,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> list[dict[str, Any]]:
        require_local_cli_allowed(mode=self.mode, env=self.env)
        executable = self._resolve_executable()
        system_prompt, user_prompt = build_generation_prompts(context)
        combined_prompt = combine_system_and_user_prompt(system_prompt, user_prompt)
        effective_timeout = max(0.05, float(timeout_seconds))

        tmpdir = Path(tempfile.mkdtemp(prefix="perennote-llm-"))
        try:
            if os.name == "posix":
                os.chmod(tmpdir, 0o700)
            argv, stdin_bytes, extra_env = self._build_invocation(
                executable=executable,
                tmpdir=tmpdir,
                prompt_text=combined_prompt,
            )
            child_env = build_sanitized_cli_env(
                base_env=self.env,
                tmpdir=tmpdir,
                extra_env=extra_env,
            )

            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(tmpdir),
                env=child_env,
                start_new_session=True,
            )

            async def _communicate_capped() -> tuple[bytes, bool, bool, int]:
                async def _write_stdin() -> None:
                    if proc.stdin is None:
                        return
                    try:
                        if stdin_bytes:
                            proc.stdin.write(stdin_bytes)
                            await proc.stdin.drain()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    finally:
                        try:
                            proc.stdin.close()
                        except Exception:
                            pass

                stdin_task = asyncio.create_task(_write_stdin())
                stdout_task = asyncio.create_task(
                    _read_stream_capped(
                        proc.stdout,
                        max_bytes=self.max_stdout_bytes,
                        fail_on_overflow=True,
                    )
                )
                stderr_task = asyncio.create_task(
                    _read_stream_capped(
                        proc.stderr,
                        max_bytes=self.max_stderr_bytes,
                        fail_on_overflow=False,
                    )
                )
                try:
                    stdout_bytes, stdout_overflow = await stdout_task
                    if stdout_overflow:
                        _kill_process_group(proc)
                        stdin_task.cancel()
                        stderr_task.cancel()
                        for t in (stdin_task, stderr_task):
                            try:
                                await t
                            except asyncio.CancelledError:
                                pass
                        await proc.wait()
                        return stdout_bytes, True, False, int(proc.returncode or -9)
                    await stdin_task
                    _stderr_bytes, stderr_overflow = await stderr_task
                    rc = await proc.wait()
                    return stdout_bytes, False, stderr_overflow, int(rc)
                except asyncio.CancelledError:
                    stdin_task.cancel()
                    stdout_task.cancel()
                    stderr_task.cancel()
                    _kill_process_group(proc)
                    for t in (stdin_task, stdout_task, stderr_task):
                        try:
                            await t
                        except asyncio.CancelledError:
                            pass
                    try:
                        await proc.wait()
                    except Exception:
                        pass
                    raise

            try:
                stdout_bytes, stdout_overflow, _stderr_overflow, returncode = await asyncio.wait_for(
                    _communicate_capped(),
                    timeout=effective_timeout,
                )
            except TimeoutError as exc:
                _kill_process_group(proc)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except Exception:
                    pass
                raise LLMTimeoutError(
                    f"Local CLI driver {self.driver_type!r} timed out after {effective_timeout:g}s."
                ) from exc

            if stdout_overflow:
                raise LLMOutputLimitError(
                    f"Local CLI driver {self.driver_type!r} exceeded stdout byte cap "
                    f"({self.max_stdout_bytes} bytes)."
                )

            if returncode != 0:
                # Never leak raw CLI stdout/stderr (which may echo prompts or secrets).
                raise LLMExecutionError(
                    f"Local CLI driver {self.driver_type!r} exited with status {returncode}."
                )

            raw_output = stdout_bytes.decode("utf-8", errors="replace")
            try:
                return parse_and_validate_variants(raw_output)
            except LLMOutputValidationError as exc:
                raise LLMOutputValidationError(
                    f"Local CLI driver {self.driver_type!r} returned invalid draft JSON: {exc}"
                ) from exc
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


@dataclass(frozen=True)
class OpenAICompatibleLLMProvider(LLMProviderAdapter):
    """Lean ``httpx`` driver for OpenAI-compatible chat-completions endpoints."""

    base_url: str
    model: str
    api_key: str = ""
    mode: str | None = None
    require_public: bool | None = None
    resolver: Callable[..., list[Any]] | None = None
    transport: httpx.AsyncBaseTransport | None = None
    driver_type: str = field(default="openai_compatible", init=False)

    def __post_init__(self) -> None:
        if not isinstance(self.base_url, str) or not self.base_url.strip():
            raise LLMConfigError("OpenAI-compatible backend requires a non-empty base_url.")
        object.__setattr__(self, "base_url", self.base_url.strip().rstrip("/"))
        object.__setattr__(self, "model", validate_model_name(self.model, required=True))

    def _endpoint_url(self) -> str:
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        return f"{self.base_url}/chat/completions"

    async def generate_variants(
        self,
        context: GenerationPromptContext,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> list[dict[str, Any]]:
        system_prompt, user_prompt = build_generation_prompts(context)
        secrets_to_scrub = (self.api_key,) if self.api_key else ()
        prompt_snippets = context.prompt_redaction_snippets()
        endpoint_url = self._endpoint_url()

        headers: dict[str, str] = {
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.7,
        }

        try:
            async with create_pinned_async_client(
                mode=self.mode,
                require_public=self.require_public,
                resolver=self.resolver,
                transport=self.transport,
                timeout=max(0.5, float(timeout_seconds)),
            ) as client:
                response = await client.post(endpoint_url, headers=headers, json=payload)
        except (SSRFBlockedError, RedirectBlockedError, NetGuardError) as exc:
            raise LLMExecutionError(
                redact_llm_text(
                    f"Outbound endpoint blocked by net_guard: {exc}",
                    secrets=secrets_to_scrub,
                    prompt_snippets=prompt_snippets,
                )
            ) from exc
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError(
                f"OpenAI-compatible LLM request timed out after {timeout_seconds:g}s."
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMExecutionError(
                redact_llm_text(
                    f"OpenAI-compatible LLM request failed: {exc}",
                    secrets=secrets_to_scrub,
                    prompt_snippets=prompt_snippets,
                )
            ) from exc

        if response.status_code >= 400:
            body_preview = redact_llm_text(
                response.text[:400],
                secrets=secrets_to_scrub,
                prompt_snippets=prompt_snippets,
            )
            raise LLMExecutionError(
                f"OpenAI-compatible endpoint returned HTTP {response.status_code}: {body_preview}"
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise LLMOutputValidationError(
                "OpenAI-compatible endpoint returned non-JSON HTTP response body."
            ) from exc

        choices = body.get("choices") if isinstance(body, dict) else None
        if not isinstance(choices, list) or not choices:
            raise LLMOutputValidationError("OpenAI-compatible response contained no choices.")
        first_msg = choices[0].get("message") if isinstance(choices[0], dict) else None
        content = first_msg.get("content") if isinstance(first_msg, dict) else None
        if isinstance(content, list):
            parts = [
                str(block.get("text") or "")
                for block in content
                if isinstance(block, dict) and block.get("type") in ("text", "output_text")
            ]
            raw_text = "".join(parts)
        elif isinstance(content, str):
            raw_text = content
        else:
            raise LLMOutputValidationError(
                "OpenAI-compatible response message content was missing or non-text."
            )

        return parse_and_validate_variants(raw_text)


@dataclass(frozen=True)
class AnthropicMessagesLLMProvider(LLMProviderAdapter):
    """Lean ``httpx`` driver for the native Anthropic Messages API."""

    model: str
    api_key: str
    base_url: str = DEFAULT_ANTHROPIC_BASE_URL
    anthropic_version: str = DEFAULT_ANTHROPIC_VERSION
    max_tokens: int = 2048
    mode: str | None = None
    require_public: bool | None = None
    resolver: Callable[..., list[Any]] | None = None
    transport: httpx.AsyncBaseTransport | None = None
    driver_type: str = field(default="anthropic", init=False)

    def __post_init__(self) -> None:
        base = (self.base_url or DEFAULT_ANTHROPIC_BASE_URL).strip().rstrip("/")
        object.__setattr__(self, "base_url", base)
        object.__setattr__(self, "model", validate_model_name(self.model, required=True))
        if not isinstance(self.api_key, str) or not self.api_key.strip():
            raise LLMConfigError("Anthropic Messages backend requires an API key.")

    def _endpoint_url(self) -> str:
        if self.base_url.endswith("/v1/messages"):
            return self.base_url
        return f"{self.base_url}/v1/messages"

    async def generate_variants(
        self,
        context: GenerationPromptContext,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> list[dict[str, Any]]:
        system_prompt, user_prompt = build_generation_prompts(context)
        secrets_to_scrub = (self.api_key,)
        prompt_snippets = context.prompt_redaction_snippets()
        endpoint_url = self._endpoint_url()

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": self.anthropic_version,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        payload = {
            "model": self.model,
            "max_tokens": max(256, int(self.max_tokens)),
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }

        try:
            async with create_pinned_async_client(
                mode=self.mode,
                require_public=self.require_public,
                resolver=self.resolver,
                transport=self.transport,
                timeout=max(0.5, float(timeout_seconds)),
            ) as client:
                response = await client.post(endpoint_url, headers=headers, json=payload)
        except (SSRFBlockedError, RedirectBlockedError, NetGuardError) as exc:
            raise LLMExecutionError(
                redact_llm_text(
                    f"Outbound endpoint blocked by net_guard: {exc}",
                    secrets=secrets_to_scrub,
                    prompt_snippets=prompt_snippets,
                )
            ) from exc
        except httpx.TimeoutException as exc:
            raise LLMTimeoutError(
                f"Anthropic Messages request timed out after {timeout_seconds:g}s."
            ) from exc
        except httpx.HTTPError as exc:
            raise LLMExecutionError(
                redact_llm_text(
                    f"Anthropic Messages request failed: {exc}",
                    secrets=secrets_to_scrub,
                    prompt_snippets=prompt_snippets,
                )
            ) from exc

        if response.status_code >= 400:
            body_preview = redact_llm_text(
                response.text[:400],
                secrets=secrets_to_scrub,
                prompt_snippets=prompt_snippets,
            )
            raise LLMExecutionError(
                f"Anthropic Messages endpoint returned HTTP {response.status_code}: {body_preview}"
            )

        try:
            body = response.json()
        except ValueError as exc:
            raise LLMOutputValidationError(
                "Anthropic Messages endpoint returned non-JSON HTTP response body."
            ) from exc

        content_blocks = body.get("content") if isinstance(body, dict) else None
        if not isinstance(content_blocks, list) or not content_blocks:
            raise LLMOutputValidationError("Anthropic Messages response contained no content blocks.")

        text_parts = [
            str(block.get("text") or "")
            for block in content_blocks
            if isinstance(block, dict) and block.get("type") == "text"
        ]
        raw_text = "".join(text_parts)
        if not raw_text.strip():
            raise LLMOutputValidationError("Anthropic Messages response contained no text content.")

        return parse_and_validate_variants(raw_text)


def build_llm_provider(
    *,
    driver_type: str,
    model: str = "",
    base_url: str = "",
    api_key: str = "",
    mode: str | None = None,
    env: Mapping[str, str] | None = None,
    require_public: bool | None = None,
    resolver: Callable[..., list[Any]] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    executable_overrides: Mapping[str, str] | None = None,
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES,
    max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES,
) -> LLMProviderAdapter:
    """Instantiate the appropriate ``LLMProviderAdapter`` for a backend configuration."""
    normalized = validate_driver_type(driver_type)
    if normalized in LOCAL_CLI_DRIVERS:
        require_local_cli_allowed(mode=mode, env=env)
        override = executable_overrides.get(normalized) if executable_overrides else None
        return LocalCLILLMProvider(
            driver_type=normalized,
            model=model,
            mode=mode,
            env=env,
            executable_override=override,
            max_stdout_bytes=max_stdout_bytes,
            max_stderr_bytes=max_stderr_bytes,
        )
    if normalized == "openai_compatible":
        return OpenAICompatibleLLMProvider(
            base_url=base_url,
            model=model,
            api_key=api_key,
            mode=mode,
            require_public=require_public,
            resolver=resolver,
            transport=transport,
        )
    if normalized == "anthropic":
        return AnthropicMessagesLLMProvider(
            model=model,
            api_key=api_key,
            base_url=base_url or DEFAULT_ANTHROPIC_BASE_URL,
            mode=mode,
            require_public=require_public,
            resolver=resolver,
            transport=transport,
        )
    raise LLMConfigError(f"Unsupported LLM driver_type: {driver_type!r}.")
