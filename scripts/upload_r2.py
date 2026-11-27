#!/usr/bin/env python3
"""
Upload de áudios para Cloudflare R2 + espelho local em public/audio/.

- Sobe o MP3 no bucket (API S3 / boto3)
- Garante cópia/hardlink em public/audio/{date}.mp3 (nginx + player)
- Lifecycle 90 dias é best-effort (Access Denied não aborta o upload)
- Retorna URL pública: R2 custom domain se configurado e ≠ SITE_URL;
  senão ./audio/{date}.mp3 (servido pelo site)

Uso:
  python3 scripts/upload_r2.py --date 2026-07-28 --file audio/2026-07-28.mp3
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
env_path = PROJECT_ROOT / ".env"
load_dotenv(dotenv_path=env_path)

R2_ACCOUNT_ID = os.getenv("R2_ACCOUNT_ID")
R2_ACCESS_KEY_ID = os.getenv("R2_ACCESS_KEY_ID")
R2_SECRET_ACCESS_KEY = os.getenv("R2_SECRET_ACCESS_KEY")
R2_BUCKET_NAME = os.getenv("R2_BUCKET_NAME", "web-jornal-liberdade")
R2_PUBLIC_DOMAIN = (os.getenv("R2_PUBLIC_DOMAIN") or "").rstrip("/")
SITE_URL = (os.getenv("SITE_URL") or "https://news.mob.tec.br").rstrip("/")

PUBLIC_AUDIO = PROJECT_ROOT / "public" / "audio"
META_DIR = PROJECT_ROOT / "episodes"


def get_r2_client():
    try:
        import boto3
        from botocore.config import Config
    except ImportError:
        print("[ERRO] Biblioteca 'boto3' não encontrada. Instale com: pip install boto3")
        return None

    if not R2_ACCOUNT_ID or not R2_ACCESS_KEY_ID or not R2_SECRET_ACCESS_KEY:
        print(
            "[AVISO] Credenciais R2 ausentes "
            "(R2_ACCOUNT_ID, R2_ACCESS_KEY_ID, R2_SECRET_ACCESS_KEY) no .env"
        )
        return None

    endpoint_url = f"https://{R2_ACCOUNT_ID}.r2.cloudflarestorage.com"
    return boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        aws_access_key_id=R2_ACCESS_KEY_ID,
        aws_secret_access_key=R2_SECRET_ACCESS_KEY,
        config=Config(signature_version="s3v4"),
        region_name="auto",
    )


_LIFECYCLE_CHECKED = False


def setup_r2_lifecycle_policy(s3_client, bucket_name: str, expiration_days: int = 90) -> bool:
    """Best-effort: token sem permissão de lifecycle não deve quebrar o upload.

    Regras de ciclo de vida no Cloudflare R2 são configurações a nível de bucket
    (configuráveis de forma definitiva no painel Cloudflare em R2 > Bucket > Settings > Lifecycle Rules).
    Tokens com escopo padrão 'Object Read & Write' não possuem permissão de PutBucketLifecycleConfiguration.
    """
    global _LIFECYCLE_CHECKED
    if not s3_client or _LIFECYCLE_CHECKED:
        return False
    _LIFECYCLE_CHECKED = True

    # Só tenta aplicar via API se explicitamente solicitado via R2_MANAGE_LIFECYCLE=1
    if os.environ.get("R2_MANAGE_LIFECYCLE", "0").lower() not in ("1", "true", "yes"):
        return False

    try:
        s3_client.put_bucket_lifecycle_configuration(
            Bucket=bucket_name,
            LifecycleConfiguration={
                "Rules": [
                    {
                        "ID": f"ExpireEpisodesAfter{expiration_days}Days",
                        "Status": "Enabled",
                        "Filter": {"Prefix": "audio/"},
                        "Expiration": {"Days": expiration_days},
                    }
                ]
            },
        )
        print(f"[R2] Lifecycle {expiration_days}d aplicada em '{bucket_name}' (prefix audio/).")
        return True
    except Exception as e:
        if "AccessDenied" not in str(e):
            print(f"[AVISO] Lifecycle R2 ignorada: {e}")
        return False


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def mirror_to_public(date_str: str, file_path: Path) -> Path:
    """Espelha o MP3 em public/audio/{date}.mp3 de forma atômica (hardlink se possível)."""
    PUBLIC_AUDIO.mkdir(parents=True, exist_ok=True)
    dest = PUBLIC_AUDIO / f"{date_str}.mp3"
    try:
        if dest.exists() and dest.resolve() == file_path.resolve():
            return dest
    except OSError:
        pass
    tmp_dest = PUBLIC_AUDIO / f".{date_str}.mp3.{os.getpid()}.tmp"
    if tmp_dest.exists() or tmp_dest.is_symlink():
        tmp_dest.unlink()
    try:
        try:
            os.link(file_path, tmp_dest)
        except OSError:
            shutil.copy2(file_path, tmp_dest)
        try:
            tmp_dest.chmod(0o644)
        except OSError:
            pass
        os.replace(tmp_dest, dest)
    except Exception:
        tmp_dest.unlink(missing_ok=True)
        raise
    print(f"[R2] Espelho local: {dest} ({dest.stat().st_size} bytes)")
    return dest


def public_url_for(date_str: str, r2_key: str) -> str:
    """
    Se R2_PUBLIC_DOMAIN for um CDN próprio (≠ SITE_URL), usa ele.
    Caso contrário serve pelo nginx do site (./audio/{date}.mp3).
    """
    local = f"./audio/{date_str}.mp3"
    domain = (R2_PUBLIC_DOMAIN or os.getenv("R2_PUBLIC_DOMAIN") or "").strip().rstrip("/")
    s_url = (SITE_URL or os.getenv("SITE_URL") or "https://news.mob.tec.br").strip().rstrip("/")
    if not domain:
        return local
    # news.mob.tec.br com arquivo local espelhado = URL absoluta do site
    if domain == s_url:
        return f"{s_url}/audio/{date_str}.mp3"
    # domínio custom do bucket (ex.: https://audio.mob.tec.br)
    return f"{domain}/{r2_key}"


def save_sidecar(date_str: str, payload: dict) -> None:
    META_DIR.mkdir(parents=True, exist_ok=True)
    path = META_DIR / f"{date_str}-r2.json"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(META_DIR),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(payload, ensure_ascii=False, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    print(f"[R2] Sidecar: {path}")


def resolve_source_file(date_str: str, file_path: Path | None) -> Path | None:
    if file_path and file_path.exists() and file_path.stat().st_size > 0:
        return file_path
    candidates = [
        PROJECT_ROOT / "audio" / f"{date_str}.mp3",
        PROJECT_ROOT / "audio" / f"{date_str}-vale-da-liberdade.mp3",
        PROJECT_ROOT / "audio" / f"{date_str}-completo.mp3",
        PROJECT_ROOT / "public" / "audio" / f"{date_str}.mp3",
    ]
    for c in candidates:
        if c.exists() and c.stat().st_size > 1000:
            return c
    return None


def upload_episode_audio_result(date_str: str, file_path: Path | None = None) -> dict:
    """
    Upload + espelho local com resultado detalhado.
    """
    src = resolve_source_file(date_str, Path(file_path) if file_path else None)
    if not src:
        print(f"[ERRO] Arquivo de áudio não encontrado para {date_str}")
        return {"url": "", "r2_uploaded": False, "error": "audio_not_found"}

    # chave canônica no bucket = nome que o player e catálogo usam
    r2_key = f"audio/{date_str}.mp3"
    size_bytes = src.stat().st_size
    size_mb = size_bytes / (1024 * 1024)
    src_sha256 = _file_sha256(src)

    # sempre espelha local (nginx)
    mirror_dest = mirror_to_public(date_str, src)

    s3 = get_r2_client()
    if not s3:
        url = f"./audio/{date_str}.mp3"
        save_sidecar(
            date_str,
            {
                "date": date_str,
                "local_url": url,
                "r2_key": r2_key,
                "r2_uploaded": False,
                "bytes": size_bytes,
                "source_sha256": src_sha256,
                "source": str(src),
                "error": "r2_client_unavailable",
            },
        )
        print(f"[R2] Sem cliente — espelho local apenas: {url}")
        return {
            "url": url,
            "r2_uploaded": False,
            "local_mirror": str(mirror_dest),
            "bytes": size_bytes,
            "source_sha256": src_sha256,
            "error": "r2_client_unavailable",
        }

    print(f"[R2] Upload {src.name} ({size_mb:.2f} MB) → s3://{R2_BUCKET_NAME}/{r2_key}")
    setup_r2_lifecycle_policy(s3, R2_BUCKET_NAME, expiration_days=90)

    extra = {
        "ContentType": "audio/mpeg",
        "CacheControl": "public, max-age=31536000",
    }
    domain = (R2_PUBLIC_DOMAIN or os.getenv("R2_PUBLIC_DOMAIN") or "").strip().rstrip("/")
    try:
        s3.upload_file(str(src), R2_BUCKET_NAME, r2_key, ExtraArgs=extra)
        url = public_url_for(date_str, r2_key)
        print(f"[R2 SUCCESS] {url}")
        save_sidecar(
            date_str,
            {
                "date": date_str,
                "local_url": f"./audio/{date_str}.mp3",
                "r2_key": r2_key,
                "r2_url": f"{domain}/{r2_key}" if domain else None,
                "catalog_url": url,
                "r2_uploaded": True,
                "bytes": size_bytes,
                "source_sha256": src_sha256,
                "source": str(src),
            },
        )
        try:
            from media_offload import after_r2

            after_r2(date_str)
        except Exception as exc:  # noqa: BLE001
            print(f"[AVISO] offload HD após R2 falhou: {exc}")
        return {
            "url": url,
            "r2_uploaded": True,
            "local_mirror": str(mirror_dest),
            "bytes": size_bytes,
            "source_sha256": src_sha256,
            "error": None,
        }
    except Exception as e:
        print(f"[ERRO R2] Falha no upload: {e}")
        url = f"./audio/{date_str}.mp3"
        save_sidecar(
            date_str,
            {
                "date": date_str,
                "local_url": url,
                "r2_key": r2_key,
                "r2_uploaded": False,
                "bytes": size_bytes,
                "source_sha256": src_sha256,
                "error": str(e),
                "source": str(src),
            },
        )
        return {
            "url": url,
            "r2_uploaded": False,
            "local_mirror": str(mirror_dest),
            "bytes": size_bytes,
            "source_sha256": src_sha256,
            "error": str(e),
        }


def upload_episode_audio(date_str: str, file_path: Path | None = None) -> str:
    """
    Upload + espelho local.
    Retorna URL para o catálogo (preferência: R2 se configurado, senão local).
    """
    return upload_episode_audio_result(date_str, file_path).get("url", "")


def main() -> int:
    parser = argparse.ArgumentParser(description="Upload de áudio para Cloudflare R2")
    parser.add_argument("--date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--file", help="Caminho do MP3 (opcional se audio/{date}.mp3 existir)")
    args = parser.parse_args()
    res = upload_episode_audio_result(args.date, Path(args.file) if args.file else None)
    url = res.get("url", "")
    if not url:
        return 1
    if not res.get("r2_uploaded"):
        print(f"Resultado URL (espelho local apenas, R2 pendente): {url}")
        return 2
    print(f"Resultado URL: {url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
