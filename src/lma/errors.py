from lma.models import ResultStatus, ToolError, ToolResult


class LmaError(Exception):
    def __init__(
        self, code: str, message: str, *, status: ResultStatus = "error", retryable: bool = False
    ):
        super().__init__(message)
        self.result = ToolResult(
            status=status, error=ToolError(code=code, message=message, retryable=retryable)
        )


def missing(kind: str) -> LmaError:
    return LmaError("not_found", f"{kind}을(를) 이 사건에서 찾을 수 없습니다.")
