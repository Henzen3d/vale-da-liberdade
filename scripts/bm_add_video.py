#!/usr/bin/env python3
"""
Entrada manual de vídeo — Pipeline Brasil e Mundo.

Empilha qualquer URL de vídeo do YouTube na mesma fila usada
pelo bm_monitor.py. Aceita vídeos de qualquer canal.

Uso:
    python scripts/bm_add_video.py --url "https://youtube.com/watch?v=XXXXX"
    python scripts/bm_add_video.py --url "https://youtu.be/XXXXX"
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from bm_queue_store import (
    CorruptStateError,
    enqueue_videos_locked,
    load_queue as _store_load_queue,
    load_seen as _store_load_seen,
    save_queue as _store_save_queue,
)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")

PIPELINE_DIR = PROJECT_ROOT / "pipelines" / "brasil_e_mundo"
QUEUE_PATH = PIPELINE_DIR / "queue.json"
SEEN_PATH = PIPELINE_DIR / "seen_videos.json"


def extract_video_id(url: str) -> str | None:
    """Extrai video_id de vários formatos de URL do YouTube."""
    patterns = [
        r"(?:youtube\.com/watch\?.*v=|youtu\.be/|youtube\.com/embed/|youtube\.com/v/)"
        r"([a-zA-Z0-9_-]{11})",
        r"^([a-zA-Z0-9_-]{11})$",  # ID puro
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


def _check_title_dup(title: str, seen: dict, queue: list[dict], video_id: str) -> tuple[bool, str]:
    if not title:
        return False, ""
    try:
        from bm_dedup import check_video_duplicate
        return check_video_duplicate(
            title,
            seen_videos=seen,
            queue=queue,
            current_video_id=video_id,
        )
    except Exception:
        return False, ""


def main():
    parser = argparse.ArgumentParser(
        description="Adicionar vídeo manualmente à fila Brasil e Mundo"
    )
    parser.add_argument("--url", required=True, help="URL do vídeo do YouTube")
    parser.add_argument("--title", default="", help="Título (opcional, preenchido depois)")
    parser.add_argument(
        "--force",
        action="store_true",
        help="Força adição mesmo se já processado",
    )
    args = parser.parse_args()

    video_id = extract_video_id(args.url)
    if not video_id:
        print(f"❌ Não foi possível extrair video_id de: {args.url}")
        sys.exit(1)

    canonical_url = f"https://www.youtube.com/watch?v={video_id}"

    try:
        if not args.force:
            seen = load_seen()
            queue = load_queue()
            if video_id in seen.get("videos", {}):
                print(f"⚠️  Vídeo {video_id} já foi processado. Use --force para reprocessar.")
                sys.exit(0)
            if any(item["video_id"] == video_id for item in queue):
                print(f"⚠️  Vídeo {video_id} já está na fila.")
                sys.exit(0)
            if args.title:
                is_dup, reason = _check_title_dup(args.title, seen, queue, video_id)
                if is_dup:
                    print(f"⚠️  Vídeo com título duplicado ({reason}). Use --force para reprocessar.")
                    sys.exit(0)

        added = enqueue_videos_locked(
            QUEUE_PATH,
            SEEN_PATH,
            [
                {
                    "video_id": video_id,
                    "url": canonical_url,
                    "title": args.title or f"(manual) {video_id}",
                    "channel": "(manual)",
                    "published": "",
                }
            ],
            source="manual",
            ignore_seen=args.force,
            force=args.force,
            check_dedup_fn=_check_title_dup if args.title else None,
        )
        if not added:
            print(f"⚠️  Vídeo {video_id} já está na fila ou foi processado.")
            sys.exit(0)
        queue_now = load_queue()
    except CorruptStateError as exc:
        print(f"❌ Erro ao acessar estado da fila: {exc}")
        sys.exit(2)

    print(f"✅ Vídeo {video_id} adicionado à fila")
    print(f"   URL: {canonical_url}")
    print(f"   Fila: {QUEUE_PATH} ({len(queue_now)} item(s))")
    print(f"\n   Para processar: python scripts/bm_pipeline.py process-queue")


if __name__ == "__main__":
    main()
