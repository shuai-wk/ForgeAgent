from fastapi import FastAPI

app = FastAPI(title="ForgeAgent")


@app.get("/healthz")
async def health() -> dict[str, str]:
    """Process liveness only. No connections, credentials or paid probes."""
    return {"status": "ok"}
