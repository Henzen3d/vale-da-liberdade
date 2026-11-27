#!/usr/bin/env python3
"""
Armazenamento concorrente e atômico para fila e histórico do Brasil e Mundo.

Centraliza leitura, mutação com lock entre processos/threads e gravação atômica
para queue.json, seen_videos.json e arquivos XML/JSON compartilhados.
"""
from __future__ import annotations

import ctypes
import json
import os
import sys
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, TypeVar

try:
    import fcntl  # type: ignore
except ImportError:
    fcntl = None  # type: ignore

try:
    import msvcrt  # type: ignore
except ImportError:
    msvcrt = None  # type: ignore

T = TypeVar("T")

_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: dict[str, threading.Lock] = {}

_INPROC_CLAIMS_GUARD = threading.Lock()
_INPROC_CLAIMS: set[str] = set()


class CorruptStateError(RuntimeError):
    """Erro recuperável quando um JSON de estado está ilegível/corrompido."""

    def __init__(self, path: Path, message: str, original_error: Exception | None = None):
        self.path = path
        self.original_error = original_error
        super().__init__(message)


def _thread_lock_for(lock_path: Path) -> threading.Lock:
    key = str(lock_path.resolve())
    with _THREAD_LOCKS_GUARD:
        lk = _THREAD_LOCKS.get(key)
        if lk is None:
            lk = threading.Lock()
            _THREAD_LOCKS[key] = lk
        return lk


def _lock_file_handle(fd: int, non_blocking: bool = False) -> None:
    if fcntl is not None:
        flags = fcntl.LOCK_EX | (fcntl.LOCK_NB if non_blocking else 0)
        fcntl.flock(fd, flags)
        return
    if msvcrt is not None:
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"1")
        os.lseek(fd, 0, os.SEEK_SET)
        mode = msvcrt.LK_NBLCK if non_blocking else msvcrt.LK_LOCK
        msvcrt.locking(fd, mode, 1)


def _unlock_file_handle(fd: int) -> None:
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return
    if msvcrt is not None:
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


@contextmanager
def file_lock(target_path: Path, timeout_s: float = 15.0):
    """Adquire lock exclusivo (threads + processos) usando sidecar .lock."""
    lock_path = Path(f"{target_path}.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    tlock = _thread_lock_for(lock_path)
    if not tlock.acquire(timeout=timeout_s):
        raise TimeoutError(f"Timeout ao aguardar lock em thread para {target_path}")
    fd: int | None = None
    locked = False
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
        deadline = time.monotonic() + timeout_s
        while True:
            try:
                _lock_file_handle(fd, non_blocking=True)
                locked = True
                break
            except OSError as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(
                        f"Timeout ({timeout_s:.1f}s) ao aguardar lock de arquivo para {target_path}"
                    ) from exc
                time.sleep(0.02)
        yield lock_path
    finally:
        if fd is not None:
            if locked:
                _unlock_file_handle(fd)
            try:
                os.close(fd)
            except OSError:
                pass
        tlock.release()


def atomic_write_text(path: Path, content: str, encoding: str = "utf-8") -> None:
    """Escreve em arquivo temporário no mesmo diretório e substitui atomicamente."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding=encoding, newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def _read_json_validated(path: Path) -> Any:
    raw = path.read_text(encoding="utf-8")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise CorruptStateError(
            path,
            f"JSON ilegível em {path} (dados originais preservados para diagnóstico): {exc}",
            original_error=exc,
        ) from exc


def load_queue_unlocked(queue_path: Path) -> list[dict]:
    if not queue_path.exists():
        return []
    data = _read_json_validated(queue_path)
    if not isinstance(data, dict) or "queue" not in data or not isinstance(data["queue"], list):
        raise CorruptStateError(
            queue_path,
            f"Estrutura inválida em {queue_path}: esperado objeto JSON com lista 'queue' (preservado para diagnóstico).",
        )
    items: list[dict] = []
    for idx, entry in enumerate(data["queue"]):
        if not isinstance(entry, dict) or not entry.get("video_id"):
            raise CorruptStateError(
                queue_path,
                f"Item inválido no índice {idx} em {queue_path}: esperado dict com 'video_id' (preservado para diagnóstico).",
            )
        items.append(entry)
    return items


def save_queue_unlocked(queue_path: Path, queue: list[dict]) -> None:
    atomic_write_json(queue_path, {"queue": queue})


def load_seen_unlocked(seen_path: Path) -> dict:
    if not seen_path.exists():
        return {"videos": {}}
    data = _read_json_validated(seen_path)
    if not isinstance(data, dict):
        raise CorruptStateError(
            seen_path,
            f"Estrutura inválida em {seen_path}: esperado objeto JSON (preservado para diagnóstico).",
        )
    videos = data.get("videos")
    if videos is None:
        data["videos"] = {}
    elif not isinstance(videos, dict):
        raise CorruptStateError(
            seen_path,
            f"Estrutura inválida em {seen_path}: campo 'videos' deve ser objeto (preservado para diagnóstico).",
        )
    return data


def save_seen_unlocked(seen_path: Path, seen: dict) -> None:
    atomic_write_json(seen_path, seen)


def load_queue(queue_path: Path) -> list[dict]:
    if not queue_path.exists():
        return []
    with file_lock(queue_path):
        return load_queue_unlocked(queue_path)


def save_queue(queue_path: Path, queue: list[dict]) -> None:
    with file_lock(queue_path):
        save_queue_unlocked(queue_path, queue)


def load_seen(seen_path: Path) -> dict:
    if not seen_path.exists():
        return {"videos": {}}
    with file_lock(seen_path):
        return load_seen_unlocked(seen_path)


def save_seen(seen_path: Path, seen: dict) -> None:
    with file_lock(seen_path):
        save_seen_unlocked(seen_path, seen)


def mutate_queue(
    queue_path: Path,
    mutator: Callable[[list[dict]], tuple[list[dict], bool, T]],
) -> T:
    """Executa leitura -> mutação -> persistência atômica de queue.json sob lock."""
    with file_lock(queue_path):
        queue = load_queue_unlocked(queue_path)
        new_queue, changed, result = mutator(queue)
        if changed:
            save_queue_unlocked(queue_path, new_queue)
        return result


def mutate_seen(
    seen_path: Path,
    mutator: Callable[[dict], tuple[dict, bool, T]],
) -> T:
    """Executa leitura -> mutação -> persistência atômica de seen_videos.json sob lock."""
    with file_lock(seen_path):
        seen = load_seen_unlocked(seen_path)
        new_seen, changed, result = mutator(seen)
        if changed:
            save_seen_unlocked(seen_path, new_seen)
        return result


def mark_seen_locked(seen_path: Path, video_id: str, metadata: dict | None = None) -> dict:
    """Registra video_id em seen_videos.json sob lock e com substituição atômica."""

    def _apply(seen: dict) -> tuple[dict, bool, dict]:
        videos = seen.setdefault("videos", {})
        entry = {
            "processed_at": datetime.now(timezone.utc).isoformat(),
            **(metadata or {}),
        }
        videos[video_id] = entry
        return seen, True, entry

    return mutate_seen(seen_path, _apply)


def enqueue_videos_locked(
    queue_path: Path,
    seen_path: Path,
    candidates: list[dict],
    *,
    source: str = "monitor",
    ignore_seen: bool = False,
    force: bool = False,
    check_dedup_fn: Callable[[str, dict, list[dict], str], tuple[bool, str]] | None = None,
) -> list[dict]:
    """Enfileira candidatos sob lock consistente (queue_path antes de seen_path)."""
    added_items: list[dict] = []
    with file_lock(queue_path):
        queue = load_queue_unlocked(queue_path)
        with file_lock(seen_path):
            seen = {"videos": {}} if ignore_seen else load_seen_unlocked(seen_path)

            changed = False
            for video in candidates:
                vid = video["video_id"]
                if not force:
                    if vid in seen.get("videos", {}):
                        continue
                    if any(item.get("video_id") == vid for item in queue):
                        continue
                    if check_dedup_fn is not None:
                        is_dup, reason = check_dedup_fn(
                            video.get("title", ""),
                            seen,
                            queue,
                            vid,
                        )
                        if is_dup:
                            print(f"  ⚠️  Duplicata detectada ({reason}) — ignorando vídeo {vid}")
                            continue
                else:
                    before_len = len(queue)
                    queue = [item for item in queue if item.get("video_id") != vid]
                    if len(queue) != before_len:
                        changed = True

                entry = {
                    "video_id": vid,
                    "url": video["url"],
                    "title": video.get("title", ""),
                    "channel": video.get("channel", ""),
                    "published": video.get("published", ""),
                    "source": source,
                    "enqueued_at": datetime.now(timezone.utc).isoformat(),
                    "status": "pending",
                }
                if force:
                    entry["force"] = True
                queue.append(entry)
                added_items.append(entry)
                changed = True

            if changed:
                save_queue_unlocked(queue_path, queue)

    return added_items


class EpisodeClaimLock:
    """Lock exclusivo por episódio mantido enquanto um consumidor processa o item."""

    def __init__(self, lock_path: Path, fd: int, claim_key: str):
        self.lock_path = lock_path
        self._fd: int | None = fd
        self._claim_key = claim_key

    @classmethod
    def try_acquire(cls, lock_path: Path) -> "EpisodeClaimLock | None":
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        claim_key = str(lock_path.resolve())
        with _INPROC_CLAIMS_GUARD:
            if claim_key in _INPROC_CLAIMS:
                return None
            _INPROC_CLAIMS.add(claim_key)

        fd: int | None = None
        try:
            fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
            _lock_file_handle(fd, non_blocking=True)
            return cls(lock_path, fd, claim_key)
        except OSError:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            with _INPROC_CLAIMS_GUARD:
                _INPROC_CLAIMS.discard(claim_key)
            return None

    def release(self) -> None:
        if self._fd is not None:
            _unlock_file_handle(self._fd)
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None
        with _INPROC_CLAIMS_GUARD:
            _INPROC_CLAIMS.discard(self._claim_key)


def is_episode_lock_held(lock_path: Path) -> bool:
    """True se outro processo ou thread detém o lock exclusivo do episódio."""
    claim_key = str(lock_path.resolve())
    with _INPROC_CLAIMS_GUARD:
        if claim_key in _INPROC_CLAIMS:
            return True
    if not lock_path.exists():
        return False
    fd: int | None = None
    locked = False
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o666)
        _lock_file_handle(fd, non_blocking=True)
        locked = True
        return False
    except OSError:
        return True
    finally:
        if fd is not None:
            if locked:
                _unlock_file_handle(fd)
            try:
                os.close(fd)
            except OSError:
                pass


def is_pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def is_processing_owner_active(
    item: dict,
    *,
    lock_dir: Path | None = None,
    now: datetime | None = None,
) -> bool:
    """Determina se um item em 'processing' ainda pertence a um produtor ativo."""
    vid = item.get("video_id", "")
    if lock_dir is not None and vid:
        if is_episode_lock_held(lock_dir / f"{vid}.lock"):
            return True

    run_id = item.get("run_id")
    lease_dt = _parse_iso_utc(item.get("lease_expires_at"))
    claim_pid = item.get("claim_pid")

    # Registro legado sem carimbo de execução/concessão e sem lock ativo
    if not run_id and lease_dt is None and claim_pid is None:
        return False

    if isinstance(claim_pid, int) and not is_pid_alive(claim_pid):
        return False

    now_dt = now or datetime.now(timezone.utc)
    if lease_dt is not None:
        return now_dt < lease_dt

    # Se houver apenas claim_pid vivo sem lock nem lease explícito, ainda respeita PID vivo
    if isinstance(claim_pid, int) and is_pid_alive(claim_pid):
        return True

    return False


def clear_claim_fields(item: dict) -> None:
    for k in ("run_id", "claim_pid", "claimed_at", "heartbeat_at", "lease_expires_at"):
        item.pop(k, None)


def sanitize_and_recover_queue_items(
    queue: list[dict],
    *,
    lock_dir: Path | None = None,
    now: datetime | None = None,
    is_interview_fn: Callable[[str], bool] | None = None,
    owner_active_fn: Callable[[dict], bool] | None = None,
) -> tuple[list[dict], bool, list[str]]:
    """Limpa entrevistas e recupera itens 'error' e 'processing' abandonados."""
    now_dt = now or datetime.now(timezone.utc)
    modified = False
    cleaned: list[dict] = []
    recovered_ids: list[str] = []

    for item in queue:
        title = item.get("title", "")
        if is_interview_fn is not None and is_interview_fn(title):
            modified = True
            continue

        status = item.get("status")
        if status == "error":
            item["status"] = "pending"
            item.setdefault("attempts", 0)
            item.setdefault("max_attempts", 4)
            item.pop("retry_after", None)
            clear_claim_fields(item)
            modified = True
        elif status == "processing":
            is_active = (
                owner_active_fn(item)
                if owner_active_fn is not None
                else is_processing_owner_active(item, lock_dir=lock_dir, now=now_dt)
            )
            if not is_active:
                vid = item.get("video_id", "")
                recoveries = int(item.get("recovery_count", 0)) + 1
                max_recoveries = int(item.get("max_recoveries", 8))
                last_stage = item.get("last_stage") or "processing"
                clear_claim_fields(item)
                item.setdefault("attempts", 0)
                item.setdefault("max_attempts", 4)
                item.pop("retry_after", None)
                item["recovery_count"] = recoveries
                item["recovered_at"] = now_dt.isoformat()
                if recoveries >= max_recoveries:
                    item["status"] = "failed"
                    item["last_error"] = (
                        f"Execução interrompida repetidamente ({recoveries}x em {last_stage})"
                    )
                else:
                    item["status"] = "pending"
                    item["last_error"] = (
                        f"Execução anterior interrompida em '{last_stage}'; retomando"
                    )
                recovered_ids.append(vid)
                modified = True

        cleaned.append(item)

    return cleaned, modified, recovered_ids


def make_run_id() -> str:
    return f"{os.getpid()}-{int(time.time())}-{uuid.uuid4().hex[:8]}"


def _compute_backoff_minutes(exit_code: int, attempts: int) -> tuple[str, int]:
    if exit_code == 3:
        return (
            "Legendas do YouTube ainda não geradas (aguardando YouTube)",
            20 if attempts == 1 else (15 + 15 * attempts),
        )
    if exit_code == 4:
        return (
            "YouTube anti-bot no yt-dlp (precisa cookies Netscape)",
            60,
        )
    return (
        f"Falha no pipeline (exit {exit_code})",
        15 * attempts,
    )


def claim_next_episode(
    queue_path: Path,
    lock_dir: Path,
    *,
    run_id: str | None = None,
    lease_seconds: int = 3600,
    force_all: bool = False,
    skip_video_ids: set[str] | None = None,
    now: datetime | None = None,
    is_interview_fn: Callable[[str], bool] | None = None,
) -> tuple[dict | None, EpisodeClaimLock | None, dict[str, Any]]:
    """Recupera abandonados, avalia elegibilidade e reserva atomicamente 1 episódio."""
    now_dt = now or datetime.now(timezone.utc)
    rid = run_id or make_run_id()
    skip_ids = skip_video_ids or set()

    with file_lock(queue_path):
        queue = load_queue_unlocked(queue_path)
        queue, modified, recovered_ids = sanitize_and_recover_queue_items(
            queue,
            lock_dir=lock_dir,
            now=now_dt,
            is_interview_fn=is_interview_fn,
        )

        waiting: list[tuple[dict, datetime]] = []
        active_processing = 0
        pending_count = 0
        failed_count = 0
        selected_item: dict | None = None
        claim_lock: EpisodeClaimLock | None = None

        for item in queue:
            status = item.get("status")
            vid = item.get("video_id", "")
            if status == "processing":
                active_processing += 1
                continue
            if status == "failed":
                failed_count += 1
                continue
            if status != "pending":
                continue

            pending_count += 1
            if vid in skip_ids:
                continue

            if not force_all:
                retry_dt = _parse_iso_utc(item.get("retry_after"))
                if retry_dt is not None and now_dt < retry_dt:
                    waiting.append((item.copy(), retry_dt))
                    continue

            if selected_item is None:
                lock = EpisodeClaimLock.try_acquire(lock_dir / f"{vid}.lock")
                if lock is None:
                    # Outro processo assumiu exatamente este item antes da atualização do JSON
                    active_processing += 1
                    continue
                item["status"] = "processing"
                item["run_id"] = rid
                item["claim_pid"] = os.getpid()
                item["claimed_at"] = now_dt.isoformat()
                item["heartbeat_at"] = now_dt.isoformat()
                item["lease_expires_at"] = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
                item.setdefault("last_stage", "reserved")
                item.setdefault("stages", {})
                selected_item = dict(item)
                claim_lock = lock
                modified = True

        if modified:
            save_queue_unlocked(queue_path, queue)

    stats = {
        "recovered_ids": recovered_ids,
        "waiting": waiting,
        "active_processing": active_processing,
        "pending_count": pending_count,
        "failed_count": failed_count,
    }
    return selected_item, claim_lock, stats


def renew_episode_claim(
    queue_path: Path,
    video_id: str,
    run_id: str,
    *,
    lease_seconds: int = 3600,
    stage: str | None = None,
    stage_data: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> bool:
    """Renova lease e/ou grava etapa durável se a reserva ainda pertence a run_id."""
    now_dt = now or datetime.now(timezone.utc)

    def _mutate(queue: list[dict]) -> tuple[list[dict], bool, bool]:
        for item in queue:
            if item.get("video_id") != video_id:
                continue
            if item.get("status") != "processing" or item.get("run_id") != run_id:
                return queue, False, False
            item["heartbeat_at"] = now_dt.isoformat()
            item["lease_expires_at"] = (now_dt + timedelta(seconds=lease_seconds)).isoformat()
            if stage:
                item["last_stage"] = stage
                stages = item.setdefault("stages", {})
                stages[stage] = {
                    "completed_at": now_dt.isoformat(),
                    **(stage_data or {}),
                }
            return queue, True, True
        return queue, False, False

    return mutate_queue(queue_path, _mutate)


def finalize_episode_claim(
    queue_path: Path,
    video_id: str,
    run_id: str,
    *,
    outcome: str,
    exit_code: int = 0,
    error_message: str | None = None,
    discard_reason: str | None = None,
    remove_finalized: bool = True,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Finaliza reserva validando propriedade (run_id).

    outcome: 'done' | 'duplicate' | 'script_only' | 'retry'
    """
    now_dt = now or datetime.now(timezone.utc)

    def _mutate(queue: list[dict]) -> tuple[list[dict], bool, dict[str, Any]]:
        target_idx = None
        for idx, item in enumerate(queue):
            if item.get("video_id") == video_id:
                target_idx = idx
                break

        if target_idx is None:
            return queue, False, {"owned": False, "reason": "missing"}

        q = queue[target_idx]
        if q.get("status") != "processing" or q.get("run_id") != run_id:
            return queue, False, {
                "owned": False,
                "reason": "ownership_lost",
                "current_run_id": q.get("run_id"),
                "current_status": q.get("status"),
            }

        clear_claim_fields(q)
        q["last_attempt_at"] = now_dt.isoformat()

        if outcome in ("done", "duplicate", "script_only"):
            q["status"] = "done" if outcome == "done" else outcome
            q["processed_at"] = now_dt.isoformat()
            q.pop("retry_after", None)
            if outcome == "duplicate":
                q["discard_reason"] = discard_reason or "Duplicata detectada"
                q.pop("last_error", None)
            elif outcome == "script_only":
                q["last_stage"] = "roteiro"
                q.pop("last_error", None)
            else:
                q.pop("last_error", None)
            result = {"owned": True, "outcome": outcome, "status": q["status"]}
            if remove_finalized:
                queue = [item for item in queue if item.get("video_id") != video_id]
            return queue, True, result

        # Falha transitória ou definitiva
        attempts = int(q.get("attempts", 0)) + 1
        max_attempts = int(q.get("max_attempts", 4))
        q["attempts"] = attempts
        err_label, backoff_mins = _compute_backoff_minutes(exit_code, attempts)
        if error_message and exit_code not in (3, 4):
            err_label = error_message
        q["last_error"] = err_label

        if attempts < max_attempts:
            retry_time = now_dt + timedelta(minutes=backoff_mins)
            q["status"] = "pending"
            q["retry_after"] = retry_time.isoformat()
            return queue, True, {
                "owned": True,
                "outcome": "retry",
                "status": "pending",
                "attempts": attempts,
                "max_attempts": max_attempts,
                "retry_after": retry_time,
                "err_label": err_label,
            }

        q["status"] = "failed"
        q.pop("retry_after", None)
        return queue, True, {
            "owned": True,
            "outcome": "failed",
            "status": "failed",
            "attempts": attempts,
            "max_attempts": max_attempts,
            "err_label": err_label,
        }

    return mutate_queue(queue_path, _mutate)


def reset_queue_items_locked(
    queue_path: Path,
    lock_dir: Path,
    *,
    video_id: str | None = None,
    retry_all: bool = False,
    now: datetime | None = None,
) -> tuple[list[dict], list[str]]:
    """Reabilita itens parados/falhos respeitando reservas em andamento."""
    now_dt = now or datetime.now(timezone.utc)

    def _mutate(queue: list[dict]) -> tuple[list[dict], bool, tuple[list[dict], list[str]]]:
        reset_items: list[dict] = []
        skipped_active: list[str] = []
        changed = False

        for q in queue:
            vid = q.get("video_id", "")
            status = q.get("status")
            if video_id and vid != video_id:
                continue

            if status == "processing" and is_processing_owner_active(
                q, lock_dir=lock_dir, now=now_dt
            ):
                skipped_active.append(vid)
                continue

            should_reset = (
                retry_all
                or status in ("failed", "error")
                or (status == "processing")
                or int(q.get("attempts", 0)) > 0
                or bool(q.get("retry_after"))
            )
            if should_reset:
                q["status"] = "pending"
                q["attempts"] = 0
                q.pop("retry_after", None)
                q.pop("last_error", None)
                clear_claim_fields(q)
                reset_items.append(dict(q))
                changed = True

        return queue, changed, (reset_items, skipped_active)

    return mutate_queue(queue_path, _mutate)


def queue_summary_counts(queue_path: Path, lock_dir: Path | None = None) -> dict[str, int]:
    """Snapshot seguro com contagem por status na fila."""
    if not queue_path.exists():
        return {"pending": 0, "processing": 0, "failed": 0, "total": 0}
    with file_lock(queue_path):
        queue = load_queue_unlocked(queue_path)
    counts = {"pending": 0, "processing": 0, "failed": 0, "total": len(queue)}
    for item in queue:
        st = item.get("status")
        if st in counts:
            counts[st] += 1
    return counts
