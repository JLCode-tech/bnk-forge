"""Explicit operator module lifecycle controls."""

from pydantic import BaseModel, model_validator


class ModuleActivationRequest(BaseModel):
    is_active: bool
    path: str | None = None
    version: str | None = None

    @model_validator(mode="after")
    def require_target_version(self) -> "ModuleActivationRequest":
        if self.path is not None and self.version is None:
            raise ValueError("version is required when path is provided")
        return self


class ModuleActivationResponse(BaseModel):
    success: bool = True
    is_active: bool
