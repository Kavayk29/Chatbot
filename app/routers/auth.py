"""Login pages: Sign in with Google, log out, and "who am I?"."""

import logging
from urllib.parse import urlsplit

from authlib.integrations.starlette_client import OAuth, OAuthError
from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import RedirectResponse

from app import storage
from app.auth import end_session, get_optional_user, hash_secret, start_session
from app.config import get_settings
from app.models import ApiKeyLogin, Me, User

settings = get_settings()
logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])

# Authlib does the Google-specific work: it builds the login URL, exchanges the code and verifies the answer.
oauth = OAuth()
oauth.register(
    name="google",
    client_id=settings.google_client_id,
    client_secret=settings.google_client_secret,
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile", "code_challenge_method": "S256"},
)

LOGIN_FAILED_URL = "/?login=failed"


@router.get("/login")
async def login(request: Request):
    """Send the browser to Google's login page."""
    if not settings.google_login_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Google login is not set up")
    # Cookies belong to one host. If the page was opened as 127.0.0.1, continue on the registered host (localhost).
    if request.url.netloc != urlsplit(settings.base_url).netloc:
        return RedirectResponse(f"{settings.base_url}/auth/login")
    return await oauth.google.authorize_redirect(
        request, f"{settings.base_url}/auth/callback", prompt="select_account"
    )


@router.get("/callback")
async def callback(request: Request):
    """Google sends the browser back here with a one-time code."""
    if not settings.google_login_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Google login is not set up")
    try:
        # Sends the code, client ID and client secret to Google and returns the user's details.
        token = await oauth.google.authorize_access_token(request)
    except OAuthError as error:  # cancelled login, or a fake, expired or already used code
        logger.warning("Google login failed: %s", error.error)
        return RedirectResponse(LOGIN_FAILED_URL)
    except Exception:  # Google not reachable, or an answer that could not be verified
        logger.exception("Google login failed")
        return RedirectResponse(LOGIN_FAILED_URL)

    google_user = token["userinfo"]
    email = google_user.get("email")
    name = google_user.get("name") or email or "User"
    user = await storage.find_or_create_google_user(google_user["sub"], email, name)
    response = RedirectResponse("/")
    await start_session(user, response)
    return response


@router.post("/key", status_code=status.HTTP_204_NO_CONTENT)
async def login_with_key(body: ApiKeyLogin, response: Response) -> None:
    """Log in to the web page with an API key. For local use only: switched off once Google login is set up."""
    if settings.google_login_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Use Google login")
    user = await storage.find_user_by_key_hash(hash_secret(body.api_key))
    if user is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid API key")
    await start_session(user, response)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(request: Request, response: Response) -> None:
    await end_session(request, response)


@router.get("/me", response_model=Me)
async def me(user: User | None = Depends(get_optional_user)) -> Me:
    """Tells the web page whether to show the chat or the login screen."""
    return Me(user=user, google_login=settings.google_login_enabled, max_input_chars=settings.max_input_chars)
