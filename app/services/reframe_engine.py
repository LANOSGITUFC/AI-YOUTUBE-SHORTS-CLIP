"""
REFRAME INTELIGENTE 16:9 -> 9:16 (segue rosto e ação automaticamente)

Como funciona
-------------
1. **Leitura do trecho** (OpenCV): o trecho do clipe é decodificado em sequência.
   - Todo quadro (até ~15 por segundo) gera uma miniatura cinza 64×36 usada só para
     detectar **cortes de cena** com precisão de quadro (histograma + diferença média).
   - Em ~4 amostras por segundo roda a análise completa: rostos (YuNet/Haar do
     `FacecamDetector`), mapa de movimento (diferença entre amostras) e mapa de
     "atividade visual" (bordas/textura, via Sobel).

2. **Ponto de interesse por amostra**, em ordem de prioridade:
   - **Rosto(s)**: o rosto principal ganha por tamanho × confiança × quanto ele se mexe
     (quem fala/gesticula se mexe mais), com bônus de continuidade para não trocar de
     pessoa à toa. Dois rostos que cabem juntos na janela 9:16 são enquadrados juntos.
     A facecam fixa de live (rosto pequeno, parado num canto do quadro) é reconhecida
     como *overlay* e ignorada: aí o enquadramento segue a gameplay.
   - **Ação**: a janela 9:16 é colocada onde ela cobre a maior quantidade de movimento
     (soma deslizante do perfil de movimento por coluna).
   - **Fallback**: sem rosto nem ação, a janela vai para o ponto de maior atividade
     visual (bordas), com leve viés para o centro.

3. **Câmera virtual suave** (por cena, sem misturar cenas diferentes):
   filtro de mediana (tira detecções soltas) → zona morta (a câmera só anda quando o
   alvo sai da área central, como um operador humano) → suavização gaussiana de fase
   zero → limite de velocidade e de aceleração. Nos cortes de cena a janela troca na
   hora (corte seco, que é natural), nunca "varre" a tela.

4. **Keyframes enxutos** (Ramer–Douglas–Peucker) viram uma expressão FFmpeg
   `crop=x='f(t)'` com árvore binária de `if()` (profundidade log2(N)), então o render
   segue a trajetória quadro a quadro sem gerar arquivos intermediários.

A mesma trajetória é devolvida ao painel, que desenha a prévia ao vivo (vídeo original
com a janela 9:16 andando + o Short recortado) antes de renderizar.
"""

from __future__ import annotations

import logging
import math
import os
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import cv2
    import numpy as np
except ImportError:  # pragma: no cover - ambiente sem OpenCV
    cv2 = None
    np = None

logger = logging.getLogger("ReframeEngine")

TRACK_VERSION = 1
OUT_W, OUT_H = 1080, 1920
TARGET_ASPECT = 9.0 / 16.0

# Perfis de suavidade: sigma (s) da gaussiana, zona morta (fração da largura da fonte),
# velocidade máxima (fração da largura por segundo) e aceleração máxima (fração/s²).
SMOOTHING_PROFILES: Dict[str, Dict[str, float]] = {
    "smooth":   {"sigma": 1.10, "deadzone": 0.055, "vmax": 0.22, "amax": 0.45},
    "balanced": {"sigma": 0.65, "deadzone": 0.040, "vmax": 0.38, "amax": 0.90},
    "fast":     {"sigma": 0.35, "deadzone": 0.025, "vmax": 0.70, "amax": 2.20},
}
SMOOTHING_LABELS = {"smooth": "Suave", "balanced": "Equilibrado", "fast": "Rápido"}

MIN_ZOOM, MAX_ZOOM = 1.0, 1.8
SAMPLE_FPS = 4.0
CUT_CHECK_FPS = 15.0
MAX_KEYFRAMES = 90


# --------------------------------------------------------------------------------------
# Parâmetros
# --------------------------------------------------------------------------------------

def normalize_params(raw: Any) -> Dict[str, Any]:
    r = raw if isinstance(raw, dict) else {}
    smoothing = str(r.get("smoothing") or "balanced")
    if smoothing not in SMOOTHING_PROFILES:
        smoothing = "balanced"
    try:
        zoom = float(r.get("zoom", 1.0))
    except (TypeError, ValueError):
        zoom = 1.0
    if zoom != zoom:
        zoom = 1.0
    zoom = round(max(MIN_ZOOM, min(MAX_ZOOM, zoom)), 2)
    return {"smoothing": smoothing, "zoom": zoom, "ignore_overlay_cam": bool(r.get("ignore_overlay_cam", True))}


def window_fraction(src_w: float, src_h: float, zoom: float) -> Tuple[float, float]:
    """Largura/altura da janela 9:16 como fração da fonte."""
    src_w = max(1.0, float(src_w))
    src_h = max(1.0, float(src_h))
    win_w_px = min(src_w, src_h * TARGET_ASPECT / zoom)
    win_h_px = min(src_h, win_w_px / TARGET_ASPECT)
    return win_w_px / src_w, win_h_px / src_h


def track_matches(track: Any, start: float, end: float, params: Dict[str, Any]) -> bool:
    """A trajetória salva ainda vale para este trecho e estes parâmetros?"""
    if not isinstance(track, dict) or track.get("version") != TRACK_VERSION:
        return False
    if not track.get("keyframes"):
        return False
    try:
        if abs(float(track.get("start", -1)) - float(start)) > 0.05:
            return False
        if abs(float(track.get("end", -1)) - float(end)) > 0.05:
            return False
    except (TypeError, ValueError):
        return False
    p = track.get("params") or {}
    return p.get("smoothing") == params["smoothing"] and abs(float(p.get("zoom", 1.0)) - params["zoom"]) < 0.005 \
        and bool(p.get("ignore_overlay_cam", True)) == params["ignore_overlay_cam"]


# --------------------------------------------------------------------------------------
# Matemática da trajetória
# --------------------------------------------------------------------------------------

def _median_filter(values: List[float], radius: int = 2) -> List[float]:
    out = []
    n = len(values)
    for i in range(n):
        lo, hi = max(0, i - radius), min(n, i + radius + 1)
        window = sorted(values[lo:hi])
        out.append(window[len(window) // 2])
    return out


def _gaussian_smooth(values: List[float], sigma_samples: float) -> List[float]:
    """Suavização gaussiana de fase zero (não atrasa a câmera) com borda replicada."""
    n = len(values)
    if n < 3 or sigma_samples < 0.3:
        return list(values)
    radius = max(1, int(math.ceil(sigma_samples * 3)))
    kernel = [math.exp(-0.5 * (k / sigma_samples) ** 2) for k in range(-radius, radius + 1)]
    ksum = sum(kernel)
    out = []
    for i in range(n):
        acc = 0.0
        for k, w in enumerate(kernel):
            j = min(n - 1, max(0, i + k - radius))
            acc += values[j] * w
        out.append(acc / ksum)
    return out


def _deadzone(values: List[float], confidences: List[float], deadzone: float) -> List[float]:
    """Zona morta com histerese (comportamento de operador de câmera):
    - parada: a câmera não se mexe enquanto o alvo fica dentro da zona morta
      (some o tremido de detecção);
    - quando o alvo sai da zona, a câmera passa a *seguir* o alvo (sem ficar
      arrastando atrás dele) até o alvo assentar de novo.
    Alvos de baixa confiança têm zona morta maior."""
    if not values:
        return []
    cam = values[0]
    following = False
    prev_v = values[0]
    out = []
    for v, conf in zip(values, confidences):
        dz = deadzone * (1.0 + (1.0 - max(0.0, min(1.0, conf))))
        if following:
            cam = v
            if abs(v - prev_v) < dz * 0.2:
                following = False
        elif abs(v - cam) > dz:
            following = True
            cam = v
        prev_v = v
        out.append(cam)
    return out


def _limit_motion(values: List[float], dt: float, vmax: float, amax: float) -> List[float]:
    """Limita velocidade e aceleração (ida e volta, para ficar simétrico)."""
    if len(values) < 2 or dt <= 0:
        return list(values)

    def one_pass(seq: List[float]) -> List[float]:
        out = [seq[0]]
        vel = 0.0
        for target in seq[1:]:
            want = (target - out[-1]) / dt
            want = max(-vmax, min(vmax, want))
            dv = max(-amax * dt, min(amax * dt, want - vel))
            vel += dv
            out.append(out[-1] + vel * dt)
        return out

    fwd = one_pass(values)
    bwd = one_pass(fwd[::-1])[::-1]
    return [(a + b) / 2.0 for a, b in zip(fwd, bwd)]


def _rdp(points: List[Tuple[float, float, float]], eps: float) -> List[Tuple[float, float, float]]:
    """Ramer–Douglas–Peucker em (t, x, y): remove keyframes redundantes."""
    if len(points) < 3:
        return list(points)
    keep = [False] * len(points)
    keep[0] = keep[-1] = True
    stack = [(0, len(points) - 1)]
    while stack:
        a, b = stack.pop()
        ta, xa, ya = points[a]
        tb, xb, yb = points[b]
        span = max(1e-9, tb - ta)
        worst, worst_i = 0.0, -1
        for i in range(a + 1, b):
            t, x, y = points[i]
            u = (t - ta) / span
            err = max(abs(x - (xa + (xb - xa) * u)), abs(y - (ya + (yb - ya) * u)))
            if err > worst:
                worst, worst_i = err, i
        if worst > eps and worst_i > 0:
            keep[worst_i] = True
            stack.append((a, worst_i))
            stack.append((worst_i, b))
    return [p for p, k in zip(points, keep) if k]


def sample_track(keyframes: Sequence[Sequence[float]], t: float) -> Tuple[float, float]:
    """Interpola (cx, cy) no tempo t (mesma regra da expressão FFmpeg e da prévia)."""
    if not keyframes:
        return 0.5, 0.5
    if t <= keyframes[0][0]:
        return float(keyframes[0][1]), float(keyframes[0][2])
    for i in range(1, len(keyframes)):
        t1 = keyframes[i][0]
        if t < t1:
            t0, x0, y0 = keyframes[i - 1][:3]
            u = (t - t0) / max(1e-9, t1 - t0)
            return x0 + (keyframes[i][1] - x0) * u, y0 + (keyframes[i][2] - y0) * u
    return float(keyframes[-1][1]), float(keyframes[-1][2])


def remap_keyframes_to_kept(
    keyframes: Sequence[Sequence[float]], kept_intervals: Optional[Sequence[Tuple[float, float]]]
) -> List[List[float]]:
    """Leva a trajetória (tempo do trecho original) para a linha do tempo pós jump-cut."""
    if not kept_intervals:
        return [list(k) for k in keyframes]
    out: List[List[float]] = []
    offset = 0.0
    for ks, ke in kept_intervals:
        x0, y0 = sample_track(keyframes, ks)
        out.append([round(offset, 3), x0, y0])
        for k in keyframes:
            if ks < k[0] < ke:
                out.append([round(offset + (k[0] - ks), 3), k[1], k[2]])
        x1, y1 = sample_track(keyframes, ke)
        offset += ke - ks
        out.append([round(max(out[-1][0], offset - 0.001), 3), x1, y1])
    return out


# --------------------------------------------------------------------------------------
# Expressão FFmpeg
# --------------------------------------------------------------------------------------

def _piecewise_expr(keyframes: Sequence[Sequence[float]], idx: int) -> str:
    """Expressão linear por partes em t, como árvore binária de if() (profundidade log2 N)."""
    pts = [(float(k[0]), float(k[idx])) for k in keyframes]
    if len(pts) == 1:
        return f"{pts[0][1]:.4f}"

    def seg(i: int) -> str:
        (t0, v0), (t1, v1) = pts[i], pts[i + 1]
        if abs(v1 - v0) < 1e-5 or t1 - t0 < 1e-6:
            return f"{v1 if t1 - t0 < 1e-6 else v0:.4f}"
        slope = (v1 - v0) / (t1 - t0)
        return f"({v0:.4f}+({slope:.5f})*(t-{t0:.3f}))"

    def build(lo: int, hi: int) -> str:
        # segmentos lo..hi-1 (segmento i vai de pts[i] a pts[i+1])
        if hi - lo == 1:
            return seg(lo)
        mid = (lo + hi) // 2
        return f"if(lt(t\\,{pts[mid][0]:.3f})\\,{build(lo, mid)}\\,{build(mid, hi)})"

    first_t, first_v = pts[0]
    last_t, last_v = pts[-1]
    body = build(0, len(pts) - 1)
    return (
        f"if(lt(t\\,{first_t:.3f})\\,{first_v:.4f}\\,"
        f"if(gte(t\\,{last_t:.3f})\\,{last_v:.4f}\\,{body}))"
    )


def build_reframe_filter(
    track: Dict[str, Any],
    input_label: str = "[0:v]",
    output_label: str = "[v]",
    keyframes: Optional[Sequence[Sequence[float]]] = None,
    static: bool = False,
) -> str:
    """Filtro FFmpeg: janela 9:16 que anda pela fonte seguindo a trajetória -> 1080×1920."""
    kf = list(keyframes if keyframes is not None else (track or {}).get("keyframes") or [])
    zoom = float(((track or {}).get("params") or {}).get("zoom", 1.0) or 1.0)
    zoom = max(MIN_ZOOM, min(MAX_ZOOM, zoom))
    if not kf:
        kf = [[0.0, 0.5, 0.5]]
    if static or len(kf) == 1:
        xs = sorted(k[1] for k in kf)
        ys = sorted(k[2] for k in kf)
        x_expr = f"{xs[len(xs) // 2]:.4f}"
        y_expr = f"{ys[len(ys) // 2]:.4f}"
    else:
        x_expr = _piecewise_expr(kf, 1)
        y_expr = _piecewise_expr(kf, 2) if zoom > 1.001 else "0.5"
    return (
        f"{input_label}crop="
        f"w=trunc(min(iw\\,ih*{TARGET_ASPECT:.6f}/{zoom:.3f})/2)*2:"
        f"h=trunc(min(ih\\,ow/{TARGET_ASPECT:.6f})/2)*2:"
        f"x=clip(({x_expr})*iw-ow/2\\,0\\,iw-ow):"
        f"y=clip(({y_expr})*ih-oh/2\\,0\\,ih-oh),"
        f"scale={OUT_W}:{OUT_H}:force_original_aspect_ratio=increase:flags=bicubic,"
        f"crop={OUT_W}:{OUT_H},setsar=1{output_label}"
    )


# --------------------------------------------------------------------------------------
# Análise de vídeo
# --------------------------------------------------------------------------------------

class SmartReframer:
    """Analisa o trecho e devolve a trajetória da janela 9:16."""

    def __init__(self, face_detector: Any = None):
        self._face_detector = face_detector

    # -------- detector de rostos (reaproveita o FacecamDetector do projeto) --------
    def _get_face_detector(self):
        if self._face_detector is None:
            from app.services.facecam_detector import FacecamDetector
            self._face_detector = FacecamDetector()
        return self._face_detector

    def _make_yunet(self):
        det = self._get_face_detector()
        if cv2 is None or not getattr(det, "yunet_model_path", None) or not hasattr(cv2, "FaceDetectorYN"):
            return None
        try:
            return cv2.FaceDetectorYN.create(det.yunet_model_path, "", (640, 360), 0.6, 0.3, 5000)
        except Exception as exc:
            logger.warning("YuNet indisponível no reframe: %s", exc)
            return None

    # -------- utilidades --------
    @staticmethod
    def _window_best_center(profile, win: float) -> Tuple[float, float]:
        """Centro (0..1) da janela de largura `win` que cobre mais energia do perfil,
        e a fração da energia total que ela cobre."""
        n = len(profile)
        total = float(profile.sum())
        if n == 0 or total <= 1e-9:
            return 0.5, 0.0
        k = max(1, min(n, int(round(win * n))))
        csum = np.concatenate([[0.0], np.cumsum(profile)])
        sums = csum[k:] - csum[:-k]
        best = int(np.argmax(sums))
        # entre posições empatadas, fica no meio delas (evita grudar na borda)
        ties = np.flatnonzero(sums >= sums[best] * 0.995)
        best = int(ties[len(ties) // 2])
        return (best + k / 2.0) / n, float(sums[best] / total)

    @staticmethod
    def _profile_centroid(profile) -> float:
        total = float(profile.sum())
        if total <= 1e-9:
            return 0.5
        idx = np.arange(len(profile), dtype=np.float64) + 0.5
        return float((profile * idx).sum() / total / len(profile))

    def analyze(
        self,
        video_path: str,
        start: float,
        end: float,
        params: Optional[Dict[str, Any]] = None,
        progress_cb=None,
    ) -> Dict[str, Any]:
        p = normalize_params(params)
        started = time.time()
        start = max(0.0, float(start))
        end = float(end)
        base = {
            "version": TRACK_VERSION,
            "start": round(start, 3),
            "end": round(end, 3),
            "params": p,
        }
        if cv2 is None or np is None or not video_path or not os.path.exists(video_path) or end - start < 0.5:
            return dict(base, keyframes=[[0.0, 0.5, 0.5]], src_w=1920, src_h=1080, window_w=0.3164,
                        window_h=1.0, cuts=[], samples=[], stats={"engine": "indisponível", "fallback": True})

        cap = cv2.VideoCapture(video_path)
        if not cap.isOpened():
            return dict(base, keyframes=[[0.0, 0.5, 0.5]], src_w=1920, src_h=1080, window_w=0.3164,
                        window_h=1.0, cuts=[], samples=[], stats={"engine": "falha ao abrir", "fallback": True})

        fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
        if not (1.0 <= fps <= 240.0):
            fps = 30.0
        src_w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or 1920
        src_h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or 1080
        win_w, win_h = window_fraction(src_w, src_h, p["zoom"])
        duration = end - start

        cap.set(cv2.CAP_PROP_POS_MSEC, start * 1000.0)
        cut_step = max(1, int(round(fps / CUT_CHECK_FPS)))
        sample_step = max(1, int(round(fps / SAMPLE_FPS)))
        total_frames = int(duration * fps)

        yunet = self._make_yunet()
        face_det = self._get_face_detector()

        an_w = 480
        an_h = max(2, int(round(an_w * src_h / src_w)))
        prev_thumb = None
        prev_hist = None
        prev_gray = None
        cuts: List[float] = []
        raw: List[Dict[str, Any]] = []
        last_cut_t = -10.0

        for fi in range(total_frames + 1):
            if fi % cut_step != 0 and fi % sample_step != 0:
                if not cap.grab():
                    break
                continue
            ok, frame = cap.read()
            if not ok or frame is None:
                break
            t = fi / fps

            # --- corte de cena (precisão de quadro) ---
            thumb = cv2.cvtColor(cv2.resize(frame, (64, 36), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY)
            hist = cv2.calcHist([thumb], [0], None, [32], [0, 256])
            cv2.normalize(hist, hist)
            is_cut = False
            if prev_thumb is not None:
                mad = float(np.mean(cv2.absdiff(thumb, prev_thumb)))
                corr = float(cv2.compareHist(prev_hist, hist, cv2.HISTCMP_CORREL))
                if (corr < 0.55 and mad > 18.0) or mad > 42.0:
                    if t - last_cut_t > 0.6:
                        cuts.append(round(t, 3))
                        last_cut_t = t
                        is_cut = True
            prev_thumb, prev_hist = thumb, hist

            if fi % sample_step != 0 and not is_cut:
                continue

            # --- análise completa da amostra ---
            small = cv2.resize(frame, (an_w, an_h), interpolation=cv2.INTER_AREA)
            gray = cv2.GaussianBlur(cv2.cvtColor(small, cv2.COLOR_BGR2GRAY), (5, 5), 0)

            if prev_gray is not None and not is_cut:
                diff = cv2.absdiff(gray, prev_gray)
                _, motion = cv2.threshold(diff, 14, 255, cv2.THRESH_TOZERO)
                motion = motion.astype(np.float32)
            else:
                motion = np.zeros_like(gray, dtype=np.float32)
            prev_gray = gray

            gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
            gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
            edges = cv2.magnitude(gx, gy)

            faces = []
            try:
                for fx, fy, fw, fh, score in face_det._detect_faces_in_frame(frame, yunet_det=yunet):
                    faces.append({
                        "cx": (fx + fw / 2.0) / src_w,
                        "cy": (fy + fh / 2.0) / src_h,
                        "w": fw / src_w,
                        "h": fh / src_h,
                        "score": float(score),
                    })
            except Exception as exc:  # detector nunca derruba a análise
                logger.debug("Falha na detecção de rosto: %s", exc)

            # energia de movimento dentro da caixa de cada rosto (quem fala/gesticula)
            for f in faces:
                x0 = int(max(0, (f["cx"] - f["w"] * 0.6) * an_w))
                x1 = int(min(an_w, (f["cx"] + f["w"] * 0.6) * an_w))
                y0 = int(max(0, (f["cy"] - f["h"] * 0.2) * an_h))
                y1 = int(min(an_h, (f["cy"] + f["h"] * 0.9) * an_h))
                region = motion[y0:y1, x0:x1]
                f["activity"] = float(region.mean()) if region.size else 0.0

            raw.append({
                "t": round(t, 3),
                "cut": is_cut,
                "faces": faces,
                "motion_profile": motion.sum(axis=0),
                "motion_energy": float(motion.mean()),
                "edge_profile": edges.sum(axis=0),
                "motion_rows": motion.sum(axis=1),
            })

            if progress_cb and len(raw) % 20 == 0:
                try:
                    progress_cb(min(0.95, t / max(0.1, duration)))
                except Exception:
                    pass

        cap.release()

        if not raw:
            return dict(base, keyframes=[[0.0, 0.5, 0.5]], src_w=src_w, src_h=src_h, window_w=round(win_w, 4),
                        window_h=round(win_h, 4), cuts=[], samples=[], stats={"engine": "sem quadros", "fallback": True})

        overlay = self._find_overlay_cam(raw) if p["ignore_overlay_cam"] else None
        targets = self._choose_targets(raw, win_w, win_h, overlay)
        keyframes = self._build_trajectory(raw, targets, cuts, win_w, win_h, p)

        kinds = [tg["kind"] for tg in targets]
        n = max(1, len(kinds))
        stats = {
            "engine": getattr(face_det, "engine_name", "fallback"),
            "samples": len(raw),
            "face_pct": round(100.0 * sum(k in ("face", "faces") for k in kinds) / n),
            "motion_pct": round(100.0 * sum(k == "motion" for k in kinds) / n),
            "saliency_pct": round(100.0 * sum(k == "saliency" for k in kinds) / n),
            "cuts": len(cuts),
            "overlay_cam_ignored": bool(overlay),
            "keyframes": len(keyframes),
            "analysis_seconds": round(time.time() - started, 1),
            "fallback": False,
        }
        return dict(
            base,
            src_w=src_w,
            src_h=src_h,
            window_w=round(win_w, 4),
            window_h=round(win_h, 4),
            keyframes=keyframes,
            cuts=cuts,
            samples=[[tg["t"], round(tg["x"], 4), tg["kind"]] for tg in targets],
            stats=stats,
        )

    # -------- facecam fixa de live (overlay) --------
    @staticmethod
    def _find_overlay_cam(raw: List[Dict[str, Any]]) -> Optional[Dict[str, float]]:
        """Rosto pequeno, quase parado e encostado numa borda na maior parte do trecho:
        é a webcam sobreposta da live, não o assunto do quadro."""
        small = []
        for s in raw:
            for f in s["faces"]:
                near_edge = f["cx"] < 0.30 or f["cx"] > 0.70 or f["cy"] < 0.25 or f["cy"] > 0.75
                if f["h"] < 0.26 and near_edge:
                    small.append(f)
        if len(small) < max(3, int(len(raw) * 0.45)):
            return None
        cxs = sorted(f["cx"] for f in small)
        cys = sorted(f["cy"] for f in small)
        mx, my = cxs[len(cxs) // 2], cys[len(cys) // 2]
        close = [f for f in small if abs(f["cx"] - mx) < 0.06 and abs(f["cy"] - my) < 0.08]
        if len(close) < max(3, int(len(raw) * 0.40)):
            return None
        hs = sorted(f["h"] for f in close)
        return {"cx": mx, "cy": my, "h": hs[len(hs) // 2]}

    @staticmethod
    def _is_overlay(face: Dict[str, float], overlay: Optional[Dict[str, float]]) -> bool:
        if not overlay:
            return False
        return abs(face["cx"] - overlay["cx"]) < 0.08 and abs(face["cy"] - overlay["cy"]) < 0.10 \
            and face["h"] < overlay["h"] * 1.6

    # -------- alvo por amostra --------
    def _choose_targets(
        self,
        raw: List[Dict[str, Any]],
        win_w: float,
        win_h: float,
        overlay: Optional[Dict[str, float]],
    ) -> List[Dict[str, Any]]:
        energies = sorted(s["motion_energy"] for s in raw)
        motion_ref = max(0.6, energies[int(len(energies) * 0.75)] if energies else 0.6)
        prev_face: Optional[Dict[str, float]] = None
        targets: List[Dict[str, Any]] = []
        mask_cache = None

        for s in raw:
            if s["cut"]:
                prev_face = None
            faces = [f for f in s["faces"] if not self._is_overlay(f, overlay) and f["h"] >= 0.07]

            # perfis sem a região da facecam overlay (senão o movimento dela puxa a janela)
            motion_prof = s["motion_profile"].astype(np.float64)
            edge_prof = s["edge_profile"].astype(np.float64)
            if overlay:
                n = len(motion_prof)
                if mask_cache is None or len(mask_cache) != n:
                    mask_cache = np.ones(n)
                    half = overlay["h"] * 0.9  # ~1,6× a largura do rosto, em fração da largura
                    a = int(max(0, (overlay["cx"] - half) * n))
                    b = int(min(n, (overlay["cx"] + half) * n))
                    mask_cache[a:b] = 0.15
                motion_prof = motion_prof * mask_cache
                edge_prof = edge_prof * mask_cache

            if faces:
                def face_score(f):
                    size = f["w"] * f["h"]
                    talk = 1.0 + min(2.0, f.get("activity", 0.0) / 6.0)
                    cont = 1.0
                    if prev_face is not None:
                        d = math.hypot(f["cx"] - prev_face["cx"], f["cy"] - prev_face["cy"])
                        cont = 1.0 + 1.5 * max(0.0, 1.0 - d / 0.15)
                    return size * f["score"] * talk * cont

                ranked = sorted(faces, key=face_score, reverse=True)
                main = ranked[0]
                kind = "face"
                x = main["cx"]
                y = main["cy"]
                # dois rostos relevantes que cabem juntos na janela: enquadra os dois
                if len(ranked) > 1:
                    other = ranked[1]
                    if face_score(other) > face_score(main) * 0.45:
                        left = min(main["cx"] - main["w"] / 2, other["cx"] - other["w"] / 2)
                        right = max(main["cx"] + main["w"] / 2, other["cx"] + other["w"] / 2)
                        if right - left < win_w * 0.92:
                            x = (left + right) / 2.0
                            y = (main["cy"] + other["cy"]) / 2.0
                            kind = "faces"
                prev_face = main
                conf = min(1.0, 0.55 + main["score"] * 0.5)
                # olhar/headroom: rosto um pouco acima do centro quando há zoom
                y = y + win_h * 0.12
            else:
                prev_face = None
                energy = s["motion_energy"]
                if energy > motion_ref * 0.35 and motion_prof.sum() > 0:
                    x, coverage = self._window_best_center(motion_prof, win_w)
                    kind = "motion"
                    conf = max(0.25, min(0.9, coverage * min(1.0, energy / motion_ref)))
                    rows = s["motion_rows"].astype(np.float64)
                    y = self._profile_centroid(rows) if rows.sum() > 0 else 0.5
                else:
                    # fallback: ponto de maior atividade visual, com viés leve para o centro
                    n = len(edge_prof)
                    bias = 1.0 - 0.35 * np.abs(np.linspace(-1.0, 1.0, n))
                    x, coverage = self._window_best_center(edge_prof * bias, win_w)
                    kind = "saliency"
                    conf = 0.2
                    y = 0.5

            half_w, half_h = win_w / 2.0, win_h / 2.0
            targets.append({
                "t": s["t"],
                "x": float(max(half_w, min(1.0 - half_w, x))),
                "y": float(max(half_h, min(1.0 - half_h, y))),
                "kind": kind,
                "conf": float(conf),
                "cut": s["cut"],
            })
        return targets

    # -------- câmera virtual --------
    def _build_trajectory(
        self,
        raw: List[Dict[str, Any]],
        targets: List[Dict[str, Any]],
        cuts: List[float],
        win_w: float,
        win_h: float,
        p: Dict[str, Any],
    ) -> List[List[float]]:
        prof = SMOOTHING_PROFILES[p["smoothing"]]
        # divide em cenas pelos cortes
        shots: List[List[int]] = [[]]
        for i, tg in enumerate(targets):
            if tg["cut"] and shots[-1]:
                shots.append([])
            shots[-1].append(i)

        dt = 1.0 / SAMPLE_FPS
        sigma_samples = prof["sigma"] / dt
        half_w, half_h = win_w / 2.0, win_h / 2.0
        points: List[Tuple[float, float, float]] = []

        for si, idxs in enumerate(shots):
            xs = [targets[i]["x"] for i in idxs]
            ys = [targets[i]["y"] for i in idxs]
            confs = [targets[i]["conf"] for i in idxs]
            if len(xs) >= 5:
                xs = _median_filter(xs, 2)
                ys = _median_filter(ys, 2)
            # começa a cena já no lugar certo: zona morta parte da mediana do início
            head = sorted(xs[: min(len(xs), 4)])
            xs_dz = _deadzone([head[len(head) // 2]] + xs, [1.0] + confs, prof["deadzone"])[1:]
            ys_dz = _deadzone([ys[0]] + ys, [1.0] + confs, prof["deadzone"] * 1.4)[1:]
            xs_s = _gaussian_smooth(xs_dz, sigma_samples)
            ys_s = _gaussian_smooth(ys_dz, sigma_samples * 1.4)
            xs_s = _limit_motion(xs_s, dt, prof["vmax"], prof["amax"])
            ys_s = _limit_motion(ys_s, dt, prof["vmax"] * 0.7, prof["amax"] * 0.7)

            shot_pts = []
            for k, i in enumerate(idxs):
                x = max(half_w, min(1.0 - half_w, xs_s[k]))
                y = max(half_h, min(1.0 - half_h, ys_s[k]))
                shot_pts.append((targets[i]["t"], x, y))

            # o corte é seco: o último ponto da cena anterior vai até 1 ms antes do corte
            if si > 0 and points:
                cut_t = shot_pts[0][0]
                lt, lx, ly = points[-1]
                if cut_t - 0.001 > lt:
                    points.append((cut_t - 0.001, lx, ly))
            points.extend(shot_pts)

        # o primeiro keyframe sempre em t=0
        if points and points[0][0] > 0:
            points.insert(0, (0.0, points[0][1], points[0][2]))

        eps = 0.003
        simplified = _rdp(points, eps)
        while len(simplified) > MAX_KEYFRAMES and eps < 0.05:
            eps *= 1.6
            simplified = _rdp(points, eps)
        return [[round(t, 3), round(x, 4), round(y, 4)] for t, x, y in simplified]
