from fastapi import FastAPI

from src.domain.contract import TITLE, WORKFLOW
from src.errors import configure_errors
from src.lifecycle import lifespan
from src.middleware import limit_body, request_context
from src.routes import auth, datasets, metering, ops, reviews, runs


app = FastAPI(title=TITLE, description=WORKFLOW, version="1.0.0", lifespan=lifespan, docs_url=None, redoc_url=None)
configure_errors(app)
app.middleware("http")(limit_body)
app.middleware("http")(request_context)
app.include_router(ops.router)
for router in (auth.router, datasets.router, runs.router, reviews.router):
    app.include_router(router, prefix="/api")

# 精量位补训工作流：主资源名 metering-*，同时挂载业务同义前缀便于交接方按牌/批称呼访问。
for prefix in ("/api/metering-batches", "/api/measurement-batches", "/api/precision-metering-batches"):
    app.include_router(metering.batches_router, prefix=prefix)
for prefix in ("/api/metering-cards", "/api/measurement-cards", "/api/measure-cards"):
    app.include_router(metering.cards_router, prefix=prefix)
for prefix in ("/api/metering-deferred-tiers", "/api/deferred-residue-tiers"):
    app.include_router(metering.deferred_router, prefix=prefix)
