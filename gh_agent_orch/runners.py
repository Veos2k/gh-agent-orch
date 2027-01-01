"""Isolated headless runners for prime-agent and agy with strict JSON validation."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from typing import Any

from .config import RoleConfig

_PRIME_DIR_LOCK = threading.Lock()


@dataclass(frozen=True)
class RunnerResult:
    ok: bool
    text: str
    data: dict[str, Any] | None
    usage: dict[str, Any]
    duration_s: float
    log_path: Path
    error: str | None = None


def ensure_prime_agent_dir(state_dir: Path) -> Path:
    """Create a clean isolated prime-agent config dir with zero desktop/Hindsight MCP overhead."""
    home_prime = Path.home() / ".prime/agent"
    own = state_dir / "prime-agent"
    with _PRIME_DIR_LOCK:
        own.mkdir(parents=True, exist_ok=True)
        for name in ("auth.json", "models.json", "kernel-venv"):
            src = home_prime / name
            dst = own / name
            if src.exists() and not dst.exists() and not dst.is_symlink():
                try:
                    os.symlink(str(src), str(dst))
                except FileExistsError:
                    pass
        settings = {
            "onboardingShown": True,
            "telemetry": {"noticeShown": True},
            "defaultProvider": "local",
            "defaultModel": "local",
            "agentTraces": {"enabled": False},
            "mcpServers": {},
        }
        tmp_settings = own / f".settings.json.{os.getpid()}.{threading.get_ident()}"
        tmp_settings.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        os.replace(str(tmp_settings), str(own / "settings.json"))
    return own


def extract_prime_assistant_text(ndjson_stdout: str) -> tuple[str, dict[str, Any]]:
    """Extract final assistant text and usage dict from prime-agent --mode json output."""
    last_text = ""
    usage: dict[str, Any] = {}
    last_error: str | None = None
    for raw_line in ndjson_stdout.splitlines():
        line = raw_line.strip()
        if not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except json.JSONDecodeError:
            continue
        etype = evt.get("type")
        if etype in ("message_end", "turn_end"):
            msg = evt.get("message") or {}
            if msg.get("role") == "assistant":
                parts = []
                for blk in msg.get("content") or []:
                    if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text"):
                        parts.append(str(blk["text"]))
                joined = "\n".join(parts).strip()
                if joined:
                    last_text = joined
                if isinstance(msg.get("usage"), dict):
                    usage = msg["usage"]
                if msg.get("stopReason") == "error" and msg.get("errorMessage"):
                    last_error = str(msg["errorMessage"])
        elif etype == "agent_end":
            msgs = evt.get("messages") or []
            for msg in reversed(msgs):
                if isinstance(msg, dict) and msg.get("role") == "assistant":
                    parts = [
                        str(blk["text"])
                        for blk in msg.get("content") or []
                        if isinstance(blk, dict) and blk.get("type") == "text" and blk.get("text")
                    ]
                    joined = "\n".join(parts).strip()
                    if joined and not last_text:
                        last_text = joined
                    if not usage and isinstance(msg.get("usage"), dict):
                        usage = msg["usage"]
                    break
        elif etype == "response" and evt.get("success") is False:
            last_error = str(evt.get("error") or "prime-agent error")
    if last_error and not last_text:
        raise RuntimeError(last_error)
    return last_text, usage


def extract_json_object(text: str) -> dict[str, Any]:
    """Extract an outermost valid JSON object from text (handles code fences and repeated objects)."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        cleaned = cleaned.strip()
    try:
        obj = json.loads(cleaned)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass
    decoder = json.JSONDecoder()
    # Scan forward first so repeated/concatenated top-level JSON objects return the full
    # outermost object instead of a nested child object from the tail.
    for m in re.finditer(r"\{", cleaned):
        try:
            obj, _ = decoder.raw_decode(cleaned[m.start():])
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue
    raise ValueError(f"No valid JSON object found in output: {cleaned[:400]!r}")


def validate_against_schema(data: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Lightweight JSON-schema validator covering object/array/string/integer/boolean/enum/required."""
    errors: list[str] = []
    expected = schema.get("type")
    if expected == "object":
        if not isinstance(data, dict):
            return [f"{path}: expected object, got {type(data).__name__}"]
        for req in schema.get("required", []):
            if req not in data:
                errors.append(f"{path}: missing required key '{req}'")
        props = schema.get("properties", {})
        if schema.get("additionalProperties") is False:
            for k in data:
                if k not in props:
                    errors.append(f"{path}: unexpected key '{k}'")
        for k, sub in props.items():
            if k in data:
                errors.extend(validate_against_schema(data[k], sub, f"{path}.{k}"))
    elif expected == "array":
        if not isinstance(data, list):
            return [f"{path}: expected array, got {type(data).__name__}"]
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for i, item in enumerate(data):
                errors.extend(validate_against_schema(item, item_schema, f"{path}[{i}]"))
    elif expected == "string":
        if not isinstance(data, str):
            errors.append(f"{path}: expected string, got {type(data).__name__}")
    elif expected == "boolean":
        if not isinstance(data, bool):
            errors.append(f"{path}: expected boolean, got {type(data).__name__}")
    elif expected == "integer":
        if not isinstance(data, int) or isinstance(data, bool):
            errors.append(f"{path}: expected integer, got {type(data).__name__}")
    elif expected == "number":
        if not isinstance(data, (int, float)) or isinstance(data, bool):
            errors.append(f"{path}: expected number, got {type(data).__name__}")
    if "enum" in schema and data not in schema["enum"]:
        errors.append(f"{path}: value {data!r} not in enum {schema['enum']!r}")
    return errors


def _make_log_path(state_dir: Path, repo_slug: str, item_label: str, role: str) -> Path:
    logs_dir = state_dir / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    safe_item = re.sub(r"[^a-zA-Z0-9_.-]+", "_", item_label)
    return logs_dir / f"{ts}-{repo_slug}-{safe_item}-{role}.log"


def _compact_prime_stdout(ndjson_stdout: str) -> str:
    """Drop per-token message_update streaming events so log files stay compact."""
    kept: list[str] = []
    dropped = 0
    for line in ndjson_stdout.splitlines():
        if '"type":"message_update"' in line or '"type": "message_update"' in line:
            dropped += 1
            continue
        kept.append(line)
    if dropped:
        kept.append(f"# [gh-agent-orch omitted {dropped} message_update delta events]")
    return "\n".join(kept)


def _build_clean_env(*, prime_dir: Path | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("PRIME_AGENT_", "RLM_", "ANTIGRAVITY_"))
    }
    env["HINDSIGHT_DISABLED"] = "1"
    env["PATH"] = f"{Path.home()}/.local/bin:{env.get('PATH', '/usr/local/bin:/usr/bin:/bin')}"
    if prime_dir is not None:
        env["PRIME_AGENT_CODING_AGENT_DIR"] = str(prime_dir)
        env["PRIME_AGENT_KERNEL_VENV"] = str(prime_dir / "kernel-venv")
        env["PRIME_AGENT_DAEMON_SOCKET"] = str(prime_dir / "daemon.sock")
    return env


def run_prime_agent(
    role: RoleConfig,
    *,
    cwd: Path,
    task_prompt: str,
    state_dir: Path,
    repo_slug: str,
    item_label: str,
    extra_system_prompt: str = "",
    attachments: list[Path] | None = None,
) -> RunnerResult:
    prime_dir = ensure_prime_agent_dir(state_dir)
    log_path = _make_log_path(state_dir, repo_slug, item_label, role.name)

    sys_parts = []
    if role.prompt_path and role.prompt_path.exists():
        sys_parts.append(role.prompt_path.read_text(encoding="utf-8").strip())
    if extra_system_prompt.strip():
        sys_parts.append(extra_system_prompt.strip())

    schema_obj: dict[str, Any] | None = None
    if role.schema_path and role.schema_path.exists():
        schema_text = role.schema_path.read_text(encoding="utf-8").strip()
        schema_obj = json.loads(schema_text)
        sys_parts.append(
            "## Required JSON Output Schema\n"
            "Your final assistant message MUST be a single raw JSON object strictly matching this schema "
            "(no markdown fences, no prose outside the JSON):\n"
            + schema_text
        )

    def invoke(prompt_text: str) -> tuple[subprocess.CompletedProcess[str], str, dict[str, Any]]:
        cmd = [
            "prime-agent",
            "--no-session",
            "--no-skills",
            "--no-prompt-templates",
            "--no-context-files",
            "--mode",
            "json",
            "--cwd",
            str(cwd),
        ]
        if role.provider:
            cmd.extend(["--provider", role.provider])
        cmd.extend(["--model", role.model])
        if role.effort:
            cmd.extend(["--thinking", role.effort])
        if sys_parts:
            cmd.extend(["--append-system-prompt", "\n\n".join(sys_parts)])
        for att in attachments or []:
            cmd.append(f"@{Path(att).resolve()}")
        cmd.extend(["-p", prompt_text])
        proc = subprocess.run(
            cmd,
            cwd=str(cwd),
            env=_build_clean_env(prime_dir=prime_dir),
            capture_output=True,
            text=True,
            timeout=role.timeout_s,
            check=False,
        )
        text, usage = extract_prime_assistant_text(proc.stdout)
        return proc, text, usage

    t0 = time.monotonic()
    try:
        proc, text, usage = invoke(task_prompt)
        log_buf = [
            f"=== CMD role={role.name} provider={role.provider} model={role.model} effort={role.effort} ===",
            f"=== RC={proc.returncode} ===",
            "=== STDOUT (compacted) ===",
            _compact_prime_stdout(proc.stdout),
            "=== STDERR ===",
            proc.stderr,
        ]
        if proc.returncode != 0 and not text:
            log_path.write_text("\n".join(log_buf), encoding="utf-8")
            return RunnerResult(
                ok=False,
                text="",
                data=None,
                usage=usage,
                duration_s=time.monotonic() - t0,
                log_path=log_path,
                error=f"prime-agent exited {proc.returncode}: {proc.stderr.strip()[:400]}",
            )

        data: dict[str, Any] | None = None
        if schema_obj is not None:
            try:
                cand = extract_json_object(text)
                errs = validate_against_schema(cand, schema_obj)
                if errs:
                    raise ValueError("; ".join(errs))
                data = cand
            except Exception as exc:
                # One-shot format-repair fallback
                repair_prompt = (
                    f"Your previous answer failed JSON schema validation: {exc}\n\n"
                    f"Previous answer:\n{text[:8000]}\n\n"
                    "Convert the findings above into a single valid raw JSON object that strictly satisfies "
                    "the required JSON schema. Output ONLY the JSON object."
                )
                proc2, text2, usage2 = invoke(repair_prompt)
                log_buf.extend([
                    "=== FORMAT REPAIR ===",
                    f"=== RC2={proc2.returncode} ===",
                    proc2.stdout,
                    proc2.stderr,
                ])
                if usage2:
                    usage = usage2
                cand2 = extract_json_object(text2)
                errs2 = validate_against_schema(cand2, schema_obj)
                if errs2:
                    log_path.write_text("\n".join(log_buf), encoding="utf-8")
                    return RunnerResult(
                        ok=False,
                        text=text2,
                        data=None,
                        usage=usage,
                        duration_s=time.monotonic() - t0,
                        log_path=log_path,
                        error=f"schema validation failed after repair: {'; '.join(errs2)}",
                    )
                text = text2
                data = cand2

        log_path.write_text("\n".join(log_buf), encoding="utf-8")
        return RunnerResult(
            ok=True,
            text=text,
            data=data,
            usage=usage,
            duration_s=time.monotonic() - t0,
            log_path=log_path,
        )
    except Exception as exc:
        log_path.write_text(f"=== EXCEPTION ===\n{type(exc).__name__}: {exc}\n", encoding="utf-8")
        return RunnerResult(
            ok=False,
            text="",
            data=None,
            usage={},
            duration_s=time.monotonic() - t0,
            log_path=log_path,
            error=f"{type(exc).__name__}: {exc}",
        )


def _model_embeds_effort(model: str) -> bool:
    lower = model.lower()
    return "orchestrator" in lower or any(
        lower.endswith(suffix) for suffix in ("-low", "-medium", "-high", "-xhigh", "-max")
    )


def _is_transient_agy_error(text: str) -> bool:
    lower = text.lower()
    return any(tok in lower for tok in ("timeout", "deadline", "unavailable", "connection reset"))


def run_agy(
    role: RoleConfig,
    *,
    cwd: Path,
    task_prompt: str,
    state_dir: Path,
    repo_slug: str,
    item_label: str,
    model_override: str | None = None,
    extra_dirs: list[Path] | None = None,
) -> RunnerResult:
    log_path = _make_log_path(state_dir, repo_slug, item_label, role.name)
    model = model_override or role.model

    prompt_parts = []
    if role.prompt_path and role.prompt_path.exists():
        prompt_parts.append(role.prompt_path.read_text(encoding="utf-8").strip())
    prompt_parts.append(task_prompt.strip())

    schema_obj: dict[str, Any] | None = None
    if role.schema_path and role.schema_path.exists():
        schema_text = role.schema_path.read_text(encoding="utf-8").strip()
        schema_obj = json.loads(schema_text)
        prompt_parts.append(
            "## Required JSON Output Schema\n"
            "Your final response MUST be a single raw JSON object strictly matching this schema "
            "(include every required field; no markdown fences, no duplicate objects, no prose):\n"
            + schema_text
        )
    full_prompt = "\n\n---\n\n".join(prompt_parts)

    cmd = [
        "agy",
        "-p",
        full_prompt,
        "--model",
        model,
        "--output-format",
        "json",
        "--print-timeout",
        f"{role.timeout_s}s",
    ]
    if role.agent:
        cmd.extend(["--agent", role.agent])
    if role.effort and not _model_embeds_effort(model):
        cmd.extend(["--effort", role.effort])
    if role.mode:
        cmd.extend(["--mode", role.mode])
    if role.sandbox:
        cmd.append("--sandbox")
    if role.skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    for extra in extra_dirs or []:
        cmd.extend(["--add-dir", str(Path(extra).resolve())])
    if schema_obj is not None and role.schema_path is not None:
        cmd.extend(["--json-schema", str(role.schema_path)])

    t0 = time.monotonic()
    max_attempts = 2
    log_chunks: list[str] = []
    last_error = "unknown agy error"

    for attempt in range(1, max_attempts + 1):
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(cwd),
                env=_build_clean_env(prime_dir=None),
                capture_output=True,
                text=True,
                timeout=role.timeout_s + 60,
                check=False,
            )
            log_chunks.append(
                f"=== ATTEMPT {attempt}/{max_attempts} CMD role={role.name} model={model} agent={role.agent} mode={role.mode} ===\n"
                f"=== RC={proc.returncode} ===\n"
                f"=== STDOUT ===\n{proc.stdout}\n"
                f"=== STDERR ===\n{proc.stderr}\n"
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()[:400]
                last_error = f"agy exited {proc.returncode}: {detail}"
                if attempt < max_attempts and _is_transient_agy_error(detail):
                    continue
                log_path.write_text("\n".join(log_chunks), encoding="utf-8")
                return RunnerResult(
                    ok=False,
                    text="",
                    data=None,
                    usage={},
                    duration_s=time.monotonic() - t0,
                    log_path=log_path,
                    error=last_error,
                )
            payload = extract_json_object(proc.stdout)
            status = payload.get("status")
            if status != "SUCCESS":
                detail = str(payload.get("error") or payload.get("response") or "")[:300]
                last_error = f"agy status={status!r}: {detail}"
                if attempt < max_attempts and _is_transient_agy_error(detail):
                    continue
                log_path.write_text("\n".join(log_chunks), encoding="utf-8")
                return RunnerResult(
                    ok=False,
                    text=str(payload.get("response") or ""),
                    data=None,
                    usage=payload.get("usage") or {},
                    duration_s=float(payload.get("duration_seconds") or (time.monotonic() - t0)),
                    log_path=log_path,
                    error=last_error,
                )
            response_text = str(payload.get("response") or "")
            usage = payload.get("usage") if isinstance(payload.get("usage"), dict) else {}
            data: dict[str, Any] | None = None
            if schema_obj is not None:
                so = payload.get("structured_output")
                if isinstance(so, dict):
                    data = so
                else:
                    data = extract_json_object(response_text)
                errs = validate_against_schema(data, schema_obj)
                if errs:
                    log_path.write_text("\n".join(log_chunks), encoding="utf-8")
                    return RunnerResult(
                        ok=False,
                        text=response_text,
                        data=None,
                        usage=usage,
                        duration_s=float(payload.get("duration_seconds") or (time.monotonic() - t0)),
                        log_path=log_path,
                        error=f"agy schema validation failed: {'; '.join(errs)}",
                    )
            log_path.write_text("\n".join(log_chunks), encoding="utf-8")
            return RunnerResult(
                ok=True,
                text=response_text,
                data=data,
                usage=usage,
                duration_s=float(payload.get("duration_seconds") or (time.monotonic() - t0)),
                log_path=log_path,
            )
        except subprocess.TimeoutExpired as exc:
            log_chunks.append(
                f"=== ATTEMPT {attempt}/{max_attempts} TIMEOUT after {role.timeout_s + 60}s ===\n"
                f"{exc}\n"
            )
            last_error = f"TimeoutExpired: {exc}"
            if attempt < max_attempts:
                continue
        except Exception as exc:
            log_chunks.append(
                f"=== ATTEMPT {attempt}/{max_attempts} EXCEPTION ===\n{type(exc).__name__}: {exc}\n"
            )
            last_error = f"{type(exc).__name__}: {exc}"
            if attempt < max_attempts and _is_transient_agy_error(last_error):
                continue
            break

    log_path.write_text("\n".join(log_chunks), encoding="utf-8")
    return RunnerResult(
        ok=False,
        text="",
        data=None,
        usage={},
        duration_s=time.monotonic() - t0,
        log_path=log_path,
        error=last_error,
    )
