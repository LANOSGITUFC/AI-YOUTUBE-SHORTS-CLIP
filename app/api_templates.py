"""
API da Biblioteca de Templates e da Biblioteca de Áudio livre.

Rotas:
  GET    /api/templates                      lista embutidos + do usuário + layouts salvos no Editor Visual
  POST   /api/templates                      cria template (config direto ou a partir de um clipe)
  PATCH  /api/templates/{template_id}        renomeia / edita um template do usuário
  DELETE /api/templates/{template_id}        apaga um template do usuário
  POST   /api/templates/{template_id}/favorite   marca/desmarca favorito (qualquer template)
  POST   /api/templates/apply                aplica um template em vários clipes (lote) e re-renderiza opcional

  GET    /api/audio-library                  catálogo livre + arquivos de BGM/SFX
  POST   /api/audio-library/generate         sintetiza trilhas/efeitos livres (FFmpeg, local)
  POST   /api/audio-library/upload           envia BGM ou SFX próprio
  GET    /api/audio-library/file/{kind}/{filename}   toca a prévia no painel
  DELETE /api/audio-library/{kind}/{filename}
"""

import json
import logging
import os
import shutil
import threading
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from app.database.models import ClipSegment, ClipTemplate, SystemSetting
from app.database.session import SessionLocal, get_db
from app.services import audio_library
from app.services.template_library import (
    KINDS,
    apply_config,
    builtin_templates,
    config_from_clip,
    infer_kind,
    normalize_config,
    summarize,
)

logger = logging.getLogger("TemplatesAPI")
router = APIRouter()

FAVORITES_KEY = "TEMPLATE_FAVORITES_JSON"
SAVED_LAYOUTS_KEY = "SAVED_LAYOUTS_JSON"
MAX_BATCH = 300


# ------------------------------------------------------------------
# Helpers
# ------------------------------------------------------------------

def _setting(db: Session, key: str, default: str) -> str:
    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    return row.value if (row and row.value is not None) else default


def _set_setting(db: Session, key: str, value: str, description: str = "") -> None:
    row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
    if row:
        row.value = value
    else:
        db.add(SystemSetting(key=key, value=value, description=description))


def _json_list(raw: str) -> list:
    try:
        data = json.loads(raw)
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _favorites(db: Session) -> List[str]:
    return [str(x) for x in _json_list(_setting(db, FAVORITES_KEY, "[]"))]


def _parse_cfg(raw: Optional[str]) -> Dict[str, Any]:
    try:
        data = json.loads(raw or "{}")
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _user_template_dict(t: ClipTemplate) -> Dict[str, Any]:
    cfg = normalize_config(_parse_cfg(t.config_json))
    return {
        "id": f"user:{t.id}",
        "name": t.name,
        "kind": t.kind,
        "description": t.description or "",
        "builtin": False,
        "source": "user",
        "times_applied": t.times_applied or 0,
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "config": cfg,
    }


def _saved_layout_templates(db: Session) -> List[Dict[str, Any]]:
    out = []
    for item in _json_list(_setting(db, SAVED_LAYOUTS_KEY, "[]")):
        if not isinstance(item, dict) or not isinstance(item.get("layout"), dict):
            continue
        cfg = normalize_config({"layout": {"crop_mode": "split_screen", "layout": item["layout"]}})
        if not cfg.get("layout", {}).get("layout"):
            continue
        out.append({
            "id": f"saved_layout:{item.get('id')}",
            "name": item.get("name") or "Layout salvo",
            "kind": "layout",
            "description": "Salvo no Editor Visual de Layout.",
            "builtin": False,
            "source": "layout_editor",
            "config": cfg,
        })
    return out


def _all_templates(db: Session) -> List[Dict[str, Any]]:
    items: List[Dict[str, Any]] = []
    users = db.query(ClipTemplate).order_by(ClipTemplate.created_at.desc()).all()
    items.extend(_user_template_dict(t) for t in users)
    items.extend(_saved_layout_templates(db))
    for t in builtin_templates():
        t = dict(t)
        t["source"] = "builtin"
        items.append(t)
    favs = set(_favorites(db))
    for t in items:
        t["favorite"] = t["id"] in favs
        t["summary"] = summarize(t["config"])
    return items


def _find_template(db: Session, template_id: str) -> Dict[str, Any]:
    tid = str(template_id or "").strip()
    if tid.startswith("user:"):
        try:
            row = db.query(ClipTemplate).filter(ClipTemplate.id == int(tid.split(":", 1)[1])).first()
        except ValueError:
            row = None
        if row:
            return _user_template_dict(row)
    elif tid.startswith("saved_layout:"):
        for t in _saved_layout_templates(db):
            if t["id"] == tid:
                return t
    else:
        for t in builtin_templates():
            if t["id"] == tid:
                return t
    raise HTTPException(status_code=404, detail="Template não encontrado.")


def _user_row(db: Session, template_id: str) -> ClipTemplate:
    if not str(template_id).startswith("user:"):
        raise HTTPException(status_code=400, detail="Templates prontos da biblioteca não podem ser alterados. Duplique como seu template.")
    try:
        row_id = int(str(template_id).split(":", 1)[1])
    except ValueError:
        raise HTTPException(status_code=404, detail="Template não encontrado.")
    row = db.query(ClipTemplate).filter(ClipTemplate.id == row_id).first()
    if not row:
        raise HTTPException(status_code=404, detail="Template não encontrado.")
    return row


def _ensure_audio_files(cfg: Dict[str, Any]) -> List[str]:
    """Gera as trilhas livres do catálogo que o template usa (se ainda não existem). Retorna avisos."""
    warnings = []
    aud = cfg.get("audio") or {}
    for key, kind in (("bgm_file", "bgm"), ("sfx_intro", "sfx")):
        fn = aud.get(key)
        if fn and not audio_library.ensure_file(fn, kind):
            warnings.append(f"Arquivo de áudio '{fn}' não encontrado; o clipe será renderizado sem ele.")
    return warnings


# ------------------------------------------------------------------
# Templates
# ------------------------------------------------------------------

@router.get("/api/templates")
def list_templates(kind: Optional[str] = None, db: Session = Depends(get_db)):
    all_items = _all_templates(db)
    counts = {k: 0 for k in KINDS}
    for t in all_items:
        counts[t["kind"]] = counts.get(t["kind"], 0) + 1
    items = [t for t in all_items if t["kind"] == kind] if kind in KINDS else all_items
    return {"templates": items, "counts": counts}


@router.post("/api/templates")
def create_template(payload: Dict[str, Any], db: Session = Depends(get_db)):
    name = str(payload.get("name") or "").strip()[:120]
    if not name:
        raise HTTPException(status_code=400, detail="Dê um nome ao template.")

    if payload.get("from_clip_id"):
        clip = db.query(ClipSegment).filter(ClipSegment.id == int(payload["from_clip_id"])).first()
        if not clip:
            raise HTTPException(status_code=404, detail="Clipe não encontrado.")
        ed = _parse_cfg(clip.editor_config_json)
        if isinstance(payload.get("editor_config"), dict):
            ed.update(payload["editor_config"])  # estado atual do formulário (ainda não salvo)
        sections = payload.get("sections") if isinstance(payload.get("sections"), list) else None
        cfg = config_from_clip(ed, str(payload.get("crop_mode") or clip.crop_mode or "split_screen"), sections)
    else:
        cfg = normalize_config(payload.get("config"))

    if not cfg:
        raise HTTPException(status_code=400, detail="Escolha pelo menos uma parte (layout, legenda, efeitos ou trilha) para salvar.")

    kind = infer_kind(cfg)
    row = ClipTemplate(
        name=name,
        kind=kind,
        description=str(payload.get("description") or "").strip()[:300],
        config_json=json.dumps(cfg, ensure_ascii=False),
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    data = _user_template_dict(row)
    data["summary"] = summarize(data["config"])
    data["favorite"] = False
    return {"success": True, "template": data}


@router.patch("/api/templates/{template_id}")
def update_template(template_id: str, payload: Dict[str, Any], db: Session = Depends(get_db)):
    row = _user_row(db, template_id)
    if "name" in payload:
        name = str(payload.get("name") or "").strip()[:120]
        if not name:
            raise HTTPException(status_code=400, detail="O nome não pode ficar vazio.")
        row.name = name
    if "description" in payload:
        row.description = str(payload.get("description") or "").strip()[:300]
    if isinstance(payload.get("config"), dict):
        cfg = normalize_config(payload["config"])
        if not cfg:
            raise HTTPException(status_code=400, detail="Template vazio.")
        row.config_json = json.dumps(cfg, ensure_ascii=False)
        row.kind = infer_kind(cfg)
    db.commit()
    return {"success": True, "template": _user_template_dict(row)}


@router.delete("/api/templates/{template_id}")
def delete_template(template_id: str, db: Session = Depends(get_db)):
    row = _user_row(db, template_id)
    db.delete(row)
    favs = [f for f in _favorites(db) if f != template_id]
    _set_setting(db, FAVORITES_KEY, json.dumps(favs))
    db.commit()
    return {"success": True, "deleted_id": template_id}


@router.post("/api/templates/{template_id}/favorite")
def favorite_template(template_id: str, payload: Optional[Dict[str, Any]] = None, db: Session = Depends(get_db)):
    _find_template(db, template_id)
    favs = _favorites(db)
    want = bool((payload or {}).get("favorite", template_id not in favs))
    if want and template_id not in favs:
        favs.append(template_id)
    if not want:
        favs = [f for f in favs if f != template_id]
    _set_setting(db, FAVORITES_KEY, json.dumps(favs), "Templates favoritos da biblioteca")
    db.commit()
    return {"success": True, "id": template_id, "favorite": want}


_batch_lock = threading.Lock()
_batch_state: Dict[str, Any] = {"running": False, "total": 0, "done": 0, "failed": [], "current": None}


def _render_batch(clip_ids: List[int]) -> None:
    from app.services.editor import VideoEditor

    with _batch_lock:
        _batch_state.update({"running": True, "total": len(clip_ids), "done": 0, "failed": [], "current": None})
    try:
        for cid in clip_ids:
            with _batch_lock:
                _batch_state["current"] = cid
            try:
                with SessionLocal() as sdb:
                    VideoEditor(sdb).render_clip(cid)
            except Exception as exc:
                logger.warning("Render em lote falhou no clipe #%s: %s", cid, exc)
                with _batch_lock:
                    _batch_state["failed"].append({"clip_id": cid, "error": str(exc)[:200]})
            with _batch_lock:
                _batch_state["done"] += 1
    finally:
        with _batch_lock:
            _batch_state.update({"running": False, "current": None})


@router.post("/api/templates/apply")
def apply_template(payload: Dict[str, Any], db: Session = Depends(get_db)):
    """Aplica um template (ou config avulso) em um ou vários clipes."""
    raw_ids = payload.get("clip_ids") or []
    if not isinstance(raw_ids, list) or not raw_ids:
        raise HTTPException(status_code=400, detail="Selecione pelo menos um clipe.")
    try:
        clip_ids = list(dict.fromkeys(int(x) for x in raw_ids))[:MAX_BATCH]
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Lista de clipes inválida.")

    template_id = str(payload.get("template_id") or "")
    if template_id:
        tpl = _find_template(db, template_id)
        cfg = tpl["config"]
    else:
        tpl = None
        cfg = normalize_config(payload.get("config"))
    only = payload.get("sections")
    if isinstance(only, list) and only:
        cfg = {k: v for k, v in cfg.items() if k in only}
    if not cfg:
        raise HTTPException(status_code=400, detail="O template não tem nada para aplicar.")

    warnings = _ensure_audio_files(cfg)

    clips = db.query(ClipSegment).filter(ClipSegment.id.in_(clip_ids)).all()
    if not clips:
        raise HTTPException(status_code=404, detail="Nenhum dos clipes foi encontrado.")
    applied = []
    for clip in clips:
        ed = _parse_cfg(clip.editor_config_json)
        new_ed, new_crop = apply_config(ed, clip.crop_mode or "split_screen", cfg)
        if tpl:
            new_ed["template_id"] = tpl["id"]
            new_ed["template_name"] = tpl["name"]
        clip.editor_config_json = json.dumps(new_ed, ensure_ascii=False)
        clip.crop_mode = new_crop
        applied.append(clip.id)

    if template_id.startswith("user:"):
        row = _user_row(db, template_id)
        row.times_applied = (row.times_applied or 0) + len(applied)
    db.commit()

    re_render = bool(payload.get("re_render"))
    render_ids = [c.id for c in clips if c.status in ("analyzed", "rendered", "scheduled")] if re_render else []
    queued = False
    if render_ids:
        with _batch_lock:
            busy = _batch_state["running"]
        if busy:
            warnings.append("Já existe um render em lote rodando; os clipes foram atualizados e serão renderizados pela esteira.")
        else:
            threading.Thread(target=_render_batch, args=(render_ids,), daemon=True, name="template-batch-render").start()
            queued = True

    missing = sorted(set(clip_ids) - set(applied))
    return {
        "success": True,
        "applied": applied,
        "missing": missing,
        "render_queued": len(render_ids) if queued else 0,
        "warnings": warnings,
    }


@router.get("/api/templates/batch-status")
def batch_render_status():
    with _batch_lock:
        return dict(_batch_state, failed=list(_batch_state["failed"]))


# ------------------------------------------------------------------
# Biblioteca de áudio livre
# ------------------------------------------------------------------

@router.get("/api/audio-library")
def get_audio_library():
    return audio_library.list_library()


@router.post("/api/audio-library/generate")
def generate_audio_library(payload: Optional[Dict[str, Any]] = None):
    if not audio_library.ffmpeg_available():
        raise HTTPException(status_code=400, detail="FFmpeg não encontrado no sistema. Instale o FFmpeg para gerar as trilhas livres.")
    ids = (payload or {}).get("ids")
    if not isinstance(ids, list) or not ids:
        ids = [item["id"] for item in audio_library.AUDIO_CATALOG]
    generated, failed = [], []
    for tid in ids:
        path = audio_library.generate_track(str(tid), force=bool((payload or {}).get("force")))
        (generated if path else failed).append(tid)
    return {"success": not failed, "generated": generated, "failed": failed, "library": audio_library.list_library()}


@router.post("/api/audio-library/upload")
async def upload_audio(kind: str = Form("bgm"), file: UploadFile = File(...)):
    kind = "sfx" if kind == "sfx" else "bgm"
    name = audio_library.safe_audio_filename(file.filename or "audio.mp3")
    if not name.lower().endswith(audio_library.AUDIO_EXTS):
        raise HTTPException(status_code=400, detail="Envie um arquivo de áudio (.mp3, .wav, .m4a, .ogg ou .aac).")
    folder = audio_library.SFX_DIR if kind == "sfx" else audio_library.BGM_DIR
    os.makedirs(folder, exist_ok=True)
    dest = os.path.join(folder, name)
    with open(dest, "wb") as out:
        shutil.copyfileobj(file.file, out)
    return {"success": True, "kind": kind, "filename": name, "size_kb": round(os.path.getsize(dest) / 1024, 1)}


def _audio_path(kind: str, filename: str) -> str:
    folder = audio_library.SFX_DIR if kind == "sfx" else audio_library.BGM_DIR
    safe = os.path.basename(filename)
    path = os.path.join(folder, safe)
    if kind not in ("bgm", "sfx") or not safe.lower().endswith(audio_library.AUDIO_EXTS) or not os.path.isfile(path):
        raise HTTPException(status_code=404, detail="Arquivo de áudio não encontrado.")
    return path


@router.get("/api/audio-library/file/{kind}/{filename}")
def stream_audio(kind: str, filename: str):
    return FileResponse(_audio_path(kind, filename))


@router.delete("/api/audio-library/{kind}/{filename}")
def delete_audio(kind: str, filename: str):
    os.remove(_audio_path(kind, filename))
    return {"success": True, "deleted": os.path.basename(filename)}
