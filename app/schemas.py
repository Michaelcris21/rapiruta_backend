from pydantic import BaseModel, EmailStr

# --- Schemas para Usuarios ---
class UserCreate(BaseModel):
    email: EmailStr
    password: str
    full_name: str | None = None
    usuario: str
    telefono: str

class UserOut(BaseModel):
    id: int
    email: EmailStr
    full_name: str | None = None

    class Config:
        from_attributes = True

class UserLogin(BaseModel):
    email: EmailStr
    password: str

# --- Schemas para Tokens ---
class Token(BaseModel):
    access_token: str
    token_type: str

class TokenData(BaseModel):
    id: str | None = None