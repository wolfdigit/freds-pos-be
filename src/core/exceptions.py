from typing import Any, Optional

from src.schemas.common import BusinessErrorCode


class BusinessException(Exception):
    """Raised for catalog business failures that map to BusinessError JSON bodies."""

    def __init__(
        self,
        status_code: int,
        code: BusinessErrorCode,
        message: str,
        *,
        exact_match: Optional[bool] = None,
        existing_customers: Optional[list[dict[str, Any]]] = None,
    ) -> None:
        self.status_code = status_code
        self.code = code
        self.message = message
        self.exact_match = exact_match
        self.existing_customers = existing_customers
        super().__init__(message)
