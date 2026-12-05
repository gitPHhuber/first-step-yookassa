from fastapi import FastAPI


def app_factory() -> FastAPI:
    app = FastAPI(title="Первый шаг")

    @app.get("/health")
    def health() -> dict[str, bool]:
        return {"ok": True}

    return app
