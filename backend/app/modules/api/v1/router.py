from fastapi import APIRouter

from app.modules.api.v1 import (
    alerts,
    auth,
    calculations,
    chats,
    commercial,
    dashboard,
    hypotheses,
    instruments,
    issuers,
    market,
    onboarding,
    organization,
    research,
    research_jobs,
    research_runs,
    rules,
    saved_research,
    support,
    sync,
    watchlists,
)

router = APIRouter(prefix="/api/v1")
router.include_router(auth.router)
router.include_router(organization.router)
router.include_router(chats.router)
router.include_router(research.router)
router.include_router(research_jobs.router)
router.include_router(research_runs.router)
router.include_router(issuers.router)
router.include_router(instruments.router)
router.include_router(market.router)
router.include_router(calculations.router)
router.include_router(alerts.router)
router.include_router(rules.router)
router.include_router(watchlists.router)
router.include_router(hypotheses.router)
router.include_router(saved_research.router)
router.include_router(sync.router)
router.include_router(dashboard.router)
router.include_router(commercial.router)
router.include_router(support.router)
router.include_router(onboarding.router)

