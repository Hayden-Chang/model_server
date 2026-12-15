"""Operator-managed checkout for one WeChat account before the public switch."""
import time
from pathlib import Path

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError


class MembershipPreview(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    channel: str = Field(pattern=r"^[a-f0-9]{32}$")
    starts: int
    expires: int
    account: str | None = Field(pattern=r"^[a-f0-9]{64}$")
    expected_fen: int = Field(gt=0, le=2147483647)

    def require_account(self, account):
        if not self.account or self.account != account:
            raise HTTPException(403, detail={"message": "测试账号尚未确认，确认后请刷新会员状态"})


def preview_for(request, settings, ledger):
    # The channel is a build identifier, never proof of identity. A null
    # account only allows pairing; no public route can change this file.
    channel = request.path_params.get("channel")
    if channel is None:
        return None
    # Native diagnostics only send Authorization. They still need the scoped session.
    if (not settings.membership_preview_path or settings.membership_enabled or ledger.membership_enabled()
            or (not request.url.path.endswith("/diagnostics") and request.headers.get("x-rent-room-capacity-version") != "3")):
        raise HTTPException(404)
    try:
        rule = MembershipPreview.model_validate_json(Path(settings.membership_preview_path).read_bytes())
    except (OSError, ValidationError):
        raise HTTPException(404) from None
    if rule.channel != channel or not rule.starts <= time.time() < rule.expires <= rule.starts + 86400:
        raise HTTPException(404)
    return rule
