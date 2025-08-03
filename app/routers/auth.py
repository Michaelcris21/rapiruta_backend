from fastapi import APIRouter, Depends, status, HTTPException
from sqlalchemy.orm import Session

from .. import database, schemas, models, utils, auth

router = APIRouter(
    prefix="/auth",
    tags=['Authentication']
)

@router.post("/register", status_code=status.HTTP_201_CREATED, response_model=schemas.Token)
def create_user(user: schemas.UserCreate, db: Session = Depends(database.get_db)):
    
    # Verificar si el email o el usuario ya existen
    if db.query(models.User).filter(models.User.email == user.email).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="El correo electrónico ya está en uso")
    if db.query(models.User).filter(models.User.usuario == user.usuario).first():
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="El nombre de usuario ya está en uso")

    hashed_password = utils.hash_password(user.password)
    
    new_user = models.User(
        email=user.email,
        password_hash=hashed_password,
        full_name=user.full_name,
        # --- AÑADE LOS CAMPOS NUEVOS ---
        usuario=user.usuario,
        telefono=user.telefono
    )

    db.add(new_user)
    db.commit()
    db.refresh(new_user)
    
    # --- CREA Y DEVUELVE UN TOKEN (IGUAL QUE EN LOGIN) ---
    access_token = auth.create_access_token(data={"user_id": str(new_user.id)})
    
    return {"access_token": access_token, "token_type": "bearer"}

@router.post("/login", response_model=schemas.Token)
def login(user_credentials: schemas.UserLogin, db: Session = Depends(database.get_db)):
    user = db.query(models.User).filter(models.User.email == user_credentials.email).first()

    if not user or not utils.verify_password(user_credentials.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid Credentials"
        )
    
    access_token = auth.create_access_token(data={"user_id": str(user.id)})
    
    return {"access_token": access_token, "token_type": "bearer"}