"""
PAINEL DE MÉTRICAS PÓS-PUBLICAÇÃO

Acompanha o desempenho dos Shorts depois de publicados e devolve isso para a esteira:

1. Coleta
   - Real: YouTube Data API v3 (views, likes, comentários) + YouTube Analytics API v2
     (retenção média, duração média assistida, inscritos ganhos e, quando a conta libera,
     impressões e CTR da miniatura). Precisa do token OAuth de cada canal de destino.
   - Simulada (modo demonstração): enquanto o canal não tem OAuth/dados reais, cada Short
     publicado ganha uma curva de crescimento determinística (mesmo post = mesmos números),
     marcada como `simulated`. Assim que chega o primeiro dado real do post, os simulados dele
     são apagados.
   Cada coleta grava uma foto acumulada em `post_metric_snapshots`; a diferença entre fotos dá
   a evolução por dia/semana/mês.

2. Painel: KPIs com variação contra o período anterior, série temporal, comparativo entre
   canais (com sparkline) e ranking dos melhores Shorts.

3. Realimentação dos pesos: cada canal ganha uma nota de desempenho (0-100) a partir dos seus
   Shorts recentes; com `METRICS_AUTO_WEIGHTS` ligado, os pesos dos canais ativos andam na
   direção dessa nota (no máximo 1x por dia, com piso mínimo por canal e soma sempre 100%).
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import math
import os
import random
from collections import defaultdict
from typing import Any, Dict, Iterable, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.database.models import (
    DestinationChannel,
    PostMetricSnapshot,
    ScheduledPost,
    SystemSetting,
)
from app.services.dest_weights import largest_remainder

logger = logging.getLogger("MetricsDashboard")

# ---------------------------------------------------------------------------
# Configuração
# ---------------------------------------------------------------------------
SETTING_AUTO_WEIGHTS = "METRICS_AUTO_WEIGHTS"
SETTING_DEMO_MODE = "METRICS_DEMO_MODE"
SETTING_STRENGTH = "METRICS_WEIGHT_STRENGTH"      # 0-100: quanto a nota puxa o peso a cada ajuste
SETTING_MIN_WEIGHT = "METRICS_MIN_WEIGHT"         # piso (%) de cada canal ativo
SETTING_LOOKBACK = "METRICS_LOOKBACK_DAYS"        # janela de Shorts usada na nota do canal
SETTING_LAST_WEIGHTS = "METRICS_LAST_WEIGHT_UPDATE"
SETTING_WEIGHT_HISTORY = "METRICS_WEIGHT_HISTORY"
SETTING_LAST_SYNC = "METRICS_LAST_SYNC"

DEFAULTS = {
    SETTING_AUTO_WEIGHTS: "false",
    SETTING_DEMO_MODE: "true",
    SETTING_STRENGTH: "35",
    SETTING_MIN_WEIGHT: "5",
    SETTING_LOOKBACK: "28",
}

AUTO_WEIGHT_MIN_INTERVAL_H = 24     # realimentação automática no máximo 1x por dia
PERIODIC_SYNC_INTERVAL_H = 6        # worker 24/7 sincroniza a cada 6h
MIN_POSTS_FOR_SCORE = 2             # canal precisa de pelo menos 2 Shorts medidos para ter nota
SIM_MAX_BACKFILL_DAYS = 120
SIM_MIN_GAP_H = 3                   # não grava foto simulada nova com menos de 3h da anterior

EXCLUDED_STATUSES = ("cancelled", "failed")
PERIODS = ("day", "week", "month")


def _now() -> dt.datetime:
    """UTC sem fuso (o SQLite devolve datetimes 'naive')."""
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)


def _naive(value: Optional[dt.datetime]) -> Optional[dt.datetime]:
    if value is None:
        return None
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


def _is_real_video_id(video_id: Optional[str]) -> bool:
    return bool(video_id) and not str(video_id).startswith("yt_sim_")


def _bucket_start(ts: dt.datetime, period: str) -> dt.date:
    d = ts.date()
    if period == "week":
        return d - dt.timedelta(days=d.weekday())
    if period == "month":
        return d.replace(day=1)
    return d


def _next_bucket(d: dt.date, period: str) -> dt.date:
    if period == "week":
        return d + dt.timedelta(days=7)
    if period == "month":
        return (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    return d + dt.timedelta(days=1)


def _pct_change(cur: float, prev: float) -> Optional[float]:
    if prev <= 0:
        return None
    return round((cur - prev) * 100.0 / prev, 1)


def performance_score(views: int, likes: int, comments: int, retention: float, ctr: float, subs: int) -> float:
    """
    Nota 0-100 de um Short. Componentes normalizados (escala log nas views para um viral não
    esmagar o resto); componentes sem dado (retenção/CTR zerados) saem da conta em vez de
    puxar a nota para baixo.
    """
    views = max(0, int(views or 0))
    if views <= 0:
        return 0.0
    parts: List[Tuple[float, float]] = [
        (0.40, min(1.0, math.log10(1 + views) / 6.0)),                       # 1M views = teto
        (0.15, min(1.0, ((likes or 0) + 2 * (comments or 0)) / views / 0.10)),  # engajamento 10% = teto
        (0.10, min(1.0, (subs or 0) / views / 0.01)),                           # 1 inscrito a cada 100 views = teto
    ]
    if retention and retention > 0:
        parts.append((0.25, min(1.0, float(retention) / 100.0)))
    if ctr and ctr > 0:
        parts.append((0.10, min(1.0, float(ctr) / 12.0)))
    total_w = sum(w for w, _ in parts)
    return round(100.0 * sum(w * v for w, v in parts) / total_w, 1)


class MetricsDashboardService:
    def __init__(self, db: Session):
        self.db = db

    # ------------------------------------------------------------------ settings
    def _get(self, key: str) -> str:
        row = self.db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if row and row.value is not None:
            return row.value
        return DEFAULTS.get(key, "")

    def _set(self, key: str, value: str, description: str = "") -> None:
        row = self.db.query(SystemSetting).filter(SystemSetting.key == key).first()
        if row:
            row.value = value
        else:
            self.db.add(SystemSetting(key=key, value=value, description=description or None))

    def _get_int(self, key: str, lo: int, hi: int) -> int:
        try:
            return max(lo, min(hi, int(float(self._get(key)))))
        except (TypeError, ValueError):
            return max(lo, min(hi, int(DEFAULTS.get(key, lo))))

    def _get_bool(self, key: str) -> bool:
        return str(self._get(key)).strip().lower() in ("1", "true", "yes", "on", "sim")

    def get_settings(self) -> Dict[str, Any]:
        return {
            "auto_weights": self._get_bool(SETTING_AUTO_WEIGHTS),
            "demo_mode": self._get_bool(SETTING_DEMO_MODE),
            "strength": self._get_int(SETTING_STRENGTH, 0, 100),
            "min_weight": self._get_int(SETTING_MIN_WEIGHT, 0, 30),
            "lookback_days": self._get_int(SETTING_LOOKBACK, 7, 180),
            "last_sync": self._get(SETTING_LAST_SYNC) or None,
            "last_weight_update": self._get(SETTING_LAST_WEIGHTS) or None,
        }

    def update_settings(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if "auto_weights" in payload:
            self._set(SETTING_AUTO_WEIGHTS, "true" if payload["auto_weights"] else "false",
                      "Métricas pós-publicação ajustam automaticamente os pesos dos canais de destino")
        if "demo_mode" in payload:
            self._set(SETTING_DEMO_MODE, "true" if payload["demo_mode"] else "false",
                      "Gera métricas simuladas para Shorts sem dados reais do YouTube")
        for field, key, lo, hi, desc in (
            ("strength", SETTING_STRENGTH, 0, 100, "Força (%) da realimentação de pesos por desempenho"),
            ("min_weight", SETTING_MIN_WEIGHT, 0, 30, "Peso mínimo (%) de cada canal ativo na realimentação"),
            ("lookback_days", SETTING_LOOKBACK, 7, 180, "Janela (dias) de Shorts usada na nota de cada canal"),
        ):
            if field in payload:
                try:
                    val = max(lo, min(hi, int(float(payload[field]))))
                except (TypeError, ValueError):
                    continue
                self._set(key, str(val), desc)
        self.db.commit()
        return self.get_settings()

    # ------------------------------------------------------------------ posts
    def _published_at(self, p: ScheduledPost) -> Optional[dt.datetime]:
        return _naive(p.published_at) or _naive(p.scheduled_for)

    def measurable_posts(self, include_unconfirmed: bool = False) -> List[ScheduledPost]:
        """
        Shorts que já deveriam estar no ar.
        - Sempre: status 'published', ou com youtube_video_id e horário de publicação já passado.
        - include_unconfirmed (modo demonstração): qualquer post não cancelado/falho cujo horário já
          passou, para o painel ter o que mostrar antes de o upload real estar configurado.
        """
        now = _now()
        out = []
        q = self.db.query(ScheduledPost).filter(~ScheduledPost.status.in_(EXCLUDED_STATUSES))
        for p in q.all():
            pub = self._published_at(p)
            if pub is None or pub > now:
                continue
            if p.status == "published" or p.youtube_video_id or include_unconfirmed:
                out.append(p)
        return out

    # ------------------------------------------------------------------ snapshots
    def _record(self, post: ScheduledPost, when: dt.datetime, values: Dict[str, Any], source: str) -> None:
        self.db.add(PostMetricSnapshot(
            post_id=post.id,
            destination_channel_id=post.destination_channel_id,
            captured_at=when,
            views=int(values.get("views", 0) or 0),
            likes=int(values.get("likes", 0) or 0),
            comments=int(values.get("comments", 0) or 0),
            avg_retention_pct=float(values.get("retention", 0.0) or 0.0),
            ctr_pct=float(values.get("ctr", 0.0) or 0.0),
            impressions=int(values.get("impressions", 0) or 0),
            subscribers_gained=int(values.get("subs", 0) or 0),
            avg_view_duration_s=float(values.get("avg_view_s", 0.0) or 0.0),
            source=source,
        ))

    def _apply_to_post(self, post: ScheduledPost, values: Dict[str, Any], source: str, when: dt.datetime) -> None:
        post.views_count = int(values.get("views", 0) or 0)
        post.likes_count = int(values.get("likes", 0) or 0)
        post.comments_count = int(values.get("comments", 0) or 0)
        if values.get("retention"):
            post.avg_retention_pct = round(float(values["retention"]), 1)
        if values.get("ctr"):
            post.ctr_pct = round(float(values["ctr"]), 2)
        if values.get("impressions"):
            post.impressions_count = int(values["impressions"])
        if values.get("subs") is not None:
            post.subscribers_gained = int(values.get("subs") or 0)
        if values.get("avg_view_s"):
            post.avg_view_duration_s = round(float(values["avg_view_s"]), 1)
        post.metrics_source = source
        post.metrics_updated_at = when

    # ------------------------------------------------------------------ simulação
    @staticmethod
    def _sim_profile(post: ScheduledPost) -> Dict[str, float]:
        """Parâmetros fixos por post (semente = id), para os números não pularem entre coletas."""
        rng = random.Random(post.id * 7919 + 17)
        ch_rng = random.Random((post.destination_channel_id or 0) * 104729 + 3)
        clip = post.clip
        virality = (getattr(clip, "virality_score", None) or 75) / 100.0
        hook = (getattr(clip, "hook_score", None) or 80) / 100.0
        duration = float(getattr(clip, "duration", None) or 40.0)
        channel_factor = ch_rng.uniform(0.55, 1.5)
        quality = max(0.2, virality * channel_factor * rng.lognormvariate(0, 0.35))
        return {
            "final_views": 300 + 22000 * quality ** 2 * rng.lognormvariate(0, 0.75),
            "tau_days": rng.uniform(1.2, 5.0),
            "tail_per_day": rng.uniform(0.002, 0.01),
            "like_rate": rng.uniform(0.025, 0.06) * (0.7 + 0.6 * quality),
            "comment_rate": rng.uniform(0.0015, 0.008),
            "sub_rate": rng.uniform(0.0008, 0.005) * (0.6 + 0.8 * quality),
            "retention": max(35.0, min(112.0, 38 + 55 * hook * channel_factor ** 0.3 + rng.gauss(0, 6))),
            "ctr": max(2.0, min(14.0, rng.uniform(3.5, 9.5) * (0.8 + 0.4 * quality))),
            "duration": duration,
        }

    @staticmethod
    def _sim_values(profile: Dict[str, float], age_days: float) -> Dict[str, Any]:
        t = max(0.0, age_days)
        growth = (1 - math.exp(-t / profile["tau_days"])) + profile["tail_per_day"] * t
        views = int(profile["final_views"] * growth)
        retention = profile["retention"] * (1 - 0.04 * (1 - math.exp(-t / 10)))  # cai um pouco com o alcance
        ctr = profile["ctr"]
        return {
            "views": views,
            "likes": int(views * profile["like_rate"]),
            "comments": int(views * profile["comment_rate"]),
            "subs": int(views * profile["sub_rate"]),
            "retention": round(retention, 1),
            "ctr": round(ctr, 2),
            "impressions": int(views * 100.0 / ctr) if ctr > 0 else 0,
            "avg_view_s": round(profile["duration"] * min(1.0, retention / 100.0), 1),
        }

    def simulate(self, posts: Optional[Iterable[ScheduledPost]] = None) -> int:
        """Gera/atualiza fotos simuladas dos posts sem dado real. Retorna quantos posts foram tocados."""
        now = _now()
        touched = 0
        if posts is None:
            posts = self.measurable_posts(include_unconfirmed=True)
        for p in posts:
            if p.metrics_source == "youtube":
                continue
            pub = self._published_at(p)
            if pub is None or pub > now:
                continue
            profile = self._sim_profile(p)
            last = (
                self.db.query(PostMetricSnapshot)
                .filter(PostMetricSnapshot.post_id == p.id)
                .order_by(PostMetricSnapshot.captured_at.desc())
                .first()
            )
            times: List[dt.datetime] = []
            if last is None:
                start = max(pub, now - dt.timedelta(days=SIM_MAX_BACKFILL_DAYS))
                k = 1
                while True:
                    ts = pub + dt.timedelta(days=k)
                    if ts >= now:
                        break
                    if ts >= start:
                        times.append(ts)
                    k += 1
                times.append(now)
            elif last.source == "simulated" and (now - _naive(last.captured_at)) >= dt.timedelta(hours=SIM_MIN_GAP_H):
                times.append(now)
            elif last.source != "simulated":
                continue
            for ts in times:
                vals = self._sim_values(profile, (ts - pub).total_seconds() / 86400.0)
                self._record(p, ts, vals, "simulated")
            if times:
                self._apply_to_post(p, self._sim_values(profile, (times[-1] - pub).total_seconds() / 86400.0), "simulated", times[-1])
                touched += 1
        self.db.flush()
        return touched

    def clear_simulated(self) -> int:
        n = self.db.query(PostMetricSnapshot).filter(PostMetricSnapshot.source == "simulated").delete(synchronize_session=False)
        for p in self.db.query(ScheduledPost).filter(ScheduledPost.metrics_source == "simulated").all():
            p.views_count = p.likes_count = p.comments_count = 0
            p.avg_retention_pct = 0.0
            p.ctr_pct = 0.0
            p.impressions_count = 0
            p.subscribers_gained = 0
            p.avg_view_duration_s = 0.0
            p.metrics_source = None
            p.metrics_updated_at = None
        self.db.commit()
        return int(n or 0)

    # ------------------------------------------------------------------ coleta real
    def sync_real(self) -> Dict[str, Any]:
        result = {"channels": 0, "videos": 0, "analytics_videos": 0, "errors": [], "needs_reconnect": []}
        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
            from googleapiclient.discovery import build
        except ImportError:
            result["errors"].append("Bibliotecas Google API não instaladas (pip install -r requirements.txt).")
            return result

        now = _now()
        posts = [p for p in self.measurable_posts() if _is_real_video_id(p.youtube_video_id)]
        by_dest: Dict[int, List[ScheduledPost]] = defaultdict(list)
        for p in posts:
            by_dest[p.destination_channel_id].append(p)

        for dest in self.db.query(DestinationChannel).all():
            dest_posts = by_dest.get(dest.id) or []
            token = dest.oauth_credentials_path
            if not dest_posts or not token or not os.path.exists(token):
                continue
            try:
                creds = Credentials.from_authorized_user_file(token)
                if creds and creds.expired and creds.refresh_token:
                    creds.refresh(Request())
                    with open(token, "w", encoding="utf-8") as f:
                        f.write(creds.to_json())
                youtube = build("youtube", "v3", credentials=creds, cache_discovery=False)
            except Exception as exc:
                result["errors"].append(f"{dest.name}: {exc}")
                continue

            result["channels"] += 1
            values: Dict[str, Dict[str, Any]] = {}
            vid_map = {p.youtube_video_id: p for p in dest_posts}
            ids = list(vid_map.keys())

            # 1. Data API: views, likes, comentários
            for i in range(0, len(ids), 50):
                try:
                    resp = youtube.videos().list(part="statistics", id=",".join(ids[i:i + 50])).execute()
                except Exception as exc:
                    result["errors"].append(f"{dest.name}: {exc}")
                    continue
                for item in resp.get("items", []):
                    st = item.get("statistics", {})
                    values[item["id"]] = {
                        "views": int(st.get("viewCount", 0) or 0),
                        "likes": int(st.get("likeCount", 0) or 0),
                        "comments": int(st.get("commentCount", 0) or 0),
                    }

            # 2. Analytics API: retenção, duração média, inscritos ganhos (+ CTR quando liberado)
            granted = set(getattr(creds, "scopes", None) or [])
            if granted and "https://www.googleapis.com/auth/yt-analytics.readonly" not in granted:
                result["needs_reconnect"].append(dest.name)
            else:
                try:
                    yta = build("youtubeAnalytics", "v2", credentials=creds, cache_discovery=False)
                    start_date = min(self._published_at(p) for p in dest_posts).date().isoformat()
                    end_date = now.date().isoformat()
                    for i in range(0, len(ids), 50):
                        batch = ids[i:i + 50]
                        base = dict(ids="channel==MINE", startDate=start_date, endDate=end_date,
                                    dimensions="video", filters="video==" + ",".join(batch), maxResults=len(batch))
                        rep = yta.reports().query(
                            metrics="views,averageViewPercentage,averageViewDuration,subscribersGained", **base
                        ).execute()
                        for row in rep.get("rows") or []:
                            vid = row[0]
                            v = values.setdefault(vid, {})
                            v["retention"] = float(row[2] or 0.0)
                            v["avg_view_s"] = float(row[3] or 0.0)
                            v["subs"] = int(row[4] or 0)
                            result["analytics_videos"] += 1
                        try:  # CTR/impressões: nem toda conta/versão da API expõe
                            rep2 = yta.reports().query(
                                metrics="videoThumbnailImpressions,videoThumbnailImpressionsClickRate", **base
                            ).execute()
                            for row in rep2.get("rows") or []:
                                v = values.setdefault(row[0], {})
                                v["impressions"] = int(row[1] or 0)
                                v["ctr"] = float(row[2] or 0.0)
                        except Exception:
                            pass
                except Exception as exc:
                    msg = str(exc)
                    if "insufficient" in msg.lower() or "403" in msg:
                        result["needs_reconnect"].append(dest.name)
                    else:
                        result["errors"].append(f"{dest.name} (Analytics): {msg[:160]}")

            for vid, vals in values.items():
                post = vid_map.get(vid)
                if not post or "views" not in vals:
                    continue
                if post.metrics_source != "youtube":
                    self.db.query(PostMetricSnapshot).filter(
                        PostMetricSnapshot.post_id == post.id, PostMetricSnapshot.source != "youtube"
                    ).delete(synchronize_session=False)
                # Mantém retenção/CTR já salvos se a Analytics API não respondeu desta vez
                full = {
                    "retention": post.avg_retention_pct if post.metrics_source == "youtube" else 0.0,
                    "ctr": post.ctr_pct if post.metrics_source == "youtube" else 0.0,
                    "impressions": post.impressions_count if post.metrics_source == "youtube" else 0,
                    "subs": post.subscribers_gained if post.metrics_source == "youtube" else 0,
                    "avg_view_s": post.avg_view_duration_s if post.metrics_source == "youtube" else 0.0,
                }
                full.update({k: v for k, v in vals.items() if v is not None})
                self._record(post, now, full, "youtube")
                self._apply_to_post(post, full, "youtube", now)
                result["videos"] += 1
        self.db.flush()
        return result

    # ------------------------------------------------------------------ sincronização
    def sync(self, allow_auto_weights: bool = True) -> Dict[str, Any]:
        real = self.sync_real()
        simulated = 0
        if self._get_bool(SETTING_DEMO_MODE):
            simulated = self.simulate()
        now = _now()
        self._set(SETTING_LAST_SYNC, now.isoformat() + "Z", "Última coleta de métricas pós-publicação")
        self.db.commit()

        weights = None
        if allow_auto_weights and self._get_bool(SETTING_AUTO_WEIGHTS):
            weights = self.apply_weight_feedback(auto=True)

        parts = []
        if real["videos"]:
            parts.append(f"{real['videos']} Short(s) com dados reais do YouTube")
        if simulated:
            parts.append(f"{simulated} Short(s) com dados simulados")
        if real["needs_reconnect"]:
            parts.append("reconecte " + ", ".join(sorted(set(real["needs_reconnect"]))) + " para liberar retenção/CTR")
        if weights and weights.get("applied"):
            parts.append("pesos dos canais realimentados")
        return {
            "status": "synced",
            "real": real,
            "simulated_posts": simulated,
            "weights": weights,
            "message": ("Métricas atualizadas: " + "; ".join(parts) + ".") if parts else (
                "As métricas já estão em dia (dados simulados avançam a cada 3h)."
                if self.measurable_posts(include_unconfirmed=self._get_bool(SETTING_DEMO_MODE))
                else "Nenhum Short publicado com métricas para atualizar ainda."
            ),
        }

    def maybe_periodic_sync(self) -> Optional[Dict[str, Any]]:
        """Chamado pelo worker 24/7: sincroniza se a última coleta tem mais de 6h."""
        last = self._get(SETTING_LAST_SYNC)
        if last:
            try:
                last_dt = dt.datetime.fromisoformat(last.rstrip("Z"))
                if _now() - last_dt < dt.timedelta(hours=PERIODIC_SYNC_INTERVAL_H):
                    return None
            except ValueError:
                pass
        return self.sync()

    # ------------------------------------------------------------------ agregação
    def _snapshots_by_post(self, post_ids: List[int]) -> Dict[int, List[PostMetricSnapshot]]:
        out: Dict[int, List[PostMetricSnapshot]] = defaultdict(list)
        if not post_ids:
            return out
        for i in range(0, len(post_ids), 500):
            rows = (
                self.db.query(PostMetricSnapshot)
                .filter(PostMetricSnapshot.post_id.in_(post_ids[i:i + 500]))
                .order_by(PostMetricSnapshot.captured_at.asc(), PostMetricSnapshot.id.asc())
                .all()
            )
            for r in rows:
                out[r.post_id].append(r)
        return out

    @staticmethod
    def _post_latest(p: ScheduledPost) -> Dict[str, Any]:
        return {
            "views": int(p.views_count or 0),
            "likes": int(p.likes_count or 0),
            "comments": int(p.comments_count or 0),
            "retention": float(p.avg_retention_pct or 0.0),
            "ctr": float(p.ctr_pct or 0.0),
            "impressions": int(p.impressions_count or 0),
            "subs": int(p.subscribers_gained or 0),
        }

    def dashboard(self, period: str = "day", range_days: int = 30, channel_id: Optional[int] = None) -> Dict[str, Any]:
        period = period if period in PERIODS else "day"
        range_days = max(1, min(730, int(range_days or 30)))
        now = _now()
        start = now - dt.timedelta(days=range_days)
        prev_start = start - dt.timedelta(days=range_days)
        settings = self.get_settings()

        dests = self.db.query(DestinationChannel).order_by(DestinationChannel.id.asc()).all()
        dest_map = {d.id: d for d in dests}
        posts = [p for p in self.measurable_posts(include_unconfirmed=settings["demo_mode"])
                 if channel_id is None or p.destination_channel_id == channel_id]
        snaps = self._snapshots_by_post([p.id for p in posts])

        # Buckets contínuos (zerados quando não há crescimento)
        buckets: List[dt.date] = []
        b = _bucket_start(start, period)
        end_b = _bucket_start(now, period)
        while b <= end_b and len(buckets) < 800:
            buckets.append(b)
            b = _next_bucket(b, period)
        idx = {bk: i for i, bk in enumerate(buckets)}

        def blank():
            return {"views": 0, "likes": 0, "comments": 0, "subs": 0, "ret_w": 0.0, "ret_v": 0, "ctr_w": 0.0, "ctr_i": 0}

        series = [blank() for _ in buckets]
        ch_series: Dict[int, List[int]] = defaultdict(lambda: [0] * len(buckets))
        totals_cur = {"views": 0, "likes": 0, "comments": 0, "subs": 0}
        totals_prev = {"views": 0, "likes": 0, "comments": 0, "subs": 0}
        sources = defaultdict(int)

        for p in posts:
            prev_vals = {"views": 0, "likes": 0, "comments": 0, "subs": 0}
            last_in_bucket: Dict[int, PostMetricSnapshot] = {}
            for s in snaps.get(p.id, []):
                ts = _naive(s.captured_at)
                cur_vals = {"views": s.views or 0, "likes": s.likes or 0, "comments": s.comments or 0, "subs": s.subscribers_gained or 0}
                delta = {k: max(0, cur_vals[k] - prev_vals[k]) for k in cur_vals}
                prev_vals = cur_vals
                if ts >= start:
                    for k in totals_cur:
                        totals_cur[k] += delta[k]
                    bi = idx.get(_bucket_start(ts, period))
                    if bi is not None:
                        for k in delta:
                            series[bi][k] += delta[k]
                        ch_series[p.destination_channel_id][bi] += delta["views"]
                        last_in_bucket[bi] = s
                elif ts >= prev_start:
                    for k in totals_prev:
                        totals_prev[k] += delta[k]
            for bi, s in last_in_bucket.items():
                if s.avg_retention_pct and s.views:
                    series[bi]["ret_w"] += s.avg_retention_pct * s.views
                    series[bi]["ret_v"] += s.views
                if s.ctr_pct and s.impressions:
                    series[bi]["ctr_w"] += s.ctr_pct * s.impressions
                    series[bi]["ctr_i"] += s.impressions
            if p.metrics_source:
                sources[p.metrics_source] += 1

        timeseries = [{
            "bucket": bk.isoformat(),
            "views": series[i]["views"],
            "likes": series[i]["likes"],
            "comments": series[i]["comments"],
            "subs": series[i]["subs"],
            "retention": round(series[i]["ret_w"] / series[i]["ret_v"], 1) if series[i]["ret_v"] else None,
            "ctr": round(series[i]["ctr_w"] / series[i]["ctr_i"], 2) if series[i]["ctr_i"] else None,
        } for i, bk in enumerate(buckets)]

        # KPIs vitalícios (última foto de cada Short)
        life = {"views": 0, "likes": 0, "comments": 0, "subs": 0, "ret_w": 0.0, "ret_v": 0, "ctr_w": 0.0, "ctr_i": 0}
        posts_in_range = 0
        for p in posts:
            v = self._post_latest(p)
            for k in ("views", "likes", "comments", "subs"):
                life[k] += v[k]
            if v["retention"] > 0 and v["views"] > 0:
                life["ret_w"] += v["retention"] * v["views"]
                life["ret_v"] += v["views"]
            if v["ctr"] > 0 and v["impressions"] > 0:
                life["ctr_w"] += v["ctr"] * v["impressions"]
                life["ctr_i"] += v["impressions"]
            if self._published_at(p) and self._published_at(p) >= start:
                posts_in_range += 1

        kpis = {
            "views": {"period": totals_cur["views"], "change_pct": _pct_change(totals_cur["views"], totals_prev["views"]), "lifetime": life["views"]},
            "likes": {"period": totals_cur["likes"], "change_pct": _pct_change(totals_cur["likes"], totals_prev["likes"]), "lifetime": life["likes"]},
            "comments": {"period": totals_cur["comments"], "change_pct": _pct_change(totals_cur["comments"], totals_prev["comments"]), "lifetime": life["comments"]},
            "subs": {"period": totals_cur["subs"], "change_pct": _pct_change(totals_cur["subs"], totals_prev["subs"]), "lifetime": life["subs"]},
            "retention": {"value": round(life["ret_w"] / life["ret_v"], 1) if life["ret_v"] else None},
            "ctr": {"value": round(life["ctr_w"] / life["ctr_i"], 2) if life["ctr_i"] else None},
            "posts": {"period": posts_in_range, "lifetime": len(posts)},
        }

        # Comparativo entre canais + sugestão de pesos
        scores = self.channel_scores()
        suggestion = self.suggest_weights(scores=scores)
        channels = []
        for d in dests:
            if channel_id is not None and d.id != channel_id:
                continue
            ch_posts = [p for p in posts if p.destination_channel_id == d.id]
            lv = [self._post_latest(p) for p in ch_posts]
            views = sum(x["views"] for x in lv)
            eng = sum(x["likes"] + x["comments"] for x in lv)
            ret_pairs = [(x["retention"], x["views"]) for x in lv if x["retention"] > 0 and x["views"] > 0]
            ctr_pairs = [(x["ctr"], x["impressions"]) for x in lv if x["ctr"] > 0 and x["impressions"] > 0]
            sc = scores.get(d.id, {})
            channels.append({
                "channel_id": d.id,
                "name": d.name,
                "is_active": bool(d.is_active),
                "oauth_connected": bool(d.oauth_credentials_path and os.path.exists(d.oauth_credentials_path)),
                "posts": len(ch_posts),
                "views": views,
                "views_period": sum(ch_series[d.id]) if d.id in ch_series else 0,
                "avg_views": round(views / len(ch_posts)) if ch_posts else 0,
                "engagement_pct": round(eng * 100.0 / views, 2) if views else None,
                "retention": round(sum(r * v for r, v in ret_pairs) / sum(v for _, v in ret_pairs), 1) if ret_pairs else None,
                "ctr": round(sum(c * i for c, i in ctr_pairs) / sum(i for _, i in ctr_pairs), 2) if ctr_pairs else None,
                "subs": sum(x["subs"] for x in lv),
                "score": sc.get("score"),
                "scored_posts": sc.get("posts", 0),
                "weight": int(d.weight or 0),
                "suggested_weight": suggestion["weights"].get(d.id),
                "spark": ch_series[d.id] if d.id in ch_series else [0] * len(buckets),
                "simulated": any(p.metrics_source == "simulated" for p in ch_posts),
            })
        channels.sort(key=lambda c: (c["score"] if c["score"] is not None else -1, c["views"]), reverse=True)

        # Top Shorts
        top = []
        for p in posts:
            v = self._post_latest(p)
            if v["views"] <= 0:
                continue
            clip = p.clip
            streamer = None
            if clip and clip.video and clip.video.channel:
                streamer = clip.video.channel.name
            thumb = None
            if clip and clip.thumbnail_path and os.path.exists(clip.thumbnail_path):
                thumb = "/media/thumbnails/" + os.path.basename(clip.thumbnail_path)
            pub = self._published_at(p)
            top.append({
                "post_id": p.id,
                "clip_id": p.clip_id,
                "title": (clip.title if clip else None) or f"Short #{p.id}",
                "channel_id": p.destination_channel_id,
                "channel_name": dest_map[p.destination_channel_id].name if p.destination_channel_id in dest_map else f"Canal #{p.destination_channel_id}",
                "streamer": streamer,
                "published_at": pub.isoformat() + "Z" if pub else None,
                "views": v["views"],
                "likes": v["likes"],
                "comments": v["comments"],
                "retention": v["retention"] or None,
                "ctr": v["ctr"] or None,
                "subs": v["subs"],
                "score": performance_score(v["views"], v["likes"], v["comments"], v["retention"], v["ctr"], v["subs"]),
                "youtube_url": p.youtube_url if _is_real_video_id(p.youtube_video_id) else None,
                "thumbnail_url": thumb,
                "source": p.metrics_source,
            })
        top.sort(key=lambda x: (x["score"], x["views"]), reverse=True)

        return {
            "period": period,
            "range_days": range_days,
            "channel_id": channel_id,
            "generated_at": now.isoformat() + "Z",
            "settings": settings,
            "data_sources": dict(sources),
            "has_simulated": sources.get("simulated", 0) > 0,
            "kpis": kpis,
            "timeseries": timeseries,
            "channels": channels,
            "top_clips": top[:50],
            "weight_suggestion": suggestion,
            "weight_history": self.weight_history()[:10],
        }

    # ------------------------------------------------------------------ pesos
    def channel_scores(self) -> Dict[int, Dict[str, Any]]:
        """Nota média dos Shorts de cada canal publicados na janela `lookback_days`."""
        lookback = self._get_int(SETTING_LOOKBACK, 7, 180)
        since = _now() - dt.timedelta(days=lookback)
        acc: Dict[int, List[float]] = defaultdict(list)
        for p in self.measurable_posts(include_unconfirmed=self._get_bool(SETTING_DEMO_MODE)):
            pub = self._published_at(p)
            if pub is None or pub < since or not p.views_count:
                continue
            acc[p.destination_channel_id].append(performance_score(
                p.views_count, p.likes_count, p.comments_count, p.avg_retention_pct or 0.0, p.ctr_pct or 0.0, p.subscribers_gained or 0
            ))
        return {
            cid: {"score": round(sum(v) / len(v), 1), "posts": len(v)}
            for cid, v in acc.items() if len(v) >= MIN_POSTS_FOR_SCORE
        }

    def suggest_weights(self, scores: Optional[Dict[int, Dict[str, Any]]] = None) -> Dict[str, Any]:
        """
        Pesos sugeridos para os canais ATIVOS (soma 100%).
        - Canais sem nota (poucos Shorts medidos) mantêm o peso atual.
        - Os canais com nota redistribuem entre si a soma dos pesos atuais deles: o alvo é
          proporcional à nota, e o peso anda `strength`% do caminho até o alvo a cada ajuste.
        - Ninguém fica abaixo do piso `min_weight`.
        """
        if scores is None:
            scores = self.channel_scores()
        strength = self._get_int(SETTING_STRENGTH, 0, 100) / 100.0
        floor = float(self._get_int(SETTING_MIN_WEIGHT, 0, 30))
        active = (
            self.db.query(DestinationChannel)
            .filter(DestinationChannel.is_active == True)  # noqa: E712
            .order_by(DestinationChannel.id.asc())
            .all()
        )
        current = {c.id: float(c.weight or 0) for c in active}
        scored = [c.id for c in active if c.id in scores and scores[c.id]["score"] > 0]
        if len(active) < 2 or len(scored) < 2:
            return {
                "weights": {cid: int(w) for cid, w in current.items()},
                "changed": False,
                "reason": "São necessários pelo menos 2 canais ativos com Shorts medidos para comparar desempenho.",
                "scored_channels": len(scored),
            }

        pool = sum(current[cid] for cid in scored) or float(len(scored))
        # Nota ao quadrado: notas próximas (ex.: 73 vs 60) ainda geram diferença perceptível de peso
        strength_of = {cid: scores[cid]["score"] ** 2 for cid in scored}
        total_score = sum(strength_of.values())
        target = {cid: pool * strength_of[cid] / total_score for cid in scored}
        new = dict(current)
        for cid in scored:
            new[cid] = (1 - strength) * current[cid] + strength * target[cid]

        # Piso mínimo: sobe quem ficou abaixo e tira proporcionalmente dos demais com nota
        if floor > 0 and floor * len(active) < 100:
            for _ in range(len(active)):
                low = [cid for cid in new if new[cid] < floor]
                if not low:
                    break
                need = sum(floor - new[cid] for cid in low)
                for cid in low:
                    new[cid] = floor
                donors = [cid for cid in new if cid not in low and new[cid] > floor]
                spare = sum(new[cid] - floor for cid in donors)
                if spare <= 0:
                    break
                for cid in donors:
                    new[cid] -= need * (new[cid] - floor) / spare

        weights = largest_remainder(new, 100)
        changed = any(weights[cid] != int(current[cid]) for cid in weights)
        return {
            "weights": weights,
            "changed": changed,
            "reason": None,
            "scored_channels": len(scored),
        }

    def weight_history(self) -> List[Dict[str, Any]]:
        raw = self._get(SETTING_WEIGHT_HISTORY)
        try:
            data = json.loads(raw) if raw else []
            return data if isinstance(data, list) else []
        except ValueError:
            return []

    def apply_weight_feedback(self, auto: bool = False) -> Dict[str, Any]:
        now = _now()
        if auto:
            last = self._get(SETTING_LAST_WEIGHTS)
            if last:
                try:
                    if now - dt.datetime.fromisoformat(last.rstrip("Z")) < dt.timedelta(hours=AUTO_WEIGHT_MIN_INTERVAL_H):
                        return {"applied": False, "reason": "Realimentação automática já rodou nas últimas 24h."}
                except ValueError:
                    pass
        sug = self.suggest_weights()
        if not sug["changed"]:
            return {"applied": False, "reason": sug.get("reason") or "Os pesos atuais já refletem o desempenho.", "weights": sug["weights"]}

        before = {}
        for ch in self.db.query(DestinationChannel).filter(DestinationChannel.id.in_(list(sug["weights"].keys()))).all():
            before[ch.id] = int(ch.weight or 0)
            ch.weight = int(sug["weights"][ch.id])
        history = self.weight_history()
        history.insert(0, {
            "at": now.isoformat() + "Z",
            "mode": "auto" if auto else "manual",
            "changes": [{"channel_id": cid, "from": before.get(cid), "to": w} for cid, w in sug["weights"].items() if before.get(cid) != w],
        })
        self._set(SETTING_WEIGHT_HISTORY, json.dumps(history[:30]), "Histórico da realimentação de pesos por métricas")
        self._set(SETTING_LAST_WEIGHTS, now.isoformat() + "Z", "Última realimentação de pesos por métricas")
        self.db.commit()
        return {"applied": True, "weights": sug["weights"], "before": before}
