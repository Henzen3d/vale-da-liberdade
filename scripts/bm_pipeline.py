#!/usr/bin/env python3
"""
Orquestrador do Pipeline Brasil e Mundo.

Pipeline completo e independente do jornal diário.
Reutiliza componentes de baixo nível (TTS, upload, publicação)
sem herdar as regras editoriais do noticiário diário.

Uso:
    # Pipeline completo a partir de URL
    python scripts/bm_pipeline.py full --url "https://youtube.com/watch?v=XXXXX"

    # Processar tudo que está na fila
    python scripts/bm_pipeline.py process-queue

    # Etapas individuais
    python scripts/bm_pipeline.py transcript --url "URL"
    python scripts/bm_pipeline.py roteiro --video-id "abc123"
    python scripts/bm_pipeline.py audio --video-id "abc123"

Cron sugerido:
    */60 * * * *   python scripts/bm_monitor.py
    */60 * * * *   python scripts/bm_pipeline.py process-queue
    0 9 * * 1      python scripts/bm_persona_digest.py
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from dotenv import load_dotenv
load_dotenv(PROJECT_ROOT / ".env")
load_dotenv(Path.home() / ".hermes" / ".env", override=False)

from bm_queue_store import (
    CorruptStateError,
    atomic_write_text,
    claim_next_episode,
    file_lock,
    finalize_episode_claim,
    load_queue as _store_load_queue,
    load_seen as _store_load_seen,
    make_run_id,
    mark_seen_locked,
    queue_summary_counts,
    renew_episode_claim,
    reset_queue_items_locked,
    sanitize_and_recover_queue_items,
    save_queue as _store_save_queue,
    save_seen as _store_save_seen,
)

PIPELINE_DIR = PROJECT_ROOT / "pipelines" / "brasil_e_mundo"
RAW_DIR      = PROJECT_ROOT / "output" / "brasil_e_mundo" / "raw"
EPS_DIR      = PROJECT_ROOT / "output" / "brasil_e_mundo" / "episodes"
AUDIO_DIR    = PROJECT_ROOT / "output" / "brasil_e_mundo" / "audio"
FEED_PATH    = PROJECT_ROOT / "output" / "brasil_e_mundo" / "feed.xml"
META_DIR     = PROJECT_ROOT / "episodes"
PUBLIC_DIR   = PROJECT_ROOT / "public"
QUEUE_PATH   = PIPELINE_DIR / "queue.json"
SEEN_PATH    = PIPELINE_DIR / "seen_videos.json"

# Hermes python (servidor Linux) ou python local
HERMES_PY = Path("/home/osmar/.hermes/hermes-agent/venv/bin/python3")
PY = str(HERMES_PY) if HERMES_PY.exists() else sys.executable

ITUNES_NS = "http://www.itunes.com/dtds/podcast-1.0.dtd"
ATOM_NS = "http://www.w3.org/2005/Atom"
CONTENT_NS = "http://purl.org/rss/1.0/modules/content/"


class DuplicateEpisodeDiscard(Exception):
    """Sinaliza descarte explícito por duplicidade sem tratar como erro de execução."""

    def __init__(self, video_id: str, reason: str):
        self.video_id = video_id
        self.reason = reason
        super().__init__(f"Duplicata descartada ({video_id}): {reason}")


def _lock_dir() -> Path:
    return QUEUE_PATH.parent / "locks"


def _py(script: str) -> list[str]:
    """Retorna [python, script_path]."""
    return [PY, str(SCRIPT_DIR / script)]


def extract_video_id(url: str) -> str | None:
    patterns = [
        r"(?:youtube\.com/watch\?.*v=|youtu\.be/|youtube\.com/embed/)([a-zA-Z0-9_-]{11})",
        r"^([a-zA-Z0-9_-]{11})$",
    ]
    for pat in patterns:
        m = re.search(pat, url)
        if m:
            return m.group(1)
    return None


def load_queue() -> list[dict]:
    return _store_load_queue(QUEUE_PATH)


def save_queue(queue: list[dict]) -> None:
    _store_save_queue(QUEUE_PATH, queue)


def load_seen() -> dict:
    return _store_load_seen(SEEN_PATH)


def save_seen(seen: dict) -> None:
    _store_save_seen(SEEN_PATH, seen)


def mark_seen(video_id: str, metadata: dict | None = None) -> None:
    mark_seen_locked(SEEN_PATH, video_id, metadata)


def run_step_code(cmd: list[str], label: str, env: dict | None = None) -> int:
    """Roda um subprocesso e retorna o código de saída (returncode)."""
    env = {**os.environ, **(env or {})}
    print(f"\n  ▶ {label}")
    result = subprocess.run(cmd, env=env, cwd=str(PROJECT_ROOT), capture_output=True, text=True, encoding="utf-8")
    # Cron no_agent entrega stdout no Telegram. Filho em sucesso fica no log do wrapper.
    if result.returncode != 0:
        print(f"  ❌ FALHA ({label}): exit {result.returncode}")
        if result.stderr:
            print(result.stderr[-2000:])
        if result.stdout:
            print(result.stdout[-2000:])
    return result.returncode


def run_step(cmd: list[str], label: str, env: dict | None = None) -> bool:
    """Roda um subprocesso e retorna True se bem-sucedido."""
    return run_step_code(cmd, label, env) == 0


# ── Etapas do pipeline ──────────────────────────────────────────────────────

def step_transcript(url: str, video_id: str) -> int:
    """Fase 2: Extrair transcrição. Retorna returncode (0 = ok, 3 = sem legendas no YT, 1/2 = erro)."""
    raw_path = RAW_DIR / f"{video_id}.json"
    if raw_path.exists():
        raw = json.loads(raw_path.read_text(encoding="utf-8"))
        if raw.get("transcript") and len(raw["transcript"].split()) > 50:
            print(f"  ℹ️  Transcrição já existe ({raw.get('transcript_words', '?')} palavras)")
            return 0
    return run_step_code(
        _py("bm_transcript.py") + ["--url", url],
        "Extração de transcrição (yt-dlp)",
    )


def step_roteiro(video_id: str, force: bool = False) -> bool:
    """Fase 3: Condensar transcrição em roteiro."""
    json_path = EPS_DIR / f"especial-{video_id}.json"
    if json_path.exists() and not force:
        try:
            from bm_condensador import roteiro_has_corrupt_controls
            existing = json.loads(json_path.read_text(encoding="utf-8"))
            if not roteiro_has_corrupt_controls(existing):
                print(f"  ℹ️  Roteiro já existe: {json_path.name}")
                return True
            print(
                f"  ⚠️  {json_path.name} com acentos corrompidos "
                "(C0 no lugar de Á/ó). Regenerando."
            )
            force = True
        except Exception:
            print(f"  ⚠️  {json_path.name} ilegível. Regenerando.")
            force = True
    # Passar video_id como valor de variável de ambiente para evitar problemas
    # com IDs que começam com '-' (ex: -G7PwtSmQ7Q)
    env = os.environ.copy()
    env["BM_VIDEO_ID"] = video_id
    cmd = _py("bm_condensador.py") + ["--video-id-env"]
    if force:
        cmd.append("--force")
    return run_step(cmd, "Condensação LLM (Peter solo ~5 min)", env=env)


def step_preprocess_tts(video_id: str) -> bool:
    """Fase 4a: Pré-processamento TTS."""
    md_path  = EPS_DIR / f"especial-{video_id}.md"
    tts_path = EPS_DIR / f"especial-{video_id}-tts.txt"

    if not md_path.exists():
        print(f"  ❌ Roteiro MD não encontrado: {md_path}")
        return False

    from tts_preprocessor import preprocess_for_tts
    content = md_path.read_text(encoding="utf-8")
    tts_text = preprocess_for_tts(content)
    tts_path.write_text(tts_text, encoding="utf-8")
    print(f"  ✅ TTS preprocessado: {tts_path} ({len(tts_text.split())} palavras)")
    return True


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _audio_date_key(path: Path) -> tuple[str, float]:
    m = re.search(r"_(\d{4}-\d{2}-\d{2})\.mp3$", path.name)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (m.group(1) if m else "0000-00-00", mtime)


def probe_mp3_duration_s(path: Path) -> float | None:
    """Retorna duração do MP3 em segundos via ffprobe, ou None se inválido/indisponível."""
    try:
        proc = subprocess.run(
            [
                "ffprobe",
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-show_streams",
                "-of",
                "json",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        info = json.loads(proc.stdout)
        streams = info.get("streams") or []
        has_audio = any(s.get("codec_type") == "audio" for s in streams)
        dur = float((info.get("format") or {}).get("duration") or 0)
        if not has_audio or dur <= 0:
            return None
        return dur
    except FileNotFoundError:
        return None
    except Exception:
        return None


def is_valid_bm_mp3(path: Path) -> bool:
    """Valida se o arquivo MP3 existe, não é parcial e contém áudio decodificável."""
    if not path or path.name.endswith((".tmp", ".partial")):
        return False
    try:
        if not path.is_file():
            return False
        size = path.stat().st_size
    except OSError:
        return False

    if size < 2048:
        return False

    if shutil.which("ffprobe"):
        dur = probe_mp3_duration_s(path)
        return dur is not None and dur >= 0.2

    # Fallback caso ffprobe não esteja disponível no ambiente
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return False
    has_mp3_header = head.startswith(b"ID3") or (
        len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0
    )
    return size >= 100_000 or has_mp3_header


def resolve_bm_mp3(video_id: str) -> Path | None:
    """Retorna o MP3 válido mais recente de output/brasil_e_mundo/audio/{video_id}_*.mp3."""
    if not AUDIO_DIR.exists():
        return None
    files = sorted(
        AUDIO_DIR.glob(f"{video_id}_*.mp3"),
        key=_audio_date_key,
        reverse=True,
    )
    for p in files:
        if is_valid_bm_mp3(p):
            return p
    return None


def _r2_sidecar_path(video_id: str) -> Path:
    return META_DIR / f"especial-{video_id}-r2.json"


def _r2_sidecar_matches_mp3(video_id: str, mp3_path: Path) -> dict | None:
    """Valida se o sidecar R2 confirma upload correspondente exatamente a mp3_path."""
    sidecar = _r2_sidecar_path(video_id)
    if not sidecar.is_file():
        return None
    try:
        meta = json.loads(sidecar.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(meta, dict) or meta.get("r2_uploaded") is not True:
        return None
    expected_key = f"audio/especial-{video_id}.mp3"
    if meta.get("r2_key") and meta.get("r2_key") != expected_key:
        return None
    try:
        mp3_size = mp3_path.stat().st_size
    except OSError:
        return None
    if meta.get("bytes") is not None and int(meta["bytes"]) != mp3_size:
        return None
    if meta.get("source_sha256"):
        if meta["source_sha256"] != _file_sha256(mp3_path):
            return None
    url = meta.get("catalog_url") or meta.get("r2_url")
    if not url:
        return None
    return meta


def _ensure_public_mirror(video_id: str, mp3_path: Path) -> Path:
    """Garante espelho local atômico em public/audio/especial-{video_id}.mp3."""
    pub_audio = PUBLIC_DIR / "audio"
    pub_audio.mkdir(parents=True, exist_ok=True)
    dest = pub_audio / f"especial-{video_id}.mp3"
    try:
        if dest.is_file() and dest.stat().st_size == mp3_path.stat().st_size:
            return dest
    except OSError:
        pass
    tmp = pub_audio / f".especial-{video_id}.mp3.{os.getpid()}.tmp"
    try:
        if tmp.exists() or tmp.is_symlink():
            tmp.unlink()
        shutil.copy2(mp3_path, tmp)
        try:
            tmp.chmod(0o644)
        except OSError:
            pass
        os.replace(tmp, dest)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def step_audio(video_id: str) -> bool:
    """Fase 4b: Gerar áudio TTS single-speaker (Peter).

    BM 2026-09-09: Edge TTS (AntonioNeural) é o principal; Gemini 3.1
    (Charon) só entra se o Edge falhar numa metade. Diário não muda.
    """
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)

    existing_mp3 = resolve_bm_mp3(video_id)
    if existing_mp3 is not None:
        print(f"  ℹ️  MP3 válido já existe: {existing_mp3}")
        return True

    tts_path = EPS_DIR / f"especial-{video_id}-tts.txt"
    if not tts_path.exists():
        print(f"  ❌ TTS não encontrado: {tts_path}")
        return False

    today = datetime.now().strftime("%Y-%m-%d")
    wav_out = AUDIO_DIR / f"{video_id}_{today}-completo.wav"
    mp3_out = AUDIO_DIR / f"{video_id}_{today}.mp3"

    # Verifica se MP3 já existe
    if is_valid_bm_mp3(mp3_out):
        print(f"  ℹ️  MP3 já existe: {mp3_out}")
        return True

    tts_script = SCRIPT_DIR / "generate_gemini_tts_multi.py"

    # Edge principal (cadência); Gemini 3.1 só se o Edge falhar.
    ok = run_step(
        [PY, str(tts_script),
         "--episode", str(tts_path),
         "--out", str(wav_out),
         "--speakers", "Peter",
         "--single-speaker", "Peter",
         "--mode", "halves",
         "--prefer-edge",
         "--model", "gemini-3.1-flash-tts-preview",
         "--skip-preprocess"],
        "Geração TTS Edge (Peter/AntonioNeural) — BM; Gemini fallback",
    )

    # Verificar se MP3 foi gerado pelo pós-processamento do TTS
    if ok and is_valid_bm_mp3(mp3_out):
        size = mp3_out.stat().st_size
        print(f"  ✅ MP3 gerado: {mp3_out} ({size/1e6:.2f} MB)")
        if size < 200_000:
            print(f"  ⚠️  MP3 curto ({size} bytes) — validado via áudio")
        return True

    # Fallback: tentar gerar MP3 com ffmpeg a partir do WAV
    if wav_out.exists():
        print("  🔁 Convertendo WAV → MP3 via ffmpeg...")
        tmp_mp3 = AUDIO_DIR / f".{video_id}_{today}.mp3.{os.getpid()}.tmp.mp3"
        ok2 = run_step(
            ["ffmpeg", "-y", "-i", str(wav_out),
             "-codec:a", "libmp3lame", "-qscale:a", "2",
             "-af", "loudnorm=I=-16:LRA=11:TP=-1.5",
             str(tmp_mp3)],
            "Conversão WAV→MP3 (ffmpeg)",
        )
        if ok2 and is_valid_bm_mp3(tmp_mp3):
            os.replace(tmp_mp3, mp3_out)
            print(f"  ✅ MP3: {mp3_out}")
            return True
        tmp_mp3.unlink(missing_ok=True)

    print("  ❌ Falha na geração de áudio")
    return False


def step_upload_r2_especial(video_id: str, force: bool = False) -> bool:
    """Fase 4c: Upload do áudio especial para Cloudflare R2 + sidecar.

    Catálogo usa id especial-{video_id} e chave R2 audio/especial-{video_id}.mp3.
    """
    mp3 = resolve_bm_mp3(video_id)
    if not mp3:
        print(f"  ❌ Sem MP3 válido para upload R2 (video_id={video_id})")
        return False

    especial_id = f"especial-{video_id}"
    if not force:
        matched = _r2_sidecar_matches_mp3(video_id, mp3)
        if matched is not None:
            _ensure_public_mirror(video_id, mp3)
            print(
                f"  ℹ️  Upload R2 já confirmado para {especial_id} "
                f"({mp3.name}, {mp3.stat().st_size} bytes) — reaproveitando"
            )
            return True

    r2_script = SCRIPT_DIR / "upload_r2.py"
    if not r2_script.exists():
        print(f"  ❌ upload_r2.py não encontrado: {r2_script}")
        return False

    print(f"  ☁️  Upload R2 especial disparado: {especial_id} ← {mp3.name}")
    ok = run_step(
        [PY, str(r2_script), "--date", especial_id, "--file", str(mp3)],
        f"Upload R2 ({especial_id})",
    )
    if not ok:
        print(f"  ❌ Upload R2 falhou para {especial_id} — publish_site NÃO será executado")
        return False

    # Se houver sidecar gerado pelo uploader, validar que R2 foi confirmado para este MP3
    sidecar = _r2_sidecar_path(video_id)
    if sidecar.exists() and _r2_sidecar_matches_mp3(video_id, mp3) is None:
        print(
            f"  ❌ Sidecar R2 não confirmou upload para {especial_id} "
            f"(arquivo {mp3.name}) — publish_site NÃO será executado"
        )
        return False

    domain = (os.environ.get("R2_PUBLIC_DOMAIN") or "https://audio.mob.tec.br").rstrip("/")
    print(f"  ✅ R2 especial OK: {domain}/audio/{especial_id}.mp3")
    return True


def step_publish_site_catalog() -> bool:
    """Reconstroi catálogo/RSS do portal (public/data + feed)."""
    pub_script = SCRIPT_DIR / "publish_site.py"
    if not pub_script.exists():
        print(f"  ❌ publish_site.py não encontrado: {pub_script}")
        return False
    ok = run_step([PY, str(pub_script)], "Publish site catalog")
    if ok:
        print("  ✅ Catálogo/site atualizado (publish_site.py)")
    else:
        print("  ❌ publish_site.py falhou")
    return ok


def _resolve_bm_public_audio_url(video_id: str, mp3_path: Path, site_url: str) -> str:
    """Resolve a URL pública correspondente ao artefato publicado (R2 ou espelho local)."""
    base = site_url.strip().rstrip("/")
    sidecar = _r2_sidecar_matches_mp3(video_id, mp3_path)
    if sidecar is not None:
        raw_url = str(sidecar.get("catalog_url") or sidecar.get("r2_url") or "").strip()
        if raw_url:
            if raw_url.startswith("./"):
                return f"{base}/{raw_url.lstrip('./')}"
            if raw_url.startswith("/"):
                return f"{base}{raw_url}"
            return raw_url
    _ensure_public_mirror(video_id, mp3_path)
    return f"{base}/audio/especial-{video_id}.mp3"


def _register_feed_namespaces(raw_xml: str | None = None) -> list[tuple[str, str]]:
    """Registra namespaces padrão e preserva os declarados no XML existente."""
    seen_ns: list[tuple[str, str]] = []
    if raw_xml:
        for _event, ns in ET.iterparse(io.StringIO(raw_xml), events=("start-ns",)):
            prefix, uri = ns
            seen_ns.append((prefix, uri))
            if prefix:
                # Python 3.14+: register_namespace rejeita prefixos no formato
                # auto-gerado do ElementTree ("ns0", "ns1", ...) — "Prefix format
                # reserved for internal use". Esses prefixos seguem preservados na
                # declaração do root via _ensure_declared_namespaces; o registro
                # global é dispensável para eles.
                if re.match(r"ns\d+$", prefix):
                    continue
                ET.register_namespace(prefix, uri)
    ET.register_namespace("itunes", ITUNES_NS)
    ET.register_namespace("atom", ATOM_NS)
    ET.register_namespace("content", CONTENT_NS)
    return seen_ns


def _ensure_declared_namespaces(xml_text: str, declared: list[tuple[str, str]]) -> str:
    """Preserva declarações xmlns:* do root mesmo se nenhum filho usar o prefixo."""
    m = re.search(r"<rss\b([^>]*)>", xml_text)
    if not m:
        return xml_text
    attrs = m.group(1)
    additions = []
    for prefix, uri in declared:
        if not prefix:
            continue
        if f"xmlns:{prefix}=" not in attrs:
            additions.append(f' xmlns:{prefix}="{_xml_escape(uri)}"')
    if not additions:
        return xml_text
    new_open = f"<rss{attrs}{''.join(additions)}>"
    return xml_text[: m.start()] + new_open + xml_text[m.end() :]


def _build_initial_feed_tree(site_url: str) -> ET.Element:
    _register_feed_namespaces()
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    rss = ET.Element("rss", {"version": "2.0"})
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "Brasil e Mundo — Vale da Liberdade"
    ET.SubElement(channel, "link").text = f"{site_url}/brasil-e-mundo"
    ET.SubElement(channel, "description").text = (
        "Comentários do Peter Albuquerque sobre notícias do Brasil e do Mundo "
        "com viés libertário e anarcocapitalista."
    )
    ET.SubElement(channel, "language").text = "pt-BR"
    ET.SubElement(channel, "lastBuildDate").text = now
    ET.SubElement(
        channel,
        f"{{{ATOM_NS}}}link",
        {
            "href": f"{site_url}/feed-brasil-e-mundo.xml",
            "rel": "self",
            "type": "application/rss+xml",
        },
    )
    ET.SubElement(channel, f"{{{ITUNES_NS}}}author").text = "Peter Albuquerque"
    ET.SubElement(channel, f"{{{ITUNES_NS}}}category", {"text": "News"})
    ET.SubElement(channel, f"{{{ITUNES_NS}}}explicit").text = "false"
    return rss


def _build_rss_item_element(
    video_id: str,
    episode_data: dict,
    audio_url: str,
    mp3_size: int,
    duration_secs: int,
    pub_date: str,
) -> ET.Element:
    refs = episode_data.get("fonte_referencias") or []
    refs_text = ""
    if refs:
        refs_text = " Referências: " + " | ".join(
            f"{str(r.get('veiculo', '')).strip()}: {str(r.get('url', '')).strip()}".strip(" :")
            for r in refs
            if isinstance(r, dict) and r.get("url")
        )
    show_notes = (
        "Comentário do Peter sobre notícias do Brasil e do Mundo. "
        f"Fonte original: {episode_data.get('fonte_veiculo') or episode_data.get('fonte_canal', 'ANCAPSU')}. "
        f"Vídeo de referência: {episode_data.get('fonte_url', '')}."
        + refs_text
    )

    item = ET.Element("item")
    ET.SubElement(item, "title").text = str(
        episode_data.get("titulo") or "Episódio Brasil e Mundo"
    )
    ET.SubElement(item, "link").text = audio_url
    ET.SubElement(item, "description").text = show_notes
    ET.SubElement(item, "pubDate").text = pub_date
    guid_el = ET.SubElement(item, "guid", {"isPermaLink": "false"})
    guid_el.text = f"brasil-e-mundo-{video_id}"
    ET.SubElement(
        item,
        "enclosure",
        {
            "url": audio_url,
            "length": str(mp3_size),
            "type": "audio/mpeg",
        },
    )
    ET.SubElement(item, f"{{{ITUNES_NS}}}episodeType").text = "bonus"
    ET.SubElement(item, f"{{{ITUNES_NS}}}duration").text = str(duration_secs)
    for tag in episode_data.get("tags") or []:
        tag_str = str(tag).strip()
        if tag_str:
            ET.SubElement(item, "category").text = tag_str
    return item


def step_publish_feed(video_id: str) -> bool:
    """Fase 4c: Atualizar feed RSS do Brasil e Mundo de forma idempotente e atômica."""
    feed_path = FEED_PATH
    eps_json = EPS_DIR / f"especial-{video_id}.json"

    mp3_path = resolve_bm_mp3(video_id)
    if not mp3_path:
        print(
            f"  ❌ Áudio obrigatório ausente ou inválido para '{video_id}' em {AUDIO_DIR}. "
            "Gere ou valide o MP3 antes de atualizar o RSS."
        )
        return False

    if not eps_json.exists():
        print(f"  ❌ Roteiro JSON obrigatório ausente para RSS: {eps_json}")
        return False

    try:
        episode_data = json.loads(eps_json.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"  ❌ Roteiro JSON ilegível em {eps_json}: {exc}")
        return False

    mp3_size = mp3_path.stat().st_size
    probed_s = probe_mp3_duration_s(mp3_path)
    duration_secs = max(1, int(round(probed_s))) if probed_s is not None else 300

    site_url = os.environ.get("SITE_URL", "https://news.mob.tec.br").strip().rstrip("/")
    audio_url = _resolve_bm_public_audio_url(video_id, mp3_path, site_url)
    guid_value = f"brasil-e-mundo-{video_id}"

    with file_lock(feed_path):
        declared_ns: list[tuple[str, str]] = [( "itunes", ITUNES_NS), ("atom", ATOM_NS)]
        if feed_path.exists():
            raw_xml = feed_path.read_text(encoding="utf-8")
            try:
                declared_ns = _register_feed_namespaces(raw_xml)
                root = ET.fromstring(raw_xml)
            except ET.ParseError as exc:
                print(
                    f"  ❌ XML inválido em {feed_path}: {exc}. "
                    "Arquivo original preservado; corrija o XML antes de republicar."
                )
                return False
            if root.tag != "rss":
                print(
                    f"  ❌ Estrutura RSS inválida em {feed_path}: raiz '{root.tag}' (esperado 'rss'). "
                    "Arquivo preservado."
                )
                return False
            channel = root.find("channel")
            if channel is None:
                print(
                    f"  ❌ Estrutura RSS inválida em {feed_path}: elemento <channel> ausente. "
                    "Arquivo preservado."
                )
                return False
        else:
            root = _build_initial_feed_tree(site_url)
            channel = root.find("channel")
            assert channel is not None

        now_rfc = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
        pub_date = now_rfc

        children = list(channel)
        match_indices: list[int] = []
        for idx, child in enumerate(children):
            if child.tag != "item":
                continue
            g = child.find("guid")
            if g is not None and (g.text or "").strip() == guid_value:
                match_indices.append(idx)
                existing_pub = child.findtext("pubDate")
                if existing_pub and existing_pub.strip() and pub_date == now_rfc:
                    pub_date = existing_pub.strip()

        new_item = _build_rss_item_element(
            video_id=video_id,
            episode_data=episode_data,
            audio_url=audio_url,
            mp3_size=mp3_size,
            duration_secs=duration_secs,
            pub_date=pub_date,
        )

        if match_indices:
            first_idx = match_indices[0]
            for idx in reversed(match_indices):
                channel.remove(children[idx])
            channel.insert(first_idx, new_item)
        else:
            channel.append(new_item)

        last_build = channel.find("lastBuildDate")
        if last_build is None:
            last_build = ET.SubElement(channel, "lastBuildDate")
        last_build.text = now_rfc

        ET.indent(root, space="  ")
        xml_body = ET.tostring(root, encoding="unicode")
        xml_body = _ensure_declared_namespaces(xml_body, declared_ns)
        xml_out = '<?xml version="1.0" encoding="UTF-8"?>\n' + xml_body + "\n"

        # Verifica validade final do XML antes de substituir atomicamente
        ET.fromstring(xml_out)
        atomic_write_text(feed_path, xml_out, encoding="utf-8")

    print(
        f"  ✅ Feed RSS atualizado: {feed_path} "
        f"(guid={guid_value}, bytes={mp3_size}, dur={duration_secs}s)"
    )
    return True


def _xml_escape(text: str) -> str:
    return (
        str(text)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _build_initial_feed(first_item: str, site_url: str) -> str:
    now = datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"
     xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd"
     xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>Brasil e Mundo — Vale da Liberdade</title>
    <link>{_xml_escape(site_url)}/brasil-e-mundo</link>
    <description>Comentários do Peter Albuquerque sobre notícias do Brasil e do Mundo com viés libertário e anarcocapitalista.</description>
    <language>pt-BR</language>
    <lastBuildDate>{now}</lastBuildDate>
    <atom:link href="{_xml_escape(site_url)}/feed-brasil-e-mundo.xml" rel="self" type="application/rss+xml"/>
    <itunes:author>Peter Albuquerque</itunes:author>
    <itunes:category text="News"/>
    <itunes:explicit>false</itunes:explicit>
{first_item}
  </channel>
</rss>"""


def step_persona_watch(video_id: str) -> None:
    """Fase 5: Análise de estilo (não-bloqueante)."""
    try:
        run_step(
            _py("bm_persona_watch.py") + ["--video-id", video_id],
            "Análise de estilo (persona watch)",
        )
    except Exception as exc:
        print(f"  ⚠️  Persona watch falhou (não-bloqueante): {exc}")


def _verify_bm_published_outputs(video_id: str) -> tuple[bool, list[str]]:
    """Valida que as saídas obrigatórias do BM existem após publicação."""
    errors: list[str] = []
    mp3 = resolve_bm_mp3(video_id)
    if not mp3:
        errors.append(f"MP3 válido ausente para {video_id}")
        return False, errors

    guid = f"brasil-e-mundo-{video_id}"
    feed_path = FEED_PATH
    if not feed_path.is_file():
        errors.append(f"Feed BM ausente: {feed_path}")
    else:
        try:
            root = ET.fromstring(feed_path.read_text(encoding="utf-8"))
            guids = [
                (el.text or "").strip()
                for el in root.findall("./channel/item/guid")
            ]
            if guid not in guids:
                errors.append(f"GUID {guid} ausente em {feed_path}")
        except Exception as exc:
            errors.append(f"XML inválido em {feed_path}: {exc}")

    pub_feed = PUBLIC_DIR / "feed-brasil-e-mundo.xml"
    if not pub_feed.is_file():
        errors.append(f"Feed público BM ausente: {pub_feed}")
    else:
        try:
            pub_root = ET.fromstring(pub_feed.read_text(encoding="utf-8"))
            pub_guids = [
                (el.text or "").strip()
                for el in pub_root.findall("./channel/item/guid")
            ]
            if guid not in pub_guids:
                errors.append(f"GUID {guid} ausente em {pub_feed}")
        except Exception as exc:
            errors.append(f"XML inválido em {pub_feed}: {exc}")

    catalog_path = PUBLIC_DIR / "data" / "episodes.json"
    if not catalog_path.is_file():
        errors.append(f"Catálogo ausente: {catalog_path}")
    else:
        try:
            cat = json.loads(catalog_path.read_text(encoding="utf-8"))
            eps = cat.get("episodes") or []
            ep = next((e for e in eps if e.get("id") == f"especial-{video_id}"), None)
            if ep is None:
                errors.append(f"Episódio especial-{video_id} ausente em {catalog_path}")
            elif not ep.get("audio_url"):
                errors.append(f"audio_url ausente para especial-{video_id} em {catalog_path}")
        except Exception as exc:
            errors.append(f"JSON inválido em {catalog_path}: {exc}")

    return len(errors) == 0, errors


def _episode_state_path(video_id: str) -> Path:
    return EPS_DIR / f"especial-{video_id}.state.json"


def _record_episode_stage(video_id: str, stage: str, extra: dict[str, Any] | None = None) -> None:
    try:
        path = _episode_state_path(video_id)
        data: dict[str, Any] = {}
        if path.is_file():
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        if not isinstance(data, dict):
            data = {}
        data["video_id"] = video_id
        data["last_stage"] = stage
        data["updated_at"] = datetime.now(timezone.utc).isoformat()
        stages = data.setdefault("stages", {})
        stages[stage] = {
            "completed_at": datetime.now(timezone.utc).isoformat(),
            **(extra or {}),
        }
        atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
    except Exception as exc:
        print(f"  ⚠️  Falha ao gravar checkpoint local ({stage}): {exc}")


# ── Comandos CLI ─────────────────────────────────────────────────────────────

def cmd_full(
    url: str,
    skip_audio: bool = False,
    force: bool = False,
    stage_cb: Callable[[str, dict[str, Any] | None], None] | None = None,
) -> dict[str, Any]:
    """Pipeline completo: URL → transcrição → roteiro → TTS → R2 → RSS → catálogo → seen."""
    video_id = extract_video_id(url)
    if not video_id:
        print(f"❌ Não foi possível extrair video_id de: {url}")
        sys.exit(1)

    def _checkpoint(stage: str, extra: dict[str, Any] | None = None) -> None:
        _record_episode_stage(video_id, stage, extra)
        if stage_cb is not None:
            stage_cb(stage, extra)

    print(f"\n🚀 Pipeline Brasil e Mundo — {video_id}")
    print("=" * 55)

    # 1. Transcrição
    print("\n📥 Etapa 1/7 — Extração de transcrição")
    tr_rc = step_transcript(url, video_id)
    if tr_rc != 0:
        if tr_rc == 3:
            print("⏳ FALHA: Legendas do YouTube ainda não geradas para este vídeo. Abortando com exit 3 (aguardando retry).")
            sys.exit(3)
        if tr_rc == 4:
            print("❌ FALHA: YouTube anti-bot no yt-dlp (exit 4). Precisa de credentials/youtube_cookies.txt — NÃO é ausência de legenda.")
            sys.exit(4)
        print("❌ FALHA na extração. Abortando.")
        sys.exit(2)
    _checkpoint("transcript", None)

    # Checagem de duplicata pós-extração de título (evita queimar tokens LLM em vídeo duplicado)
    if not force:
        raw_json = RAW_DIR / f"{video_id}.json"
        if raw_json.exists():
            try:
                raw_data = json.loads(raw_json.read_text(encoding="utf-8"))
                v_title = raw_data.get("title", "")
                if v_title:
                    from bm_dedup import check_video_duplicate
                    seen_data = load_seen()
                    is_dup, reason = check_video_duplicate(
                        v_title,
                        seen_videos=seen_data,
                        current_video_id=video_id,
                    )
                    if is_dup:
                        print(f"⏭️  Duplicata detectada ({reason}) — descartando {video_id}. Use --force para reprocessar.")
                        raise DuplicateEpisodeDiscard(video_id, reason)
            except DuplicateEpisodeDiscard:
                raise
            except Exception as exc:
                print(f"  ⚠️  Falha ao checar dedup: {exc}")

    # 2. Roteiro LLM
    print("\n🧠 Etapa 2/7 — Condensação LLM")
    if not step_roteiro(video_id, force=force):
        print("❌ FALHA na condensação. Abortando.")
        sys.exit(2)
    _checkpoint("roteiro", None)

    # 3. Pré-processamento TTS
    print("\n📝 Etapa 3/7 — Pré-processamento TTS")
    if not step_preprocess_tts(video_id):
        print("❌ FALHA no pré-processamento. Abortando.")
        sys.exit(2)
    _checkpoint("tts_prep", None)

    # 4. Áudio
    if skip_audio:
        existing_mp3 = resolve_bm_mp3(video_id)
        if existing_mp3 is None:
            print(
                f"\n📝 Etapa 4/7 — Áudio IGNORADO (--skip-audio): apenas roteiro gerado para {video_id}. "
                "Publicação R2/RSS/catálogo e seen_videos NÃO executados."
            )
            return {"status": "script_only", "video_id": video_id, "mp3": None}
        print(f"\n🎙️  Etapa 4/7 — --skip-audio ativo, mas MP3 válido já existe ({existing_mp3.name}); seguindo publicação")
    else:
        print("\n🎙️  Etapa 4/7 — Geração de áudio (Peter solo)")
        if not step_audio(video_id):
            print("❌ FALHA na geração de áudio. Abortando.")
            sys.exit(2)

    mp3 = resolve_bm_mp3(video_id)
    if not mp3:
        print("❌ FALHA: MP3 válido não encontrado após etapa de áudio.")
        sys.exit(2)
    _checkpoint("audio", {"mp3": str(mp3), "bytes": mp3.stat().st_size})

    # 4.5. Imagem editorial (Cloudflare). Não bloqueia o áudio.
    print("\n🖼️  Etapa 4.5/7 — Imagem editorial Cloudflare")
    thumb = {"failed": True, "is_placeholder": True}
    date_str = None
    try:
        m = re.search(r"_(\d{4}-\d{2}-\d{2})\.mp3$", mp3.name)
        if m:
            date_str = m.group(1)
    except Exception:
        pass
    if not date_str:
        date_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    try:
        from thumbnail_generator import generate_thumbnail_safe
        eps_json_pre = EPS_DIR / f"especial-{video_id}.json"
        h, s = video_id, video_id
        if eps_json_pre.exists():
            try:
                _d = json.loads(eps_json_pre.read_text(encoding="utf-8"))
                h = _d.get("titulo") or _d.get("title") or h
                s = _d.get("resumo") or _d.get("summary") or h
            except Exception:
                pass
        thumb = generate_thumbnail_safe(
            date=date_str,
            episode_id=f"bm_{video_id}",
            headline=str(h),
            summary=str(s)[:600],
        )
        if thumb.get("path"):
            print(
                f"  ✅ editorial: {thumb.get('path')} "
                f"(model={thumb.get('image_model_used')} placeholder={thumb.get('is_placeholder')})"
            )
        else:
            print(f"  ⚠️  editorial sem path (não bloqueia o áudio): {thumb.get('error', thumb)}")
    except Exception as e:
        print(f"⚠️  editorial falhou (não bloqueia o áudio): {e}")
        thumb = {"failed": True, "is_placeholder": True}

    # 4.6. Thumbnail YouTube (mockup). Não bloqueia áudio/publicação.
    print("\n🖼️  Etapa 4.6/7 — Thumbnail YouTube (mockup)")
    try:
        if thumb.get("is_placeholder") or thumb.get("failed") or not thumb.get("path"):
            print(
                "  ⚠️  editorial IA fraca/ausente — mockup tenta og:image da matéria "
                "e só falha se as duas faltarem"
            )
        project_py = PROJECT_ROOT / ".venv" / "bin" / "python3"
        yt_py = str(project_py) if project_py.is_file() else PY
        cmd = [yt_py, str(SCRIPT_DIR / "youtube_thumbnail.py"), "--video-id", video_id]
        if date_str:
            cmd += ["--date", str(date_str)]
        print(f"  ▶ youtube_thumbnail.py via {yt_py}")
        result = subprocess.run(
            cmd,
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=180,
        )
        if result.stdout:
            print(result.stdout[-2000:])
        if result.returncode != 0:
            err = (result.stderr or result.stdout or "")[-1500:]
            print(f"  ❌ thumbnail YouTube falhou (exit {result.returncode}): {err}")
        else:
            print("  ✅ youtube_thumbnail gerada")
    except subprocess.TimeoutExpired:
        print("  ❌ thumbnail YouTube: timeout 180s (Playwright) — áudio segue")
    except Exception as e:
        print(f"  ❌ thumbnail YouTube falhou: {e}")

    # 5. Persona watch (opcional, não-bloqueante)
    print("\n🧬 Etapa 5/7 — Análise de estilo (persona watch)")
    step_persona_watch(video_id)

    # 6. Publicação obrigatória: Upload R2 -> RSS BM -> Catálogo do site -> Verificação
    print("\n☁️  Etapa 6/7 — Upload R2 especial + RSS BM + publish_site")
    if not step_upload_r2_especial(video_id, force=force):
        print(f"❌ FALHA na etapa obrigatória de upload R2 para {video_id}. Abortando.")
        sys.exit(2)
    _checkpoint("upload_r2", {"r2_key": f"audio/especial-{video_id}.mp3"})

    if not step_publish_feed(video_id):
        print(f"❌ FALHA na etapa obrigatória de RSS BM para {video_id}. Abortando.")
        sys.exit(2)
    _checkpoint("feed", {"guid": f"brasil-e-mundo-{video_id}"})

    if not step_publish_site_catalog():
        print(f"❌ FALHA na etapa obrigatória de catálogo/site (publish_site.py) para {video_id}. Abortando.")
        sys.exit(2)
    _checkpoint("publish_site", None)

    outputs_ok, output_errors = _verify_bm_published_outputs(video_id)
    if not outputs_ok:
        print("❌ FALHA na verificação das saídas obrigatórias de publicação:")
        for err in output_errors:
            print(f"   - {err}")
        sys.exit(2)

    # 7. Registrar seen_videos SOMENTE após todas as saídas obrigatórias existirem
    eps_json = EPS_DIR / f"especial-{video_id}.json"
    meta = {}
    if eps_json.exists():
        data = json.loads(eps_json.read_text(encoding="utf-8"))
        meta = {"titulo": data.get("titulo", ""), "tags": data.get("tags", [])}
    mark_seen(video_id, {"status": "published", **meta})
    _checkpoint("seen", None)

    print(f"\n✅ Pipeline concluído: {video_id}")
    print(f"   Roteiro: {EPS_DIR / f'especial-{video_id}.md'}")
    print(f"   Áudio:   {AUDIO_DIR}")
    print(f"   Feed:    {FEED_PATH}")
    print(f"   MP3:     {mp3}")
    print(f"   R2 id:   especial-{video_id}")
    return {"status": "published", "video_id": video_id, "mp3": str(mp3)}


def is_interview_title(title: str) -> bool:
    """Heurística para identificar entrevistas do ANCAPSU que não devem ser processadas no pipeline de notícias."""
    low = title.lower()
    if re.search(r"\bpeter\s+entrevista\b", low):
        return True
    if re.search(r"\bentrevista\s*:", low):
        return True
    if re.search(r"\bentrevista\s+com\b", low):
        return True
    return False


def sanitize_and_recover_queue(
    queue: list[dict],
    save: bool = False,
    now: datetime | None = None,
) -> list[dict]:
    """Recupera itens presos em 'error' ou 'processing' abandonado e descarta entrevistas legadas."""
    cleaned, modified, recovered_ids = sanitize_and_recover_queue_items(
        queue,
        lock_dir=_lock_dir(),
        now=now,
        is_interview_fn=is_interview_title,
    )
    if recovered_ids:
        print(f"🔄 Recuperado(s) de 'processing' abandonado: {', '.join(recovered_ids)}")
    if modified and save:
        save_queue(cleaned)
    return cleaned


class _LeaseHeartbeat:
    """Renova periodicamente o lease da reserva em queue.json durante execuções longas."""

    def __init__(
        self,
        queue_path: Path,
        video_id: str,
        run_id: str,
        lease_seconds: int,
        interval_s: float = 30.0,
    ):
        self.queue_path = queue_path
        self.video_id = video_id
        self.run_id = run_id
        self.lease_seconds = lease_seconds
        self.interval_s = max(0.2, interval_s)
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self.lost_ownership = False

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run,
            name=f"bm-lease-{self.video_id}",
            daemon=True,
        )
        self._thread.start()

    def _run(self) -> None:
        while not self._stop_event.wait(self.interval_s):
            try:
                ok = renew_episode_claim(
                    self.queue_path,
                    self.video_id,
                    self.run_id,
                    lease_seconds=self.lease_seconds,
                )
                if not ok:
                    self.lost_ownership = True
                    return
            except Exception:
                pass

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)


def cmd_process_queue(
    skip_audio: bool = False,
    force_all: bool = False,
    max_items: int | None = None,
    lease_seconds: int = 3600,
) -> None:
    """Processa vídeos pendentes na fila com reserva atômica, recuperação e backoff."""
    lock_dir = _lock_dir()
    attempted_ids: set[str] = set()
    slots_used = 0
    done_count = 0
    dup_count = 0
    script_only_count = 0
    retry_count = 0
    failed_count = 0
    announced_header = False

    while True:
        if max_items and max_items > 0 and slots_used >= max_items:
            break

        run_id = make_run_id()
        item, claim_lock, stats = claim_next_episode(
            QUEUE_PATH,
            lock_dir,
            run_id=run_id,
            lease_seconds=lease_seconds,
            force_all=force_all,
            skip_video_ids=attempted_ids,
            is_interview_fn=is_interview_title,
        )

        if not announced_header:
            announced_header = True
            for vid in stats.get("recovered_ids") or []:
                print(f"🔄 Recuperado de 'processing' abandonado: {vid}")
            for w_item, retry_dt in stats.get("waiting") or []:
                t_str = retry_dt.strftime("%H:%M:%S UTC")
                print(
                    f"⏳ Aguardando retry: {w_item.get('title', w_item['video_id'])[:50]}... "
                    f"(até {t_str}, tentativa {w_item.get('attempts', 0)}/{w_item.get('max_attempts', 4)})"
                )
            if stats.get("active_processing"):
                print(f"🔒 {stats['active_processing']} episódio(s) em processamento ativo por outro consumidor")

        if item is None:
            if slots_used == 0 and dup_count == 0:
                if stats.get("waiting"):
                    print(
                        f"ℹ️  Nenhum vídeo pronto para processamento imediato "
                        f"({len(stats['waiting'])} aguardando retry de legenda/processamento)."
                    )
                elif stats.get("active_processing"):
                    print("ℹ️  Nenhum vídeo livre na fila (em processamento ativo).")
                else:
                    print("ℹ️  Nenhum vídeo pendente na fila")
            break

        video_id = item["video_id"]
        url = item["url"]
        title = item.get("title", video_id)
        item_force = bool(item.get("force"))
        attempted_ids.add(video_id)

        hb = _LeaseHeartbeat(
            QUEUE_PATH,
            video_id,
            run_id,
            lease_seconds=lease_seconds,
            interval_s=min(30.0, max(0.5, lease_seconds / 6.0)),
        )
        hb.start()

        def _stage_cb(stage: str, extra: dict[str, Any] | None = None) -> None:
            ok = renew_episode_claim(
                QUEUE_PATH,
                video_id,
                run_id,
                lease_seconds=lease_seconds,
                stage=stage,
                stage_data=extra,
            )
            if not ok:
                raise RuntimeError(f"Reserva perdida para {video_id} (run_id={run_id})")

        print(f"\n{'='*55}")
        print(f"🎬 Processando: {title[:60]} (run={run_id})")

        outcome = "retry"
        exit_code = 0
        error_message: str | None = None
        discard_reason: str | None = None
        try:
            res = cmd_full(
                url,
                skip_audio=skip_audio,
                force=item_force,
                stage_cb=_stage_cb,
            )
            if res.get("status") == "script_only":
                outcome = "script_only"
            else:
                outcome = "done"
        except DuplicateEpisodeDiscard as dup_exc:
            outcome = "duplicate"
            discard_reason = dup_exc.reason
            mark_seen(
                video_id,
                {
                    "status": "duplicate",
                    "discard_reason": dup_exc.reason,
                    "titulo": title,
                },
            )
            print(f"  ⏭️  Duplicata descartada sem consumir tentativas: {video_id} ({dup_exc.reason})")
        except SystemExit as e:
            exit_code = e.code if isinstance(e.code, int) else 1
            error_message = f"Falha no pipeline (exit {exit_code})"
            print(f"  ❌ Falha ao processar {video_id} (exit code {exit_code})")
        except Exception as exc:
            exit_code = 1
            error_message = f"Exceção no pipeline: {exc}"
            print(f"  ❌ Exceção ao processar {video_id}: {exc}")
        finally:
            hb.stop()
            try:
                fin = finalize_episode_claim(
                    QUEUE_PATH,
                    video_id,
                    run_id,
                    outcome=outcome,
                    exit_code=exit_code,
                    error_message=error_message,
                    discard_reason=discard_reason,
                    remove_finalized=True,
                )
            finally:
                if claim_lock is not None:
                    claim_lock.release()

        if not fin.get("owned"):
            print(f"  ⚠️  Reserva de {video_id} não pertence mais a run={run_id} ({fin.get('reason')}); estado preservado")
            slots_used += 1
            continue

        if outcome == "done":
            done_count += 1
            slots_used += 1
            print(f"  ✅ Concluído com sucesso: {video_id}")
        elif outcome == "script_only":
            script_only_count += 1
            slots_used += 1
            print(f"  📝 Roteiro concluído (--skip-audio): {video_id} (não publicado nem marcado em seen)")
        elif outcome == "duplicate":
            dup_count += 1
        elif fin.get("outcome") == "retry":
            retry_count += 1
            slots_used += 1
            retry_time = fin["retry_after"]
            print(
                f"  ⏳ {fin['err_label']}. Reagendado para {retry_time.strftime('%H:%M:%S UTC')} "
                f"(tentativa {fin['attempts']}/{fin['max_attempts']})"
            )
        else:
            failed_count += 1
            slots_used += 1
            print(
                f"  ❌ Limite de tentativas excedido ({fin['attempts']}/{fin['max_attempts']}). "
                f"Vídeo marcado como 'failed'. Erro: {fin['err_label']}"
            )

    counts = queue_summary_counts(QUEUE_PATH, lock_dir=lock_dir)
    if slots_used > 0 or dup_count > 0:
        print(f"\n✅ {done_count}/{slots_used} vídeo(s) processado(s) com sucesso nesta rodada")
        print(
            "📊 Resumo da rodada: "
            f"publicados={done_count}, duplicatas={dup_count}, roteiro_apenas={script_only_count}, "
            f"retries={retry_count}, esgotados={failed_count}, "
            f"restantes_pendentes={counts['pending']}, ativos={counts['processing']}, falhos_total={counts['failed']}"
        )


def cmd_retry_queue(video_id: str | None = None, retry_all: bool = False) -> None:
    """Reabilita itens da fila para 'pending', respeitando reservas ativas em andamento."""
    reset_items, skipped_active = reset_queue_items_locked(
        QUEUE_PATH,
        _lock_dir(),
        video_id=video_id,
        retry_all=retry_all,
    )
    for vid in skipped_active:
        print(f"  🔒 Ignorando {vid}: em processamento ativo por outro consumidor")
    for q in reset_items:
        print(f"  🔄 Resetado para pending: {q.get('video_id')} — {q.get('title', '')[:50]}")
    print(f"✅ {len(reset_items)} vídeo(s) reabilitado(s) na fila para processamento.")


def find_incomplete_seen_episodes(video_id: str | None = None) -> list[dict[str, Any]]:
    """Lista episódios em seen_videos.json que possuem MP3 válido mas publicação incompleta."""
    seen = load_seen()
    videos = seen.get("videos") or {}
    incomplete: list[dict[str, Any]] = []

    catalog_ids_with_audio: set[str] = set()
    catalog_path = PUBLIC_DIR / "data" / "episodes.json"
    if catalog_path.is_file():
        try:
            cat = json.loads(catalog_path.read_text(encoding="utf-8"))
            for ep in cat.get("episodes") or []:
                if ep.get("id") and ep.get("audio_url"):
                    catalog_ids_with_audio.add(str(ep["id"]))
        except Exception:
            pass

    feed_guids: set[str] = set()
    if FEED_PATH.is_file():
        try:
            root = ET.fromstring(FEED_PATH.read_text(encoding="utf-8"))
            for el in root.findall("./channel/item/guid"):
                if el.text:
                    feed_guids.add(el.text.strip())
        except Exception:
            pass

    pub_feed_guids: set[str] = set()
    pub_feed = PUBLIC_DIR / "feed-brasil-e-mundo.xml"
    if pub_feed.is_file():
        try:
            root = ET.fromstring(pub_feed.read_text(encoding="utf-8"))
            for el in root.findall("./channel/item/guid"):
                if el.text:
                    pub_feed_guids.add(el.text.strip())
        except Exception:
            pass

    for vid, meta in videos.items():
        if video_id and vid != video_id:
            continue
        if isinstance(meta, dict) and meta.get("status") == "duplicate":
            continue
        mp3 = resolve_bm_mp3(vid)
        if mp3 is None:
            continue

        missing: list[str] = []
        if _r2_sidecar_matches_mp3(vid, mp3) is None:
            missing.append("upload_r2")
        if f"brasil-e-mundo-{vid}" not in feed_guids:
            missing.append("feed")
        if f"brasil-e-mundo-{vid}" not in pub_feed_guids:
            missing.append("public_feed")
        if f"especial-{vid}" not in catalog_ids_with_audio:
            missing.append("catalog")

        if missing:
            incomplete.append(
                {
                    "video_id": vid,
                    "mp3": str(mp3),
                    "has_script": (EPS_DIR / f"especial-{vid}.json").is_file(),
                    "missing": missing,
                }
            )

    return incomplete


def cmd_reconcile(dry_run: bool = False, video_id: str | None = None) -> list[dict[str, Any]]:
    """Lista e opcionalmente reconcilia episódios vistos com publicação incompleta."""
    items = find_incomplete_seen_episodes(video_id=video_id)
    if not items:
        print("✅ Nenhum episódio visto com MP3 válido e publicação incompleta encontrado.")
        return []

    print(f"📋 {len(items)} episódio(s) visto(s) com publicação incompleta:")
    for entry in items:
        print(f"  - {entry['video_id']} | faltando={','.join(entry['missing'])} | mp3={Path(entry['mp3']).name}")

    if dry_run:
        return items

    need_catalog = False
    for entry in items:
        vid = entry["video_id"]
        missing = set(entry["missing"])
        if "upload_r2" in missing:
            if not step_upload_r2_especial(vid):
                print(f"  ❌ Reconciliação falhou no upload R2 de {vid}")
                sys.exit(2)
            need_catalog = True
        if "feed" in missing or "upload_r2" in missing:
            if not step_publish_feed(vid):
                print(f"  ❌ Reconciliação falhou no feed RSS de {vid}")
                sys.exit(2)
            need_catalog = True
        if "public_feed" in missing or "catalog" in missing:
            need_catalog = True

    if need_catalog:
        if not step_publish_site_catalog():
            print("  ❌ Reconciliação falhou ao atualizar publish_site.py")
            sys.exit(2)

    for entry in items:
        ok, errs = _verify_bm_published_outputs(entry["video_id"])
        if not ok:
            print(f"  ❌ Reconciliação incompleta para {entry['video_id']}: {'; '.join(errs)}")
            sys.exit(2)

    print(f"✅ {len(items)} episódio(s) reconciliado(s) com sucesso.")
    return items


def main():
    # Diagnóstico: logar argv recebido para depuração de falhas argparse (2026-09-08)
    print(f"[bm_pipeline] argv={sys.argv}", file=sys.stderr, flush=True)

    parser = argparse.ArgumentParser(
        description="Pipeline Brasil e Mundo — Orquestrador",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Comandos:
  full            Pipeline completo a partir de URL
  process-queue   Processa vídeos pendentes na fila (respeita backoff/retry)
  retry-queue     Reabilita itens da fila (reseta status de erro e backoff)
  reconcile       Lista e reconcilia episódios vistos com publicação incompleta
  transcript      Apenas extrai a transcrição
  roteiro         Apenas gera o roteiro (precisa de transcrição)
  audio           Apenas gera o áudio (precisa de roteiro)
  assets          Coleta imagens por quadro (bm_assets_collector)
  review          Gate de qualidade dos assets (bm_assets_review)
  composicao      Gera HTML HyperFrames (destaques, sem karaoke)
        """,
    )
    parser.add_argument(
        "command",
        choices=[
            "full",
            "process-queue",
            "retry-queue",
            "reconcile",
            "transcript",
            "roteiro",
            "audio",
            "assets",
            "review",
            "composicao",
        ],
    )
    parser.add_argument("--url", "--youtube-url", dest="url", help="URL do vídeo do YouTube (para: full, transcript)")
    parser.add_argument("--video-id", help="ID do vídeo")
    parser.add_argument("--skip-audio", action="store_true", help="Pular geração de áudio")
    parser.add_argument("--force", action="store_true", help="Forçar regeneração de arquivos existentes")
    parser.add_argument("--force-all", action="store_true", help="process-queue: processa vídeos ignorando tempo de retry")
    parser.add_argument("--max", type=int, default=None, help="process-queue: limite máximo de vídeos a processar nesta rodada")
    parser.add_argument("--retry-all", action="store_true", help="retry-queue: reseta todos os vídeos da fila")
    parser.add_argument("--dry-run", action="store_true", help="reconcile: apenas lista IDs incompletos sem publicar")
    parser.add_argument("--generate", action="store_true", help="assets: permite DashScope")
    parser.add_argument("--json", action="store_true", help="review: saída JSON")
    parser.add_argument("--approve", action="store_true", help="review: aprovar")
    parser.add_argument("--force-approve", action="store_true", help="review: aprovar com ressalvas")
    parser.add_argument("--project-dir", default=None, help="composicao: diretório do projeto HyperFrames")
    args = parser.parse_args()

    try:
        if args.command == "full":
            if not args.url:
                print("❌ --url é obrigatório para o comando 'full'")
                sys.exit(1)
            try:
                cmd_full(args.url, skip_audio=args.skip_audio, force=args.force)
            except DuplicateEpisodeDiscard as exc:
                print(f"⏭️  {exc}. Encerrando sem erro (use --force para reprocessar).")
                sys.exit(0)

        elif args.command == "process-queue":
            cmd_process_queue(skip_audio=args.skip_audio, force_all=args.force_all, max_items=args.max)

        elif args.command == "retry-queue":
            cmd_retry_queue(video_id=args.video_id, retry_all=args.retry_all)

        elif args.command == "reconcile":
            cmd_reconcile(dry_run=args.dry_run, video_id=args.video_id)

        elif args.command == "transcript":
            if not args.url:
                print("❌ --url é obrigatório para 'transcript'")
                sys.exit(1)
            video_id = extract_video_id(args.url)
            rc = step_transcript(args.url, video_id)
            if rc != 0:
                sys.exit(rc)

        elif args.command == "roteiro":
            if not args.video_id:
                print("❌ --video-id é obrigatório para 'roteiro'")
                sys.exit(1)
            if not step_roteiro(args.video_id, force=args.force):
                sys.exit(2)

        elif args.command == "audio":
            if not args.video_id:
                print("❌ --video-id é obrigatório para 'audio'")
                sys.exit(1)
            if not step_preprocess_tts(args.video_id):
                sys.exit(2)
            if not step_audio(args.video_id):
                sys.exit(2)
            # Após gerar o MP3 do especial: upload R2 + RSS BM + catálogo
            print("\n☁️  Upload R2 especial + RSS BM + publish_site (pós-áudio)")
            if not step_upload_r2_especial(args.video_id, force=args.force):
                print("  ❌ Upload R2 falhou — publish_site NÃO executado")
                sys.exit(3)
            if not step_publish_feed(args.video_id):
                print("  ❌ Feed RSS BM falhou — publish_site NÃO executado")
                sys.exit(3)
            if not step_publish_site_catalog():
                print("  ❌ publish_site.py falhou")
                sys.exit(3)

        elif args.command == "assets":
            if not args.video_id:
                print("❌ --video-id é obrigatório para 'assets'")
                sys.exit(1)
            cmd = _py("bm_assets_collector.py") + ["--video-id", args.video_id]
            if args.force:
                cmd.append("--force")
            if args.generate:
                cmd.append("--generate")
            if not run_step(cmd, "Coleta de assets por quadro"):
                sys.exit(2)

        elif args.command == "review":
            if not args.video_id:
                print("❌ --video-id é obrigatório para 'review'")
                sys.exit(1)
            cmd = _py("bm_assets_review.py") + ["--video-id", args.video_id]
            if args.json:
                cmd.append("--json")
            if args.approve:
                cmd.append("--approve")
            if args.force_approve:
                cmd.append("--force-approve")
            if not run_step(cmd, "Review de assets"):
                sys.exit(2)

        elif args.command == "composicao":
            if not args.video_id:
                print("❌ --video-id é obrigatório para 'composicao'")
                sys.exit(1)
            gen = PROJECT_ROOT / "references" / "youtube" / "prototype" / "bancada-render" / "build_episode_composition.py"
            cmd = [PY, str(gen), "--video-id", args.video_id, "--legenda-mode", "destaques"]
            if args.project_dir:
                cmd += ["--project-dir", args.project_dir]
            if not run_step(cmd, "Composição HyperFrames"):
                sys.exit(2)
    except CorruptStateError as exc:
        print(f"❌ Erro recuperável de estado corrompido: {exc}")
        sys.exit(2)


if __name__ == "__main__":
    main()
