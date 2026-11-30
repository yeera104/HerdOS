from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import audit
from ..config import get_settings
from ..db import get_db
from ..deps import get_current_user
from ..models import User
from ..permissions import permissions_of
from ..schemas import LoginOut, MeOut, UserOut
from ..security import create_token, verify_password
from ..seed import DEMO_PASSWORD, DEMO_USERS

router = APIRouter(prefix="/api/auth", tags=["auth"])


@router.post("/login", response_model=LoginOut)
def login(form: OAuth2PasswordRequestForm = Depends(), db: Session = Depends(get_db)):
    username = form.username.strip().lower()
    user = db.scalar(select(User).where(func.lower(User.username) == username))
    if user is None or not user.is_active or not verify_password(form.password, user.password_hash):
        audit.log(db, None, "login_failed", "users", details={"username": username[:64]})
        db.commit()
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Неверный логин или пароль")
    audit.log(db, user, "login", "users", user.id)
    db.commit()
    return LoginOut(access_token=create_token(user.id, user.role), user=UserOut.model_validate(user),
                    permissions=permissions_of(db, user.role))


@router.get("/me", response_model=MeOut)
def me(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return MeOut(user=UserOut.model_validate(user), permissions=permissions_of(db, user.role))


@router.get("/demo-accounts")
def demo_accounts():
    """Кнопки «войти как...» на странице входа. Только в демо-режиме."""
    if not get_settings().demo_mode:
        return []
    return [{"username": u, "label": label.replace(" (демо)", ""), "role": role, "password": DEMO_PASSWORD}
            for u, label, role in DEMO_USERS]
