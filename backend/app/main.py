import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app import scheduler
from app.api import router
from app.config import get_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(app: FastAPI):
    if get_settings().scheduler_enabled:
        scheduler.start()
    yield
    scheduler.shutdown()


app = FastAPI(title="Outreach Agent", lifespan=lifespan)
app.include_router(router)
