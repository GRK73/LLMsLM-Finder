import secrets
from collections.abc import Callable

from fastapi import Depends, FastAPI, Header, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.middleware.trustedhost import TrustedHostMiddleware

from lma.errors import LmaError
from lma.models import CaseCreate, ClueCreate, ToolRequest, ToolResult
from lma.service import ImportArgs, RunArgs, Service

ERRORS = {
    "not_found": 404,
    "invalid_input": 422,
    "run_conflict": 409,
    "idempotency_conflict": 409,
    "stale_lease": 409,
    "size_limit": 413,
    "budget_exhausted": 429,
}


def failure(result: ToolResult, http_status: int) -> JSONResponse:
    return JSONResponse(status_code=http_status, content=result.model_dump(mode="json"))


def create_app(service: Service, token: str) -> FastAPI:
    if not token:
        raise ValueError("API 인증 토큰이 필요합니다.")
    app = FastAPI(title="LostMediaAgent", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])

    def authenticate(
        request: Request, authorization: str = Header(default=""), origin: str | None = Header(None)
    ) -> None:
        if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
            raise LmaError(
                "invalid_origin", "로컬 API와 같은 Origin에서 요청하세요.", status="blocked"
            )
        if not secrets.compare_digest(authorization.encode(), f"Bearer {token}".encode()):
            raise LmaError("authentication_required", "유효한 로컬 API 토큰을 제공하세요.")

    def result_response(result: ToolResult, success: int = 200) -> JSONResponse:
        code = result.error.code if result.error else ""
        status = {"unavailable": 503, "blocked": 403, "approval_required": 403, "error": 500}.get(
            result.status, success
        )
        return failure(result, ERRORS.get(code, status))

    @app.exception_handler(LmaError)
    def lma_error(_request: Request, error: LmaError) -> JSONResponse:
        if error.result.error.code == "authentication_required":
            return failure(error.result, 401)
        return result_response(error.result)

    @app.exception_handler(RequestValidationError)
    def validation_error(_request: Request, _error: RequestValidationError) -> JSONResponse:
        return failure(LmaError("invalid_input", "요청 스키마를 확인하세요.").result, 422)

    def invoke(tool: str, case_id: str | None = None, **args) -> ToolResult:
        return service.call({"tool": tool, "case_id": case_id, "args": args})

    access = [Depends(authenticate)]

    @app.get("/v1/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/v1/capabilities", dependencies=access)
    def capabilities() -> JSONResponse:
        return result_response(invoke("system.doctor"))

    @app.post("/v1/tools/call", dependencies=access)
    def tool_call(request: ToolRequest) -> JSONResponse:
        return result_response(service.call(request))

    @app.post("/v1/cases", dependencies=access)
    def create_case(args: CaseCreate) -> JSONResponse:
        return result_response(invoke("case.create", **args.model_dump(mode="json")), 201)

    @app.get("/v1/cases/{case_id}", dependencies=access)
    def get_case(case_id: str) -> JSONResponse:
        return result_response(invoke("case.status", case_id))

    @app.post("/v1/cases/{case_id}/inputs", dependencies=access)
    def add_input(case_id: str, args: ImportArgs | ClueCreate) -> JSONResponse:
        tool = "files.ingest" if isinstance(args, ImportArgs) else "case.add_clue"
        return result_response(invoke(tool, case_id, **args.model_dump(mode="json")), 201)

    @app.get("/v1/cases/{case_id}/evidence", dependencies=access)
    def evidence(case_id: str, limit: int = 25, cursor: str | None = None) -> JSONResponse:
        return result_response(invoke("evidence.list", case_id, limit=limit, cursor=cursor))

    @app.post("/v1/cases/{case_id}/runs", dependencies=access)
    def create_run(case_id: str, args: RunArgs) -> JSONResponse:
        return result_response(invoke("case.run", case_id, **args.model_dump()), 202)

    @app.get("/v1/runs/{run_id}", dependencies=access)
    def get_run(run_id: str) -> dict:
        return service.queue.snapshot(service.queue.get_run(run_id))

    def run_action(action: str) -> Callable:
        def endpoint(run_id: str) -> JSONResponse:
            run = service.queue.get_run(run_id)
            return result_response(invoke(f"case.{action}", run.case_id, run_id=run.id))

        return endpoint

    for action in ("pause", "resume", "cancel", "step"):
        app.add_api_route(
            f"/v1/runs/{{run_id}}/{action}",
            run_action(action),
            methods=["POST"],
            dependencies=access,
            name=f"{action}_run",
        )
    return app
