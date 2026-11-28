"""
GANCHO AUTOMÁTICO PARA SHORTS (título + thumbnail + abertura de 2s)

Para cada clipe gera, sem intervenção:
1. Título curto e chamativo (via ViralSEOEngine, com o ângulo escolhido pelo tipo de momento:
   áudio -> reação, fala -> história/curiosidade, visual -> curiosidade) e um texto curto de capa
   (frase falada no pico, ou o título enxuto).
2. Abertura de 2s: o trecho mais impactante do clipe, escolhido por volume + ataque súbito de áudio,
   intensidade da fala (gatilhos, exclamações, ritmo) e o pico do Melhores Momentos (se existir).
   O editor mostra esse trecho primeiro (cold open) e depois o clipe em ordem cronológica.
3. Thumbnail: depois do render, amostra quadros do MP4 final, pontua nitidez, cor, exposição, rosto,
   movimento e volume, guarda as 4 melhores opções e compõe a capa com o texto estilizado.

Tudo fica em editor_config_json["auto_hook"] do clipe. O painel pode editar o texto, trocar a
thumbnail (outra opção, um segundo exato ou imagem própria) e ajustar o início da abertura.
"""

import os
import re
import json
import shutil
import logging
import datetime
import subprocess
import tempfile
import unicodedata
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text as sql_text
from sqlalchemy.orm import Session

from app.database.models import ClipSegment, SourceVideo, SystemSetting

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None

try:
    import cv2
except Exception:  # pragma: no cover
    cv2 = None

logger = logging.getLogger("AutoHookEngine")

THUMBNAILS_DIR = "./data/thumbnails"
HOP = 0.1  # resolução das curvas (s)
MIN_CLIP_FOR_HOOK = 10.0
THUMB_CANDIDATES = 4

TRIGGER_WORDS = [
    "meu deus", "caramba", "nossa", "socorro", "nao acredito", "que isso", "olha isso", "olha",
    "mano", "puts", "caraca", "caralho", "porra", "vish", "eita", "rapaz", "corre", "morri",
    "ganhei", "perdi", "acabou", "pera", "espera", "como assim", "serio",
    "kkk", "kkkk", "haha", "hahaha", "aaa", "aaaa", "oh my god", "what", "no way", "bro", "wtf",
]
STRONG_TRIGGERS = {"meu deus", "socorro", "nao acredito", "que isso", "caralho", "porra", "como assim", "no way", "oh my god", "wtf"}

KIND_TO_ANGLE = {
    "audio": "choque_reacao",
    "speech": "storytelling",
    "visual": "curiosidade",
    "mixed": "curiosidade",
}
CATEGORY_TO_ANGLE = {
    "funny": "choque_reacao",
    "rage": "choque_reacao",
    "scare": "choque_reacao",
    "clutch": "curiosidade",
    "epic": "curiosidade",
    "fail": "choque_reacao",
    "story": "storytelling",
}
KIND_LABELS = {"audio": "áudio", "speech": "fala", "visual": "visual", "mixed": "misto"}


def _strip_accents(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s or "") if unicodedata.category(c) != "Mn")


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", _strip_accents(s).lower()).strip()


def _filter_path(path: str) -> str:
    p = os.path.abspath(path).replace("\\", "/")
    return p.replace(":", "\\:").replace("'", "\\'")


def _load_cfg(clip: ClipSegment) -> Dict[str, Any]:
    try:
        data = json.loads(clip.editor_config_json) if clip.editor_config_json else {}
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cfg(clip: ClipSegment, cfg: Dict[str, Any]) -> None:
    clip.editor_config_json = json.dumps(cfg, ensure_ascii=False)


def _setting(db: Session, key: str, default: str) -> str:
    try:
        row = db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if row and row.value is not None and str(row.value).strip():
            return str(row.value).strip()
    except Exception:
        pass
    return default


def auto_hook_default_enabled(db: Session) -> bool:
    return _setting(db, "AUTO_HOOK_ENABLED", "true").lower() not in ("0", "false", "no", "off", "nao", "não")


def auto_hook_seconds(db: Session) -> float:
    try:
        return max(1.5, min(4.0, float(_setting(db, "AUTO_HOOK_SECONDS", "2.0"))))
    except ValueError:
        return 2.0


def hook_enabled_for(db: Session, ed_cfg: Dict[str, Any]) -> bool:
    """Abertura ligada? Escolha do clipe vence; sem escolha, vale o padrão global (ligado)."""
    if "hook_enabled" in ed_cfg and ed_cfg.get("hook_enabled") is not None:
        return bool(ed_cfg.get("hook_enabled"))
    return auto_hook_default_enabled(db)


def thumb_file(clip_id: int, kind: str, idx: Optional[int] = None) -> str:
    names = {
        "final": f"thumb_{clip_id}.jpg",
        "base": f"thumbbase_{clip_id}.jpg",
        "upload": f"thumbup_{clip_id}.jpg",
        "cand": f"thumbcand_{clip_id}_{idx}.jpg",
    }
    return os.path.join(THUMBNAILS_DIR, names[kind])


def map_to_cut_timeline(t_rel: float, clip_start: float, kept: Optional[List[Tuple[float, float]]]) -> float:
    """Converte segundo relativo ao início do clipe para a linha do tempo depois do corte de silêncios."""
    if not kept:
        return t_rel
    abs_t = clip_start + t_rel
    acc = 0.0
    for s, e in kept:
        if abs_t < s:
            return acc
        if abs_t <= e:
            return acc + (abs_t - s)
        acc += e - s
    return acc


def wrap_lines(text: str, max_chars: int = 14, max_lines: int = 3) -> List[str]:
    words = text.split()
    lines: List[str] = []
    cur = ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if len(cand) <= max_chars or not cur:
            cur = cand
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) > max_lines:
        lines = lines[:max_lines]
        lines[-1] = lines[-1].rstrip(".,!?") + "…"
    return lines


class AutoHookEngine:
    def __init__(self, db: Session):
        self.db = db
        os.makedirs(THUMBNAILS_DIR, exist_ok=True)

    # ------------------------------------------------------------------ dados de apoio
    def _moment_hint(self, clip: ClipSegment) -> Optional[Dict[str, Any]]:
        """Pico/tipo do detector de Melhores Momentos (tabela video_moments), quando existir."""
        try:
            rows = self.db.execute(
                sql_text(
                    "SELECT kind, peak_time, score, category, clip_id FROM video_moments "
                    "WHERE video_id = :vid AND end_time > :s AND start_time < :e "
                    "ORDER BY (clip_id = :cid) DESC, score DESC LIMIT 1"
                ),
                {"vid": clip.video_id, "s": float(clip.start_time), "e": float(clip.end_time), "cid": clip.id},
            ).fetchall()
        except Exception:
            try:
                self.db.rollback()
            except Exception:
                pass
            rows = []
        if rows:
            kind, peak, score, category, _cid = rows[0]
            return {"kind": kind or "mixed", "peak_time": float(peak) if peak is not None else None,
                    "score": int(score or 0), "category": category}
        sb = str(clip.suggested_by or "")
        if sb.startswith("moments:"):
            return {"kind": sb.split(":", 1)[1] or "mixed", "peak_time": None, "score": 0, "category": clip.category}
        return None

    def _clip_words(self, clip: ClipSegment) -> List[Dict[str, Any]]:
        try:
            from app.services.transcriber import resolve_clip_words
            words, _src, _lang = resolve_clip_words(self.db, clip, auto_transcribe=False)
            return words or []
        except Exception as exc:
            logger.debug("Sem palavras para clipe #%s: %s", clip.id, exc)
            return []

    def _audio_db_curve(self, video_path: str, start: float, duration: float) -> Optional["np.ndarray"]:
        if np is None or not video_path or not os.path.exists(video_path):
            return None
        sr = 8000
        cmd = [
            "ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{duration:.3f}", "-i", video_path,
            "-vn", "-ac", "1", "-ar", str(sr), "-f", "s16le", "pipe:1",
        ]
        try:
            res = subprocess.run(cmd, capture_output=True, timeout=120)
        except Exception:
            return None
        if res.returncode != 0 or not res.stdout:
            return None
        samples = np.frombuffer(res.stdout, dtype=np.int16).astype(np.float32) / 32768.0
        hop = int(sr * HOP)
        n = len(samples) // hop
        if n < 5:
            return None
        frames = samples[: n * hop].reshape(n, hop)
        rms = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-10)
        return 20.0 * np.log10(rms + 1e-6)

    @staticmethod
    def _z(x: "np.ndarray") -> "np.ndarray":
        med = float(np.median(x))
        mad = float(np.median(np.abs(x - med))) * 1.4826
        scale = max(mad, float(np.std(x)) * 0.5, 1e-3)
        return np.clip((x - med) / scale, -3.0, 4.0)

    def _speech_curve(self, words: List[Dict[str, Any]], clip_start: float, n: int) -> Tuple["np.ndarray", Dict[int, str]]:
        curve = np.zeros(n, dtype=np.float32)
        tags: Dict[int, str] = {}
        if not words:
            return curve, tags
        norm_words = []
        for w in words:
            try:
                ws = float(w.get("start", 0)) - clip_start
                we = float(w.get("end", ws + 0.2)) - clip_start
            except Exception:
                continue
            raw = str(w.get("word") or w.get("text") or "")
            norm_words.append((ws, we, raw, _norm(raw)))
        for i, (ws, we, raw, nw) in enumerate(norm_words):
            b = int(max(0, min(n - 1, ws / HOP)))
            curve[b] += 0.25  # densidade de fala
            if "!" in raw or "?" in raw:
                curve[b] += 0.6
                tags.setdefault(b, "exclamação")
            if raw.isupper() and len(raw) > 2:
                curve[b] += 0.5
            bigram = f"{nw} {norm_words[i + 1][3]}" if i + 1 < len(norm_words) else nw
            hit = None
            for trig in TRIGGER_WORDS:
                if bigram.startswith(trig) or nw == trig:
                    hit = trig
                    break
            if hit:
                curve[b] += 1.3 if hit in STRONG_TRIGGERS else 0.6
                tags[b] = f'fala "{hit}"'
            if re.fullmatch(r"(k{3,}|(ha){2,}|a{3,})", nw or ""):
                curve[b] += 1.0
                tags[b] = "risada/grito"
        # suaviza ~0.5s
        k = np.ones(5, dtype=np.float32) / 5.0
        return np.convolve(curve, k, mode="same"), tags

    # ------------------------------------------------------------------ janela de abertura
    def _pick_window(self, clip: ClipSegment, video: SourceVideo, words: List[Dict[str, Any]],
                     moment: Optional[Dict[str, Any]], hook_dur: float) -> Dict[str, Any]:
        start = float(clip.start_time)
        duration = float(clip.end_time) - start
        fallback_s = max(0.0, min(duration - hook_dur, duration * 0.62))
        result = {"start": round(fallback_s, 2), "end": round(fallback_s + hook_dur, 2),
                  "score": 0, "reasons": ["meio do clímax (sem sinais suficientes)"], "source": "fallback"}
        if np is None or duration < MIN_CLIP_FOR_HOOK:
            return result

        n = int(duration / HOP)
        audio = self._audio_db_curve(video.video_path or "", start, duration)
        if audio is not None:
            audio = np.pad(audio, (0, max(0, n - len(audio))), mode="edge")[:n]
        speech, speech_tags = self._speech_curve(words, start, n)

        combined = np.zeros(n, dtype=np.float32)
        a_z = onset_z = None
        if audio is not None:
            sm = np.convolve(audio, np.ones(3) / 3.0, mode="same")
            a_z = self._z(sm)
            onset = np.maximum(0.0, sm - np.concatenate([np.full(5, sm[0]), sm[:-5]]))  # subida em 0.5s
            onset_z = self._z(onset)
            combined += 0.55 * a_z + 0.35 * onset_z
        if speech.any():
            combined += 0.8 * self._z(speech)
        peak_rel = None
        if moment and moment.get("peak_time") is not None:
            peak_rel = float(moment["peak_time"]) - start
            if 0 <= peak_rel <= duration:
                idx = np.arange(n) * HOP
                combined += 1.2 * np.exp(-0.5 * ((idx - peak_rel) / 1.2) ** 2)

        if not combined.any():
            return result

        win = max(1, int(round(hook_dur / HOP)))
        # Não usa o começo (o clipe já começa ali) nem o finalzinho.
        lo = int(max(hook_dur + 1.0, 3.0) / HOP)
        hi = n - win - int(0.3 / HOP)
        if hi <= lo:
            return result
        csum = np.concatenate([[0.0], np.cumsum(combined)])
        means = (csum[lo + win: hi + win + 1] - csum[lo: hi + 1]) / win
        # pico dentro da janela também conta (golpe curto e forte)
        peaks = np.array([combined[i: i + win].max() for i in range(lo, hi + 1)])
        scores = means + 0.4 * peaks
        best = int(np.argmax(scores)) + lo

        # Pequeno recuo para pegar a "entrada" do pico, não o meio dele
        local = combined[best: best + win]
        peak_off = int(np.argmax(local)) if len(local) else 0
        if peak_off < int(0.4 / HOP):
            best = max(lo, best - int(0.4 / HOP))
        s_rel = best * HOP

        # Encaixa no começo de uma palavra (não corta fala no meio)
        for w in words:
            try:
                ws = float(w.get("start", 0)) - start
            except Exception:
                continue
            if s_rel - 0.45 <= ws <= s_rel + 0.2:
                s_rel = max(lo * HOP, ws - 0.05)
                break
        s_rel = round(max(0.0, min(duration - hook_dur, s_rel)), 2)

        reasons: List[str] = []
        b0, b1 = int(s_rel / HOP), int((s_rel + hook_dur) / HOP)
        if a_z is not None and a_z[b0:b1].size and float(a_z[b0:b1].max()) > 1.2:
            reasons.append("pico de volume")
        if onset_z is not None and onset_z[b0:b1].size and float(onset_z[b0:b1].max()) > 1.5:
            reasons.append("som súbito")
        for b in range(b0, b1):
            if b in speech_tags and speech_tags[b] not in reasons:
                reasons.append(speech_tags[b])
        if peak_rel is not None and s_rel - 1.0 <= peak_rel <= s_rel + hook_dur + 1.0:
            reasons.append(f"pico do Melhores Momentos ({KIND_LABELS.get(moment.get('kind'), 'misto')})")
        if not reasons:
            reasons.append("trecho mais intenso do clipe")

        top = float(scores.max())
        score = int(max(1, min(99, 50 + top * 14)))
        return {"start": s_rel, "end": round(s_rel + hook_dur, 2), "score": score,
                "reasons": reasons[:4], "source": "auto"}

    # ------------------------------------------------------------------ título e texto da capa
    def _overlay_from_words(self, words: List[Dict[str, Any]], clip_start: float, s_rel: float, e_rel: float) -> str:
        picked = []
        for w in words:
            try:
                ws = float(w.get("start", 0)) - clip_start
            except Exception:
                continue
            if s_rel - 0.6 <= ws <= e_rel + 0.8:
                raw = str(w.get("word") or w.get("text") or "").strip()
                if raw:
                    picked.append(raw)
        phrase = re.sub(r"\s+", " ", " ".join(picked)).strip(" ,.;:-")
        letters = re.sub(r"[^A-Za-zÀ-ÿ]", "", phrase)
        if len(letters) < 4 or len(phrase.split()) > 7:
            return ""
        return f"“{phrase.upper()}”"

    @staticmethod
    def _overlay_from_title(title: str, streamer: str = "") -> str:
        t = re.sub(r"[\U0001F000-\U0001FFFF☀-➿]", "", title or "").strip()
        t = re.sub(r"#\S+", "", t).strip()
        if streamer:
            t = re.sub(rf"^\s*{re.escape(streamer)}\s*[:\-–|]\s*", "", t, flags=re.IGNORECASE)
        t = re.split(r"\s[|–\-]\s", t)[0].strip()
        if len(t) > 34:
            cut = t[:34].rsplit(" ", 1)[0]
            t = cut if len(cut) >= 12 else t[:34]
        return t.upper().strip(" ,.;:")

    def _make_titles(self, clip: ClipSegment, moment: Optional[Dict[str, Any]], words: List[Dict[str, Any]],
                     window: Dict[str, Any]) -> Dict[str, Any]:
        kind = (moment or {}).get("kind") or ""
        angle = KIND_TO_ANGLE.get(kind) or CATEGORY_TO_ANGLE.get((clip.category or "").lower()) or "curiosidade"
        seo: Dict[str, Any] = {}
        try:
            from app.services.seo_engine import ViralSEOEngine, _clean_streamer_name
            seo = ViralSEOEngine(self.db).generate_for_clip(clip, prefer_llm=True, style_angle=angle,
                                                            variation_nonce=clip.id or 1)
            streamer = _clean_streamer_name(clip.video.channel.name if (clip.video and clip.video.channel) else "")
        except Exception as exc:
            logger.warning("SEO do gancho falhou para clipe #%s: %s", clip.id, exc)
            streamer = ""
        title = str(seo.get("title") or clip.title or "").strip()[:100]
        overlay = self._overlay_from_words(words, float(clip.start_time), window["start"], window["end"])
        if not overlay:
            overlay = self._overlay_from_title(title, streamer)
        return {"title": title, "overlay_text": overlay[:60], "angle": angle, "seo": seo}

    # ------------------------------------------------------------------ API principal
    def needs_refresh(self, clip: ClipSegment) -> bool:
        hook = _load_cfg(clip).get("auto_hook") or {}
        if not hook.get("generated_at"):
            return True
        return (abs(float(hook.get("clip_start", -1)) - float(clip.start_time)) > 0.05
                or abs(float(hook.get("clip_end", -1)) - float(clip.end_time)) > 0.05)

    def ensure(self, clip: ClipSegment) -> Dict[str, Any]:
        if self.needs_refresh(clip):
            return self.prepare(clip)
        return _load_cfg(clip).get("auto_hook") or {}

    def prepare(self, clip: ClipSegment, regenerate_title: bool = True, keep_manual_window: bool = True,
                commit: bool = False, unlock: bool = False) -> Dict[str, Any]:
        """Gera (ou atualiza) título, texto da capa e janela de abertura do clipe.
        unlock=True (botão "Gerar de novo") descarta título/texto editados à mão."""
        cfg = _load_cfg(clip)
        hook = dict(cfg.get("auto_hook") or {})
        if unlock:
            hook.pop("title_locked", None)
            hook.pop("overlay_locked", None)
        video = clip.video or self.db.query(SourceVideo).filter(SourceVideo.id == clip.video_id).first()
        hook_dur = auto_hook_seconds(self.db)
        moment = self._moment_hint(clip)
        words = self._clip_words(clip)

        same_bounds = (abs(float(hook.get("clip_start", -1)) - float(clip.start_time)) <= 0.05
                       and abs(float(hook.get("clip_end", -1)) - float(clip.end_time)) <= 0.05)
        if keep_manual_window and same_bounds and hook.get("window_source") == "manual" and hook.get("start") is not None:
            window = {"start": float(hook["start"]), "end": float(hook["start"]) + hook_dur,
                      "score": hook.get("score", 0), "reasons": ["início escolhido no painel"], "source": "manual"}
        else:
            window = self._pick_window(clip, video, words, moment, hook_dur) if video else {
                "start": 0.0, "end": hook_dur, "score": 0, "reasons": [], "source": "fallback"}

        hook.update({
            "start": window["start"],
            "end": window["end"],
            "duration": hook_dur,
            "score": window.get("score", 0),
            "reasons": window.get("reasons", []),
            "window_source": window.get("source", "auto"),
            "moment_kind": (moment or {}).get("kind"),
            "clip_start": float(clip.start_time),
            "clip_end": float(clip.end_time),
        })

        if regenerate_title or not hook.get("title"):
            titles = self._make_titles(clip, moment, words, window)
            hook["angle"] = titles["angle"]
            if not hook.get("overlay_locked"):
                hook["overlay_text"] = titles["overlay_text"]
            if not hook.get("title_locked"):
                hook["title"] = titles["title"]
                if titles["title"]:
                    clip.title = titles["title"][:240]
            seo = titles.get("seo") or {}
            if seo and not str(cfg.get("seo_description") or "").strip():
                cfg["seo_description"] = seo.get("description", "")
                cfg["seo_tags"] = seo.get("tags_csv", "")
                cfg["seo_hashtags"] = seo.get("hashtags_str", "")
            if not (clip.hook_text or "").strip() and hook.get("overlay_text"):
                clip.hook_text = hook["overlay_text"].strip("“”")[:280]

        hook["generated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        cfg["auto_hook"] = hook
        _save_cfg(clip, cfg)
        if commit:
            self.db.commit()
        return hook

    def set_manual_start(self, clip: ClipSegment, start_rel: Optional[float]) -> Dict[str, Any]:
        cfg = _load_cfg(clip)
        hook = dict(cfg.get("auto_hook") or {})
        dur = auto_hook_seconds(self.db)
        if start_rel is None:
            hook["window_source"] = "auto"
            cfg["auto_hook"] = hook
            _save_cfg(clip, cfg)
            return self.prepare(clip, regenerate_title=False, keep_manual_window=False)
        clip_len = float(clip.end_time) - float(clip.start_time)
        s = round(max(0.0, min(clip_len - dur, float(start_rel))), 2)
        hook.update({"start": s, "end": round(s + dur, 2), "duration": dur, "window_source": "manual",
                     "reasons": ["início escolhido no painel"],
                     "clip_start": float(clip.start_time), "clip_end": float(clip.end_time)})
        hook.setdefault("generated_at", datetime.datetime.now(datetime.timezone.utc).isoformat())
        cfg["auto_hook"] = hook
        _save_cfg(clip, cfg)
        return hook

    def teaser_window(self, clip: ClipSegment, kept: Optional[List[Tuple[float, float]]],
                      eff_duration: float) -> Optional[Tuple[float, float]]:
        """Janela da abertura na linha do tempo do render (já com silêncios cortados)."""
        hook = _load_cfg(clip).get("auto_hook") or {}
        if hook.get("start") is None:
            return None
        dur = float(hook.get("duration") or auto_hook_seconds(self.db))
        s = map_to_cut_timeline(float(hook["start"]), float(clip.start_time), kept)
        s = max(0.0, min(eff_duration - dur, s))
        return round(s, 3), round(s + dur, 3)

    # ------------------------------------------------------------------ thumbnail
    def _grab_frame(self, video_path: str, t: float, out_path: str) -> bool:
        res = subprocess.run(
            ["ffmpeg", "-y", "-v", "error", "-ss", f"{max(0.0, t):.3f}", "-i", video_path,
             "-frames:v", "1", "-q:v", "2", out_path],
            capture_output=True, timeout=30,
        )
        return res.returncode == 0 and os.path.exists(out_path) and os.path.getsize(out_path) > 0

    def _face_detector(self):
        try:
            from app.services.facecam_detector import FacecamDetector
            det = FacecamDetector()
            yunet = None
            if det.yunet_model_path and hasattr(cv2, "FaceDetectorYN"):
                yunet = cv2.FaceDetectorYN.create(det.yunet_model_path, "", (640, 360), 0.55, 0.3, 5000)
            return det, yunet
        except Exception:
            return None, None

    def _score_frames(self, rendered_path: str, times: List[float], focus_t: Optional[float]) -> List[Dict[str, Any]]:
        if cv2 is None or np is None:
            return [{"time": t, "score": 0.0, "img": None} for t in times]
        cap = cv2.VideoCapture(rendered_path)
        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        det, yunet = self._face_detector()
        audio = self._audio_db_curve(rendered_path, 0.0, max(times) + 1.0) if times else None
        a_z = self._z(audio) if audio is not None and len(audio) > 5 else None
        out = []
        for t in times:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(t * fps))
            ok, frame = cap.read()
            if not ok or frame is None:
                continue
            ok2, nxt = cap.read()
            small = cv2.resize(frame, (270, 480))
            gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
            sharp = float(cv2.Laplacian(gray, cv2.CV_64F).var())
            b, g, r = [c.astype(np.float32) for c in cv2.split(small)]
            rg, yb = np.abs(r - g), np.abs(0.5 * (r + g) - b)
            colorful = float(np.sqrt(rg.std() ** 2 + yb.std() ** 2) + 0.3 * np.sqrt(rg.mean() ** 2 + yb.mean() ** 2))
            bright = float(gray.mean())
            contrast = float(gray.std())
            motion = 0.0
            if ok2 and nxt is not None:
                g2 = cv2.cvtColor(cv2.resize(nxt, (270, 480)), cv2.COLOR_BGR2GRAY)
                motion = float(np.mean(cv2.absdiff(gray, g2)))
            face = 0.0
            if det is not None:
                try:
                    faces = det._detect_faces_in_frame(frame, yunet_det=yunet)
                    if faces:
                        h = frame.shape[0]
                        face = max(min(1.0, (fh / h) / 0.25) * conf for (_x, _y, _w, fh, conf) in faces)
                except Exception:
                    pass
            loud = 0.0
            if a_z is not None:
                i = int(t / HOP)
                if 0 <= i < len(a_z):
                    loud = float(a_z[max(0, i - 3): i + 4].max())
            score = (
                min(1.0, np.log1p(sharp) / 7.0) * 2.0
                + min(1.0, colorful / 70.0) * 1.4
                + min(1.0, contrast / 60.0) * 0.8
                + face * 2.2
                + min(1.0, motion / 18.0) * 0.6
                + max(0.0, loud) * 0.35
                - (1.5 if bright < 35 or bright > 225 else 0.0)
            )
            if focus_t is not None:
                score += 1.0 * float(np.exp(-0.5 * ((t - focus_t) / 1.5) ** 2))
            out.append({"time": round(t, 2), "score": round(float(score), 3), "img": frame})
        cap.release()
        return out

    def compose_thumbnail(self, base_path: str, text: str, out_path: str) -> bool:
        """Frame + texto grande estilizado (linhas alternando branco/amarelo com contorno)."""
        text = (text or "").strip()
        vf = ["scale=1080:1920:force_original_aspect_ratio=increase", "crop=1080:1920",
              "eq=contrast=1.08:saturation=1.22:brightness=0.01", "unsharp=5:5:0.6"]
        tmp_files: List[str] = []
        try:
            if text:
                lines = wrap_lines(text, max_chars=14, max_lines=3)
                longest = max(len(l) for l in lines) if lines else 10
                size = 118 if longest <= 9 else (100 if longest <= 12 else 86)
                gap = int(size * 1.18)
                y0 = 300
                font = "Montserrat"
                try:
                    from app.services.subtitles import resolve_system_font
                    font = resolve_system_font("auto")
                except Exception:
                    pass
                # faixa escura atrás do texto para leitura em qualquer frame
                band_h = gap * len(lines) + 70
                vf.append(f"drawbox=x=0:y={y0 - 40}:w=iw:h={band_h}:color=black@0.42:t=fill")
                for i, line in enumerate(lines):
                    fd, path = tempfile.mkstemp(suffix=".txt", prefix="hook_")
                    with os.fdopen(fd, "w", encoding="utf-8") as fh:
                        fh.write(line)
                    tmp_files.append(path)
                    color = "#FFE600" if i % 2 == 1 or len(lines) == 1 else "white"
                    vf.append(
                        f"drawtext=font='{font}':textfile='{_filter_path(path)}':fontsize={size}:fontcolor={color}:"
                        f"borderw=9:bordercolor=black:shadowcolor=black@0.7:shadowx=5:shadowy=6:"
                        f"x=(w-text_w)/2:y={y0 + i * gap}"
                    )
            cmd = ["ffmpeg", "-y", "-v", "error", "-i", base_path, "-vf", ",".join(vf), "-frames:v", "1", "-q:v", "2", out_path]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
            if res.returncode != 0 and text:
                # ffmpeg sem fontconfig: tenta sem escolher a fonte
                cmd[cmd.index("-vf") + 1] = ",".join(vf).replace(f"font='{font}':", "")
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=40)
            if res.returncode != 0:
                logger.warning("Falha ao compor thumbnail: %s", (res.stderr or "")[-300:])
                return False
            return os.path.exists(out_path) and os.path.getsize(out_path) > 0
        finally:
            for p in tmp_files:
                try:
                    os.remove(p)
                except OSError:
                    pass

    def build_thumbnails(self, clip: ClipSegment, rendered_path: str, out_path: str,
                         body_offset: float, eff_duration: float) -> Dict[str, Any]:
        """
        Escolhe e compõe a thumbnail a partir do MP4 renderizado.
        body_offset = duração da abertura (os quadros dela têm o selo TEASER, então ficam de fora).
        """
        cfg = _load_cfg(clip)
        hook = dict(cfg.get("auto_hook") or {})
        total = max(1.0, eff_duration)
        lo = min(total - 0.5, body_offset + 0.4)
        hi = max(lo + 0.1, total - 0.6)
        n = 16
        times = [lo + (hi - lo) * i / (n - 1) for i in range(n)]
        focus = None
        if hook.get("start") is not None:
            focus = body_offset + float(hook["start"]) + 0.6
            times += [focus - 0.4, focus, focus + 0.5, focus + 1.0]
        times = sorted({round(min(hi, max(lo, t)), 2) for t in times})

        scored = self._score_frames(rendered_path, times, focus)
        scored.sort(key=lambda d: d["score"], reverse=True)
        picks: List[Dict[str, Any]] = []
        for d in scored:
            if all(abs(d["time"] - p["time"]) >= 1.2 for p in picks):
                picks.append(d)
            if len(picks) >= THUMB_CANDIDATES:
                break

        cands = []
        for i, d in enumerate(picks):
            path = thumb_file(clip.id, "cand", i)
            ok = False
            if d.get("img") is not None and cv2 is not None:
                ok = bool(cv2.imwrite(path, d["img"], [int(cv2.IMWRITE_JPEG_QUALITY), 92]))
            if not ok:
                ok = self._grab_frame(rendered_path, d["time"], path)
            if ok:
                cands.append({"index": i, "time": d["time"], "score": d["score"]})
        for i in range(len(cands), THUMB_CANDIDATES):
            stale = thumb_file(clip.id, "cand", i)
            if os.path.exists(stale):
                os.remove(stale)

        choice = hook.get("thumb_choice") or {"mode": "auto"}
        base = thumb_file(clip.id, "base")
        upload = thumb_file(clip.id, "upload")
        if choice.get("mode") == "upload" and os.path.exists(upload):
            shutil.copyfile(upload, base)
        elif choice.get("mode") == "time" and choice.get("time") is not None:
            if not self._grab_frame(rendered_path, min(total - 0.1, float(choice["time"])), base):
                choice = {"mode": "auto"}
        if choice.get("mode") not in ("upload", "time"):
            if cands:
                shutil.copyfile(thumb_file(clip.id, "cand", 0), base)
                choice = {"mode": "auto", "time": cands[0]["time"]}
            elif not self._grab_frame(rendered_path, total / 2.0, base):
                return {"success": False}

        text = hook.get("overlay_text", "") if hook.get("thumb_text", True) else ""
        ok = self.compose_thumbnail(base, text, out_path)
        if not ok:
            shutil.copyfile(base, out_path)
        hook["thumb_candidates"] = cands
        hook["thumb_choice"] = choice
        hook["body_offset"] = round(body_offset, 3)
        hook["render_duration"] = round(total, 3)
        cfg["auto_hook"] = hook
        _save_cfg(clip, cfg)
        return {"success": True, "candidates": cands, "choice": choice}

    def recompose(self, clip: ClipSegment) -> bool:
        """Refaz só a capa (texto novo ou outra imagem) sem renderizar o vídeo de novo."""
        cfg = _load_cfg(clip)
        hook = dict(cfg.get("auto_hook") or {})
        base = thumb_file(clip.id, "base")
        choice = hook.get("thumb_choice") or {"mode": "auto"}
        rendered = clip.clip_path if clip.clip_path and os.path.exists(clip.clip_path) else None
        if choice.get("mode") == "upload" and os.path.exists(thumb_file(clip.id, "upload")):
            shutil.copyfile(thumb_file(clip.id, "upload"), base)
        elif choice.get("mode") == "candidate":
            src = thumb_file(clip.id, "cand", int(choice.get("index", 0)))
            if os.path.exists(src):
                shutil.copyfile(src, base)
        elif choice.get("mode") == "time" and rendered and choice.get("time") is not None:
            self._grab_frame(rendered, float(choice["time"]), base)
        if not os.path.exists(base):
            if not rendered:
                return False
            self._grab_frame(rendered, float(hook.get("render_duration") or clip.duration or 2) / 2.0, base)
        out = thumb_file(clip.id, "final")
        text = hook.get("overlay_text", "") if hook.get("thumb_text", True) else ""
        tmp = out + ".tmp.jpg"
        ok = self.compose_thumbnail(base, text, tmp)
        if not ok:
            shutil.copyfile(base, tmp)
        os.replace(tmp, out)
        clip.thumbnail_path = out
        return True

    def choose_thumbnail(self, clip: ClipSegment, candidate: Optional[int] = None, time: Optional[float] = None,
                         upload_bytes: Optional[bytes] = None) -> Dict[str, Any]:
        cfg = _load_cfg(clip)
        hook = dict(cfg.get("auto_hook") or {})
        if upload_bytes:
            ext = ".png" if upload_bytes[:4] == b"\x89PNG" else (".webp" if upload_bytes[:4] == b"RIFF" else ".jpg")
            fd, raw_path = tempfile.mkstemp(suffix=ext, prefix="thumbup_")
            with os.fdopen(fd, "wb") as fh:
                fh.write(upload_bytes)
            try:
                res = subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", "-i", raw_path, "-frames:v", "1", "-q:v", "2",
                     thumb_file(clip.id, "upload")],
                    capture_output=True, timeout=30,
                )
            finally:
                os.remove(raw_path)
            if res.returncode != 0:
                raise ValueError("Não consegui ler a imagem enviada.")
            choice = {"mode": "upload"}
        elif candidate is not None:
            cands = hook.get("thumb_candidates") or []
            match = next((c for c in cands if int(c.get("index", -1)) == int(candidate)), None)
            if not match:
                raise ValueError("Opção de thumbnail não encontrada. Renderize o clipe primeiro.")
            # guarda como tempo: sobrevive a um novo render
            choice = {"mode": "time", "time": match["time"]}
            src = thumb_file(clip.id, "cand", int(candidate))
            if os.path.exists(src):
                shutil.copyfile(src, thumb_file(clip.id, "base"))
                hook["thumb_choice"] = choice
                cfg["auto_hook"] = hook
                _save_cfg(clip, cfg)
                self._recompose_from_base(clip, hook)
                return hook
        elif time is not None:
            choice = {"mode": "time", "time": round(max(0.0, float(time)), 2)}
        else:
            choice = {"mode": "auto"}
            cands = hook.get("thumb_candidates") or []
            if cands:
                choice["time"] = cands[0]["time"]
                src = thumb_file(clip.id, "cand", 0)
                if os.path.exists(src):
                    shutil.copyfile(src, thumb_file(clip.id, "base"))
            hook["thumb_choice"] = choice
            cfg["auto_hook"] = hook
            _save_cfg(clip, cfg)
            self._recompose_from_base(clip, hook)
            return hook
        hook["thumb_choice"] = choice
        cfg["auto_hook"] = hook
        _save_cfg(clip, cfg)
        self.recompose(clip)
        return hook

    def _recompose_from_base(self, clip: ClipSegment, hook: Dict[str, Any]) -> None:
        out = thumb_file(clip.id, "final")
        tmp = out + ".tmp.jpg"
        text = hook.get("overlay_text", "") if hook.get("thumb_text", True) else ""
        if not self.compose_thumbnail(thumb_file(clip.id, "base"), text, tmp):
            shutil.copyfile(thumb_file(clip.id, "base"), tmp)
        os.replace(tmp, out)
        clip.thumbnail_path = out


def serialize_hook(db: Session, clip: ClipSegment) -> Dict[str, Any]:
    cfg = _load_cfg(clip)
    hook = cfg.get("auto_hook") or {}

    def _url(path: str) -> Optional[str]:
        if not os.path.exists(path):
            return None
        return f"/media/thumbnails/{os.path.basename(path)}?v={int(os.path.getmtime(path))}"

    cands = []
    for c in hook.get("thumb_candidates") or []:
        u = _url(thumb_file(clip.id, "cand", int(c.get("index", 0))))
        if u:
            cands.append({**c, "url": u})
    return {
        "enabled": hook_enabled_for(db, cfg),
        "generated": bool(hook.get("generated_at")),
        "title": hook.get("title") or clip.title,
        "overlay_text": hook.get("overlay_text", ""),
        "thumb_text": hook.get("thumb_text", True),
        "start": hook.get("start"),
        "end": hook.get("end"),
        "duration": hook.get("duration") or auto_hook_seconds(db),
        "score": hook.get("score", 0),
        "reasons": hook.get("reasons", []),
        "window_source": hook.get("window_source", "auto"),
        "moment_kind": hook.get("moment_kind"),
        "angle": hook.get("angle"),
        "body_offset": hook.get("body_offset"),
        "thumb_choice": hook.get("thumb_choice") or {"mode": "auto"},
        "candidates": cands,
        "thumbnail_url": _url(clip.thumbnail_path) if clip.thumbnail_path else None,
        "has_upload": os.path.exists(thumb_file(clip.id, "upload")),
    }
