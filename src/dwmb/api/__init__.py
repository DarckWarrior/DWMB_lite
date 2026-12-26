from fastapi import APIRouter

from dwmb.api.extra import router as extra_router
from dwmb.api.routes import router as core_router

api_router = APIRouter()
api_router.include_router(core_router)
api_router.include_router(extra_router)

__all__ = ["api_router"]
