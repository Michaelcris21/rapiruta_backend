from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from .. import models, schemas, auth

router = APIRouter(
    prefix="/users",
    tags=['Users']
)

@router.get("/me", response_model=schemas.UserOut)
def read_users_me(current_user: models.User = Depends(auth.get_current_user)):
    # La dependencia 'auth.get_current_user' ya nos devuelve el objeto de usuario completo.
    # ¡Simplemente lo retornamos!
    return current_user