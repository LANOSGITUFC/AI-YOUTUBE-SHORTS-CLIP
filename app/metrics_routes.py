"""Rotas do painel de métricas pós-publicação (/api/metrics/*)."""
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session

from app.database.session import get_db
from app.services.metrics_dashboard import MetricsDashboardService, PERIODS

router = APIRouter(prefix="/api/metrics", tags=["metrics"])


@router.get("/dashboard")
def metrics_dashboard(
    period: str = Query("day"),
    range_days: int = Query(30, ge=1, le=730),
    channel_id: Optional[int] = Query(None),
    db: Session = Depends(get_db),
):
    if period not in PERIODS:
        raise HTTPException(status_code=400, detail="period deve ser day, week ou month.")
    return MetricsDashboardService(db).dashboard(period=period, range_days=range_days, channel_id=channel_id)


@router.post("/sync")
def metrics_sync(db: Session = Depends(get_db)):
    """Coleta real (canais com OAuth) + simulada (modo demonstração) e realimenta pesos se ativado."""
    return MetricsDashboardService(db).sync()


@router.delete("/simulated")
def metrics_clear_simulated(db: Session = Depends(get_db)):
    removed = MetricsDashboardService(db).clear_simulated()
    return {"status": "cleared", "removed_snapshots": removed}


@router.get("/settings")
def metrics_get_settings(db: Session = Depends(get_db)):
    return MetricsDashboardService(db).get_settings()


@router.put("/settings")
def metrics_update_settings(payload: Dict[str, Any], db: Session = Depends(get_db)):
    return MetricsDashboardService(db).update_settings(payload or {})


@router.get("/weights/suggestion")
def metrics_weight_suggestion(db: Session = Depends(get_db)):
    svc = MetricsDashboardService(db)
    scores = svc.channel_scores()
    return {"scores": scores, **svc.suggest_weights(scores=scores)}


@router.post("/weights/apply")
def metrics_apply_weights(db: Session = Depends(get_db)):
    return MetricsDashboardService(db).apply_weight_feedback(auto=False)
