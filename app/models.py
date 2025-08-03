from sqlalchemy import Column, Integer, String, DateTime
from sqlalchemy.sql import func
from .database import Base
from geoalchemy2 import Geometry

class User(Base):
    __tablename__ = "users"

    id = Column(Integer, primary_key=True, index=True)
    email = Column(String, unique=True, index=True, nullable=False)
    password_hash = Column(String, nullable=False)
    full_name = Column(String)
    usuario = Column(String(50), unique=True, nullable=False)
    telefono = Column(String(30), nullable=True) # Puede ser opcional
    created_at = Column(DateTime(timezone=True), server_default=func.now())

class Route(Base):
    __tablename__ = "routes"

    id = Column(Integer, primary_key=True, index=True)
    route_identifier = Column(String, index=True, nullable=False)
    company_name = Column(String)
    vehicle_color_hex = Column(String)
    
    # Esta es la columna mágica para los datos geoespaciales
    # 'LINESTRING' es el tipo para una polilínea.
    # '4326' es el sistema de coordenadas estándar (WGS84 para lat/lng).
    path_geometry = Column(Geometry('LINESTRING', srid=4326), nullable=False)