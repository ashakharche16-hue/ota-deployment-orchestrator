"""
OTA Fleet Deployment Orchestrator — Main Application

A production-grade OTA update orchestration engine for connected vehicle fleets.
Demonstrates distributed systems patterns: state machines, circuit breakers,
idempotent commands, and deployment strategies (canary, rolling, blue-green).
"""

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.routes import router

app = FastAPI(
    title="OTA Fleet Deployment Orchestrator",
    description=(
        "Orchestrates over-the-air software updates across connected vehicle fleets. "
        "Handles offline recovery, race conditions, and failure-aware rollout strategies."
    ),
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)


@app.get("/", tags=["Health"])
def root():
    return {
        "service": "OTA Fleet Deployment Orchestrator",
        "version": "1.0.0",
        "docs": "/docs",
        "health": "ok",
    }


@app.get("/health", tags=["Health"])
def health_check():
    return {"status": "healthy"}
