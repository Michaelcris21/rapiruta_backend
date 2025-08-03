# Archivo: app/routers/routes.py

import json
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from .. import database, models, config
from pydantic import BaseModel
from geoalchemy2.functions import ST_DWithin, ST_ClosestPoint, ST_AsGeoJSON, ST_LineSubstring, ST_LineLocatePoint, ST_Distance
from sqlalchemy.sql import func
from sqlalchemy import and_
import openrouteservice
import itertools
from typing import Optional, Dict, List, Any
from dataclasses import dataclass

# --- Configuración de límites ---
@dataclass
class WalkingLimits:
    INITIAL_WALK_MAX = 1800  # Desde origen hasta primer bus
    TRANSFER_WALK_MAX = 250  # Caminata de transbordo
    FINAL_WALK_MAX = 3000  # Límite razonable para caminata final (3km)
    FINAL_WALK_PENALTY_THRESHOLD = 1000  # A partir de aquí se penaliza la caminata final
    FINAL_WALK_PENALTY_FACTOR = 2.0  # Factor de penalización por metro extra
    TRANSFER_PENALTY = 300  # Penalización reducida por transbordo

LIMITS = WalkingLimits()

# --- Esquemas ---
class RouteQuery(BaseModel):
    origin_lat: float
    origin_lon: float
    dest_lat: float
    dest_lon: float

class RouteCandidate:
    def __init__(self, candidate_type: str, cost: float, **kwargs):
        self.type = candidate_type
        self.cost = cost
        self.__dict__.update(kwargs)

# --- Configuración del router ---
router = APIRouter(prefix="/routes", tags=['Routes'])
ors_client = openrouteservice.Client(key=config.settings.ors_api_key)

# --- Funciones auxiliares optimizadas ---

def get_walk_route(start_coords: tuple, end_coords: tuple) -> Optional[Dict[str, Any]]:
    """Obtiene la ruta caminando entre dos puntos, con manejo de distancia cero."""
    # Verificar si los puntos son prácticamente idénticos
    if (abs(start_coords[0] - end_coords[0]) < 0.00001 and 
        abs(start_coords[1] - end_coords[1]) < 0.00001):
        return {"distance": 0.0, "geometry": ""}
    
    try:
        route = ors_client.directions(
            coordinates=[start_coords, end_coords], 
            profile='foot-walking'
        )
        return {
            "distance": route['routes'][0]['summary']['distance'],
            "geometry": route['routes'][0]['geometry']
        }
    except Exception as e:
        print(f"ERROR en ORS: {e}")
        return None

def get_route_segment(db: Session, route: models.Route, start_point, end_point) -> Optional[List]:
    """Extrae un segmento de la ruta entre dos puntos."""
    try:
        start_fraction = db.query(ST_LineLocatePoint(route.path_geometry, start_point)).scalar()
        end_fraction = db.query(ST_LineLocatePoint(route.path_geometry, end_point)).scalar()
        
        if (start_fraction is None or end_fraction is None or 
            start_fraction >= end_fraction):
            return None
        
        bus_segment = db.query(
            ST_LineSubstring(route.path_geometry, start_fraction, end_fraction)
        ).scalar()
        
        return json.loads(
            db.query(func.ST_AsGeoJSON(bus_segment)).scalar()
        )['coordinates']
    except Exception:
        return None

def validate_route_direction(db: Session, route: models.Route, start_point, end_point) -> bool:
    """Valida que el punto final esté después del punto inicial en la ruta."""
    start_fraction = db.query(ST_LineLocatePoint(route.path_geometry, start_point)).scalar()
    end_fraction = db.query(ST_LineLocatePoint(route.path_geometry, end_point)).scalar()
    
    return (start_fraction is not None and end_fraction is not None and 
            start_fraction < end_fraction)

def get_geojson_coordinates(db: Session, geometry) -> List[float]:
    """Convierte geometría a coordenadas GeoJSON."""
    return json.loads(
        db.query(func.ST_AsGeoJSON(geometry)).scalar()
    )['coordinates']

# --- Búsqueda de candidatos optimizada ---

def calculate_final_walk_cost(distance: float) -> float:
    """Calcula el costo penalizado de la caminata final."""
    if distance <= LIMITS.FINAL_WALK_PENALTY_THRESHOLD:
        return distance
    
    # Aplicar penalización exponencial para caminatas largas
    excess = distance - LIMITS.FINAL_WALK_PENALTY_THRESHOLD
    penalty = excess * LIMITS.FINAL_WALK_PENALTY_FACTOR
    return distance + penalty

def find_direct_candidates(db: Session, origin_geom, dest_geom, walk_radius: int) -> List[RouteCandidate]:
    """Busca rutas directas optimizada con una sola consulta."""
    candidates = []
    
    # Consulta optimizada que obtiene todo en una sola query
    routes_query = (
        db.query(
            models.Route,
            ST_ClosestPoint(models.Route.path_geometry, origin_geom).label('boarding_point'),
            ST_ClosestPoint(models.Route.path_geometry, dest_geom).label('alighting_point'),
            (ST_Distance(origin_geom, ST_ClosestPoint(models.Route.path_geometry, origin_geom)) +
             ST_Distance(ST_ClosestPoint(models.Route.path_geometry, dest_geom), dest_geom)).label('estimated_walk')
        )
        .filter(
            and_(
                ST_DWithin(models.Route.path_geometry, origin_geom, walk_radius),
                ST_DWithin(models.Route.path_geometry, dest_geom, walk_radius)
            )
        )
    )
    
    for route, boarding_point, alighting_point, estimated_walk in routes_query:
        # Calcular distancias específicas para evaluar mejor
        initial_walk = db.query(ST_Distance(origin_geom, boarding_point)).scalar()
        final_walk = db.query(ST_Distance(alighting_point, dest_geom)).scalar()
        
        # Descartar si la caminata inicial excede el límite
        if initial_walk > LIMITS.INITIAL_WALK_MAX:
            continue
            
        # Calcular costo real con penalización por caminata final larga
        final_walk_cost = calculate_final_walk_cost(final_walk)
        total_cost = initial_walk + final_walk_cost
        
        candidates.append(RouteCandidate(
            candidate_type="direct",
            cost=total_cost,
            route=route,
            points={
                "boarding": boarding_point,
                "alighting": alighting_point
            },
            initial_walk_distance=initial_walk,
            final_walk_distance=final_walk
        ))
    
    return candidates

def find_optimal_transfer_points(db: Session, o_route: models.Route, d_route: models.Route, 
                                origin_geom, dest_geom, transfer_radius: int) -> Optional[Dict]:
    """Encuentra el punto de transferencia óptimo entre dos rutas."""
    best_transfer = None
    min_total_cost = float('inf')
    
    # Evaluar múltiples puntos a lo largo de las rutas
    for fraction in [0.1, 0.3, 0.5, 0.7, 0.9]:
        try:
            # Punto interpolado en la primera ruta
            o_test_point = db.query(
                func.ST_LineInterpolatePoint(o_route.path_geometry, fraction)
            ).scalar()
            
            # Punto más cercano en la segunda ruta
            d_test_point = db.query(
                ST_ClosestPoint(d_route.path_geometry, o_test_point)
            ).scalar()
            
            # Verificar distancia de transferencia
            transfer_distance = db.query(
                ST_Distance(o_test_point, d_test_point)
            ).scalar()
            
            if transfer_distance > transfer_radius:
                continue
            
            # Puntos de abordaje
            b1_geom = db.query(ST_ClosestPoint(o_route.path_geometry, origin_geom)).scalar()
            a2_geom = db.query(ST_ClosestPoint(d_route.path_geometry, dest_geom)).scalar()
            
            # Validar dirección de las rutas
            if (not validate_route_direction(db, o_route, b1_geom, o_test_point) or
                not validate_route_direction(db, d_route, d_test_point, a2_geom)):
                continue
            
            # Calcular costo total
            total_walk = db.query(
                ST_Distance(origin_geom, b1_geom) + 
                ST_Distance(o_test_point, d_test_point) + 
                ST_Distance(a2_geom, dest_geom)
            ).scalar()
            
            if total_walk < min_total_cost:
                min_total_cost = total_walk
                best_transfer = {
                    "b1": b1_geom,
                    "a1": o_test_point,
                    "b2": d_test_point,
                    "a2": a2_geom
                }
        
        except Exception:
            continue
    
    return best_transfer

def find_transfer_candidates(db: Session, origin_geom, dest_geom, 
                           walk_radius: int, transfer_radius: int) -> List[RouteCandidate]:
    """Busca candidatos con transbordo mejorados."""
    candidates = []
    
    # Obtener rutas cercanas al origen y destino
    origin_routes = db.query(models.Route).filter(
        ST_DWithin(models.Route.path_geometry, origin_geom, walk_radius)
    ).all()
    
    dest_routes = db.query(models.Route).filter(
        ST_DWithin(models.Route.path_geometry, dest_geom, walk_radius)
    ).all()
    
    # Evaluar combinaciones de rutas
    for o_route, d_route in itertools.product(origin_routes, dest_routes):
        if o_route.id == d_route.id:
            continue
            
        # Verificar si las rutas se intersectan dentro del radio de transferencia
        if db.query(o_route.path_geometry.ST_DWithin(d_route.path_geometry, transfer_radius)).scalar():
            transfer_points = find_optimal_transfer_points(
                db, o_route, d_route, origin_geom, dest_geom, transfer_radius
            )
            
            if transfer_points:
                # Calcular distancias específicas
                initial_walk = db.query(ST_Distance(origin_geom, transfer_points["b1"])).scalar()
                transfer_walk = db.query(ST_Distance(transfer_points["a1"], transfer_points["b2"])).scalar()
                final_walk = db.query(ST_Distance(transfer_points["a2"], dest_geom)).scalar()
                
                # Descartar temprano si excede límites críticos
                if initial_walk > LIMITS.INITIAL_WALK_MAX or transfer_walk > LIMITS.TRANSFER_WALK_MAX:
                    continue
                
                # Calcular costo real
                final_walk_cost = calculate_final_walk_cost(final_walk)
                total_cost = initial_walk + transfer_walk + final_walk_cost + LIMITS.TRANSFER_PENALTY
                
                candidates.append(RouteCandidate(
                    candidate_type="transfer",
                    cost=total_cost,
                    o_route=o_route,
                    d_route=d_route,
                    points=transfer_points,
                    initial_walk_distance=initial_walk,
                    transfer_walk_distance=transfer_walk,
                    final_walk_distance=final_walk
                ))
    
    return candidates

# --- Procesamiento de soluciones optimizado ---

def process_direct_solution(candidate: RouteCandidate, origin_coords: tuple, 
                          dest_coords: tuple, db: Session) -> Optional[Dict]:
    """Procesa una solución directa con límites actualizados."""
    route = candidate.route
    boarding_coords = get_geojson_coordinates(db, candidate.points['boarding'])
    alighting_coords = get_geojson_coordinates(db, candidate.points['alighting'])
    
    # Obtener rutas caminando
    walk1 = get_walk_route(origin_coords, boarding_coords)
    walk2 = get_walk_route(alighting_coords, dest_coords)
    
    if not walk1 or not walk2:
        return None
    
    # Aplicar límites específicos
    if walk1['distance'] > LIMITS.INITIAL_WALK_MAX:
        print(f"      -> DIRECTA DESCARTADA: Caminata inicial {walk1['distance']:.0f}m > {LIMITS.INITIAL_WALK_MAX}m")
        return None
    
    # Aplicar límite a caminata final
    if walk2['distance'] > LIMITS.FINAL_WALK_MAX:
        print(f"      -> DIRECTA DESCARTADA: Caminata final {walk2['distance']:.0f}m > {LIMITS.FINAL_WALK_MAX}m")
        return None
    
    # Validar dirección de la ruta
    if not validate_route_direction(db, route, candidate.points['boarding'], candidate.points['alighting']):
        print(f"      -> DIRECTA DESCARTADA: Dirección de ruta inválida")
        return None
    
    # Obtener segmento de bus
    bus_segment = get_route_segment(db, route, candidate.points['boarding'], candidate.points['alighting'])
    if not bus_segment:
        print(f"      -> DIRECTA DESCARTADA: No se pudo obtener segmento de ruta")
        return None
    
    total_walk = walk1['distance'] + walk2['distance']
    final_walk_cost = calculate_final_walk_cost(walk2['distance'])
    total_cost = walk1['distance'] + final_walk_cost
    
    # Alertar sobre caminatas largas
    if walk2['distance'] > LIMITS.FINAL_WALK_PENALTY_THRESHOLD:
        print(f"      -> DIRECTA CON CAMINATA LARGA: Final {walk2['distance']:.0f}m (penalizada a {final_walk_cost:.0f})")
    
    print(f"      -> VÁLIDA DIRECTA. Caminata total: {total_walk:.0f}m, Costo: {total_cost:.0f}")
    
    return {
        "total_cost": total_cost,
        "total_walking_distance": total_walk,
        "final_walk_distance": walk2['distance'],
        "steps": [
            {
                "type": "WALK",
                "instructions": f"Camina {walk1['distance']:.0f}m al bus",
                "geometry": walk1['geometry']
            },
            {
                "type": "BUS",
                "instructions": f"Toma el bus '{route.route_identifier}'",
                "route_info": {"color": route.vehicle_color_hex},
                "geometry": bus_segment
            },
            {
                "type": "WALK",
                "instructions": f"Camina {walk2['distance']:.0f}m a tu destino",
                "geometry": walk2['geometry']
            }
        ]
    }

def process_transfer_solution(candidate: RouteCandidate, origin_coords: tuple, 
                            dest_coords: tuple, db: Session) -> Optional[Dict]:
    """Procesa una solución con transbordo con límites actualizados."""
    o_route, d_route = candidate.o_route, candidate.d_route
    points = candidate.points
    
    # Validar direcciones de ambas rutas
    if (not validate_route_direction(db, o_route, points['b1'], points['a1']) or
        not validate_route_direction(db, d_route, points['b2'], points['a2'])):
        print(f"      -> TRANSBORDO DESCARTADO: Dirección de ruta inválida")
        return None
    
    # Obtener coordenadas de todos los puntos
    coords = {}
    for key, point in points.items():
        coords[key] = get_geojson_coordinates(db, point)
    
    # Obtener rutas caminando
    walk1 = get_walk_route(origin_coords, coords['b1'])
    walk_transfer = get_walk_route(coords['a1'], coords['b2'])
    walk2 = get_walk_route(coords['a2'], dest_coords)
    
    if not all([walk1, walk_transfer, walk2]):
        return None
    
    # Aplicar límites específicos
    if walk1['distance'] > LIMITS.INITIAL_WALK_MAX:
        print(f"      -> TRANSBORDO DESCARTADO: Caminata inicial {walk1['distance']:.0f}m > {LIMITS.INITIAL_WALK_MAX}m")
        return None
        
    if walk_transfer['distance'] > LIMITS.TRANSFER_WALK_MAX:
        print(f"      -> TRANSBORDO DESCARTADO: Caminata transbordo {walk_transfer['distance']:.0f}m > {LIMITS.TRANSFER_WALK_MAX}m")
        return None
    
    # Obtener segmentos de bus
    bus1_segment = get_route_segment(db, o_route, points['b1'], points['a1'])
    bus2_segment = get_route_segment(db, d_route, points['b2'], points['a2'])
    
    if not bus1_segment or not bus2_segment:
        print(f"      -> TRANSBORDO DESCARTADO: No se pudo obtener segmento de ruta")
        return None
    
    total_walk = walk1['distance'] + walk_transfer['distance'] + walk2['distance']
    final_walk_cost = calculate_final_walk_cost(walk2['distance'])
    total_cost = walk1['distance'] + walk_transfer['distance'] + final_walk_cost + LIMITS.TRANSFER_PENALTY
    
    print(f"      -> VÁLIDO TRANSBORDO. Caminata total: {total_walk:.0f}m, Costo: {total_cost:.0f}m")
    
    return {
        "total_cost": total_cost,
        "total_walking_distance": total_walk,
        "final_walk_distance": walk2['distance'],
        "steps": [
            {
                "type": "WALK",
                "instructions": f"Camina {walk1['distance']:.0f}m al primer bus",
                "geometry": walk1['geometry']
            },
            {
                "type": "BUS",
                "instructions": f"Toma el bus '{o_route.route_identifier}'",
                "route_info": {"color": o_route.vehicle_color_hex},
                "geometry": bus1_segment
            },
            {
                "type": "WALK",
                "instructions": f"Transbordo: Camina {walk_transfer['distance']:.0f}m",
                "geometry": walk_transfer['geometry']
            },
            {
                "type": "BUS",
                "instructions": f"Toma el bus '{d_route.route_identifier}'",
                "route_info": {"color": d_route.vehicle_color_hex},
                "geometry": bus2_segment
            },
            {
                "type": "WALK",
                "instructions": f"Camina {walk2['distance']:.0f}m a tu destino",
                "geometry": walk2['geometry']
            }
        ]
    }

# --- Endpoint principal ---

@router.post("/find-solution")
def find_solution(query: RouteQuery, db: Session = Depends(database.get_db)):
    """Encuentra la mejor solución de ruta con límites optimizados."""
    origin_coords = (query.origin_lon, query.origin_lat)
    dest_coords = (query.dest_lon, query.dest_lat)
    
    # Crear geometrías
    origin_geom = func.ST_SetSRID(func.ST_MakePoint(origin_coords[0], origin_coords[1]), 4326)
    dest_geom = func.ST_SetSRID(func.ST_MakePoint(dest_coords[0], dest_coords[1]), 4326)
    
    # Configuración de búsqueda
    walk_radius = 1000  # Aumentado para encontrar más opciones de transbordo
    transfer_radius = 500  # Aumentado para mejor detección de transferencias
    
    print("\n--- INICIANDO BÚSQUEDA OPTIMIZADA ---")
    print(f"Límites: Inicial≤{LIMITS.INITIAL_WALK_MAX}m, Transbordo≤{LIMITS.TRANSFER_WALK_MAX}m, Final≤{LIMITS.FINAL_WALK_MAX}m")
    
    # Buscar candidatos
    direct_candidates = find_direct_candidates(db, origin_geom, dest_geom, walk_radius)
    transfer_candidates = find_transfer_candidates(db, origin_geom, dest_geom, walk_radius, transfer_radius)
    
    print(f"Encontrados: {len(direct_candidates)} directos, {len(transfer_candidates)} con transbordo")
    
    # Combinar y ordenar por costo estimado
    all_candidates = direct_candidates + transfer_candidates
    all_candidates.sort(key=lambda x: x.cost)
    
    if not all_candidates:
        raise HTTPException(
            status_code=404,
            detail="No se encontraron rutas candidatas"
        )
    
    print(f"\n--- REFINANDO LAS {min(15, len(all_candidates))} MEJORES CANDIDATAS ---")
    
    # Procesar candidatos
    valid_solutions = []
    for i, candidate in enumerate(all_candidates[:15]):
        candidate_info = f"Tipo: {candidate.type}"
        if hasattr(candidate, 'final_walk_distance'):
            candidate_info += f", Final walk: {candidate.final_walk_distance:.0f}m"
        
        print(f"  Procesando candidato {i+1} ({candidate_info}, Costo est.: {candidate.cost:.0f})")
        
        if candidate.type == 'direct':
            solution = process_direct_solution(candidate, origin_coords, dest_coords, db)
        else:
            solution = process_transfer_solution(candidate, origin_coords, dest_coords, db)
        
        if solution:
            valid_solutions.append(solution)
    
    if not valid_solutions:
        print("\n--- FIN: Ningún candidato pasó la validación ---")
        raise HTTPException(
            status_code=404,
            detail="Ninguna ruta cumplió con los límites de caminata establecidos"
        )
    
    # Seleccionar la mejor solución
    best_solution = min(valid_solutions, key=lambda x: x['total_cost'])
    print(f"\n--- MEJOR SOLUCIÓN ENCONTRADA (Costo: {best_solution['total_cost']:.0f}m) ---")
    
    return best_solution