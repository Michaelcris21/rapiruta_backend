from fastapi import FastAPI
from . import models
from .database import engine
from .routers import auth as auth_router # Le damos un alias para evitar confusiones
from .routers import users as users_router # <-- AÑADIREMOS ESTO AHORA
from .routers import routes as routes_router
from app.routers.routes_optimized import router as routes_router

# Crea las tablas en la base de datos
models.Base.metadata.create_all(bind=engine)

app = FastAPI(title="RapiRuta API")

# Incluimos los routers en nuestra aplicación principal
app.include_router(auth_router.router)
app.include_router(users_router.router) # <-- AÑADIREMOS ESTO AHORA
app.include_router(routes_router)

@app.get("/")
def root():
    return {"message": "Bienvenido a la API de RapiRuta"}