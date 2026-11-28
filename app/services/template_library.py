"""
TEMPLATE LIBRARY — Biblioteca de templates reutilizáveis para Shorts.

Um template é um dicionário com até 4 seções independentes. Ao aplicar, só as seções
presentes são gravadas no `editor_config` do clipe; o resto do clipe fica intacto.

    {
      "layout":  {"crop_mode": "split_screen", "layout": {...layout_engine...} | null},
      "caption": {"caption_enabled": true, "caption_preset": "karaoke", "caption_config": {...}},
      "effects": {"motion_type", "transition_type", "transition_out", "shake_mode",
                  "shake_intensity", "progress_bar", "auto_color": {...}},
      "audio":   {"bgm_file", "bgm_volume", "bgm_ducking", "sfx_intro", "sfx_volume"}
    }

Tipos (kind): layout | caption | effects | audio | combo (qualquer combinação).

Templates embutidos têm id "builtin:<kind>:<slug>" e não podem ser apagados.
Templates do usuário ficam na tabela `clip_templates` (id numérico, "user:<id>" na API).
Modelos salvos no Editor Visual de Layout aparecem como "saved_layout:<id>".
"""

import copy
from typing import Any, Dict, List, Optional, Tuple

from app.services.layout_engine import normalize_layout
from app.services.subtitles import OPUS_CAPTION_PRESETS

KINDS = ("layout", "caption", "effects", "audio", "combo")
SECTIONS = ("layout", "caption", "effects", "audio")

VALID_CROP_MODES = {"split_screen", "blur_bg", "face_tracking", "three", "four"}
VALID_MOTIONS = {"none", "punch-in", "slow-push", "auto-zoom"}
VALID_TRANSITIONS = {"hard-cut", "dip-to-black", "white-flash", "defocus", "signal-glitch"}
VALID_TRANSITIONS_OUT = {"none", "dip-to-black", "white-flash"}
VALID_SHAKE = {"none", "hook", "full", "category"}
VALID_STYLE_MODES = {"word_reveal", "single_word", "word_highlight", "karaoke_pop", "box_caption", "clean_minimal"}
CAPTION_PRESET_IDS = {p["id"] for p in OPUS_CAPTION_PRESETS}
CAPTION_CONFIG_KEYS = {
    "style_mode", "font_name", "font_size", "primary_color", "highlight_color", "outline_color",
    "back_color", "border_style", "outline_width", "shadow_depth", "words_per_line", "uppercase",
    "pop_animation",
}

# Recorte central 9:16 de uma fonte 16:9
_V916 = {"x": 0.3418, "y": 0.0, "w": 0.3164, "h": 1.0}
_CAM_SRC = {"x": 0.72, "y": 0.0, "w": 0.28, "h": 0.34}


def _src_for_box(w: int, h: int, src_aspect: float = 16 / 9) -> Dict[str, float]:
    """Recorte central da gameplay com a mesma proporção da caixa de destino."""
    frac_w = min(1.0, (w / h) / src_aspect)
    return {"x": round((1 - frac_w) / 2, 4), "y": 0.0, "w": round(frac_w, 4), "h": 1.0}


def _layout(name: str, has_cam: bool, cam_dst, game_dst, caption, game_src=None, background="blur") -> Dict[str, Any]:
    return {
        "name": name,
        "enabled": True,
        "has_cam": has_cam,
        "background": background,
        "cam": {"src": dict(_CAM_SRC), "dst": cam_dst or {"x": 0, "y": 0, "w": 1080, "h": 600}},
        "game": {"src": game_src or _src_for_box(game_dst["w"], game_dst["h"]), "dst": game_dst},
        "caption": caption,
    }


def _builtin_layouts() -> List[Dict[str, Any]]:
    cap_low = {"x": 60, "y": 1400, "w": 960, "h": 220}
    items = [
        ("cam-top", "Câmera em cima", "Facecam no topo (1/3) e gameplay embaixo. O clássico de react gamer.",
         _layout("Câmera em cima", True, {"x": 0, "y": 0, "w": 1080, "h": 600}, {"x": 0, "y": 600, "w": 1080, "h": 1320}, cap_low)),
        ("cam-bottom", "Câmera embaixo", "Gameplay em cima e a reação embaixo. Bom quando a ação está no topo da tela.",
         _layout("Câmera embaixo", True, {"x": 0, "y": 1320, "w": 1080, "h": 600}, {"x": 0, "y": 0, "w": 1080, "h": 1320}, {"x": 60, "y": 1020, "w": 960, "h": 220})),
        ("cam-top-small", "Câmera em cima (faixa fina)", "Faixa de câmera menor para dar mais espaço à gameplay.",
         _layout("Câmera em cima (faixa fina)", True, {"x": 0, "y": 0, "w": 1080, "h": 480}, {"x": 0, "y": 480, "w": 1080, "h": 1440}, {"x": 60, "y": 1440, "w": 960, "h": 220})),
        ("split-50", "Metade / metade", "Câmera e gameplay com o mesmo tamanho. Ótimo para reações fortes.",
         _layout("Metade / metade", True, {"x": 0, "y": 0, "w": 1080, "h": 960}, {"x": 0, "y": 960, "w": 1080, "h": 960}, {"x": 60, "y": 850, "w": 960, "h": 220})),
        ("cam-float", "Câmera flutuante", "Gameplay em tela cheia com a câmera num quadrado no canto superior.",
         _layout("Câmera flutuante", True, {"x": 680, "y": 130, "w": 340, "h": 340}, {"x": 0, "y": 0, "w": 1080, "h": 1920}, cap_low, game_src=dict(_V916))),
        ("pip", "Picture-in-picture", "Gameplay cheia e a câmera pequena no canto inferior, acima da legenda.",
         _layout("Picture-in-picture", True, {"x": 700, "y": 1010, "w": 340, "h": 340}, {"x": 0, "y": 0, "w": 1080, "h": 1920}, {"x": 60, "y": 1420, "w": 960, "h": 220}, game_src=dict(_V916))),
        ("side-by-side", "Lado a lado", "Câmera à esquerda e gameplay à direita, no meio do quadro com fundo desfocado.",
         _layout("Lado a lado", True, {"x": 0, "y": 560, "w": 540, "h": 800}, {"x": 540, "y": 560, "w": 540, "h": 800}, {"x": 60, "y": 1420, "w": 960, "h": 220})),
        ("game-only", "Só gameplay (cheia)", "Sem câmera: recorte vertical do centro da gameplay em tela cheia.",
         _layout("Só gameplay (cheia)", False, None, {"x": 0, "y": 0, "w": 1080, "h": 1920}, {"x": 60, "y": 1380, "w": 960, "h": 220}, game_src=dict(_V916))),
        ("game-fit", "Gameplay inteira + blur", "A tela 16:9 inteira no meio, com fundo desfocado em cima e embaixo.",
         _layout("Gameplay inteira + blur", False, None, {"x": 0, "y": 656, "w": 1080, "h": 608}, {"x": 60, "y": 1304, "w": 960, "h": 220}, game_src={"x": 0.0, "y": 0.0, "w": 1.0, "h": 1.0})),
    ]
    out = []
    for slug, name, desc, lay in items:
        out.append({
            "id": f"builtin:layout:{slug}",
            "name": name,
            "kind": "layout",
            "description": desc,
            "builtin": True,
            "config": {"layout": {"crop_mode": "split_screen", "layout": normalize_layout(lay)}},
        })
    return out


def _builtin_captions() -> List[Dict[str, Any]]:
    out = []
    for p in OPUS_CAPTION_PRESETS:
        out.append({
            "id": f"builtin:caption:{p['id']}",
            "name": p["name"],
            "kind": "caption",
            "description": f"Estilo {p['source']}: {p['wordsPerLine']} palavra(s) por vez" + (", com pop" if p.get("pop") else ""),
            "builtin": True,
            "config": {"caption": {"caption_enabled": True, "caption_preset": p["id"], "caption_config": {}}},
        })
    extras = [
        ("gamer-yellow-pop", "Amarelo Gamer Pop", "Palavra ativa amarela gigante com pop a cada palavra.",
         {"style_mode": "karaoke_pop", "font_size": 84, "primary_color": "#FFFFFF", "highlight_color": "#FFD400",
          "outline_color": "#000000", "outline_width": 8, "shadow_depth": 4, "words_per_line": 2, "uppercase": True}),
        ("one-word-giant", "Uma palavra gigante", "Uma palavra por vez, enorme, no centro da atenção.",
         {"style_mode": "single_word", "font_size": 100, "primary_color": "#FFFFFF", "highlight_color": "#FFFFFF",
          "outline_color": "#000000", "outline_width": 9, "shadow_depth": 5, "words_per_line": 1, "uppercase": True}),
        ("black-box", "Caixa preta legível", "Texto branco numa caixa escura: lê bem em cima de qualquer gameplay.",
         {"style_mode": "box_caption", "font_size": 62, "primary_color": "#FFFFFF", "highlight_color": "#FACC15",
          "outline_color": "#000000", "back_color": "#000000", "border_style": 3, "outline_width": 10,
          "shadow_depth": 0, "words_per_line": 4, "uppercase": False}),
        ("neon-pink", "Neon rosa", "Destaque rosa neon com contorno roxo, estilo stream noturna.",
         {"style_mode": "word_highlight", "font_size": 74, "primary_color": "#FFFFFF", "highlight_color": "#FF2BD6",
          "outline_color": "#2A0845", "outline_width": 7, "shadow_depth": 3, "words_per_line": 3, "uppercase": True}),
        ("reveal-clean", "Revelação limpa", "Palavras surgindo uma a uma, sem caixa alta, visual elegante.",
         {"style_mode": "word_reveal", "font_size": 64, "primary_color": "#F8FAFC", "highlight_color": "#93C5FD",
          "outline_color": "#0F172A", "outline_width": 4, "shadow_depth": 2, "words_per_line": 4, "uppercase": False}),
        ("minimal", "Minimalista", "Legenda discreta, pequena e sem destaque de cor.",
         {"style_mode": "clean_minimal", "font_size": 54, "primary_color": "#FFFFFF", "highlight_color": "#FFFFFF",
          "outline_color": "#000000", "outline_width": 3, "shadow_depth": 2, "words_per_line": 5, "uppercase": False}),
    ]
    for slug, name, desc, cfg in extras:
        out.append({
            "id": f"builtin:caption:{slug}",
            "name": name,
            "kind": "caption",
            "description": desc,
            "builtin": True,
            "config": {"caption": {"caption_enabled": True, "caption_preset": "", "caption_config": cfg}},
        })
    return out


def _builtin_effects() -> List[Dict[str, Any]]:
    items = [
        ("clean", "Limpo (sem efeitos)", "Corte seco, sem zoom nem tremida. Para conteúdo que fala por si.",
         {"motion_type": "none", "transition_type": "hard-cut", "transition_out": "none", "shake_mode": "none",
          "shake_intensity": 5, "progress_bar": False, "auto_color": {"enabled": False}}),
        ("impact", "Impacto", "Punch-in nos momentos fortes, flash branco na entrada e tremida no gancho.",
         {"motion_type": "punch-in", "transition_type": "white-flash", "transition_out": "none", "shake_mode": "hook",
          "shake_intensity": 7, "progress_bar": False, "auto_color": {"enabled": True, "sharpen": 0.5, "denoise": 0.3, "deblock": True, "glow": False}}),
        ("retention", "Retenção máxima", "Punch-in + barra de progresso + cor viva. Segura o espectador até o fim.",
         {"motion_type": "punch-in", "transition_type": "hard-cut", "transition_out": "none", "shake_mode": "none",
          "shake_intensity": 5, "progress_bar": True, "auto_color": {"enabled": True, "sharpen": 0.5, "denoise": 0.3, "deblock": True, "glow": False}}),
        ("chaos", "Caos / Rage", "Auto-zoom pulsante, glitch RGB na entrada e tremida forte o clipe todo.",
         {"motion_type": "auto-zoom", "transition_type": "signal-glitch", "transition_out": "none", "shake_mode": "full",
          "shake_intensity": 9, "progress_bar": False, "auto_color": {"enabled": True, "sharpen": 0.6, "denoise": 0.2, "deblock": True, "glow": False}}),
        ("cinematic", "Cinemático", "Zoom lento contínuo, entrada desfocada e saída em fade preto.",
         {"motion_type": "slow-push", "transition_type": "defocus", "transition_out": "dip-to-black", "shake_mode": "none",
          "shake_intensity": 5, "progress_bar": False, "auto_color": {"enabled": True, "sharpen": 0.4, "denoise": 0.3, "deblock": True, "glow": True}}),
        ("smooth", "Suave", "Fade preto na entrada e na saída, zoom lento. Bom para histórias.",
         {"motion_type": "slow-push", "transition_type": "dip-to-black", "transition_out": "dip-to-black", "shake_mode": "none",
          "shake_intensity": 5, "progress_bar": False, "auto_color": {"enabled": False}}),
        ("scare", "Susto", "Tremida automática em clipes de susto/raiva e saída com flash branco.",
         {"motion_type": "punch-in", "transition_type": "hard-cut", "transition_out": "white-flash", "shake_mode": "category",
          "shake_intensity": 8, "progress_bar": False, "auto_color": {"enabled": True, "sharpen": 0.5, "denoise": 0.3, "deblock": True, "glow": False}}),
    ]
    return [{
        "id": f"builtin:effects:{slug}",
        "name": name,
        "kind": "effects",
        "description": desc,
        "builtin": True,
        "config": {"effects": cfg},
    } for slug, name, desc, cfg in items]


def _builtin_audio() -> List[Dict[str, Any]]:
    items = [
        ("none", "Sem música", "Remove a trilha de fundo e o efeito de entrada.", {"bgm_file": "", "sfx_intro": ""}),
        ("lofi", "Lo-fi Chill", "Trilha calma bem baixinha por trás da voz.", {"bgm_file": "livre_lofi_chill.mp3", "bgm_volume": 0.12, "bgm_ducking": True, "sfx_intro": ""}),
        ("hype", "Hype + Whoosh", "Batida 128 BPM e whoosh na entrada. Para clutch e jogadas épicas.", {"bgm_file": "livre_hype_gamer.mp3", "bgm_volume": 0.16, "bgm_ducking": True, "sfx_intro": "livre_whoosh.mp3", "sfx_volume": 0.8}),
        ("suspense", "Suspense + Riser", "Drone tenso e riser no começo. Para terror e sustos.", {"bgm_file": "livre_suspense.mp3", "bgm_volume": 0.2, "bgm_ducking": True, "sfx_intro": "livre_riser.mp3", "sfx_volume": 0.7}),
        ("comedy", "Comédia + Pop", "Trilha saltitante e um pop na entrada. Para fails e zoeira.", {"bgm_file": "livre_comedy_bounce.mp3", "bgm_volume": 0.14, "bgm_ducking": True, "sfx_intro": "livre_pop.mp3", "sfx_volume": 0.8}),
        ("synthwave", "Synthwave", "Pulso retrô para montagens e highlights.", {"bgm_file": "livre_synthwave.mp3", "bgm_volume": 0.15, "bgm_ducking": True, "sfx_intro": ""}),
        ("story", "Narrativa + Ding", "Ambiente suave para histórias, com um ding de abertura.", {"bgm_file": "livre_ambient_story.mp3", "bgm_volume": 0.13, "bgm_ducking": True, "sfx_intro": "livre_ding.mp3", "sfx_volume": 0.6}),
        ("boom-only", "Só Boom na entrada", "Sem música: só um impacto grave no primeiro frame.", {"bgm_file": "", "sfx_intro": "livre_boom.mp3", "sfx_volume": 0.85}),
    ]
    return [{
        "id": f"builtin:audio:{slug}",
        "name": name,
        "kind": "audio",
        "description": desc,
        "builtin": True,
        "config": {"audio": cfg},
    } for slug, name, desc, cfg in items]


def _builtin_combos(layouts, captions, effects, audios) -> List[Dict[str, Any]]:
    by_id = {t["id"]: t for t in layouts + captions + effects + audios}

    def sec(tid: str, key: str) -> Dict[str, Any]:
        return copy.deepcopy(by_id[tid]["config"][key])

    combos = [
        ("react-viral", "React gamer viral", "Câmera em cima + Think Media + Impacto + Hype.",
         ["builtin:layout:cam-top", "builtin:caption:think-media", "builtin:effects:impact", "builtin:audio:hype"]),
        ("clutch", "Clutch épico", "Gameplay cheia com câmera flutuante, palavra gigante, caos e boom.",
         ["builtin:layout:cam-float", "builtin:caption:one-word-giant", "builtin:effects:chaos", "builtin:audio:boom-only"]),
        ("story", "Storytelling", "Metade/metade, revelação limpa, cinemático e trilha narrativa.",
         ["builtin:layout:split-50", "builtin:caption:reveal-clean", "builtin:effects:cinematic", "builtin:audio:story"]),
        ("terror", "Susto / terror", "Câmera em cima, caixa preta legível, susto e suspense.",
         ["builtin:layout:cam-top", "builtin:caption:black-box", "builtin:effects:scare", "builtin:audio:suspense"]),
        ("fail", "Fail engraçado", "PiP, karaokê neon, retenção máxima e comédia.",
         ["builtin:layout:pip", "builtin:caption:karaoke", "builtin:effects:retention", "builtin:audio:comedy"]),
    ]
    out = []
    for slug, name, desc, parts in combos:
        cfg: Dict[str, Any] = {}
        for tid, key in zip(parts, SECTIONS):
            cfg[key] = sec(tid, key)
        out.append({
            "id": f"builtin:combo:{slug}",
            "name": name,
            "kind": "combo",
            "description": desc,
            "builtin": True,
            "config": cfg,
        })
    return out


def builtin_templates() -> List[Dict[str, Any]]:
    layouts = _builtin_layouts()
    captions = _builtin_captions()
    effects = _builtin_effects()
    audios = _builtin_audio()
    combos = _builtin_combos(layouts, captions, effects, audios)
    return combos + layouts + captions + effects + audios


# ------------------------------------------------------------------
# Validação
# ------------------------------------------------------------------

def _num(v: Any, default: float, lo: float, hi: float) -> float:
    try:
        f = float(v)
        if f != f:
            return default
        return max(lo, min(hi, f))
    except (TypeError, ValueError):
        return default


def _hex(v: Any, default: str) -> str:
    s = str(v or "").strip()
    if len(s) == 7 and s.startswith("#"):
        try:
            int(s[1:], 16)
            return s.upper()
        except ValueError:
            pass
    return default


def _audio_name(v: Any) -> str:
    import os
    import re
    s = os.path.basename(str(v or "").strip())
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", s)[:120] if s else ""


def normalize_config(raw: Any) -> Dict[str, Any]:
    """Valida um config de template, mantendo só as seções e chaves conhecidas."""
    raw = raw if isinstance(raw, dict) else {}
    out: Dict[str, Any] = {}

    lay = raw.get("layout")
    if isinstance(lay, dict):
        crop = str(lay.get("crop_mode") or "split_screen")
        layout = normalize_layout(lay.get("layout")) if isinstance(lay.get("layout"), dict) else None
        out["layout"] = {"crop_mode": crop if crop in VALID_CROP_MODES else "split_screen", "layout": layout}

    cap = raw.get("caption")
    if isinstance(cap, dict):
        cc_raw = cap.get("caption_config") if isinstance(cap.get("caption_config"), dict) else {}
        cc: Dict[str, Any] = {}
        for k, v in cc_raw.items():
            if k not in CAPTION_CONFIG_KEYS or v is None or v == "":
                continue
            if k.endswith("_color"):
                cc[k] = _hex(v, "#FFFFFF")
            elif k == "style_mode":
                if v in VALID_STYLE_MODES:
                    cc[k] = v
            elif k == "font_size":
                cc[k] = int(_num(v, 72, 30, 140))
            elif k in ("outline_width", "shadow_depth"):
                cc[k] = int(_num(v, 4, 0, 16))
            elif k == "words_per_line":
                cc[k] = int(_num(v, 3, 1, 6))
            elif k == "border_style":
                cc[k] = 3 if int(_num(v, 1, 1, 3)) == 3 else 1
            elif k in ("uppercase", "pop_animation"):
                cc[k] = bool(v)
            elif k == "font_name":
                cc[k] = str(v)[:60]
        preset = str(cap.get("caption_preset") or "")
        out["caption"] = {
            "caption_enabled": bool(cap.get("caption_enabled", True)),
            "caption_preset": preset if preset in CAPTION_PRESET_IDS else "",
            "caption_config": cc,
        }

    eff = raw.get("effects")
    if isinstance(eff, dict):
        ac = eff.get("auto_color") if isinstance(eff.get("auto_color"), dict) else {}
        motion = str(eff.get("motion_type") or "none")
        t_in = str(eff.get("transition_type") or "hard-cut")
        t_out = str(eff.get("transition_out") or "none")
        shake = str(eff.get("shake_mode") or "none")
        out["effects"] = {
            "motion_type": motion if motion in VALID_MOTIONS else "none",
            "transition_type": t_in if t_in in VALID_TRANSITIONS else "hard-cut",
            "transition_out": t_out if t_out in VALID_TRANSITIONS_OUT else "none",
            "shake_mode": shake if shake in VALID_SHAKE else "none",
            "shake_intensity": int(_num(eff.get("shake_intensity"), 6, 2, 14)),
            "progress_bar": bool(eff.get("progress_bar", False)),
            "auto_color": {
                "enabled": bool(ac.get("enabled", False)),
                "sharpen": _num(ac.get("sharpen"), 0.5, 0, 1.2),
                "denoise": _num(ac.get("denoise"), 0.3, 0, 1),
                "deblock": bool(ac.get("deblock", True)),
                "glow": bool(ac.get("glow", False)),
            } if ac.get("enabled") else {"enabled": False},
        }

    aud = raw.get("audio")
    if isinstance(aud, dict):
        out["audio"] = {
            "bgm_file": _audio_name(aud.get("bgm_file")),
            "bgm_volume": round(_num(aud.get("bgm_volume"), 0.15, 0.02, 0.85), 3),
            "bgm_ducking": bool(aud.get("bgm_ducking", True)),
            "sfx_intro": _audio_name(aud.get("sfx_intro")),
            "sfx_volume": round(_num(aud.get("sfx_volume"), 0.8, 0.05, 1.5), 3),
        }
    return out


def infer_kind(config: Dict[str, Any]) -> str:
    present = [s for s in SECTIONS if s in config]
    return present[0] if len(present) == 1 else "combo"


# ------------------------------------------------------------------
# Captura e aplicação
# ------------------------------------------------------------------

def config_from_clip(editor_config: Dict[str, Any], crop_mode: str, sections: Optional[List[str]] = None) -> Dict[str, Any]:
    """Monta um template a partir da configuração atual de um clipe ("Salvar como template")."""
    ed = editor_config if isinstance(editor_config, dict) else {}
    wanted = [s for s in (sections or SECTIONS) if s in SECTIONS]
    raw: Dict[str, Any] = {}
    if "layout" in wanted:
        lay = ed.get("layout") or ed.get("customLayout")
        raw["layout"] = {"crop_mode": crop_mode or "split_screen", "layout": lay if isinstance(lay, dict) and lay.get("enabled") else None}
    if "caption" in wanted:
        raw["caption"] = {
            "caption_enabled": ed.get("caption_enabled", True),
            "caption_preset": ed.get("caption_preset") or "",
            "caption_config": ed.get("caption_config") or {},
        }
    if "effects" in wanted:
        raw["effects"] = {k: ed.get(k) for k in ("motion_type", "transition_type", "transition_out", "shake_mode", "shake_intensity", "progress_bar", "auto_color")}
    if "audio" in wanted:
        raw["audio"] = {k: ed.get(k) for k in ("bgm_file", "bgm_volume", "bgm_ducking", "sfx_intro", "sfx_volume")}
    return normalize_config(raw)


def apply_config(editor_config: Dict[str, Any], crop_mode: str, template_config: Dict[str, Any]) -> Tuple[Dict[str, Any], str]:
    """
    Aplica as seções do template num editor_config de clipe. Retorna (novo_editor_config, novo_crop_mode).
    No layout, o recorte da câmera já ajustado no clipe (cam.src) é preservado: o template muda
    a posição das caixas no quadro final, não onde a câmera está no vídeo original.
    """
    ed = copy.deepcopy(editor_config) if isinstance(editor_config, dict) else {}
    cfg = normalize_config(template_config)
    new_crop = crop_mode or "split_screen"

    if "layout" in cfg:
        sec = cfg["layout"]
        new_crop = sec["crop_mode"]
        tpl_layout = copy.deepcopy(sec.get("layout"))
        old = ed.get("layout") or ed.get("customLayout")
        if tpl_layout and isinstance(old, dict) and old.get("enabled"):
            old_cam = (old.get("cam") or {}).get("src")
            if isinstance(old_cam, dict):
                tpl_layout["cam"]["src"] = old_cam
        ed.pop("customLayout", None)
        ed["layout"] = normalize_layout(tpl_layout) if tpl_layout else None

    if "caption" in cfg:
        sec = cfg["caption"]
        ed["caption_enabled"] = sec["caption_enabled"]
        ed["caption_preset"] = sec["caption_preset"]
        ed["caption_config"] = sec["caption_config"]

    if "effects" in cfg:
        ed.update(cfg["effects"])

    if "audio" in cfg:
        ed.update(cfg["audio"])

    return ed, new_crop


def summarize(config: Dict[str, Any]) -> Dict[str, Any]:
    """Resumo curto para os cards do painel."""
    out: Dict[str, Any] = {"sections": [s for s in SECTIONS if s in config]}
    if "layout" in config:
        lay = config["layout"].get("layout")
        out["layout_name"] = (lay or {}).get("name") or config["layout"].get("crop_mode")
    if "caption" in config:
        c = config["caption"]
        out["caption_name"] = c.get("caption_preset") or (c.get("caption_config") or {}).get("style_mode") or "personalizada"
    if "effects" in config:
        e = config["effects"]
        out["effects_name"] = f"{e.get('motion_type')} · {e.get('transition_type')}"
    if "audio" in config:
        a = config["audio"]
        out["audio_name"] = a.get("bgm_file") or a.get("sfx_intro") or "sem música"
    return out
