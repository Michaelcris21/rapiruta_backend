import json
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.config import settings
from app.models import Route
from geoalchemy2.shape import from_shape
from shapely.geometry import LineString

# --- Configuración de la Conexión ---
engine = create_engine(settings.database_url)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
db = SessionLocal()

# --- Lectura y Procesamiento del Archivo JSON ---
print("Abriendo el archivo de rutas...")
try:
    with open('rutas_trujillo.json', 'r', encoding='utf-8') as f:
        rutas_data = json.load(f)
except FileNotFoundError:
    print("Error: No se encontró el archivo 'rutas_trujillo.json'. Asegúrate de que esté en la misma carpeta que el script.")
    exit()

print(f"Se encontraron {len(rutas_data)} rutas en el archivo para procesar.")
rutas_creadas = 0
rutas_actualizadas = 0

# --- Bucle de Inserción/Actualización ---
try:
    for ruta_json in rutas_data:
        route_id = ruta_json['routeId']
        print(f"Procesando ruta: {route_id}...")
        
        # 1. Buscar si la ruta ya existe en la base de datos
        ruta_existente = db.query(Route).filter(Route.route_identifier == route_id).first()

        # 2. Preparar los datos de la ruta del archivo JSON
        points = [(p['longitude'], p['latitude']) for p in ruta_json['polylinePoints']]
        line = LineString(points)
        
        company_name = ruta_json.get('companyName', 'N/A')
        color = ruta_json.get('vehicleInfo', {}).get('color', '#FFFFFF')
        path_geom = from_shape(line, srid=4326)

        if ruta_existente:
            # 3a. Si existe, ACTUALIZAMOS sus campos
            print(f"  -> Ruta existente encontrada. Actualizando...")
            ruta_existente.company_name = company_name
            ruta_existente.vehicle_color_hex = color
            ruta_existente.path_geometry = path_geom
            rutas_actualizadas += 1
        else:
            # 3b. Si no existe, CREAMOS una nueva
            print(f"  -> Ruta nueva. Creando...")
            nueva_ruta = Route(
                route_identifier=route_id,
                company_name=company_name,
                vehicle_color_hex=color,
                path_geometry=path_geom
            )
            db.add(nueva_ruta)
            rutas_creadas += 1
    
    # 4. Guardar todos los cambios en la base de datos
    print("\nGuardando cambios en la base de datos...")
    db.commit()
    print("¡Éxito!")
    print(f"Resumen: {rutas_creadas} rutas creadas, {rutas_actualizadas} rutas actualizadas.")

except Exception as e:
    print(f"\nOcurrió un error: {e}")
    print("Haciendo rollback... no se guardó ningún cambio en esta ejecución.")
    db.rollback()

finally:
    print("Cerrando la conexión a la base de datos.")
    db.close()