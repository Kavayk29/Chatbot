import secrets

from fastapi import Depends, Header, HTTPException, status

from app.config import Settings, get_settings


def verify_api_key(
    x_api_key: str = Header(...),
    settings: Settings = Depends(get_settings),
) -> None:
    # compare_digest takes the same time for any wrong key, so attackers cannot guess it letter by letter.
    if not secrets.compare_digest(x_api_key, settings.gateway_api_key):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid API key")
