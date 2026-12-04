"""
AUDIO LIBRARY — trilhas e efeitos sonoros 100% livres de direitos autorais.

Nenhum áudio de terceiros é baixado ou embutido: cada trilha é SINTETIZADA localmente
pelo FFmpeg (aevalsrc/anoisesrc) a partir de fórmulas matemáticas deste arquivo.
Como o som é gerado na sua máquina, não existe dono de direitos autorais nem risco de
Content ID / claim no YouTube, TikTok ou Instagram.

- Trilhas de fundo (bgm) vão para ./data/bgm  (mesma pasta da BGM enviada pelo usuário)
- Efeitos sonoros (sfx) vão para ./data/sfx

O editor (VideoEditor) lê:
- editor_config.bgm_file  -> ./data/bgm/<arquivo> em loop, com auto-ducking da voz
- editor_config.sfx_intro -> ./data/sfx/<arquivo> tocado no início do clipe (t=0)
"""

import logging
import os
import re
import shutil
import subprocess
from typing import Any, Dict, List, Optional

logger = logging.getLogger("AudioLibrary")

BGM_DIR = "./data/bgm"
SFX_DIR = "./data/sfx"
AUDIO_EXTS = (".mp3", ".wav", ".m4a", ".ogg", ".aac")
SAMPLE_RATE = 44100


def _pick(seq_expr: str, values: List[float]) -> str:
    """Expressão FFmpeg que devolve values[floor(seq_expr)] (índice 0..n-1) com if/lt aninhados."""
    expr = f"{values[-1]}"
    for i in range(len(values) - 2, -1, -1):
        expr = f"if(lt({seq_expr},{i + 1}),{values[i]},{expr})"
    return expr


def _chord_pad(chords: List[List[float]], chord_len: float, amp: float) -> str:
    """Pad de acordes: cada acorde dura chord_len s, com ataque suave e fade no fim (sem estalos)."""
    cycle = chord_len * len(chords)
    idx = f"floor(mod(t,{cycle})/{chord_len})"
    local = f"mod(t,{chord_len})"
    env = f"(1-exp(-6*{local}))*exp(-0.35*{local})*min(1,({chord_len}-{local})*8)"
    voices = []
    for v in range(len(chords[0])):
        freq = _pick(idx, [c[v] for c in chords])
        voices.append(f"sin(2*PI*{freq}*t)")
    return f"{amp}*{env}*(" + "+".join(voices) + f")/{len(chords[0])}"


def _kick(beat: float, amp: float, offset: float = 0.0) -> str:
    lt = f"mod(t+{offset},{beat})"
    return f"{amp}*sin(2*PI*(48+70*exp(-35*{lt}))*{lt})*exp(-9*{lt})"


def _hat(beat: float, amp: float, offset: float) -> str:
    lt = f"mod(t+{offset},{beat})"
    return f"{amp}*(random(0)*2-1)*exp(-70*{lt})"


def _arp(notes: List[float], step: float, amp: float) -> str:
    n = len(notes)
    idx = f"floor(mod(t/{step},{n}))"
    local = f"mod(t,{step})"
    env = f"exp(-7*{local})*min(1,{local}*200)*min(1,({step}-{local})*60)"
    freq = _pick(idx, notes)
    return f"{amp}*{env}*(sin(2*PI*{freq}*t)+0.3*sin(4*PI*{freq}*t))"


def _bass(notes: List[float], step: float, amp: float) -> str:
    n = len(notes)
    idx = f"floor(mod(t/{step},{n}))"
    local = f"mod(t,{step})"
    env = f"min(1,{local}*80)*min(1,({step}-{local})*30)*exp(-1.2*{local})"
    freq = _pick(idx, notes)
    return f"{amp}*{env}*(sin(2*PI*{freq}*t)+0.35*sin(4*PI*{freq}*t)+0.15*sin(6*PI*{freq}*t))"


# Notas (Hz)
E2, F2, G2 = 82.41, 87.31, 98.0
A2, C3, D3, E3, F3, G3, A3 = 110.0, 130.81, 146.83, 164.81, 174.61, 196.0, 220.0
B3, C4, D4, E4, F4, G4, A4, B4 = 246.94, 261.63, 293.66, 329.63, 349.23, 392.0, 440.0, 493.88
C5, D5, E5, G5, A5 = 523.25, 587.33, 659.25, 783.99, 880.0

LOFI_BEAT = 0.75        # 80 BPM
HYPE_BEAT = 0.46875     # 128 BPM
SYNTH_BEAT = 0.5        # 120 BPM

AUDIO_CATALOG: List[Dict[str, Any]] = [
    # ---------------- Trilhas de fundo (loops de 32 s) ----------------
    {
        "id": "lofi-chill", "kind": "bgm", "filename": "livre_lofi_chill.mp3",
        "title": "Lo-fi Chill", "mood": "Calmo / conversa / reação tranquila", "duration": 32.0,
        "expr": "+".join([
            _chord_pad([[A3, C4, E4, G4], [F3, A3, C4, E4], [C4, E4, G4, B4], [G3, B3, D4, F4]], 2.0, 0.55),
            _kick(LOFI_BEAT, 0.45),
            _hat(LOFI_BEAT, 0.05, LOFI_BEAT / 2),
        ]),
        "af": "lowpass=f=3200,aecho=0.6:0.5:120:0.25,volume=0.9",
    },
    {
        "id": "hype-gamer", "kind": "bgm", "filename": "livre_hype_gamer.mp3",
        "title": "Hype Gamer 128 BPM", "mood": "Clutch / jogada épica / energia alta", "duration": 32.0,
        "expr": "+".join([
            _kick(HYPE_BEAT, 0.6),
            _hat(HYPE_BEAT, 0.08, HYPE_BEAT / 2),
            _bass([A2, A2, C3, C3, G2, G2, E2, E2], HYPE_BEAT, 0.35),
            _arp([A4, C5, E5, A4, G4, C5, E5, G4], HYPE_BEAT / 2, 0.12),
        ]),
        "af": "highpass=f=35,acompressor=threshold=0.25:ratio=3,volume=0.85",
    },
    {
        "id": "suspense", "kind": "bgm", "filename": "livre_suspense.mp3",
        "title": "Suspense / Tensão", "mood": "Susto / terror / momento tenso", "duration": 32.0,
        "expr": "+".join([
            "0.30*(0.6+0.4*sin(2*PI*t/8))*(sin(2*PI*55*t)+sin(2*PI*58.27*t)+0.5*sin(2*PI*110*t))/2.5",
            _kick(1.0, 0.35),
            _kick(1.0, 0.25, 0.75),
            "0.04*(random(0)*2-1)*(0.5+0.5*sin(2*PI*t/16))",
        ]),
        "af": "lowpass=f=1800,aecho=0.7:0.6:300:0.3,volume=1.1",
    },
    {
        "id": "synthwave", "kind": "bgm", "filename": "livre_synthwave.mp3",
        "title": "Synthwave Pulse", "mood": "Montagem / highlights / retrô", "duration": 32.0,
        "expr": "+".join([
            _bass([A2] * 4 + [F2] * 4 + [C3] * 4 + [G2] * 4, SYNTH_BEAT / 2, 0.30),
            _kick(SYNTH_BEAT, 0.5),
            _hat(SYNTH_BEAT / 2, 0.04, SYNTH_BEAT / 4),
            _chord_pad([[A3, C4, E4], [F3, A3, C4], [C4, E4, G4], [G3, B3, D4]], 2.0, 0.25),
        ]),
        "af": "aecho=0.5:0.4:250:0.2,volume=0.9",
    },
    {
        "id": "comedy-bounce", "kind": "bgm", "filename": "livre_comedy_bounce.mp3",
        "title": "Comédia Saltitante", "mood": "Engraçado / zoeira / fail", "duration": 32.0,
        "expr": "+".join([
            _arp([C5, E5, G5, E5, D5, G4, B4, D5, C5, E5, G5, A5, G5, E5, D5, C5], 0.25, 0.22),
            _bass([C3, G2, C3, G3, F3, C3, G3, G2], 0.5, 0.30),
            _kick(0.5, 0.25),
        ]),
        "af": "volume=0.9",
    },
    {
        "id": "ambient-story", "kind": "bgm", "filename": "livre_ambient_story.mp3",
        "title": "Ambiente Narrativo", "mood": "História / storytelling / curiosidade", "duration": 32.0,
        "expr": "+".join([
            _chord_pad([[C4, E4, G4, B4], [A3, C4, E4, G4], [F3, A3, C4, E4], [G3, B3, D4, G4]], 4.0, 0.5),
            _arp([E5, G5, C5, D5, E5, G4, A4, C5], 0.5, 0.06),
        ]),
        "af": "lowpass=f=4000,aecho=0.8:0.7:400:0.35,volume=0.9",
    },
    # ---------------- Efeitos sonoros (SFX) ----------------
    {
        "id": "whoosh", "kind": "sfx", "filename": "livre_whoosh.mp3",
        "title": "Whoosh (transição)", "mood": "Entrada / troca de cena", "duration": 0.9,
        "source": "anoisesrc=d=0.9:c=pink:a=0.6:r=44100",
        "af": "highpass=f=400,lowpass=f=5000,volume=5,afade=t=in:d=0.45:curve=exp,afade=t=out:st=0.45:d=0.45,alimiter=limit=0.9",
    },
    {
        "id": "boom", "kind": "sfx", "filename": "livre_boom.mp3",
        "title": "Boom (impacto grave)", "mood": "Clutch / revelação / punch-in", "duration": 1.4,
        "expr": "0.9*sin(2*PI*(45+90*exp(-8*t))*t)*exp(-3.5*t)",
        "af": "alimiter=limit=0.9",
    },
    {
        "id": "ding", "kind": "sfx", "filename": "livre_ding.mp3",
        "title": "Ding (acerto)", "mood": "Acerto / conquista / ideia", "duration": 1.6,
        "expr": "0.5*sin(2*PI*1318*t)*exp(-4*t)+0.25*sin(2*PI*2637*t)*exp(-6*t)+0.15*sin(2*PI*1975*t)*exp(-5*t)",
        "af": "afade=t=out:st=1.3:d=0.3",
    },
    {
        "id": "pop", "kind": "sfx", "filename": "livre_pop.mp3",
        "title": "Pop (bolha)", "mood": "Texto surgindo / emoji", "duration": 0.3,
        "expr": "0.8*sin(2*PI*(500+1500*exp(-40*t))*t)*exp(-25*t)",
        "af": "anull",
    },
    {
        "id": "riser", "kind": "sfx", "filename": "livre_riser.mp3",
        "title": "Riser (tensão subindo)", "mood": "Antes do momento épico", "duration": 2.5,
        "expr": "0.35*sin(2*PI*(180*t+220*t*t))*(t/2.5)+0.12*(random(0)*2-1)*(t/2.5)",
        "af": "highpass=f=150,afade=t=out:st=2.4:d=0.1",
    },
    {
        "id": "glitch", "kind": "sfx", "filename": "livre_glitch.mp3",
        "title": "Glitch digital", "mood": "Erro / bug / transição glitch", "duration": 0.6,
        "expr": "0.5*(random(0)*2-1)*lt(mod(t,0.12),0.05)+0.3*sin(2*PI*(800+600*floor(mod(t*25,4)))*t)*lt(mod(t,0.12),0.08)",
        "af": "afade=t=out:st=0.45:d=0.15",
    },
]

CATALOG_BY_ID: Dict[str, Dict[str, Any]] = {item["id"]: item for item in AUDIO_CATALOG}
CATALOG_BY_FILENAME: Dict[str, Dict[str, Any]] = {item["filename"]: item for item in AUDIO_CATALOG}

# Onde baixar mais música livre (o usuário envia o arquivo pelo painel)
FREE_MUSIC_SOURCES = [
    {"name": "Biblioteca de Áudio do YouTube", "url": "https://www.youtube.com/audiolibrary", "note": "Gratuita para vídeos do YouTube; algumas faixas pedem crédito na descrição."},
    {"name": "Pixabay Music", "url": "https://pixabay.com/music/", "note": "Licença Pixabay: uso livre, inclusive comercial, sem crédito obrigatório."},
    {"name": "Free Music Archive (CC0)", "url": "https://freemusicarchive.org/", "note": "Filtre pela licença CC0 / CC BY para usar sem problemas."},
]


def _dir_for(kind: str) -> str:
    return SFX_DIR if kind == "sfx" else BGM_DIR


def track_path(item: Dict[str, Any]) -> str:
    return os.path.join(_dir_for(item["kind"]), item["filename"])


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def generate_track(track_id: str, force: bool = False) -> Optional[str]:
    """Sintetiza uma trilha/efeito do catálogo. Retorna o caminho do arquivo (ou None se falhar)."""
    item = CATALOG_BY_ID.get(track_id)
    if not item:
        return None
    out_path = track_path(item)
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 1024 and not force:
        return out_path
    if not ffmpeg_available():
        logger.warning("FFmpeg não encontrado; não foi possível gerar '%s'.", track_id)
        return None

    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    if item.get("source"):
        src = item["source"]
    else:
        src = f"aevalsrc='{item['expr']}':s={SAMPLE_RATE}:d={item['duration']}"
    af = item.get("af") or "anull"
    if item["kind"] == "bgm":
        # Loop sem emenda audível: fade curto nas pontas + normalização de volume
        af += f",afade=t=in:d=0.05,afade=t=out:st={item['duration'] - 0.05:.2f}:d=0.05,loudnorm=I=-18:TP=-2"
    tmp_path = out_path + ".tmp.mp3"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-f", "lavfi", "-i", src,
        "-af", af, "-ac", "2", "-ar", str(SAMPLE_RATE), "-b:a", "160k",
        tmp_path,
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
        if res.returncode != 0 or not os.path.isfile(tmp_path) or os.path.getsize(tmp_path) < 512:
            logger.warning("Falha ao gerar trilha '%s': %s", track_id, (res.stderr or "")[-400:])
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            return None
        os.replace(tmp_path, out_path)
        return out_path
    except Exception as exc:
        logger.warning("Erro ao gerar trilha '%s': %s", track_id, exc)
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        return None


def ensure_file(filename: str, kind: str) -> bool:
    """Garante que um arquivo referenciado por um template existe (gera se for do catálogo livre)."""
    if not filename:
        return True
    safe = os.path.basename(filename)
    if os.path.isfile(os.path.join(_dir_for(kind), safe)):
        return True
    item = CATALOG_BY_FILENAME.get(safe)
    if item and item["kind"] == kind:
        return generate_track(item["id"]) is not None
    return False


def list_library() -> Dict[str, Any]:
    """Catálogo livre + arquivos enviados pelo usuário (bgm e sfx)."""
    catalog = []
    for item in AUDIO_CATALOG:
        path = track_path(item)
        catalog.append({
            "id": item["id"],
            "kind": item["kind"],
            "filename": item["filename"],
            "title": item["title"],
            "mood": item["mood"],
            "duration": item["duration"],
            "generated": os.path.isfile(path),
            "license": "Gerada localmente — livre de direitos autorais",
        })

    def _scan(folder: str, kind: str) -> List[Dict[str, Any]]:
        os.makedirs(folder, exist_ok=True)
        out = []
        for fn in sorted(os.listdir(folder)):
            if not fn.lower().endswith(AUDIO_EXTS) or fn.endswith(".tmp.mp3"):
                continue
            fp = os.path.join(folder, fn)
            item = CATALOG_BY_FILENAME.get(fn)
            out.append({
                "filename": fn,
                "kind": kind,
                "title": item["title"] if item else fn,
                "size_kb": round(os.path.getsize(fp) / 1024, 1),
                "builtin": bool(item),
            })
        return out

    return {
        "catalog": catalog,
        "bgm_files": _scan(BGM_DIR, "bgm"),
        "sfx_files": _scan(SFX_DIR, "sfx"),
        "free_sources": FREE_MUSIC_SOURCES,
        "ffmpeg": ffmpeg_available(),
    }


def safe_audio_filename(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", os.path.basename(name or "audio.mp3"))
