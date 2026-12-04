"""
EXPORTAÇÃO MULTI-PLATAFORMA: TikTok + Instagram Reels (além do YouTube Shorts)

- TikTok: Content Posting API (developers.tiktok.com). Conta de desenvolvedor individual serve.
  * Login Kit "Desktop": redirect http://localhost:PORTA/... com PKCE (code_challenge = SHA256 em HEX).
  * Modo "inbox" (padrão): o vídeo cai como rascunho nas notificações do app do TikTok e você publica com 1 toque.
  * Modo "direct": publica direto. Enquanto o app não passa na auditoria do TikTok, só aceita privacidade SELF_ONLY.
- Instagram: "Instagram API com login do Instagram" (graph.instagram.com). Precisa de conta profissional
  (Criador ou Empresa, ambas grátis) e o app Meta pode ficar em modo de desenvolvimento usando a própria conta
  como testadora: não precisa ser empresa nem passar por verificação.
  * Envio do MP4 por upload resumível (rupload.facebook.com). Se a Meta recusar, usa video_url apontando para
    PUBLIC_BASE_URL (um túnel https como cloudflared/ngrok para este painel).

Nenhum status é inventado: sem token real a publicação fica "failed" com o motivo, nunca "published".
"""

import os
import hmac
import json
import time
import hashlib
import secrets
import logging
import datetime
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import requests
from sqlalchemy.orm import Session

from app.database.models import (
    PlatformAccount, PlatformPublication, ScheduledPost, SystemSetting, DestinationChannel,
)

logger = logging.getLogger("SocialPublish")

PLATFORMS = ("tiktok", "instagram")
PLATFORM_LABELS = {"youtube": "YouTube Shorts", "tiktok": "TikTok", "instagram": "Instagram Reels"}

# Status em que a publicação já saiu do nosso controle (não pode mais mudar horário/destino)
STARTED_STATUSES = ("processing", "published", "sent_to_inbox")
DONE_STATUSES = ("published", "sent_to_inbox")

HTTP_TIMEOUT = 60

# ---------- TikTok ----------
TIKTOK_AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TIKTOK_API = "https://open.tiktokapis.com"
TIKTOK_TOKEN_URL = f"{TIKTOK_API}/v2/oauth/token/"
DEFAULT_TIKTOK_REDIRECT = "http://localhost:8000/api/auth/tiktok/callback/"
TIKTOK_SINGLE_CHUNK_MAX = 64 * 1024 * 1024
TIKTOK_CHUNK = 10 * 1024 * 1024
TIKTOK_PRIVACY_LEVELS = ("PUBLIC_TO_EVERYONE", "MUTUAL_FOLLOW_FRIENDS", "FOLLOWER_OF_CREATOR", "SELF_ONLY")

# ---------- Instagram ----------
IG_AUTH_URL = "https://www.instagram.com/oauth/authorize"
IG_TOKEN_URL = "https://api.instagram.com/oauth/access_token"
IG_GRAPH = "https://graph.instagram.com"
IG_VERSION = "v23.0"
IG_RUPLOAD = "https://rupload.facebook.com/ig-api-upload"
IG_SCOPES = "instagram_business_basic,instagram_business_content_publish"
DEFAULT_IG_REDIRECT_PATH = "/api/auth/instagram/callback/"
DEFAULT_IG_REDIRECT = "https://localhost:8000" + DEFAULT_IG_REDIRECT_PATH


class PlatformError(Exception):
    pass


# ==========================================
# CONFIGURAÇÃO (chaves dos apps de desenvolvedor)
# ==========================================

# chave -> (é segredo?, descrição)
CONFIG_KEYS: Dict[str, Tuple[bool, str]] = {
    "TIKTOK_CLIENT_KEY": (False, "Client key do app TikTok for Developers"),
    "TIKTOK_CLIENT_SECRET": (True, "Client secret do app TikTok for Developers"),
    "TIKTOK_REDIRECT_URI": (False, "Redirect URI cadastrada no app TikTok"),
    "TIKTOK_POST_MODE": (False, "inbox (rascunho no app) ou direct (publicação direta)"),
    "TIKTOK_PRIVACY_LEVEL": (False, "Privacidade do post direto no TikTok"),
    "INSTAGRAM_APP_ID": (False, "Instagram App ID (app Meta, produto Instagram)"),
    "INSTAGRAM_APP_SECRET": (True, "Instagram App Secret"),
    "INSTAGRAM_REDIRECT_URI": (False, "Redirect URI cadastrada no app Meta"),
    "PUBLIC_BASE_URL": (False, "URL https pública deste painel (túnel), opcional"),
}
MASK = "••••••••"


def get_config(db: Session, key: str, default: str = "") -> str:
    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    if row and row.value and row.value.strip():
        return row.value.strip()
    return (os.getenv(key) or default).strip()


def set_config(db: Session, values: Dict[str, Any]) -> None:
    for key, raw in (values or {}).items():
        if key not in CONFIG_KEYS:
            continue
        is_secret, desc = CONFIG_KEYS[key]
        value = str(raw if raw is not None else "").strip()
        if is_secret and (not value or value == MASK):
            continue  # campo de segredo vazio/mascarado = manter o atual
        if key == "TIKTOK_POST_MODE" and value not in ("", "inbox", "direct"):
            raise PlatformError("Modo do TikTok deve ser 'inbox' ou 'direct'.")
        if key == "TIKTOK_PRIVACY_LEVEL" and value and value not in TIKTOK_PRIVACY_LEVELS:
            raise PlatformError("Privacidade do TikTok inválida.")
        if key in ("PUBLIC_BASE_URL",) and value and not value.startswith("https://"):
            raise PlatformError("A URL pública precisa começar com https://")
        row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if row:
            row.value = value
        else:
            db.add(SystemSetting(key=key, value=value, description=desc))


def tiktok_redirect_uri(db: Session) -> str:
    return get_config(db, "TIKTOK_REDIRECT_URI", DEFAULT_TIKTOK_REDIRECT)


def instagram_redirect_uri(db: Session) -> str:
    custom = get_config(db, "INSTAGRAM_REDIRECT_URI")
    if custom:
        return custom
    base = get_config(db, "PUBLIC_BASE_URL").rstrip("/")
    return (base + DEFAULT_IG_REDIRECT_PATH) if base else DEFAULT_IG_REDIRECT


def public_config(db: Session) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, (is_secret, _desc) in CONFIG_KEYS.items():
        val = get_config(db, key)
        out[key] = (MASK if val else "") if is_secret else val
    out["TIKTOK_POST_MODE"] = out["TIKTOK_POST_MODE"] or "inbox"
    out["TIKTOK_PRIVACY_LEVEL"] = out["TIKTOK_PRIVACY_LEVEL"] or "PUBLIC_TO_EVERYONE"
    out["tiktok_configured"] = bool(get_config(db, "TIKTOK_CLIENT_KEY") and get_config(db, "TIKTOK_CLIENT_SECRET"))
    out["instagram_configured"] = bool(get_config(db, "INSTAGRAM_APP_ID") and get_config(db, "INSTAGRAM_APP_SECRET"))
    out["tiktok_redirect_effective"] = tiktok_redirect_uri(db)
    out["instagram_redirect_effective"] = instagram_redirect_uri(db)
    return out


# ==========================================
# OAUTH (state em memória; o retorno pode chegar pelo callback ou colando a URL no painel)
# ==========================================

_PENDING_OAUTH: Dict[str, Dict[str, Any]] = {}
_OAUTH_TTL = 30 * 60


def _utcnow() -> datetime.datetime:
    return datetime.datetime.utcnow()


def _prune_pending() -> None:
    now = time.time()
    for st in [k for k, v in _PENDING_OAUTH.items() if now - v["created"] > _OAUTH_TTL]:
        _PENDING_OAUTH.pop(st, None)


def build_auth_url(db: Session, platform: str) -> str:
    _prune_pending()
    state = f"{platform}-{secrets.token_urlsafe(16)}"
    if platform == "tiktok":
        client_key = get_config(db, "TIKTOK_CLIENT_KEY")
        if not client_key or not get_config(db, "TIKTOK_CLIENT_SECRET"):
            raise PlatformError("Preencha o Client key e o Client secret do TikTok antes de conectar.")
        redirect = tiktok_redirect_uri(db)
        mode = get_config(db, "TIKTOK_POST_MODE", "inbox")
        scope = "user.info.basic," + ("video.publish" if mode == "direct" else "video.upload")
        params = {
            "client_key": client_key,
            "scope": scope,
            "redirect_uri": redirect,
            "state": state,
            "response_type": "code",
        }
        verifier = None
        if not redirect.startswith("https://"):
            # Login Kit Desktop (localhost): PKCE obrigatório, desafio em SHA256 HEX (regra do TikTok)
            verifier = secrets.token_urlsafe(48)[:64]
            params["code_challenge"] = hashlib.sha256(verifier.encode("ascii")).hexdigest()
            params["code_challenge_method"] = "S256"
        _PENDING_OAUTH[state] = {"platform": platform, "redirect": redirect, "verifier": verifier, "created": time.time()}
        return TIKTOK_AUTH_URL + "?" + urllib.parse.urlencode(params)

    if platform == "instagram":
        app_id = get_config(db, "INSTAGRAM_APP_ID")
        if not app_id or not get_config(db, "INSTAGRAM_APP_SECRET"):
            raise PlatformError("Preencha o Instagram App ID e o App Secret antes de conectar.")
        redirect = instagram_redirect_uri(db)
        params = {
            "client_id": app_id,
            "redirect_uri": redirect,
            "response_type": "code",
            "scope": IG_SCOPES,
            "state": state,
        }
        _PENDING_OAUTH[state] = {"platform": platform, "redirect": redirect, "verifier": None, "created": time.time()}
        return IG_AUTH_URL + "?" + urllib.parse.urlencode(params)

    raise PlatformError("Plataforma desconhecida.")


def parse_pasted_redirect(raw: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """Aceita a URL inteira de retorno (ou só o code). Devolve (code, state, erro)."""
    raw = (raw or "").strip()
    if not raw:
        return None, None, "Cole a URL completa da barra de endereço depois de autorizar."
    if "://" not in raw and "code=" not in raw:
        return raw.split("#")[0], None, None
    query = urllib.parse.urlparse(raw).query if "://" in raw else raw.lstrip("?")
    qs = urllib.parse.parse_qs(query)
    if qs.get("error"):
        desc = (qs.get("error_description") or qs.get("error_reason") or [""])[0]
        return None, None, f"A plataforma recusou: {qs['error'][0]} {desc}".strip()
    code = (qs.get("code") or [None])[0]
    if code:
        code = code.split("#")[0]  # Instagram acrescenta "#_" no fim do code
    return code, (qs.get("state") or [None])[0], None if code else "Não achei o parâmetro code na URL colada."


def complete_oauth(db: Session, code: str, state: Optional[str], platform_hint: Optional[str] = None) -> PlatformAccount:
    _prune_pending()
    pending = _PENDING_OAUTH.pop(state, None) if state else None
    if state and not pending:
        raise PlatformError("Pedido de login expirou ou o servidor reiniciou. Clique em Conectar de novo.")
    if not pending:
        # Colou só o code (sem state): usa o pedido de login mais recente da plataforma
        candidates = [(k, v) for k, v in _PENDING_OAUTH.items() if not platform_hint or v["platform"] == platform_hint]
        if not candidates:
            raise PlatformError("Pedido de login expirou ou o servidor reiniciou. Clique em Conectar de novo.")
        k, pending = max(candidates, key=lambda kv: kv[1]["created"])
        _PENDING_OAUTH.pop(k, None)
    if platform_hint and pending["platform"] != platform_hint:
        raise PlatformError("O retorno não corresponde à plataforma que está sendo conectada.")
    if pending["platform"] == "tiktok":
        return _tiktok_finish_login(db, code, pending)
    return _instagram_finish_login(db, code, pending)


def _upsert_account(db: Session, platform: str, external_id: str, **fields) -> PlatformAccount:
    acc = (
        db.query(PlatformAccount)
        .filter(PlatformAccount.platform == platform, PlatformAccount.external_user_id == external_id)
        .first()
    )
    if not acc:
        acc = PlatformAccount(platform=platform, external_user_id=external_id, auto_publish=True, is_active=True)
        # Com um único canal YouTube, já espelha nele; com vários, recebe de todos até o usuário escolher
        dests = db.query(DestinationChannel).all()
        if len(dests) == 1:
            acc.linked_destination_id = dests[0].id
        db.add(acc)
    for k, v in fields.items():
        setattr(acc, k, v)
    acc.is_active = True
    acc.last_error = None
    db.commit()
    db.refresh(acc)
    return acc


def _json_or_error(resp: requests.Response, what: str) -> Dict[str, Any]:
    try:
        data = resp.json()
    except ValueError:
        raise PlatformError(f"{what}: resposta inválida (HTTP {resp.status_code}): {resp.text[:300]}")
    return data


# ==========================================
# TIKTOK
# ==========================================

def _tiktok_error(data: Dict[str, Any]) -> Optional[str]:
    if data.get("error") and isinstance(data["error"], str):
        return f"{data['error']}: {data.get('error_description', '')}".strip()
    err = data.get("error") or {}
    if isinstance(err, dict) and err.get("code") not in (None, "ok"):
        return f"{err.get('code')}: {err.get('message', '')}".strip()
    return None


def _tiktok_store_tokens(acc_fields: Dict[str, Any], tok: Dict[str, Any]) -> None:
    now = _utcnow()
    acc_fields["access_token"] = tok["access_token"]
    if tok.get("refresh_token"):
        acc_fields["refresh_token"] = tok["refresh_token"]
    acc_fields["token_expires_at"] = now + datetime.timedelta(seconds=int(tok.get("expires_in") or 86400))
    if tok.get("refresh_expires_in"):
        acc_fields["refresh_expires_at"] = now + datetime.timedelta(seconds=int(tok["refresh_expires_in"]))
    if tok.get("scope"):
        acc_fields["scopes"] = tok["scope"]


def _tiktok_finish_login(db: Session, code: str, pending: Dict[str, Any]) -> PlatformAccount:
    form = {
        "client_key": get_config(db, "TIKTOK_CLIENT_KEY"),
        "client_secret": get_config(db, "TIKTOK_CLIENT_SECRET"),
        "code": urllib.parse.unquote(code),
        "grant_type": "authorization_code",
        "redirect_uri": pending["redirect"],
    }
    if pending.get("verifier"):
        form["code_verifier"] = pending["verifier"]
    resp = requests.post(TIKTOK_TOKEN_URL, data=form, timeout=HTTP_TIMEOUT,
                         headers={"Content-Type": "application/x-www-form-urlencoded"})
    tok = _json_or_error(resp, "TikTok token")
    err = _tiktok_error(tok)
    if err or not tok.get("access_token"):
        raise PlatformError(f"TikTok recusou o código: {err or tok}")

    fields: Dict[str, Any] = {}
    _tiktok_store_tokens(fields, tok)
    open_id = tok.get("open_id") or ""
    try:
        u = requests.get(
            f"{TIKTOK_API}/v2/user/info/",
            params={"fields": "open_id,avatar_url,display_name,username"},
            headers={"Authorization": f"Bearer {tok['access_token']}"},
            timeout=HTTP_TIMEOUT,
        ).json()
        user = (u.get("data") or {}).get("user") or {}
        open_id = user.get("open_id") or open_id
        fields["display_name"] = user.get("display_name") or "Conta TikTok"
        fields["username"] = user.get("username") or None
        fields["avatar_url"] = user.get("avatar_url") or None
    except Exception as exc:
        logger.warning("Não foi possível ler o perfil TikTok: %s", exc)
        fields.setdefault("display_name", "Conta TikTok")
    if not open_id:
        raise PlatformError("TikTok não devolveu o open_id da conta.")
    return _upsert_account(db, "tiktok", open_id, **fields)


def _tiktok_refresh(db: Session, acc: PlatformAccount) -> None:
    if not acc.refresh_token:
        raise PlatformError("Conta TikTok sem refresh token. Conecte de novo.")
    resp = requests.post(TIKTOK_TOKEN_URL, data={
        "client_key": get_config(db, "TIKTOK_CLIENT_KEY"),
        "client_secret": get_config(db, "TIKTOK_CLIENT_SECRET"),
        "grant_type": "refresh_token",
        "refresh_token": acc.refresh_token,
    }, timeout=HTTP_TIMEOUT, headers={"Content-Type": "application/x-www-form-urlencoded"})
    tok = _json_or_error(resp, "TikTok refresh")
    err = _tiktok_error(tok)
    if err or not tok.get("access_token"):
        raise PlatformError(f"Não deu para renovar o token TikTok ({err}). Conecte a conta de novo.")
    fields: Dict[str, Any] = {}
    _tiktok_store_tokens(fields, tok)
    for k, v in fields.items():
        setattr(acc, k, v)
    db.commit()


def _tiktok_post(acc: PlatformAccount, path: str, body: Dict[str, Any]) -> Dict[str, Any]:
    resp = requests.post(
        f"{TIKTOK_API}{path}",
        json=body,
        headers={"Authorization": f"Bearer {acc.access_token}", "Content-Type": "application/json; charset=UTF-8"},
        timeout=HTTP_TIMEOUT,
    )
    data = _json_or_error(resp, f"TikTok {path}")
    err = _tiktok_error(data)
    if err:
        raise PlatformError(f"TikTok: {err}")
    return data.get("data") or {}


def _tiktok_chunks(size: int) -> Tuple[int, int]:
    if size <= TIKTOK_SINGLE_CHUNK_MAX:
        return size, 1
    return TIKTOK_CHUNK, size // TIKTOK_CHUNK  # o último pedaço leva a sobra (regra do TikTok)


def _tiktok_publish(db: Session, pub: PlatformPublication, acc: PlatformAccount, video_path: str, caption: str) -> None:
    size = os.path.getsize(video_path)
    chunk_size, total = _tiktok_chunks(size)
    source_info = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk_size, "total_chunk_count": total}
    mode = get_config(db, "TIKTOK_POST_MODE", "inbox")
    extra = _extra(pub)
    extra["mode"] = mode

    if mode == "direct":
        creator = _tiktok_post(acc, "/v2/post/publish/creator_info/query/", {})
        options = creator.get("privacy_level_options") or ["SELF_ONLY"]
        wanted = get_config(db, "TIKTOK_PRIVACY_LEVEL", "PUBLIC_TO_EVERYONE")
        privacy = wanted if wanted in options else ("PUBLIC_TO_EVERYONE" if "PUBLIC_TO_EVERYONE" in options else options[0])
        extra["privacy_level"] = privacy
        if privacy != wanted:
            extra["privacy_note"] = (
                f"TikTok só liberou {', '.join(options)} para este app (apps sem auditoria postam como privado)."
            )
        max_dur = creator.get("max_video_post_duration_sec")
        clip = pub.post.clip if pub.post else None
        if max_dur and clip and clip.duration and float(clip.duration) > float(max_dur):
            raise PlatformError(f"Vídeo de {clip.duration:.0f}s passa do limite de {max_dur}s desta conta TikTok.")
        init = _tiktok_post(acc, "/v2/post/publish/video/init/", {
            "post_info": {
                "title": caption[:2200],
                "privacy_level": privacy,
                "disable_duet": False,
                "disable_comment": False,
                "disable_stitch": False,
                "video_cover_timestamp_ms": 1000,
            },
            "source_info": source_info,
        })
    else:
        init = _tiktok_post(acc, "/v2/post/publish/inbox/video/init/", {"source_info": source_info})

    publish_id = init.get("publish_id")
    upload_url = init.get("upload_url")
    if not publish_id or not upload_url:
        raise PlatformError(f"TikTok não devolveu publish_id/upload_url: {init}")
    pub.external_id = publish_id
    pub.extra_json = json.dumps(extra, ensure_ascii=False)
    db.commit()

    with open(video_path, "rb") as fh:
        for idx in range(total):
            start = idx * chunk_size
            end = size - 1 if idx == total - 1 else start + chunk_size - 1
            fh.seek(start)
            payload = fh.read(end - start + 1)
            r = requests.put(upload_url, data=payload, timeout=300, headers={
                "Content-Type": "video/mp4",
                "Content-Length": str(len(payload)),
                "Content-Range": f"bytes {start}-{end}/{size}",
            })
            if r.status_code not in (200, 201, 206):
                raise PlatformError(f"TikTok recusou o envio do pedaço {idx + 1}/{total} (HTTP {r.status_code}): {r.text[:300]}")

    pub.status = "processing"
    pub.error_log = None
    db.commit()
    _tiktok_check_status(db, pub, acc, polls=4)


def _tiktok_check_status(db: Session, pub: PlatformPublication, acc: PlatformAccount, polls: int = 1) -> None:
    for i in range(max(1, polls)):
        data = _tiktok_post(acc, "/v2/post/publish/status/fetch/", {"publish_id": pub.external_id})
        st = data.get("status")
        if st == "PUBLISH_COMPLETE":
            ids = data.get("publicaly_available_post_id") or data.get("publicly_available_post_id") or []
            if ids and acc.username:
                pub.external_url = f"https://www.tiktok.com/@{acc.username}/video/{ids[0]}"
            elif acc.username:
                pub.external_url = f"https://www.tiktok.com/@{acc.username}"
            _mark_done(db, pub, "published")
            return
        if st == "SEND_TO_USER_INBOX":
            pub.external_url = None
            _mark_done(db, pub, "sent_to_inbox")
            return
        if st == "FAILED":
            raise PlatformError(f"TikTok falhou ao processar: {data.get('fail_reason') or 'motivo não informado'}")
        if i < polls - 1:
            time.sleep(5)
    db.commit()  # continua "processing"; a próxima volta da esteira confere de novo


# ==========================================
# INSTAGRAM
# ==========================================

def _ig_error(data: Dict[str, Any]) -> Optional[str]:
    err = data.get("error")
    if isinstance(err, dict):
        return f"{err.get('message') or err.get('type') or err}"
    if data.get("error_message"):
        return str(data["error_message"])
    return None


def _ig_request(method: str, url: str, acc_token: str, **kw) -> Dict[str, Any]:
    params = dict(kw.pop("params", {}) or {})
    params["access_token"] = acc_token
    resp = requests.request(method, url, params=params, timeout=HTTP_TIMEOUT, **kw)
    data = _json_or_error(resp, "Instagram")
    err = _ig_error(data)
    if err:
        raise PlatformError(f"Instagram: {err}")
    return data


def _instagram_finish_login(db: Session, code: str, pending: Dict[str, Any]) -> PlatformAccount:
    app_id = get_config(db, "INSTAGRAM_APP_ID")
    app_secret = get_config(db, "INSTAGRAM_APP_SECRET")
    resp = requests.post(IG_TOKEN_URL, data={
        "client_id": app_id,
        "client_secret": app_secret,
        "grant_type": "authorization_code",
        "redirect_uri": pending["redirect"],
        "code": code,
    }, timeout=HTTP_TIMEOUT)
    short = _json_or_error(resp, "Instagram token")
    if isinstance(short.get("data"), list) and short["data"]:
        short = short["data"][0]
    err = _ig_error(short)
    if err or not short.get("access_token"):
        raise PlatformError(f"Instagram recusou o código: {err or short}")

    # Troca pelo token de longa duração (60 dias)
    long = _ig_request("GET", f"{IG_GRAPH}/access_token", short["access_token"], params={
        "grant_type": "ig_exchange_token",
        "client_secret": app_secret,
    })
    token = long.get("access_token") or short["access_token"]
    expires = int(long.get("expires_in") or 3600)

    me = _ig_request("GET", f"{IG_GRAPH}/{IG_VERSION}/me", token, params={
        "fields": "user_id,username,name,profile_picture_url,account_type",
    })
    ig_user_id = str(me.get("user_id") or me.get("id") or short.get("user_id") or "")
    if not ig_user_id:
        raise PlatformError("Instagram não devolveu o ID da conta.")
    if me.get("account_type") and me["account_type"] not in ("BUSINESS", "MEDIA_CREATOR", "CREATOR"):
        raise PlatformError("A conta precisa ser profissional (Criador ou Empresa). Mude em Configurações do Instagram.")
    return _upsert_account(
        db, "instagram", ig_user_id,
        access_token=token,
        refresh_token=None,
        token_expires_at=_utcnow() + datetime.timedelta(seconds=expires),
        scopes=",".join(short.get("permissions") or []) if isinstance(short.get("permissions"), list) else (short.get("permissions") or IG_SCOPES),
        username=me.get("username"),
        display_name=me.get("name") or me.get("username") or "Conta Instagram",
        avatar_url=me.get("profile_picture_url"),
    )


def _ig_refresh(db: Session, acc: PlatformAccount) -> None:
    data = _ig_request("GET", f"{IG_GRAPH}/refresh_access_token", acc.access_token, params={"grant_type": "ig_refresh_token"})
    acc.access_token = data.get("access_token") or acc.access_token
    acc.token_expires_at = _utcnow() + datetime.timedelta(seconds=int(data.get("expires_in") or 5184000))
    db.commit()


def public_media_token(pub_id: int) -> str:
    key = (os.getenv("PUBLIC_MEDIA_SECRET") or _media_secret()).encode()
    return hmac.new(key, f"pub:{pub_id}".encode(), hashlib.sha256).hexdigest()[:40]


_MEDIA_SECRET_CACHE: Dict[str, str] = {}


def _media_secret() -> str:
    if "v" not in _MEDIA_SECRET_CACHE:
        path = os.path.join("data", "tokens", ".public_media_secret")
        try:
            with open(path, "r", encoding="utf-8") as f:
                _MEDIA_SECRET_CACHE["v"] = f.read().strip()
        except OSError:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            val = secrets.token_hex(32)
            with open(path, "w", encoding="utf-8") as f:
                f.write(val)
            _MEDIA_SECRET_CACHE["v"] = val
    return _MEDIA_SECRET_CACHE["v"]


def _instagram_publish(db: Session, pub: PlatformPublication, acc: PlatformAccount, video_path: str, caption: str) -> None:
    extra = _extra(pub)
    container_id = extra.get("container_id")
    if not container_id:
        base_params = {"media_type": "REELS", "caption": caption[:2200], "share_to_feed": "true"}
        upload_err = None
        try:
            created = _ig_request("POST", f"{IG_GRAPH}/{IG_VERSION}/{acc.external_user_id}/media", acc.access_token,
                                  params={**base_params, "upload_type": "resumable"})
            container_id = created.get("id")
            upload_uri = created.get("uri") or f"{IG_RUPLOAD}/{IG_VERSION}/{container_id}"
            size = os.path.getsize(video_path)
            with open(video_path, "rb") as fh:
                r = requests.post(upload_uri, data=fh, timeout=600, headers={
                    "Authorization": f"OAuth {acc.access_token}",
                    "offset": "0",
                    "file_size": str(size),
                })
            if r.status_code != 200 or not (r.json() if r.content else {}).get("success", True):
                raise PlatformError(f"upload resumível recusado (HTTP {r.status_code}): {r.text[:200]}")
            extra["upload"] = "resumable"
        except Exception as exc:
            upload_err = str(exc)
            container_id = None

        if not container_id:
            base_url = get_config(db, "PUBLIC_BASE_URL").rstrip("/")
            if not base_url:
                raise PlatformError(
                    f"Instagram não aceitou o envio direto do arquivo ({upload_err}). "
                    "Configure a URL pública (túnel https) em TikTok & Instagram para o Instagram buscar o vídeo."
                )
            video_url = f"{base_url}/api/public-media/{pub.id}/{public_media_token(pub.id)}.mp4"
            created = _ig_request("POST", f"{IG_GRAPH}/{IG_VERSION}/{acc.external_user_id}/media", acc.access_token,
                                  params={**base_params, "video_url": video_url})
            container_id = created.get("id")
            extra["upload"] = "video_url"
        if not container_id:
            raise PlatformError("Instagram não criou o contêiner do Reels.")
        extra["container_id"] = container_id
        extra["container_created_at"] = _utcnow().isoformat()
        pub.external_id = container_id
        pub.status = "processing"
        pub.extra_json = json.dumps(extra, ensure_ascii=False)
        db.commit()

    _instagram_check_and_publish(db, pub, acc, polls=6)


def _instagram_check_and_publish(db: Session, pub: PlatformPublication, acc: PlatformAccount, polls: int = 1) -> None:
    extra = _extra(pub)
    container_id = extra.get("container_id")
    if not container_id:
        raise PlatformError("Contêiner do Instagram perdido; tente de novo.")
    for i in range(max(1, polls)):
        st = _ig_request("GET", f"{IG_GRAPH}/{IG_VERSION}/{container_id}", acc.access_token,
                         params={"fields": "status_code,status"})
        code = st.get("status_code")
        if code == "FINISHED":
            pubd = _ig_request("POST", f"{IG_GRAPH}/{IG_VERSION}/{acc.external_user_id}/media_publish", acc.access_token,
                               params={"creation_id": container_id})
            media_id = pubd.get("id")
            pub.external_id = media_id or container_id
            try:
                link = _ig_request("GET", f"{IG_GRAPH}/{IG_VERSION}/{media_id}", acc.access_token, params={"fields": "permalink"})
                pub.external_url = link.get("permalink")
            except Exception:
                pub.external_url = f"https://www.instagram.com/{acc.username}/" if acc.username else None
            _mark_done(db, pub, "published")
            return
        if code == "PUBLISHED":
            _mark_done(db, pub, "published")
            return
        if code in ("ERROR", "EXPIRED"):
            raise PlatformError(f"Instagram reprovou o vídeo ({code}): {st.get('status') or ''}".strip())
        if i < polls - 1:
            time.sleep(10)
    db.commit()


# ==========================================
# FLUXO GERAL
# ==========================================

def _extra(pub: PlatformPublication) -> Dict[str, Any]:
    try:
        return json.loads(pub.extra_json) if pub.extra_json else {}
    except ValueError:
        return {}


def _mark_done(db: Session, pub: PlatformPublication, status: str) -> None:
    pub.status = status
    pub.error_log = None
    pub.published_at = _utcnow()
    db.commit()
    _sync_post_status(db, pub.post)


def _sync_post_status(db: Session, post: Optional[ScheduledPost]) -> None:
    """Post só para TikTok/Instagram: vira 'published' quando todas as plataformas terminaram."""
    if not post or not post.skip_youtube:
        return
    live = [p for p in post.publications if p.status != "cancelled"]
    if live and all(p.status in DONE_STATUSES for p in live):
        post.status = "published"
        post.published_at = datetime.datetime.now()
        if post.clip:
            post.clip.status = "published"
        db.commit()


def ensure_fresh_token(db: Session, acc: PlatformAccount) -> None:
    if not acc.access_token:
        raise PlatformError("Conta sem token. Conecte de novo.")
    exp = acc.token_expires_at
    if acc.platform == "tiktok":
        if not exp or exp - _utcnow() < datetime.timedelta(minutes=10):
            _tiktok_refresh(db, acc)
    elif acc.platform == "instagram":
        if exp and exp < _utcnow():
            raise PlatformError("Token do Instagram venceu (60 dias sem uso). Conecte a conta de novo.")
        if exp and exp - _utcnow() < datetime.timedelta(days=7):
            try:
                _ig_refresh(db, acc)
            except PlatformError as exc:
                logger.warning("Refresh do token Instagram #%s falhou: %s", acc.id, exc)


def build_caption(db: Session, post: ScheduledPost, platform: str) -> str:
    import re as _re
    clip = post.clip
    cfg: Dict[str, Any] = {}
    if clip and clip.editor_config_json:
        try:
            cfg = json.loads(clip.editor_config_json) or {}
        except ValueError:
            cfg = {}
    title = _re.sub(r"\s+", " ", _re.sub(r"#shorts", "", (clip.title if clip else "") or "", flags=_re.I)).strip()
    tags_raw = str(cfg.get("seo_hashtags") or "").split()
    if not tags_raw:
        tags_raw = ["#" + t.strip().lstrip("#").replace(" ", "") for t in str(cfg.get("seo_tags") or "").split(",") if t.strip()]
        dest = post.destination_channel
        if dest and dest.default_tags:
            tags_raw += ["#" + t.strip().lstrip("#").replace(" ", "") for t in dest.default_tags.split(",") if t.strip()]
    tags: List[str] = []
    for t in tags_raw:
        t = t if t.startswith("#") else "#" + t
        tl = t.lower()
        if tl in ("#shorts", "#youtubeshorts") or tl in [x.lower() for x in tags] or len(t) < 2:
            continue
        tags.append(t)
    extra_tag = "#fyp" if platform == "tiktok" else "#reels"
    if extra_tag not in [x.lower() for x in tags]:
        tags.append(extra_tag)
    tags = tags[:8 if platform == "tiktok" else 15]  # Instagram aceita até 30; poucos e certeiros rendem mais
    desc = str(cfg.get("seo_description") or "").strip()
    parts = [title or "Corte da live"]
    if platform == "instagram" and desc and desc.lower() != (title or "").lower():
        parts.append(desc)
    parts.append(" ".join(tags))
    return "\n\n".join(p for p in parts if p)[:2200]


def publish_one(db: Session, pub: PlatformPublication) -> Dict[str, Any]:
    """Envia uma publicação agora. Lança exceção só para erros inesperados; falhas viram status 'failed'."""
    from app.services.render_guard import is_rendering, validate_mp4

    post = pub.post
    acc = pub.account
    try:
        if not acc or not acc.is_active:
            raise PlatformError("Conta desconectada ou pausada.")
        clip = post.clip if post else None
        if pub.status == "processing":
            ensure_fresh_token(db, acc)
            if acc.platform == "tiktok":
                _tiktok_check_status(db, pub, acc)
            else:
                _instagram_check_and_publish(db, pub, acc)
            return {"success": True, "status": pub.status}
        if not clip or not clip.clip_path or not os.path.isfile(clip.clip_path):
            raise PlatformError("MP4 do clipe ainda não existe. Renderize o clipe antes.")
        if is_rendering(clip.id):
            return {"success": False, "status": pub.status, "message": "Clipe renderizando agora; tenta na próxima volta."}
        if not validate_mp4(clip.clip_path, deep=True):
            raise PlatformError("MP4 do clipe está corrompido (reprovado no ffprobe). Renderize de novo.")
        ensure_fresh_token(db, acc)
        pub.attempts = int(pub.attempts or 0) + 1
        db.commit()
        caption = build_caption(db, post, acc.platform)
        if acc.platform == "tiktok":
            _tiktok_publish(db, pub, acc, clip.clip_path, caption)
        else:
            _instagram_publish(db, pub, acc, clip.clip_path, caption)
        return {"success": True, "status": pub.status}
    except PlatformError as exc:
        db.rollback()
        extra = _extra(pub)
        if extra.pop("container_id", None):
            pub.extra_json = json.dumps(extra, ensure_ascii=False)  # nova tentativa cria outro contêiner
        pub.status = "failed"
        pub.error_log = str(exc)[:1000]
        if acc:
            acc.last_error = pub.error_log
        db.commit()
        return {"success": False, "status": "failed", "message": pub.error_log}
    except requests.RequestException as exc:
        db.rollback()
        pub.error_log = f"Falha de rede: {exc}"[:1000]
        if pub.status != "processing":
            pub.status = "failed"
        db.commit()
        return {"success": False, "status": pub.status, "message": pub.error_log}


def ensure_default_publications(db: Session, post: ScheduledPost) -> int:
    """Cria (uma única vez por post) as publicações das contas marcadas para publicar automaticamente."""
    if post.platforms_initialized:
        return 0
    post.platforms_initialized = True
    created = 0
    is_future = post.scheduled_for and post.scheduled_for > datetime.datetime.now() - datetime.timedelta(minutes=30)
    if is_future and post.status in ("pending", "awaiting_oauth", "scheduled_on_youtube", "failed"):
        accounts = (
            db.query(PlatformAccount)
            .filter(PlatformAccount.is_active == True, PlatformAccount.auto_publish == True)  # noqa: E712
            .all()
        )
        have = {p.account_id for p in post.publications}
        for acc in accounts:
            if acc.linked_destination_id not in (None, post.destination_channel_id) or acc.id in have:
                continue
            db.add(PlatformPublication(scheduled_post_id=post.id, account_id=acc.id, platform=acc.platform, status="pending"))
            created += 1
    db.commit()
    return created


def set_post_platforms(db: Session, post: ScheduledPost, youtube: bool, account_ids: List[int]) -> None:
    """Aplica a escolha de destinos feita no painel (checkboxes)."""
    wanted = {int(a) for a in account_ids}
    accounts = {a.id: a for a in db.query(PlatformAccount).filter(PlatformAccount.id.in_(wanted)).all()} if wanted else {}
    if len(accounts) != len(wanted):
        raise PlatformError("Uma das contas escolhidas não existe mais.")
    if not youtube and not wanted:
        raise PlatformError("Escolha pelo menos uma plataforma.")
    if not youtube and post.status in ("scheduled_on_youtube", "published") and not post.skip_youtube:
        raise PlatformError("Este vídeo já foi enviado ao YouTube; remova pelo YouTube Studio.")

    current = {p.account_id: p for p in post.publications}
    for acc_id, pub in current.items():
        if acc_id not in wanted:
            if pub.status in STARTED_STATUSES:
                raise PlatformError(f"Já foi enviado para {PLATFORM_LABELS.get(pub.platform, pub.platform)}; não dá para desmarcar.")
            db.delete(pub)
        elif pub.status == "cancelled":
            pub.status = "pending"
    for acc_id in wanted - set(current.keys()):
        acc = accounts[acc_id]
        db.add(PlatformPublication(scheduled_post_id=post.id, account_id=acc.id, platform=acc.platform, status="pending"))

    post.skip_youtube = not youtube
    post.platforms_initialized = True
    if not youtube and post.status == "awaiting_oauth":
        post.status = "pending"
        post.error_log = None
    db.commit()
    db.refresh(post)
    _sync_post_status(db, post)


def run_due_publications(db: Session, max_per_cycle: int = 4, log=None) -> Dict[str, int]:
    """Chamado pela esteira: prepara posts novos, publica os que chegaram na hora e confere os em processamento."""
    stats = {"initialized": 0, "published": 0, "failed": 0, "checked": 0}
    now = datetime.datetime.now()

    fresh = (
        db.query(ScheduledPost)
        .filter((ScheduledPost.platforms_initialized == False) | (ScheduledPost.platforms_initialized.is_(None)))  # noqa: E712
        .filter(ScheduledPost.status != "cancelled")
        .limit(200)
        .all()
    )
    for post in fresh:
        stats["initialized"] += ensure_default_publications(db, post)

    processing = db.query(PlatformPublication).filter(PlatformPublication.status == "processing").limit(10).all()
    for pub in processing:
        res = publish_one(db, pub)
        stats["checked"] += 1
        if res.get("status") in DONE_STATUSES:
            stats["published"] += 1

    due = (
        db.query(PlatformPublication)
        .join(ScheduledPost, PlatformPublication.scheduled_post_id == ScheduledPost.id)
        .filter(PlatformPublication.status == "pending")
        .filter(ScheduledPost.status != "cancelled")
        .filter(ScheduledPost.scheduled_for <= now)
        .order_by(ScheduledPost.scheduled_for.asc())
        .limit(max_per_cycle)
        .all()
    )
    for pub in due:
        label = PLATFORM_LABELS.get(pub.platform, pub.platform)
        res = publish_one(db, pub)
        if res.get("status") in DONE_STATUSES:
            stats["published"] += 1
            if log:
                log("success", f"Clipe #{pub.post.clip_id} enviado ao {label}.")
        elif res.get("status") == "failed":
            stats["failed"] += 1
            if log:
                log("error", f"{label}: {res.get('message')}")
    return stats


def serialize_account(acc: PlatformAccount) -> Dict[str, Any]:
    exp = acc.token_expires_at
    if acc.platform == "tiktok":
        # O access token do TikTok dura 24h e é renovado sozinho; o que importa é o refresh token (1 ano)
        exp = acc.refresh_expires_at or exp
    return {
        "id": acc.id,
        "platform": acc.platform,
        "platform_label": PLATFORM_LABELS.get(acc.platform, acc.platform),
        "username": acc.username,
        "display_name": acc.display_name,
        "avatar_url": acc.avatar_url,
        "linked_destination_id": acc.linked_destination_id,
        "linked_destination_name": acc.linked_destination.name if acc.linked_destination else None,
        "auto_publish": bool(acc.auto_publish),
        "is_active": bool(acc.is_active),
        "has_token": bool(acc.access_token),
        "connection_expires_at": exp.isoformat() + "Z" if exp else None,
        "last_error": acc.last_error,
        "scopes": acc.scopes,
    }


def serialize_publications(post: ScheduledPost) -> List[Dict[str, Any]]:
    out = []
    for p in sorted(post.publications, key=lambda x: (x.platform, x.id)):
        acc = p.account
        extra = _extra(p)
        out.append({
            "id": p.id,
            "platform": p.platform,
            "platform_label": PLATFORM_LABELS.get(p.platform, p.platform),
            "account_id": p.account_id,
            "account_name": (("@" + acc.username) if acc and acc.username else (acc.display_name if acc else "conta removida")),
            "status": p.status,
            "url": p.external_url,
            "error_log": p.error_log,
            "note": extra.get("privacy_note"),
            "published_at": p.published_at.isoformat() + "Z" if p.published_at else None,
        })
    return out


def youtube_status_of(post: ScheduledPost) -> Dict[str, Any]:
    if post.skip_youtube:
        return {"platform": "youtube", "status": "skipped"}
    is_sim = bool(post.youtube_video_id and post.youtube_video_id.startswith("yt_sim_"))
    return {
        "platform": "youtube",
        "status": "simulated" if is_sim else post.status,
        "url": post.youtube_url,
        "error_log": post.error_log,
    }


def platform_summary(post: ScheduledPost) -> List[Dict[str, Any]]:
    """Resumo curto para os cards da agenda: [{platform, status}]"""
    items = [{"platform": "youtube", "status": youtube_status_of(post)["status"]}]
    for p in post.publications:
        items.append({"platform": p.platform, "status": p.status})
    return items


def disconnect_account(db: Session, acc: PlatformAccount) -> Dict[str, Any]:
    """Revoga (quando dá) o token, cancela publicações que ainda não saíram e apaga a conta."""
    revoked = False
    if acc.platform == "tiktok" and acc.access_token:
        try:
            requests.post(f"{TIKTOK_API}/v2/oauth/revoke/", data={
                "client_key": get_config(db, "TIKTOK_CLIENT_KEY"),
                "client_secret": get_config(db, "TIKTOK_CLIENT_SECRET"),
                "token": acc.access_token,
            }, timeout=20)
            revoked = True
        except requests.RequestException:
            pass
    cancelled = 0
    for pub in list(acc.publications):
        if pub.status in ("pending", "failed"):
            db.delete(pub)
            cancelled += 1
        else:
            pub.account_id = None
    name = acc.username or acc.display_name
    db.delete(acc)
    db.commit()
    return {"success": True, "name": name, "revoked": revoked, "pending_removed": cancelled}
