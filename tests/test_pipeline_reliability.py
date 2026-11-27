#!/usr/bin/env python3
"""Suíte de confiabilidade e aceite para os pipelines Diário e Brasil e Mundo."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

for mod in ["news_collector", "ai_news_filter", "generate_script", "dotenv"]:
    if mod not in sys.modules:
        sys.modules[mod] = MagicMock()

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import pytest
import bm_monitor
import bm_pipeline
import bm_queue_store as store
import description_optimizer
import pipeline as daily_pipeline
import upload_r2


def _make_valid_mp3(dest: Path, duration_s: float = 2.0) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=f=440:r=44100:d={duration_s}",
            "-codec:a",
            "libmp3lame",
            "-qscale:a",
            "4",
            str(dest),
        ],
        check=True,
        capture_output=True,
    )
    return dest


def _bash_executable() -> str | None:
    git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
    if git_bash.is_file():
        return str(git_bash)
    return shutil.which("bash")


def _to_bash_path(p: Path) -> str:
    s = str(p.resolve())
    if sys.platform == "win32" and len(s) >= 2 and s[1] == ":":
        drive = s[0].lower()
        rest = s[2:].replace("\\", "/")
        return f"/{drive}{rest}"
    return s


def _setup_bm_env(tmp_path: Path) -> dict[str, Path]:
    raw_dir = tmp_path / "output" / "brasil_e_mundo" / "raw"
    eps_dir = tmp_path / "output" / "brasil_e_mundo" / "episodes"
    audio_dir = tmp_path / "output" / "brasil_e_mundo" / "audio"
    feed_path = tmp_path / "output" / "brasil_e_mundo" / "feed.xml"
    meta_dir = tmp_path / "episodes"
    public_dir = tmp_path / "public"
    pipeline_dir = tmp_path / "pipelines" / "brasil_e_mundo"
    queue_path = pipeline_dir / "queue.json"
    seen_path = pipeline_dir / "seen_videos.json"
    for d in (raw_dir, eps_dir, audio_dir, meta_dir, public_dir / "data", public_dir / "audio", pipeline_dir):
        d.mkdir(parents=True, exist_ok=True)
    return {
        "raw": raw_dir,
        "eps": eps_dir,
        "audio": audio_dir,
        "feed": feed_path,
        "meta": meta_dir,
        "public": public_dir,
        "pipeline": pipeline_dir,
        "queue": queue_path,
        "seen": seen_path,
    }


def _patch_bm_paths(monkeypatch: pytest.MonkeyPatch, paths: dict[str, Path]) -> None:
    monkeypatch.setattr(bm_pipeline, "PROJECT_ROOT", paths["public"].parent)
    monkeypatch.setattr(bm_pipeline, "PIPELINE_DIR", paths["pipeline"])
    monkeypatch.setattr(bm_pipeline, "RAW_DIR", paths["raw"])
    monkeypatch.setattr(bm_pipeline, "EPS_DIR", paths["eps"])
    monkeypatch.setattr(bm_pipeline, "AUDIO_DIR", paths["audio"])
    monkeypatch.setattr(bm_pipeline, "FEED_PATH", paths["feed"])
    monkeypatch.setattr(bm_pipeline, "META_DIR", paths["meta"])
    monkeypatch.setattr(bm_pipeline, "PUBLIC_DIR", paths["public"])
    monkeypatch.setattr(bm_pipeline, "QUEUE_PATH", paths["queue"])
    monkeypatch.setattr(bm_pipeline, "SEEN_PATH", paths["seen"])

    monkeypatch.setattr(bm_monitor, "PIPELINE_DIR", paths["pipeline"])
    monkeypatch.setattr(bm_monitor, "QUEUE_PATH", paths["queue"])
    monkeypatch.setattr(bm_monitor, "SEEN_PATH", paths["seen"])

    monkeypatch.setattr(upload_r2, "PROJECT_ROOT", paths["public"].parent)
    monkeypatch.setattr(upload_r2, "PUBLIC_AUDIO", paths["public"] / "audio")
    monkeypatch.setattr(upload_r2, "META_DIR", paths["meta"])


def _write_fake_bm_artifacts(paths: dict[str, Path], video_id: str, title: str, tags: list[str] | None = None) -> None:
    (paths["raw"] / f"{video_id}.json").write_text(
        json.dumps(
            {
                "video_id": video_id,
                "title": title,
                "channel": "ANCAPSU",
                "url": f"https://www.youtube.com/watch?v={video_id}",
                "transcript": "Texto de transcrição completo " * 20,
                "transcript_words": 80,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (paths["eps"] / f"especial-{video_id}.json").write_text(
        json.dumps(
            {
                "titulo": title,
                "fonte_veiculo": "Gazeta do Povo",
                "fonte_url": f"https://www.youtube.com/watch?v={video_id}",
                "tags": tags or ["política", "economia"],
                "fonte_referencias": [
                    {"veiculo": "Gazeta", "url": "https://exemplo.com/materia"}
                ],
                "abertura": [{"speaker": "Peter", "texto": "Abertura."}],
                "desenvolvimento": [{"speaker": "Peter", "texto": "Corpo."}],
                "fechamento": [{"speaker": "Peter", "texto": "Fim."}],
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    (paths["eps"] / f"especial-{video_id}.md").write_text(
        f"# {title}\n\nPeter: Comentário completo.\n",
        encoding="utf-8",
    )


def _write_bm_harness_runner(tmp_path: Path, paths: dict[str, Path], behavior_json: Path) -> Path:
    runner = tmp_path / "run_bm_proc.py"
    code = f"""
import json, os, subprocess, sys, time
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, {repr(str(SCRIPTS))})
import bm_monitor
import bm_pipeline
import upload_r2

root = Path({repr(str(tmp_path))})
bm_pipeline.PROJECT_ROOT = root
bm_pipeline.PIPELINE_DIR = Path({repr(str(paths['pipeline']))})
bm_pipeline.RAW_DIR = Path({repr(str(paths['raw']))})
bm_pipeline.EPS_DIR = Path({repr(str(paths['eps']))})
bm_pipeline.AUDIO_DIR = Path({repr(str(paths['audio']))})
bm_pipeline.FEED_PATH = Path({repr(str(paths['feed']))})
bm_pipeline.META_DIR = Path({repr(str(paths['meta']))})
bm_pipeline.PUBLIC_DIR = Path({repr(str(paths['public']))})
bm_pipeline.QUEUE_PATH = Path({repr(str(paths['queue']))})
bm_pipeline.SEEN_PATH = Path({repr(str(paths['seen']))})

bm_monitor.PIPELINE_DIR = Path({repr(str(paths['pipeline']))})
bm_monitor.QUEUE_PATH = Path({repr(str(paths['queue']))})
bm_monitor.SEEN_PATH = Path({repr(str(paths['seen']))})
bm_monitor.CONFIG_PATH = Path({repr(str(paths['pipeline'] / 'config.json'))})

upload_r2.PROJECT_ROOT = root
upload_r2.PUBLIC_AUDIO = Path({repr(str(paths['public'] / 'audio'))})
upload_r2.META_DIR = Path({repr(str(paths['meta']))})

cfg = json.loads(Path({repr(str(behavior_json))}).read_text(encoding="utf-8"))
counters_path = Path(cfg["counters_path"])

def bump(name):
    with bm_pipeline.file_lock(counters_path):
        d = json.loads(counters_path.read_text(encoding="utf-8")) if counters_path.exists() else {{}}
        d[name] = d.get(name, 0) + 1
        bm_pipeline.atomic_write_text(counters_path, json.dumps(d))

def fake_transcript(url, vid):
    raw_p = bm_pipeline.RAW_DIR / f"{{vid}}.json"
    if not raw_p.exists():
        raw_p.write_text(json.dumps({{"video_id": vid, "title": f"Titulo {{vid}}", "transcript": "palavra " * 80}}), encoding="utf-8")
    return 0

def fake_roteiro(vid, force=False):
    bump("llm")
    ep_p = bm_pipeline.EPS_DIR / f"especial-{{vid}}.json"
    md_p = bm_pipeline.EPS_DIR / f"especial-{{vid}}.md"
    if not ep_p.exists():
        ep_p.write_text(json.dumps({{"titulo": f"Titulo {{vid}}", "tags": ["economia"], "abertura": [{{"speaker": "Peter", "texto": "Oi"}}]}}), encoding="utf-8")
    if not md_p.exists():
        md_p.write_text("Peter: Texto.\\n", encoding="utf-8")
    return True

def fake_audio(vid):
    existing = bm_pipeline.resolve_bm_mp3(vid)
    if existing:
        return True
    bump("tts")
    if cfg.get("pause_marker"):
        Path(cfg["pause_marker"]).write_text("in_tts", encoding="utf-8")
    if cfg.get("release_flag"):
        flag = Path(cfg["release_flag"])
        deadline = time.time() + 15.0
        while not flag.exists() and time.time() < deadline:
            time.sleep(0.03)
    if cfg.get("hang_forever"):
        while True:
            time.sleep(1.0)
    mp3 = bm_pipeline.AUDIO_DIR / f"{{vid}}_2026-11-27.mp3"
    subprocess.run(
        ["ffmpeg", "-y", "-f", "lavfi", "-i", "sine=f=440:r=44100:d=1.5", "-codec:a", "libmp3lame", "-qscale:a", "4", str(mp3)],
        check=True, capture_output=True
    )
    return True

def fake_upload_r2(vid, force=False):
    mp3 = bm_pipeline.resolve_bm_mp3(vid)
    if not mp3:
        return False
    if not force and bm_pipeline._r2_sidecar_matches_mp3(vid, mp3):
        return True
    bump("r2_upload")
    upload_r2.mirror_to_public(f"especial-{{vid}}", mp3)
    sidecar = {{
        "date": f"especial-{{vid}}",
        "local_url": f"./audio/especial-{{vid}}.mp3",
        "r2_key": f"audio/especial-{{vid}}.mp3",
        "r2_url": f"https://audio.mob.tec.br/audio/especial-{{vid}}.mp3",
        "catalog_url": f"https://audio.mob.tec.br/audio/especial-{{vid}}.mp3",
        "r2_uploaded": True,
        "bytes": mp3.stat().st_size,
        "source_sha256": bm_pipeline._file_sha256(mp3),
        "source": str(mp3),
    }}
    upload_r2.save_sidecar(f"especial-{{vid}}", sidecar)
    return True

def fake_publish_catalog():
    bump("publish_site")
    feed_src = bm_pipeline.FEED_PATH
    pub_feed = bm_pipeline.PUBLIC_DIR / "feed-brasil-e-mundo.xml"
    if feed_src.exists():
        pub_feed.write_text(feed_src.read_text(encoding="utf-8"), encoding="utf-8")
    eps = []
    for p in sorted(bm_pipeline.EPS_DIR.glob("especial-*.json")):
        if p.name.endswith(".image-manifest.json"):
            continue
        vid = p.name.removeprefix("especial-").removesuffix(".json")
        mp3 = bm_pipeline.resolve_bm_mp3(vid)
        if mp3:
            eps.append({{"id": f"especial-{{vid}}", "type": "especial", "audio_url": f"https://audio.mob.tec.br/audio/especial-{{vid}}.mp3"}})
    cat = {{"generated_at": "2026-11-27T10:00:00", "episodes": eps}}
    (bm_pipeline.PUBLIC_DIR / "data" / "episodes.json").write_text(json.dumps(cat), encoding="utf-8")
    return True

cmd = sys.argv[1]
if cmd == "process-queue":
    real_run = subprocess.run
    def selective_run(args, *a, **kw):
        if args and Path(str(args[0])).name.lower().startswith(("ffmpeg", "ffprobe")):
            return real_run(args, *a, **kw)
        return type("R", (), {{"returncode": 0, "stdout": "", "stderr": ""}})()

    with patch.object(bm_pipeline, "step_transcript", fake_transcript), \\
         patch.object(bm_pipeline, "step_roteiro", fake_roteiro), \\
         patch.object(bm_pipeline, "step_audio", fake_audio), \\
         patch.object(bm_pipeline, "step_upload_r2_especial", fake_upload_r2), \\
         patch.object(bm_pipeline, "step_publish_site_catalog", fake_publish_catalog), \\
         patch.object(bm_pipeline, "step_persona_watch", lambda vid: None), \\
         patch("subprocess.run", side_effect=selective_run):
        bm_pipeline.cmd_process_queue(max_items=1, force_all=True)
elif cmd == "monitor":
    entries = cfg.get("monitor_entries", [])
    with patch.object(bm_monitor, "fetch_feed", return_value=entries):
        sys.argv = ["bm_monitor.py"]
        bm_monitor.main()
"""
    runner.write_text(code, encoding="utf-8")
    return runner


# ==============================================================================
# 1. Concorrência na fila, escrita atômica e JSON corrompido
# ==============================================================================

def test_task1_concurrent_monitor_and_consumer_preserve_new_item(tmp_path: Path):
    """Pausa processo A após reservar item, insere item via monitor B e conclui A: item de B permanece."""
    paths = _setup_bm_env(tmp_path)
    (paths["pipeline"] / "config.json").write_text(
        json.dumps({"channels": [{"name": "ANCAPSU", "rss_url": "https://example.com/rss"}]}),
        encoding="utf-8",
    )
    store.save_queue(
        paths["queue"],
        [{"video_id": "vidAAAAAAAA", "url": "https://www.youtube.com/watch?v=vidAAAAAAAA", "title": "Notícia A", "status": "pending"}],
    )
    store.save_seen(paths["seen"], {"videos": {}})

    pause_marker = tmp_path / "paused.flag"
    release_flag = tmp_path / "release.flag"
    counters_path = tmp_path / "counters.json"
    behavior = tmp_path / "behavior.json"
    behavior.write_text(
        json.dumps(
            {
                "pause_marker": str(pause_marker),
                "release_flag": str(release_flag),
                "counters_path": str(counters_path),
                "monitor_entries": [
                    {
                        "video_id": "vidBBBBBBBB",
                        "title": "Notícia B concorrente",
                        "url": "https://www.youtube.com/watch?v=vidBBBBBBBB",
                        "channel": "ANCAPSU",
                        "published": "2026-11-27T08:00:00Z",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    runner = _write_bm_harness_runner(tmp_path, paths, behavior)

    proc_a = subprocess.Popen([sys.executable, str(runner), "process-queue"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.time() + 10.0
        while not pause_marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert pause_marker.exists(), "Processo A deveria ter alcançado a etapa de TTS"

        q_mid = store.load_queue(paths["queue"])
        assert len(q_mid) == 1
        assert q_mid[0]["video_id"] == "vidAAAAAAAA"
        assert q_mid[0]["status"] == "processing"

        # Monitor B insere novo item enquanto A está bloqueado na produção
        res_b = subprocess.run([sys.executable, str(runner), "monitor"], capture_output=True, text=True, check=True)
        assert "vidBBBBBBBB" in json.dumps(store.load_queue(paths["queue"]))

        # Libera processo A para concluir
        release_flag.write_text("go", encoding="utf-8")
        out_a, err_a = proc_a.communicate(timeout=15)
        assert proc_a.returncode == 0, f"A falhou: {out_a!r} {err_a!r}"
    finally:
        if proc_a.poll() is None:
            proc_a.kill()

    q_final = store.load_queue(paths["queue"])
    vids_final = [item["video_id"] for item in q_final]
    assert "vidBBBBBBBB" in vids_final, "Item inserido por B desapareceu ao concluir A"
    assert "vidAAAAAAAA" not in vids_final
    seen = store.load_seen(paths["seen"])
    assert "vidAAAAAAAA" in seen["videos"]


def test_task1_two_competing_consumers_trigger_single_production(tmp_path: Path):
    """Dois consumidores competindo pelo mesmo video_id disparam uma única produção de TTS."""
    paths = _setup_bm_env(tmp_path)
    (paths["pipeline"] / "config.json").write_text(json.dumps({"channels": []}), encoding="utf-8")
    store.save_queue(
        paths["queue"],
        [{"video_id": "vidRACE1234", "url": "https://www.youtube.com/watch?v=vidRACE1234", "title": "Notícia Única", "status": "pending"}],
    )
    store.save_seen(paths["seen"], {"videos": {}})

    counters_path = tmp_path / "counters.json"
    behavior = tmp_path / "behavior.json"
    behavior.write_text(json.dumps({"counters_path": str(counters_path)}), encoding="utf-8")
    runner = _write_bm_harness_runner(tmp_path, paths, behavior)

    p1 = subprocess.Popen([sys.executable, str(runner), "process-queue"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    p2 = subprocess.Popen([sys.executable, str(runner), "process-queue"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    o1, e1 = p1.communicate(timeout=20)
    o2, e2 = p2.communicate(timeout=20)
    assert p1.returncode == 0, (o1, e1)
    assert p2.returncode == 0, (o2, e2)

    counters = json.loads(counters_path.read_text(encoding="utf-8"))
    assert counters.get("tts") == 1, f"Esperado exatamente 1 TTS, obteve {counters}"
    assert counters.get("r2_upload") == 1


def test_task1_corrupt_json_preserved_and_atomic_write_safe(tmp_path: Path):
    """JSON ilegível gera CorruptStateError preservando dados; falha antes de replace preserva arquivo íntegro."""
    qpath = tmp_path / "queue.json"
    bad_payload = '{"queue": [corrompido'
    qpath.write_text(bad_payload, encoding="utf-8")

    with pytest.raises(store.CorruptStateError):
        store.load_queue(qpath)
    assert qpath.read_text(encoding="utf-8") == bad_payload

    # Gravação interrompida preserva JSON anterior completo
    good = {"queue": [{"video_id": "ok123456789", "url": "u", "title": "t", "status": "pending"}]}
    store.save_queue(qpath, good["queue"])
    with patch("os.replace", side_effect=OSError("disk error")):
        with pytest.raises(OSError):
            store.atomic_write_json(qpath, {"queue": []})
    assert store.load_queue(qpath) == good["queue"]
    assert not list(tmp_path.glob(".*.tmp"))


# ==============================================================================
# 2. Recuperação de episódios interrompidos
# ==============================================================================

def test_task2_recover_killed_consumer_and_skip_active_consumer(tmp_path: Path):
    """Interromper P1 após gravar processing -> P2 retoma. Com P1 ativo, P2 não executa TTS."""
    paths = _setup_bm_env(tmp_path)
    (paths["pipeline"] / "config.json").write_text(json.dumps({"channels": []}), encoding="utf-8")
    store.save_queue(
        paths["queue"],
        [{"video_id": "vidCRASH123", "url": "https://www.youtube.com/watch?v=vidCRASH123", "title": "Notícia Crash", "status": "pending"}],
    )
    store.save_seen(paths["seen"], {"videos": {}})

    # Parte 1: P1 entra em processing e é mantido ativo -> P2 NÃO pode executar TTS
    pause_marker = tmp_path / "p1_active.flag"
    release_flag = tmp_path / "p1_release.flag"
    counters_path = tmp_path / "counters.json"
    behavior = tmp_path / "behavior.json"
    behavior.write_text(
        json.dumps(
            {
                "pause_marker": str(pause_marker),
                "release_flag": str(release_flag),
                "counters_path": str(counters_path),
            }
        ),
        encoding="utf-8",
    )
    runner = _write_bm_harness_runner(tmp_path, paths, behavior)

    p1 = subprocess.Popen([sys.executable, str(runner), "process-queue"], stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        deadline = time.time() + 10.0
        while not pause_marker.exists() and time.time() < deadline:
            time.sleep(0.05)
        assert pause_marker.exists()

        # Enquanto P1 está ativo, P2 roda e NÃO dispara TTS
        p2 = subprocess.run([sys.executable, str(runner), "process-queue"], capture_output=True, text=True, check=True)
        counters_while_active = json.loads(counters_path.read_text(encoding="utf-8"))
        assert counters_while_active.get("tts") == 1, f"P2 não deveria rodar TTS com P1 ativo: {counters_while_active}"

        # Agora mata P1 abruptamente (simula queda / SIGKILL)
        p1.kill()
        p1.wait(timeout=5)
    finally:
        if p1.poll() is None:
            p1.kill()

    # Parte 2: P3 inicia após morte de P1 -> recupera 'processing' abandonado e conclui!
    release_flag.write_text("go", encoding="utf-8")
    p3 = subprocess.run([sys.executable, str(runner), "process-queue"], capture_output=True, text=True, check=True)
    counters_after = json.loads(counters_path.read_text(encoding="utf-8"))
    assert counters_after.get("tts") == 2
    assert store.load_queue(paths["queue"]) == []
    assert "vidCRASH123" in store.load_seen(paths["seen"])["videos"]


def test_task2_legacy_processing_recovered_and_future_retry_respected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Item legado em processing sem carimbo é retomado; retry_after futuro aguarda; retry-queue respeita dono ativo."""
    paths = _setup_bm_env(tmp_path)
    _patch_bm_paths(monkeypatch, paths)

    future_iso = (datetime.now(timezone.utc) + timedelta(minutes=30)).isoformat()
    store.save_queue(
        paths["queue"],
        [
            {"video_id": "legacyProc1", "url": "https://www.youtube.com/watch?v=legacyProc1", "title": "Legado Sem Carimbo", "status": "processing"},
            {"video_id": "futureWait1", "url": "https://www.youtube.com/watch?v=futureWait1", "title": "Aguardando Retry", "status": "pending", "attempts": 1, "retry_after": future_iso},
            {"video_id": "activeLive1", "url": "https://www.youtube.com/watch?v=activeLive1", "title": "Em Andamento", "status": "processing", "run_id": "other-live", "lease_expires_at": future_iso},
        ],
    )
    store.save_seen(paths["seen"], {"videos": {}})

    processed: list[str] = []

    def _fake_full(url, skip_audio=False, force=False, stage_cb=None):
        vid = bm_pipeline.extract_video_id(url)
        processed.append(vid)
        return {"status": "published", "video_id": vid}

    with patch.object(bm_pipeline, "cmd_full", side_effect=_fake_full):
        bm_pipeline.cmd_process_queue()

    assert processed == ["legacyProc1"]
    rem = {q["video_id"]: q for q in store.load_queue(paths["queue"])}
    assert "legacyProc1" not in rem
    assert rem["futureWait1"]["status"] == "pending"
    assert rem["activeLive1"]["status"] == "processing"

    # retry-queue respeita activeLive1 em andamento
    bm_pipeline.cmd_retry_queue(retry_all=True)
    rem_after_retry = {q["video_id"]: q for q in store.load_queue(paths["queue"])}
    assert rem_after_retry["activeLive1"]["status"] == "processing"
    assert rem_after_retry["futureWait1"]["attempts"] == 0
    assert "retry_after" not in rem_after_retry["futureWait1"]

    # Reserva expirada impede processo antigo de sobrescrever sucessor
    fin_stale = store.finalize_episode_claim(
        paths["queue"],
        "activeLive1",
        "stale-old-run",
        outcome="done",
    )
    assert fin_stale["owned"] is False


def test_task2_distinct_backoff_no_subs_vs_bot_block(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    paths = _setup_bm_env(tmp_path)
    _patch_bm_paths(monkeypatch, paths)
    store.save_queue(
        paths["queue"],
        [
            {"video_id": "vidNoSubs11", "url": "https://www.youtube.com/watch?v=vidNoSubs11", "title": "Sem legenda", "status": "pending"},
            {"video_id": "vidBotBlk11", "url": "https://www.youtube.com/watch?v=vidBotBlk11", "title": "Bloqueio bot", "status": "pending"},
        ],
    )

    def _fake_full(url, skip_audio=False, force=False, stage_cb=None):
        if "vidNoSubs11" in url:
            raise SystemExit(3)
        raise SystemExit(4)

    with patch.object(bm_pipeline, "cmd_full", side_effect=_fake_full):
        bm_pipeline.cmd_process_queue()

    q = {item["video_id"]: item for item in store.load_queue(paths["queue"])}
    dt_nosubs = datetime.fromisoformat(q["vidNoSubs11"]["retry_after"]) - datetime.fromisoformat(q["vidNoSubs11"]["last_attempt_at"])
    dt_bot = datetime.fromisoformat(q["vidBotBlk11"]["retry_after"]) - datetime.fromisoformat(q["vidBotBlk11"]["last_attempt_at"])
    assert 19 * 60 <= dt_nosubs.total_seconds() <= 21 * 60
    assert 59 * 60 <= dt_bot.total_seconds() <= 61 * 60


# ==============================================================================
# 3. RSS Brasil e Mundo repetível e proteção contra XML/áudio inválidos
# ==============================================================================

def test_task3_rss_idempotent_yesterday_mp3_special_chars_and_dedup_guid(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """MP3 de ontem, duplicata preexistente, categoria com &, segundo episódio preservado, repetição idempotente."""
    paths = _setup_bm_env(tmp_path)
    _patch_bm_paths(monkeypatch, paths)

    vid = "vidYest1234"
    _write_fake_bm_artifacts(paths, vid, "Impostos & Tarifas <2026>", tags=["Impostos & Tarifas", "Política"])
    # MP3 válido de ontem + arquivo parcial corrompido de hoje (deve ser ignorado)
    yesterday_mp3 = _make_valid_mp3(paths["audio"] / f"{vid}_2026-11-26.mp3", duration_s=3.0)
    (paths["audio"] / f"{vid}_2026-11-27.mp3").write_bytes(b"partial-incomplete")

    orig_pub_date = "Thu, 26 Nov 2026 09:30:00 +0000"
    paths["feed"].parent.mkdir(parents=True, exist_ok=True)
    paths["feed"].write_text(
        f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:atom="http://www.w3.org/2005/Atom"
     xmlns:custom="https://example.com/custom">
  <channel>
    <title>Brasil e Mundo</title>
    <link>https://news.mob.tec.br/brasil-e-mundo</link>
    <description>Desc</description>
    <item>
      <title>Outro Episódio</title>
      <guid isPermaLink="false">brasil-e-mundo-otherEp9999</guid>
      <pubDate>Wed, 25 Nov 2026 08:00:00 +0000</pubDate>
      <enclosure url="https://audio.mob.tec.br/audio/especial-otherEp9999.mp3" length="123456" type="audio/mpeg"/>
    </item>
    <item>
      <title>Duplicata Antiga 1</title>
      <guid isPermaLink="false">brasil-e-mundo-{vid}</guid>
      <pubDate>{orig_pub_date}</pubDate>
      <enclosure url="https://news.mob.tec.br/old1.mp3" length="10" type="audio/mpeg"/>
    </item>
    <item>
      <title>Duplicata Antiga 2</title>
      <guid isPermaLink="false">brasil-e-mundo-{vid}</guid>
      <pubDate>Thu, 26 Nov 2026 11:00:00 +0000</pubDate>
      <enclosure url="https://news.mob.tec.br/old2.mp3" length="20" type="audio/mpeg"/>
    </item>
  </channel>
</rss>
""",
        encoding="utf-8",
    )

    assert bm_pipeline.step_publish_feed(vid) is True
    assert bm_pipeline.step_publish_feed(vid) is True

    xml_text = paths["feed"].read_text(encoding="utf-8")
    assert 'xmlns:custom="https://example.com/custom"' in xml_text
    assert 'xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"' in xml_text
    root = ET.fromstring(xml_text)
    items = root.findall("./channel/item")
    guids = [it.findtext("guid") for it in items]
    assert guids.count(f"brasil-e-mundo-{vid}") == 1
    assert guids.count("brasil-e-mundo-otherEp9999") == 1

    target = next(it for it in items if it.findtext("guid") == f"brasil-e-mundo-{vid}")
    assert target.findtext("pubDate") == orig_pub_date
    enc = target.find("enclosure")
    assert enc is not None
    assert int(enc.get("length") or 0) == yesterday_mp3.stat().st_size
    assert enc.get("url") == f"https://news.mob.tec.br/audio/especial-{vid}.mp3"
    assert (paths["public"] / "audio" / f"especial-{vid}.mp3").is_file()
    dur_val = target.findtext(f"{{{bm_pipeline.ITUNES_NS}}}duration")
    assert dur_val is not None and int(dur_val) != 300 and 2 <= int(dur_val) <= 4
    cats = [c.text for c in target.findall("category")]
    assert "Impostos & Tarifas" in cats


def test_task3_invalid_xml_and_missing_audio_produce_error_without_clobbering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths = _setup_bm_env(tmp_path)
    _patch_bm_paths(monkeypatch, paths)

    vid = "vidBadXml11"
    _write_fake_bm_artifacts(paths, vid, "Titulo")
    # Só arquivo parcial -> áudio obrigatório ausente
    (paths["audio"] / f"{vid}_2026-11-27.mp3").write_bytes(b"short")
    assert bm_pipeline.resolve_bm_mp3(vid) is None
    assert bm_pipeline.step_publish_feed(vid) is False

    # XML corrompido preservado intacto
    _make_valid_mp3(paths["audio"] / f"{vid}_2026-11-27.mp3", duration_s=1.5)
    broken = "<rss><channel><item><title>sem fechar"
    paths["feed"].parent.mkdir(parents=True, exist_ok=True)
    paths["feed"].write_text(broken, encoding="utf-8")
    assert bm_pipeline.step_publish_feed(vid) is False
    assert paths["feed"].read_text(encoding="utf-8") == broken


# ==============================================================================
# 4. Retomada de publicação BM, semântica do uploader e reconciliação
# ==============================================================================

def test_task4_resume_r2_failure_catalog_failure_and_interruption_before_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Simula falha no R2, falha no catálogo após R2 e queda antes de mark_seen; valida contadores."""
    paths = _setup_bm_env(tmp_path)
    _patch_bm_paths(monkeypatch, paths)

    vid = "vidResume11"
    url = f"https://www.youtube.com/watch?v={vid}"
    store.save_queue(paths["queue"], [{"video_id": vid, "url": url, "title": "Retomada BM", "status": "pending"}])
    store.save_seen(paths["seen"], {"videos": {}})

    counts = {"tts": 0, "r2": 0, "pub": 0}
    state = {"fail_r2": True, "fail_pub": False, "crash_before_seen": False}

    def fake_tr(u, v):
        _write_fake_bm_artifacts(paths, v, "Retomada BM")
        return 0

    def fake_rot(v, force=False):
        return True

    def fake_audio(v):
        existing = bm_pipeline.resolve_bm_mp3(v)
        if existing:
            return True
        counts["tts"] += 1
        _make_valid_mp3(paths["audio"] / f"{v}_2026-11-26.mp3", duration_s=2.0)
        return True

    def fake_run_step(cmd, label, env=None):
        script_name = Path(cmd[1]).name if len(cmd) > 1 else ""
        if script_name == "upload_r2.py":
            if state["fail_r2"]:
                return False
            counts["r2"] += 1
            mp3 = bm_pipeline.resolve_bm_mp3(vid)
            upload_r2.mirror_to_public(f"especial-{vid}", mp3)
            upload_r2.save_sidecar(
                f"especial-{vid}",
                {
                    "date": f"especial-{vid}",
                    "local_url": f"./audio/especial-{vid}.mp3",
                    "r2_key": f"audio/especial-{vid}.mp3",
                    "r2_url": f"https://audio.mob.tec.br/audio/especial-{vid}.mp3",
                    "catalog_url": f"https://audio.mob.tec.br/audio/especial-{vid}.mp3",
                    "r2_uploaded": True,
                    "bytes": mp3.stat().st_size,
                    "source_sha256": bm_pipeline._file_sha256(mp3),
                    "source": str(mp3),
                },
            )
            return True
        if script_name == "publish_site.py":
            counts["pub"] += 1
            if state["fail_pub"]:
                return False
            shutil.copy2(paths["feed"], paths["public"] / "feed-brasil-e-mundo.xml")
            (paths["public"] / "data" / "episodes.json").write_text(
                json.dumps(
                    {
                        "generated_at": "2026-11-27T10:00:00",
                        "episodes": [
                            {"id": f"especial-{vid}", "type": "especial", "audio_url": f"https://audio.mob.tec.br/audio/especial-{vid}.mp3"}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            return True
        return True

    real_mark_seen = bm_pipeline.mark_seen

    def maybe_crash_mark_seen(v, meta=None):
        if state["crash_before_seen"]:
            raise RuntimeError("simulação de queda antes de mark_seen")
        return real_mark_seen(v, meta)

    real_sub_run = subprocess.run

    def selective_sub_run(args, *a, **kw):
        if args and Path(str(args[0])).name.lower().startswith(("ffmpeg", "ffprobe")):
            return real_sub_run(args, *a, **kw)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(bm_pipeline, "step_transcript", side_effect=fake_tr), \
         patch.object(bm_pipeline, "step_roteiro", side_effect=fake_rot), \
         patch.object(bm_pipeline, "step_audio", side_effect=fake_audio), \
         patch.object(bm_pipeline, "run_step", side_effect=fake_run_step), \
         patch.object(bm_pipeline, "step_persona_watch", lambda v: None), \
         patch.object(bm_pipeline, "mark_seen", side_effect=maybe_crash_mark_seen), \
         patch("subprocess.run", side_effect=selective_sub_run):
        # 1) Falha no R2 -> item fica recuperável (pending), seen vazio, 1 TTS
        bm_pipeline.cmd_process_queue(force_all=True)
        assert counts == {"tts": 1, "r2": 0, "pub": 0}
        assert vid not in store.load_seen(paths["seen"])["videos"]
        assert store.load_queue(paths["queue"])[0]["status"] == "pending"

        # 2) Corrige R2, mas falha catálogo -> upload R2 acontece 1x, item continua recuperável
        state["fail_r2"] = False
        state["fail_pub"] = True
        bm_pipeline.cmd_process_queue(force_all=True)
        assert counts == {"tts": 1, "r2": 1, "pub": 1}
        assert vid not in store.load_seen(paths["seen"])["videos"]
        assert store.load_queue(paths["queue"])[0]["status"] == "pending"

        # 3) Corrige catálogo, mas cai logo antes de mark_seen -> não repete TTS nem R2
        state["fail_pub"] = False
        state["crash_before_seen"] = True
        bm_pipeline.cmd_process_queue(force_all=True)
        assert counts == {"tts": 1, "r2": 1, "pub": 2}
        assert vid not in store.load_seen(paths["seen"])["videos"]
        assert store.load_queue(paths["queue"])[0]["status"] == "pending"

        # 4) Repete após queda antes de mark_seen -> finaliza sem repetir TTS nem R2
        state["crash_before_seen"] = False
        bm_pipeline.cmd_process_queue(force_all=True)
        assert counts == {"tts": 1, "r2": 1, "pub": 3}
        assert vid in store.load_seen(paths["seen"])["videos"]
        assert store.load_queue(paths["queue"]) == []

        cat = json.loads((paths["public"] / "data" / "episodes.json").read_text(encoding="utf-8"))
        assert len([e for e in cat["episodes"] if e["id"] == f"especial-{vid}"]) == 1
        rss_root = ET.fromstring((paths["public"] / "feed-brasil-e-mundo.xml").read_text(encoding="utf-8"))
        assert len([g for g in rss_root.findall("./channel/item/guid") if g.text == f"brasil-e-mundo-{vid}"]) == 1


def test_task4_upload_r2_exit_codes_and_reconcile_and_skip_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths = _setup_bm_env(tmp_path)
    _patch_bm_paths(monkeypatch, paths)

    mp3 = _make_valid_mp3(paths["audio"] / "vidUpTest11_2026-11-26.mp3", duration_s=1.5)

    # Sem cliente R2 -> espelho local criado, r2_uploaded=False, exit code 2
    with patch.object(upload_r2, "get_r2_client", return_value=None):
        monkeypatch.setattr(sys, "argv", ["upload_r2.py", "--date", "especial-vidUpTest11", "--file", str(mp3)])
        rc = upload_r2.main()
    assert rc == 2
    sidecar = json.loads((paths["meta"] / "especial-vidUpTest11-r2.json").read_text(encoding="utf-8"))
    assert sidecar["r2_uploaded"] is False
    assert (paths["public"] / "audio" / "especial-vidUpTest11.mp3").is_file()

    # Cliente R2 lança exceção -> exit code 2
    bad_s3 = MagicMock()
    bad_s3.upload_file.side_effect = RuntimeError("network timeout")
    with patch.object(upload_r2, "get_r2_client", return_value=bad_s3):
        monkeypatch.setattr(sys, "argv", ["upload_r2.py", "--date", "especial-vidUpTest11", "--file", str(mp3)])
        rc2 = upload_r2.main()
    assert rc2 == 2

    # Cliente R2 sucede -> exit code 0 e sidecar com sha256
    ok_s3 = MagicMock()
    monkeypatch.setattr(upload_r2, "R2_PUBLIC_DOMAIN", "https://audio.mob.tec.br")
    with patch.object(upload_r2, "get_r2_client", return_value=ok_s3):
        monkeypatch.setattr(sys, "argv", ["upload_r2.py", "--date", "especial-vidUpTest11", "--file", str(mp3)])
        rc3 = upload_r2.main()
    assert rc3 == 0
    sidecar_ok = json.loads((paths["meta"] / "especial-vidUpTest11-r2.json").read_text(encoding="utf-8"))
    assert sidecar_ok["r2_uploaded"] is True
    assert sidecar_ok["source_sha256"] == bm_pipeline._file_sha256(mp3)

    # --skip-audio com apenas roteiro -> resultado explícito sem mark_seen
    vid_skip = "vidSkipAud1"
    _write_fake_bm_artifacts(paths, vid_skip, "Apenas Roteiro")
    with patch.object(bm_pipeline, "step_transcript", return_value=0), \
         patch.object(bm_pipeline, "step_roteiro", return_value=True):
        res = bm_pipeline.cmd_full(f"https://www.youtube.com/watch?v={vid_skip}", skip_audio=True)
    assert res["status"] == "script_only"
    assert vid_skip not in store.load_seen(paths["seen"])["videos"]

    # Reconciliação de item visto com MP3 válido e publicação incompleta
    vid_rec = "vidRecon111"
    _write_fake_bm_artifacts(paths, vid_rec, "Episódio Antigo Incompleto")
    _make_valid_mp3(paths["audio"] / f"{vid_rec}_2026-11-25.mp3", duration_s=1.5)
    store.mark_seen_locked(paths["seen"], vid_rec, {"titulo": "Episódio Antigo Incompleto"})
    incomplete = bm_pipeline.find_incomplete_seen_episodes()
    assert any(it["video_id"] == vid_rec for it in incomplete)

    def _fake_r2_reconcile(v, force=False):
        mp3_r = bm_pipeline.resolve_bm_mp3(v)
        upload_r2.mirror_to_public(f"especial-{v}", mp3_r)
        upload_r2.save_sidecar(
            f"especial-{v}",
            {
                "date": f"especial-{v}",
                "local_url": f"./audio/especial-{v}.mp3",
                "r2_key": f"audio/especial-{v}.mp3",
                "catalog_url": f"https://audio.mob.tec.br/audio/especial-{v}.mp3",
                "r2_uploaded": True,
                "bytes": mp3_r.stat().st_size,
                "source_sha256": bm_pipeline._file_sha256(mp3_r),
            },
        )
        return True

    with patch.object(bm_pipeline, "step_upload_r2_especial", side_effect=_fake_r2_reconcile) as mock_r2, \
         patch.object(bm_pipeline, "step_publish_site_catalog") as mock_pub:
        def _fake_pub():
            shutil.copy2(paths["feed"], paths["public"] / "feed-brasil-e-mundo.xml")
            (paths["public"] / "data" / "episodes.json").write_text(
                json.dumps({"episodes": [{"id": f"especial-{vid_rec}", "audio_url": "https://audio.mob.tec.br/x.mp3"}]}),
                encoding="utf-8",
            )
            return True
        mock_pub.side_effect = _fake_pub
        bm_pipeline.cmd_reconcile(dry_run=False, video_id=vid_rec)
        mock_r2.assert_called_once_with(vid_rec)
        assert bm_pipeline.find_incomplete_seen_episodes(video_id=vid_rec) == []


# ==============================================================================
# 5. Encerrar duplicatas sem consumir tentativas
# ==============================================================================

def test_task5_duplicate_discarded_without_retries_and_frees_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    paths = _setup_bm_env(tmp_path)
    _patch_bm_paths(monkeypatch, paths)

    dup_title = "LULA anuncia PACOTE de IMPOSTOS na madrugada"
    store.save_seen(paths["seen"], {"videos": {"origVid0001": {"titulo": dup_title, "status": "published"}}})
    store.save_queue(
        paths["queue"],
        [
            {"video_id": "dupVid00001", "url": "https://www.youtube.com/watch?v=dupVid00001", "title": "Titulo diferente no RSS", "status": "pending"},
            {"video_id": "freshVid001", "url": "https://www.youtube.com/watch?v=freshVid001", "title": "Notícia Inédita", "status": "pending"},
        ],
    )

    llm_calls: list[str] = []
    tts_calls: list[str] = []

    def fake_tr(url, vid):
        t = dup_title if vid == "dupVid00001" else "Notícia Inédita de Hoje"
        (paths["raw"] / f"{vid}.json").write_text(
            json.dumps({"video_id": vid, "title": t, "transcript": "texto " * 50}),
            encoding="utf-8",
        )
        return 0

    def fake_rot(vid, force=False):
        llm_calls.append(vid)
        _write_fake_bm_artifacts(paths, vid, "Notícia Inédita de Hoje")
        return True

    def fake_audio(vid):
        tts_calls.append(vid)
        _make_valid_mp3(paths["audio"] / f"{vid}_2026-11-27.mp3", duration_s=1.5)
        return True

    def fake_run_step(cmd, label, env=None):
        sname = Path(cmd[1]).name if len(cmd) > 1 else ""
        if sname == "upload_r2.py":
            mp3 = bm_pipeline.resolve_bm_mp3("freshVid001")
            upload_r2.mirror_to_public("especial-freshVid001", mp3)
            upload_r2.save_sidecar(
                "especial-freshVid001",
                {
                    "date": "especial-freshVid001",
                    "local_url": "./audio/especial-freshVid001.mp3",
                    "r2_key": "audio/especial-freshVid001.mp3",
                    "catalog_url": "https://audio.mob.tec.br/audio/especial-freshVid001.mp3",
                    "r2_uploaded": True,
                    "bytes": mp3.stat().st_size,
                    "source_sha256": bm_pipeline._file_sha256(mp3),
                },
            )
        elif sname == "publish_site.py":
            shutil.copy2(paths["feed"], paths["public"] / "feed-brasil-e-mundo.xml")
            (paths["public"] / "data" / "episodes.json").write_text(
                json.dumps({"episodes": [{"id": "especial-freshVid001", "audio_url": "https://audio.mob.tec.br/x.mp3"}]}),
                encoding="utf-8",
            )
        return True

    real_sub_run = subprocess.run

    def selective_sub_run(args, *a, **kw):
        if args and Path(str(args[0])).name.lower().startswith(("ffmpeg", "ffprobe")):
            return real_sub_run(args, *a, **kw)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    with patch.object(bm_pipeline, "step_transcript", side_effect=fake_tr), \
         patch.object(bm_pipeline, "step_roteiro", side_effect=fake_rot), \
         patch.object(bm_pipeline, "step_audio", side_effect=fake_audio), \
         patch.object(bm_pipeline, "run_step", side_effect=fake_run_step), \
         patch.object(bm_pipeline, "step_persona_watch", lambda v: None), \
         patch("subprocess.run", side_effect=selective_sub_run):
        bm_pipeline.cmd_process_queue(max_items=1)

    # dupVid00001 não chamou LLM nem TTS, liberou vaga para freshVid001 no mesmo --max 1
    assert llm_calls == ["freshVid001"]
    assert tts_calls == ["freshVid001"]
    assert store.load_queue(paths["queue"]) == []

    seen = store.load_seen(paths["seen"])["videos"]
    assert seen["dupVid00001"]["status"] == "duplicate"
    assert "discard_reason" in seen["dupVid00001"]

    # Monitor não reinsere dupVid00001
    added = store.enqueue_videos_locked(
        paths["queue"],
        paths["seen"],
        [{"video_id": "dupVid00001", "url": "https://www.youtube.com/watch?v=dupVid00001", "title": dup_title}],
    )
    assert added == []
    assert store.load_queue(paths["queue"]) == []


# ==============================================================================
# 6. Propagação de falhas e recuperação da publicação do diário
# ==============================================================================

def _make_daily_project(tmp_path: Path, date: str, with_mp3: bool = True) -> dict[str, Path]:
    scripts_dir = tmp_path / "scripts"
    episodes_dir = tmp_path / "episodes"
    audio_dir = tmp_path / "audio"
    archive_dir = tmp_path / "archive"
    public_dir = tmp_path / "public"
    for d in (scripts_dir, episodes_dir, audio_dir, archive_dir, public_dir / "data", public_dir / "audio"):
        d.mkdir(parents=True, exist_ok=True)

    (episodes_dir / f"raw-{date}.md").write_text("# raw\n#### • Notícia\n- **Resumo**: texto longo " + ("x " * 100), encoding="utf-8")
    (episodes_dir / f"{date}.md").write_text("Peter: " + ("palavra " * 1600), encoding="utf-8")
    (episodes_dir / f"roteiro-{date}.json").write_text(
        json.dumps({"manchetes": ["Manchete 1"], "introducao": ["a"], "quadros": [{"nome": "Política", "falas": [{"texto": "oi"}]}], "fechamento": ["f"]}),
        encoding="utf-8",
    )
    if with_mp3:
        _make_valid_mp3(audio_dir / f"{date}.mp3", duration_s=2.0)

    return {
        "root": tmp_path,
        "scripts": scripts_dir,
        "episodes": episodes_dir,
        "audio": audio_dir,
        "archive": archive_dir,
        "public": public_dir,
    }


def _write_daily_publish_stubs(
    d: dict[str, Path],
    date: str,
    *,
    r2_rc: int = 2,
    create_mirror: bool = True,
    pub_rc: int = 0,
    pub_sleep_s: float = 0.0,
) -> None:
    (d["scripts"] / "upload_r2.py").write_text(
        f"""import json, shutil, sys
from pathlib import Path
pub_audio = Path({repr(str(d['public'] / 'audio'))})
meta_dir = Path({repr(str(d['episodes']))})
src = Path(sys.argv[sys.argv.index("--file") + 1])
if {repr(create_mirror)}:
    pub_audio.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, pub_audio / f"{date}.mp3")
r2_ok = ({r2_rc} == 0)
meta_dir.mkdir(parents=True, exist_ok=True)
(meta_dir / f"{date}-r2.json").write_text(json.dumps({{"date": "{date}", "r2_uploaded": r2_ok, "catalog_url": "https://audio.mob.tec.br/audio/{date}.mp3" if r2_ok else None}}), encoding="utf-8")
sys.exit({r2_rc})
""",
        encoding="utf-8",
    )
    (d["scripts"] / "build_site.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    (d["scripts"] / "publish_site.py").write_text(
        f"""import json, sys, time
from datetime import datetime
from pathlib import Path
if {pub_sleep_s} > 0:
    time.sleep({pub_sleep_s})
if {pub_rc} != 0:
    sys.exit({pub_rc})
pub = Path({repr(str(d['public']))})
(pub / "data").mkdir(parents=True, exist_ok=True)
audio_url = "https://audio.mob.tec.br/audio/{date}.mp3" if {r2_rc == 0} else "./audio/{date}.mp3"
(pub / "data" / "episodes.json").write_text(json.dumps({{
    "generated_at": datetime.now().isoformat(timespec="seconds"),
    "episodes": [{{"id": "{date}", "date": "{date}", "audio_url": audio_url}}],
}}), encoding="utf-8")
(pub / "feed.xml").write_text(
    '<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel>'
    '<item><guid isPermaLink="false">vld-{date}</guid>'
    f'<enclosure url="{{audio_url}}" length="4096" type="audio/mpeg"/></item>'
    '</channel></rss>',
    encoding="utf-8",
)
(pub / "feed.json").write_text(json.dumps({{"items": [{{"id": "vld-{date}"}}]}}), encoding="utf-8")
sys.exit(0)
""",
        encoding="utf-8",
    )


def _patch_daily_paths(monkeypatch: pytest.MonkeyPatch, d: dict[str, Path]) -> None:
    monkeypatch.setattr(daily_pipeline, "PROJECT_ROOT", d["root"])
    monkeypatch.setattr(daily_pipeline, "SCRIPT_DIR", d["scripts"])
    monkeypatch.setattr(daily_pipeline, "EPISODES_DIR", d["episodes"])
    monkeypatch.setattr(daily_pipeline, "AUDIO_DIR", d["audio"])
    monkeypatch.setattr(daily_pipeline, "ARCHIVE_DIR", d["archive"])
    monkeypatch.setattr(daily_pipeline, "PUBLIC_DIR", d["public"])


def test_task6_daily_publish_failures_timeout_mirror_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    date = "2026-11-27"
    d = _make_daily_project(tmp_path, date)
    _patch_daily_paths(monkeypatch, d)

    # 1) Publicador retorna saída não zero -> publish e full sinalizam falha
    _write_daily_publish_stubs(d, date, r2_rc=2, create_mirror=True, pub_rc=1)
    with pytest.raises(SystemExit) as exc_pub:
        daily_pipeline.cmd_publish_site(date)
    assert exc_pub.value.code != 0

    with patch.object(daily_pipeline, "cmd_init"), \
         patch.object(daily_pipeline, "ensure_roteiro_json"), \
         patch.object(daily_pipeline, "cmd_process"), \
         patch.object(daily_pipeline, "cmd_validate", return_value=(True, [], [])), \
         patch.object(daily_pipeline, "cmd_audio"), \
         patch.object(daily_pipeline, "_run_subprocess_step", return_value=0):
        with pytest.raises(SystemExit) as exc_full:
            daily_pipeline.cmd_full(date)
        assert exc_full.value.code != 0
    assert "Pipeline completo finalizado" not in capsys.readouterr().out

    # 2) Timeout do publicador -> sinaliza falha
    _write_daily_publish_stubs(d, date, r2_rc=2, create_mirror=True, pub_rc=0, pub_sleep_s=2.0)
    monkeypatch.setenv("PUBLISH_SITE_TIMEOUT_S", "1")
    with pytest.raises(SystemExit) as exc_to:
        daily_pipeline.cmd_publish_site(date)
    assert exc_to.value.code != 0
    monkeypatch.delenv("PUBLISH_SITE_TIMEOUT_S", raising=False)

    # 3) Espelho local ausente quando R2 falhou -> falha explícita
    for f in (d["public"] / "audio").glob("*.mp3"):
        f.unlink()
    _write_daily_publish_stubs(d, date, r2_rc=2, create_mirror=False, pub_rc=0)
    with pytest.raises(SystemExit) as exc_nomirror:
        daily_pipeline.cmd_publish_site(date)
    assert exc_nomirror.value.code != 0

    # 4) Recuperação via publish --date com espelho local válido (R2 exit 2)
    _write_daily_publish_stubs(d, date, r2_rc=2, create_mirror=True, pub_rc=0)
    res = daily_pipeline.cmd_publish_site(date)
    assert res["ok"] is True
    assert res["upload_mode"] == "local_mirror"
    assert (d["public"] / "audio" / f"{date}.mp3").is_file()
    out = capsys.readouterr().out
    assert "espelho local" in out.lower()

    # 5) R2 confirmado -> upload_mode == r2_confirmed
    _write_daily_publish_stubs(d, date, r2_rc=0, create_mirror=True, pub_rc=0)
    res_r2 = daily_pipeline.cmd_publish_site(date)
    assert res_r2["upload_mode"] == "r2_confirmed"


# ==============================================================================
# 7. Título antes da descrição no diário + cron wrappers em Bash
# ==============================================================================

def test_task7_daily_title_runs_before_description_and_cache_invalidates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    date = "2026-11-27"
    d = _make_daily_project(tmp_path, date)
    _patch_daily_paths(monkeypatch, d)
    _write_daily_publish_stubs(d, date, r2_rc=0, create_mirror=True, pub_rc=0)

    seen_by_desc: dict[str, str] = {}
    order: list[str] = []

    (d["scripts"] / "title_optimizer.py").write_text(
        f"""import time
from pathlib import Path
time.sleep(0.25)
Path({repr(str(d['episodes'] / f'{date}-title.txt'))}).write_text("TÍTULO EDITORIAL FINAL\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )
    (d["scripts"] / "description_optimizer.py").write_text(
        f"""from pathlib import Path
tfile = Path({repr(str(d['episodes'] / f'{date}-title.txt'))})
val = tfile.read_text(encoding="utf-8").strip() if tfile.exists() else "<AUSENTE>"
Path({repr(str(tmp_path / 'desc_saw_title.txt'))}).write_text(val, encoding="utf-8")
Path({repr(str(d['episodes'] / f'{date}-description.txt'))}).write_text("Descrição para " + val + "\\n", encoding="utf-8")
""",
        encoding="utf-8",
    )

    with patch.object(daily_pipeline, "cmd_init"), \
         patch.object(daily_pipeline, "ensure_roteiro_json"), \
         patch.object(daily_pipeline, "cmd_process"), \
         patch.object(daily_pipeline, "cmd_validate", return_value=(True, [], [])), \
         patch.object(daily_pipeline, "cmd_audio"):
        daily_pipeline.cmd_full(date)

    assert (tmp_path / "desc_saw_title.txt").read_text(encoding="utf-8") == "TÍTULO EDITORIAL FINAL"

    # Cache da descrição regenera quando chega título editorial após cache provisório
    desc_dir = tmp_path / "desc_cache_test"
    desc_dir.mkdir()
    monkeypatch.setattr(description_optimizer, "EPISODES_DIR", desc_dir)
    (desc_dir / f"roteiro-{date}.json").write_text(
        json.dumps({"manchetes": ["Manchete Teste"], "quadros": []}),
        encoding="utf-8",
    )
    with patch.object(description_optimizer, "generate_description_via_llm", return_value=None):
        d1, _ = description_optimizer.generate_daily_description(date)
        meta1 = json.loads((desc_dir / f"{date}-description.meta.json").read_text(encoding="utf-8"))
        assert meta1["provisional"] is True

        # Agora grava título editorial final e chama novamente sem --force -> deve regenerar
        (desc_dir / f"{date}-title.txt").write_text("STF JULGA CASO DECISIVO\n", encoding="utf-8")
        with patch.object(description_optimizer, "deterministic_description", side_effect=lambda ctx: f"Desc com {ctx['title']} para o teste.") as spy:
            d2, _ = description_optimizer.generate_daily_description(date)
            assert spy.call_count == 1
            assert "STF JULGA CASO DECISIVO" in d2

        # Chamada repetida com mesmo título -> reaproveita cache sem regenerar
        with patch.object(description_optimizer, "deterministic_description") as spy2:
            d3, _ = description_optimizer.generate_daily_description(date)
            assert spy2.call_count == 0
            assert d3 == d2


def test_task6_7_cron_wrappers_in_bash(tmp_path: Path):
    """Exercita cron-wrapper.sh e bm-hourly-pipeline.sh em Bash (pausa, orçamento, timeout e RC)."""
    bash = _bash_executable()
    if not bash:
        pytest.skip("bash indisponível neste ambiente")

    # 1) Testar cron-wrapper.sh propagando falha de pipeline.py
    cw_root = tmp_path / "cw"
    (cw_root / "scripts").mkdir(parents=True)
    shutil.copy2(SCRIPTS / "cron-wrapper.sh", cw_root / "scripts" / "cron-wrapper.sh")
    (cw_root / "scripts" / "pipeline.py").write_text(
        """import sys
print("🌐 Etapa 7/8 — Publicar site (public/)")
print("❌ FALHA (etapa: publish_site) na publicação de 2026-11-27: exit 1")
sys.exit(5)
""",
        encoding="utf-8",
    )
    cw_env = os.environ.copy()
    cw_env["PIPELINE_PYTHON"] = sys.executable
    cw_res = subprocess.run(
        [bash, _to_bash_path(cw_root / "scripts" / "cron-wrapper.sh"), "2026-11-27"],
        capture_output=True,
        text=True,
        env=cw_env,
        timeout=15,
    )
    assert cw_res.returncode == 5
    assert "EXIT:5" in cw_res.stdout
    assert "2026-11-27" in cw_res.stderr
    assert "publish --date 2026-11-27" in cw_res.stderr

    # 2) Testar bm-hourly-pipeline.sh: pausa YouTube, orçamento insuficiente e timeout 124
    bm_root = tmp_path / "bm_cron"
    (bm_root / "scripts").mkdir(parents=True)
    (bm_root / "logs").mkdir(parents=True)
    shutil.copy2(SCRIPTS / "bm-hourly-pipeline.sh", bm_root / "scripts" / "bm-hourly-pipeline.sh")
    (bm_root / "scripts" / "bm_monitor.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    (bm_root / "scripts" / "bm_pipeline.py").write_text(
        """import os, sys, time
if os.environ.get("SIM_TIMEOUT") == "1":
    time.sleep(5)
print("🎬 Processando: Episódio X")
print("✅ Pipeline concluído: vidX")
sys.exit(0)
""",
        encoding="utf-8",
    )
    (bm_root / "scripts" / "bm_mockup_video.py").write_text(
        """from pathlib import Path
Path("render_ran.flag").write_text("ran", encoding="utf-8")
""",
        encoding="utf-8",
    )
    # Cria interpretadores executáveis em bash apontando para python real
    hermes_py_sh = tmp_path / "hermes_py.sh"
    hermes_py_sh.write_text(f"#!/bin/bash\nexec {json.dumps(_to_bash_path(Path(sys.executable)))} \"$@\"\n", encoding="utf-8")
    hermes_py_sh.chmod(0o755)
    proj_py_sh = tmp_path / "proj_py.sh"
    proj_py_sh.write_text(f"#!/bin/bash\nexec {json.dumps(_to_bash_path(Path(sys.executable)))} \"$@\"\n", encoding="utf-8")
    proj_py_sh.chmod(0o755)

    base_env = os.environ.copy()
    base_env["WORK_DIR"] = _to_bash_path(bm_root)
    base_env["LOG_DIR"] = _to_bash_path(bm_root / "logs")
    base_env["HERMES_PY"] = _to_bash_path(hermes_py_sh)
    base_env["PROJECT_PY"] = _to_bash_path(proj_py_sh)
    base_env["MOCKUP_LOCK"] = _to_bash_path(tmp_path / "mockup.lock")

    # 2a) Pausa .pause-youtube-video pula render sem afetar fila
    (bm_root / ".pause-youtube-video").write_text("canal em revisão", encoding="utf-8")
    r_pause = subprocess.run([bash, _to_bash_path(bm_root / "scripts" / "bm-hourly-pipeline.sh")], capture_output=True, text=True, env=base_env, timeout=20)
    assert r_pause.returncode == 0
    assert "produção de vídeo pausada" in r_pause.stderr
    assert not (bm_root / "render_ran.flag").exists()
    (bm_root / ".pause-youtube-video").unlink()

    # 2b) Tempo insuficiente (BUDGET_S=100 < MOCKUP_MIN_S=900) pula render
    env_low = {**base_env, "BUDGET_S": "100", "MOCKUP_MIN_S": "900"}
    r_low = subprocess.run([bash, _to_bash_path(bm_root / "scripts" / "bm-hourly-pipeline.sh")], capture_output=True, text=True, env=env_low, timeout=20)
    assert r_low.returncode == 0
    assert "pulando mockup nesta rodada" in r_low.stderr
    assert not (bm_root / "render_ran.flag").exists()

    # 2c) Timeout no process-queue (rc 124) -> registra budget_timeout e preserva QUEUE_RC=0
    env_to = {**base_env, "BUDGET_S": "2", "QUEUE_MIN_S": "1", "MOCKUP_MIN_S": "900", "SIM_TIMEOUT": "1"}
    r_to = subprocess.run([bash, _to_bash_path(bm_root / "scripts" / "bm-hourly-pipeline.sh")], capture_output=True, text=True, env=env_to, timeout=25)
    assert r_to.returncode == 0
    log_txt = (bm_root / "logs" / "bm-hourly.log").read_text(encoding="utf-8")
    assert "queue_status=budget_timeout" in log_txt


@pytest.mark.skipif(
    not shutil.which("flock"),
    reason="flock nativo do Linux indisponível no Windows/Git Bash; validar disputa de lock do render no Linux",
)
def test_task7_bm_hourly_render_single_flock_linux(tmp_path: Path):
    """Em Linux com flock real: duas execuções disputam o mesmo lock; uma renderiza e a outra pula."""
    bash = _bash_executable()
    assert bash
    bm_root = tmp_path / "bm_flock"
    (bm_root / "scripts").mkdir(parents=True)
    (bm_root / "logs").mkdir(parents=True)
    shutil.copy2(SCRIPTS / "bm-hourly-pipeline.sh", bm_root / "scripts" / "bm-hourly-pipeline.sh")
    (bm_root / "scripts" / "bm_monitor.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    (bm_root / "scripts" / "bm_pipeline.py").write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    (bm_root / "scripts" / "bm_mockup_video.py").write_text(
        """import time
from pathlib import Path
c = Path("render_count.txt")
n = int(c.read_text()) if c.exists() else 0
c.write_text(str(n + 1))
Path("render_started.flag").write_text("1")
time.sleep(1.5)
""",
        encoding="utf-8",
    )

    env = os.environ.copy()
    env["WORK_DIR"] = str(bm_root)
    env["LOG_DIR"] = str(bm_root / "logs")
    env["HERMES_PY"] = sys.executable
    env["PROJECT_PY"] = sys.executable
    env["MOCKUP_LOCK"] = str(tmp_path / "render.lock")
    env["BUDGET_S"] = "120"
    env["MOCKUP_MIN_S"] = "5"

    p1 = subprocess.Popen([bash, str(bm_root / "scripts" / "bm-hourly-pipeline.sh")], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    deadline = time.time() + 8.0
    while not (bm_root / "render_started.flag").exists() and time.time() < deadline:
        time.sleep(0.05)
    assert (bm_root / "render_started.flag").exists()

    p2 = subprocess.run([bash, str(bm_root / "scripts" / "bm-hourly-pipeline.sh")], env=env, capture_output=True, text=True, timeout=10)
    assert p2.returncode == 0
    assert "lock" in p2.stderr.lower() and "ocupado" in p2.stderr.lower()
    p1.communicate(timeout=10)
    assert (bm_root / "render_count.txt").read_text().strip() == "1"
