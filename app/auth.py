"""Login check. One shared login for now; Day 6 replaces this with per-client accounts."""
import os
import secrets

from fastapi import Depends, HTTPException
from fastapi.security import HTTPBasic, HTTPBasicCredentials

APP_USER = os.environ.get("APP_USER", "admin")
APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
security = HTTPBasic()


def auth(creds: HTTPBasicCredentials = Depends(security)):
    ok_user = secrets.compare_digest(creds.username.encode(), APP_USER.encode())
    ok_pass = bool(APP_PASSWORD) and secrets.compare_digest(creds.password.encode(), APP_PASSWORD.encode())
    if not (ok_user and ok_pass):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})
    return creds.username


def current_client(user=Depends(auth)):
    """The client whose data this request may see. Everyone is 'admin' until accounts exist (Day 6)."""
    return "admin"
