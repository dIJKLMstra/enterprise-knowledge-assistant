from fastapi import FastAPI

app = FastAPI(title="Enterprise Knowledge Agent")

@app.get("/health")
def health():
    return {"status": "ok"}
