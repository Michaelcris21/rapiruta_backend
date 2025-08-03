# Archivo: app/routers/routes.py

import json
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session
from .. import database, models, config
from pydantic import BaseModel
from geoalchemy2.functions import ST_DWithin, ST_ClosestPoint, ST_AsGeoJSON, ST_LineSubstring, ST_LineLocatePoint, ST_Distance
from sqlalchemy.sql import func
from sqlalchemy import and_, or_
import openrouteservice
import itertools
from typing import Optional, Dict, List, Any, Tuple
from dataclasses import dataclass
import math

# --- Configuración optimizada para mínima caminata ---
@dataclass
class OptimizedConfig:
    # Radios de búsqueda progresivos (en metros)
    INITIAL_SEARCH_RADIUS = 800    # Primera búsqueda
    EXTENDED_SEARCH_RADIUS = 1500  # Si no encuentra suficientes opciones
    MAX_SEARCH_RADIUS = 2500       # Búsqueda máxima
    
    # Criterios de optimización
    MIN_CANDIDATES_DIRECT = 3      # Mínimo de rutas directas antes de expandir
    MIN_CANDIDATES_TRANSFER = 5    # Mínimo de transbordos antes de expandir
    MAX_CANDIDATES_TO_PROCESS = 15 # Máximo a procesar para evitar lentitud
    
    # Factores de costo para selección inteligente
    WALK_COST_FACTOR = 1.0         # Peso principal: distancia caminando
    TRANSFER_PENALTY = 200         # Penalización por transbordo (reducida)
    BUS_EFFICIENCY_BONUS = 0.1     # Bonus por eficiencia de ruta
    
    # Optimización de API
    BATCH_SIZE = 10                # Procesar rutas en lotes
    CACHE_WALK_ROUTES = True       # Cache para rutas repetitivas
    TRANSFER_PENALTY = 200
    BOARDING_PENALTY = 400
    DETOUR_PENALTY_FACTOR = 300
    DIRECT_ROUTE_CONVENIENCE_THRESHOLD = 400 # Distancia mínima para considerar una ruta directa conveniente

CONFIG = OptimizedConfig()

# --- Esquemas ---
class RouteQuery(BaseModel):
    origin_lat: float
    origin_lon: float
    dest_lat: float
    dest_lon: float

class OptimizedCandidate:
    def __init__(self, candidate_type: str, straight_line_distance: float, **kwargs):
        self.type = candidate_type
        self.straight_line_distance = straight_line_distance
        self.__dict__.update(kwargs)
        self.cost = 0
        self.total_walk_distance = 0
        
    def calculate_optimized_cost(self):
        """
        Calcula el costo incluyendo una penalización por desvíos
        ineficientes.
        """
        # Calcular caminata total y costo de abordaje como antes
        if self.type == 'direct':
            self.total_walk_distance = self.initial_walk + self.final_walk
            base_cost = self.total_walk_distance + CONFIG.BOARDING_PENALTY
        else:  # transfer
            self.total_walk_distance = self.initial_walk + self.transfer_walk + self.final_walk
            base_cost = self.total_walk_distance + (CONFIG.BOARDING_PENALTY * 2)

        # --- CÁLCULO DE LA PENALIZACIÓN POR DESVÍO ---
        detour_penalty = 0
        # Evitar división por cero y solo aplicar si hay distancia de bus
        if self.straight_line_distance > 10 and self.bus_distance > 0:
            # Ratio de desvío: >1.0 significa que es un desvío.
            detour_ratio = self.bus_distance / self.straight_line_distance
            
            # Si el desvío es significativo (p.ej., recorre > 50% extra de la distancia ideal)
            if detour_ratio > 1.5:
                 # La penalización aumenta con la ineficiencia de la ruta
                detour_penalty = (detour_ratio - 1) * CONFIG.DETOUR_PENALTY_FACTOR
        
        # El costo final es la suma de todo
        self.cost = base_cost + detour_penalty
        
        # El bonus de eficiencia original ahora es menos importante, pero puede servir para desempatar
        self.cost -= self.bus_distance * CONFIG.BUS_EFFICIENCY_BONUS
        
        return self.cost

# --- Configuración del router ---
router = APIRouter(prefix="/routes", tags=['Routes'])
ors_client = openrouteservice.Client(key=config.settings.ors_api_key)

# --- Cache simple para optimizar API calls ---
_walk_cache = {}

def get_cached_walk_route(start_coords: tuple, end_coords: tuple) -> Optional[Dict[str, Any]]:
    """Obtiene ruta caminando con cache para optimizar API calls."""
    # Verificar distancia cero
    if (abs(start_coords[0] - end_coords[0]) < 0.00001 and 
        abs(start_coords[1] - end_coords[1]) < 0.00001):
        return {"distance": 0.0, "geometry": ""}
    
    # Crear clave de cache
    cache_key = f"{start_coords[0]:.5f},{start_coords[1]:.5f}-{end_coords[0]:.5f},{end_coords[1]:.5f}"
    
    if CONFIG.CACHE_WALK_ROUTES and cache_key in _walk_cache:
        return _walk_cache[cache_key]
    
    try:
        route = ors_client.directions(
            coordinates=[start_coords, end_coords], 
            profile='foot-walking'
        )
        result = {
            "distance": route['routes'][0]['summary']['distance'],
            "geometry": route['routes'][0]['geometry']
        }
        
        if CONFIG.CACHE_WALK_ROUTES:
            _walk_cache[cache_key] = result
            
        return result
    except Exception as e:
        print(f"ERROR en ORS: {e}")
        return None

def calculate_bus_distance_optimized(db: Session, route: models.Route, start_point, end_point) -> float:
    """Versión optimizada del cálculo de distancia de bus."""
    try:
        # Una sola consulta para obtener ambas fracciones
        result = db.query(
            ST_LineLocatePoint(route.path_geometry, start_point).label('start_fraction'),
            ST_LineLocatePoint(route.path_geometry, end_point).label('end_fraction')
        ).first()
        
        if not result or result.start_fraction >= result.end_fraction:
            return float('inf')
        
        # Calcular distancia del segmento
        bus_segment = db.query(
            func.ST_Length(
                ST_LineSubstring(route.path_geometry, result.start_fraction, result.end_fraction)
            )
        ).scalar()
        
        return bus_segment if bus_segment else float('inf')
        
    except Exception:
        return float('inf')

def get_geojson_coordinates_optimized(db: Session, geometry) -> List[float]:
    """Versión optimizada para obtener coordenadas."""
    try:
        return json.loads(
            db.query(func.ST_AsGeoJSON(geometry)).scalar()
        )['coordinates']
    except:
        return []

# --- Búsqueda progresiva optimizada ---

def find_closest_routes_progressive(db: Session, point_geom, search_type: str = "origin") -> List[models.Route]:
    """Encuentra rutas más cercanas de forma progresiva para optimizar rendimiento."""
    routes_found = []
    
    for radius in [CONFIG.INITIAL_SEARCH_RADIUS, CONFIG.EXTENDED_SEARCH_RADIUS, CONFIG.MAX_SEARCH_RADIUS]:
        print(f"    Buscando rutas {search_type} en radio {radius}m...")
        
        # Consulta optimizada con límite
        routes = db.query(models.Route).filter(
            ST_DWithin(models.Route.path_geometry, point_geom, radius)
        ).limit(20).all()  # Limitar para evitar sobrecarga
        
        routes_found.extend(routes)
        print(f"    Encontradas {len(routes)} rutas en radio {radius}m")
        
        # Si encontramos suficientes rutas, no necesitamos expandir más
        if len(routes_found) >= 15:
            break
    
    # Remover duplicados manteniendo orden
    seen = set()
    unique_routes = []
    for route in routes_found:
        if route.id not in seen:
            seen.add(route.id)
            unique_routes.append(route)
    
    return unique_routes

def find_optimal_direct_candidates(db: Session, origin_geom, dest_geom, straight_line_distance) -> List[OptimizedCandidate]:
    """Encuentra candidatos directos optimizados priorizando cercanía."""
    candidates = []
    
    print("  🔍 Buscando rutas directas óptimas...")
    
    # Buscar rutas cercanas al origen
    origin_routes = find_closest_routes_progressive(db, origin_geom, "origin")
    
    for route in origin_routes:
        # Verificar si la ruta también pasa cerca del destino
        near_dest = db.query(
            ST_DWithin(route.path_geometry, dest_geom, CONFIG.MAX_SEARCH_RADIUS)
        ).scalar()
        
        if not near_dest:
            continue
        
        # Encontrar puntos óptimos de abordaje y bajada
        boarding_point = db.query(ST_ClosestPoint(route.path_geometry, origin_geom)).scalar()
        alighting_point = db.query(ST_ClosestPoint(route.path_geometry, dest_geom)).scalar()
        
        # Calcular distancias de caminata
        distances = db.query(
            ST_Distance(origin_geom, boarding_point).label('initial_walk'),
            ST_Distance(alighting_point, dest_geom).label('final_walk')
        ).first()
        
        # Validar dirección de la ruta
        fractions = db.query(
            ST_LineLocatePoint(route.path_geometry, boarding_point).label('start_frac'),
            ST_LineLocatePoint(route.path_geometry, alighting_point).label('end_frac')
        ).first()
        
        if not fractions or fractions.start_frac >= fractions.end_frac:
            continue
        
        # Calcular distancia de bus
        bus_distance = calculate_bus_distance_optimized(db, route, boarding_point, alighting_point)
        if bus_distance == float('inf'):
            continue
        
        candidate = OptimizedCandidate(
            candidate_type="direct",
            straight_line_distance=straight_line_distance,
            route=route,
            boarding_point=boarding_point,
            alighting_point=alighting_point,
            initial_walk=distances.initial_walk,
            final_walk=distances.final_walk,
            bus_distance=bus_distance
        )
        candidate.calculate_optimized_cost()
        candidates.append(candidate)
        
        print(f"    ✅ Ruta {route.route_identifier}: {distances.initial_walk:.0f}m + {distances.final_walk:.0f}m = {candidate.total_walk_distance:.0f}m total")
    
    print(f"  Encontradas {len(candidates)} rutas directas válidas")
    return candidates

def find_optimal_transfer_candidates_improved(db: Session, origin_geom, dest_geom, straight_line_distance) -> List[OptimizedCandidate]:
    """
    VERSIÓN MEJORADA: Encuentra candidatos de transbordo priorizando intersecciones reales.
    """
    candidates = []
    
    print("  🔄 Buscando transbordos óptimos con detección mejorada de cruces...")
    
    # Obtener rutas cercanas a origen y destino
    origin_routes = find_closest_routes_progressive(db, origin_geom, "origin")[:12]
    dest_routes = find_closest_routes_progressive(db, dest_geom, "destination")[:12]
    
    print(f"    Evaluando {len(origin_routes)} x {len(dest_routes)} combinaciones")
    
    # Evaluar combinaciones priorizando las que realmente se intersectan
    intersection_candidates = []
    proximity_candidates = []
    
    for o_route in origin_routes:
        for d_route in dest_routes:
            if o_route.id == d_route.id:
                continue
            
            # PASO 1: Verificar si hay intersección real
            has_intersection = db.query(
                func.ST_Intersects(o_route.path_geometry, d_route.path_geometry)
            ).scalar()
            
            if has_intersection:
                # Prioridad ALTA: rutas que se intersectan
                transfer_info = find_best_transfer_point(db, o_route, d_route, origin_geom, dest_geom)
                if transfer_info:
                    candidate = OptimizedCandidate(
                        candidate_type="transfer",
                        straight_line_distance=straight_line_distance,
                        o_route=o_route,
                        d_route=d_route,
                        transfer_info=transfer_info,
                        initial_walk=transfer_info['initial_walk'],
                        transfer_walk=transfer_info['transfer_walk'],
                        final_walk=transfer_info['final_walk'],
                        bus_distance=transfer_info['bus1_distance'] + transfer_info['bus2_distance'],
                        has_intersection=True  # Marcar como intersección real
                    )
                    candidate.calculate_optimized_cost()
                    intersection_candidates.append(candidate)
                    
                    total_walk = candidate.total_walk_distance
                    transfer_type = "🎯CRUCE" if transfer_info['transfer_walk'] < 50 else "🔄CERCA"
                    print(f"    ✅ {transfer_type} {o_route.route_identifier}→{d_route.route_identifier}: {total_walk:.0f}m total")
            
            else:
                # PASO 2: Solo si no se intersectan, verificar proximidad
                can_connect = db.query(
                    o_route.path_geometry.ST_DWithin(d_route.path_geometry, CONFIG.MAX_SEARCH_RADIUS)
                ).scalar()
                
                if can_connect:
                    transfer_info = find_best_transfer_point(db, o_route, d_route, origin_geom, dest_geom)
                    if transfer_info:
                        candidate = OptimizedCandidate(
                            candidate_type="transfer",
                            straight_line_distance=straight_line_distance,
                            o_route=o_route,
                            d_route=d_route,
                            transfer_info=transfer_info,
                            initial_walk=transfer_info['initial_walk'],
                            transfer_walk=transfer_info['transfer_walk'],
                            final_walk=transfer_info['final_walk'],
                            bus_distance=transfer_info['bus1_distance'] + transfer_info['bus2_distance'],
                            has_intersection=False
                        )
                        candidate.calculate_optimized_cost()
                        proximity_candidates.append(candidate)

    # PRIORIZAR: Primero las intersecciones reales, luego las proximidades
    candidates = intersection_candidates + proximity_candidates
    
    print(f"  Encontrados {len(intersection_candidates)} con intersección real y {len(proximity_candidates)} por proximidad")
    return candidates

def find_best_transfer_point(db: Session, o_route: models.Route, d_route: models.Route, 
                           origin_geom, dest_geom) -> Optional[Dict]:
    """
    Encuentra el mejor punto de transferencia priorizando intersecciones reales.
    MEJORADO: Detecta múltiples intersecciones y elige la más conveniente.
    """
    try:
        o_path = o_route.path_geometry
        d_path = d_route.path_geometry

        print(f"    🔍 Analizando transferencia {o_route.route_identifier} → {d_route.route_identifier}")

        # --- MEJORADO: DETECCIÓN DE INTERSECCIONES MÚLTIPLES ---
        # Usar ST_Intersection para encontrar todos los puntos donde se cruzan las rutas
        intersection_geom = db.query(func.ST_Intersection(o_path, d_path)).scalar()
        
        best_transfer_option = None
        min_total_walk = float('inf')

        if intersection_geom:
            # Verificar si hay intersección real (no vacía)
            is_empty = db.query(func.ST_IsEmpty(intersection_geom)).scalar()
            
            if not is_empty:
                # Obtener el tipo de geometría de intersección
                geom_type = db.query(func.ST_GeometryType(intersection_geom)).scalar()
                print(f"    ⭐ Intersección encontrada! Tipo: {geom_type}")
                
                intersection_points = []
                
                if geom_type == 'ST_Point':
                    # Una sola intersección
                    intersection_points = [intersection_geom]
                elif geom_type in ['ST_MultiPoint', 'ST_GeometryCollection']:
                    # Múltiples intersecciones - extraer cada punto
                    num_geoms = db.query(func.ST_NumGeometries(intersection_geom)).scalar()
                    for i in range(1, num_geoms + 1):  # PostGIS indexa desde 1
                        point = db.query(func.ST_GeometryN(intersection_geom, i)).scalar()
                        if point:
                            point_type = db.query(func.ST_GeometryType(point)).scalar()
                            if point_type == 'ST_Point':
                                intersection_points.append(point)
                elif geom_type == 'ST_LineString':
                    # Las rutas se superponen en un segmento - tomar punto medio
                    midpoint = db.query(func.ST_PointOnSurface(intersection_geom)).scalar()
                    if midpoint:
                        intersection_points = [midpoint]

                # Evaluar cada punto de intersección para encontrar el mejor
                for intersection_point in intersection_points:
                    option = evaluate_transfer_option(
                        db, o_route, d_route, intersection_point, intersection_point,
                        origin_geom, dest_geom, transfer_walk=0
                    )
                    
                    if option and option['total_walk'] < min_total_walk:
                        min_total_walk = option['total_walk']
                        best_transfer_option = option
                        print(f"    ✅ Intersección válida: {option['total_walk']:.0f}m caminata total")

        # --- FALLBACK: PUNTOS MÁS CERCANOS SI NO HAY INTERSECCIÓN ---
        if not best_transfer_option:
            print(f"    🔄 No hay intersección directa, buscando puntos más cercanos...")
            
            # Encontrar los puntos más cercanos entre las rutas
            shortest_line = db.query(func.ST_ShortestLine(o_path, d_path)).scalar()
            
            if shortest_line:
                o_transfer = db.query(func.ST_StartPoint(shortest_line)).scalar()
                d_transfer = db.query(func.ST_EndPoint(shortest_line)).scalar()
                transfer_walk = db.query(func.ST_Length(shortest_line)).scalar()
                
                option = evaluate_transfer_option(
                    db, o_route, d_route, o_transfer, d_transfer,
                    origin_geom, dest_geom, transfer_walk
                )
                
                if option:
                    best_transfer_option = option
                    print(f"    ✅ Puntos cercanos: {transfer_walk:.0f}m transbordo, {option['total_walk']:.0f}m total")

        return best_transfer_option

    except Exception as e:
        print(f"    ❌ Error en transferencia: {e}")
        return None

def evaluate_transfer_option(db: Session, o_route: models.Route, d_route: models.Route,
                           o_transfer_point, d_transfer_point, origin_geom, dest_geom,
                           transfer_walk: float) -> Optional[Dict]:
    """
    Evalúa una opción específica de transferencia y retorna los datos si es válida.
    """
    try:
        # Encontrar puntos de abordaje y bajada
        o_boarding = db.query(ST_ClosestPoint(o_route.path_geometry, origin_geom)).scalar()
        d_alighting = db.query(ST_ClosestPoint(d_route.path_geometry, dest_geom)).scalar()

        # Validar direcciones de ambas rutas
        o_fractions = db.query(
            ST_LineLocatePoint(o_route.path_geometry, o_boarding).label('start'),
            ST_LineLocatePoint(o_route.path_geometry, o_transfer_point).label('end')
        ).first()
        
        d_fractions = db.query(
            ST_LineLocatePoint(d_route.path_geometry, d_transfer_point).label('start'),
            ST_LineLocatePoint(d_route.path_geometry, d_alighting).label('end')
        ).first()

        # Validar que las direcciones sean correctas
        if (not o_fractions or not d_fractions or 
            o_fractions.start >= o_fractions.end or 
            d_fractions.start >= d_fractions.end):
            return None

        # Calcular distancias
        initial_walk = db.query(ST_Distance(origin_geom, o_boarding)).scalar()
        final_walk = db.query(ST_Distance(d_alighting, dest_geom)).scalar()
        
        bus1_dist = calculate_bus_distance_optimized(db, o_route, o_boarding, o_transfer_point)
        bus2_dist = calculate_bus_distance_optimized(db, d_route, d_transfer_point, d_alighting)

        if bus1_dist == float('inf') or bus2_dist == float('inf'):
            return None

        total_walk = initial_walk + transfer_walk + final_walk

        return {
            'o_boarding': o_boarding,
            'o_transfer': o_transfer_point,
            'd_transfer': d_transfer_point,
            'd_alighting': d_alighting,
            'initial_walk': initial_walk,
            'transfer_walk': transfer_walk,
            'final_walk': final_walk,
            'bus1_distance': bus1_dist,
            'bus2_distance': bus2_dist,
            'total_walk': total_walk
        }

    except Exception as e:
        print(f"    ❌ Error evaluando opción: {e}")
        return None

# --- Procesamiento optimizado de soluciones ---

def process_direct_solution_optimized(candidate: OptimizedCandidate, origin_coords: tuple, 
                                    dest_coords: tuple, db: Session) -> Optional[Dict]:
    """Procesa solución directa de forma optimizada."""
    try:
        route = candidate.route
        boarding_coords = get_geojson_coordinates_optimized(db, candidate.boarding_point)
        alighting_coords = get_geojson_coordinates_optimized(db, candidate.alighting_point)
        
        # Obtener rutas caminando (con cache)
        walk1 = get_cached_walk_route(origin_coords, boarding_coords)
        walk2 = get_cached_walk_route(alighting_coords, dest_coords)
        
        if not walk1 or not walk2:
            return None
        
        # Obtener segmento de bus
        bus_segment = get_route_segment_optimized(db, route, candidate.boarding_point, candidate.alighting_point)
        if not bus_segment:
            return None
        
        total_walk = walk1['distance'] + walk2['distance']
        
        return {
            "total_walking_distance": total_walk,
            "transfer_count": 0,
            "efficiency_score": candidate.bus_distance / max(total_walk, 1),
            "steps": [
                {
                    "type": "WALK",
                    "instructions": f"Camina {walk1['distance']:.0f}m hacia la parada",
                    "distance": walk1['distance'],
                    "geometry": walk1['geometry']
                },
                {
                    "type": "BUS",
                    "instructions": f"Toma el bus {route.route_identifier} por {candidate.bus_distance:.0f}m",
                    "route_info": {
                        "id": route.route_identifier,
                        "color": route.vehicle_color_hex
                    },
                    "distance": candidate.bus_distance,
                    "geometry": bus_segment
                },
                {
                    "type": "WALK",
                    "instructions": f"Camina {walk2['distance']:.0f}m a tu destino",
                    "distance": walk2['distance'],
                    "geometry": walk2['geometry']
                }
            ]
        }
    except Exception as e:
        print(f"Error procesando directa: {e}")
        return None

def process_transfer_solution_optimized(candidate: OptimizedCandidate, origin_coords: tuple, 
                                      dest_coords: tuple, db: Session) -> Optional[Dict]:
    """Procesa solución con transbordo de forma optimizada."""
    try:
        o_route, d_route = candidate.o_route, candidate.d_route
        info = candidate.transfer_info
        
        # Obtener coordenadas de todos los puntos
        coords = {
            'o_boarding': get_geojson_coordinates_optimized(db, info['o_boarding']),
            'o_transfer': get_geojson_coordinates_optimized(db, info['o_transfer']),
            'd_transfer': get_geojson_coordinates_optimized(db, info['d_transfer']),
            'd_alighting': get_geojson_coordinates_optimized(db, info['d_alighting'])
        }
        
        # Obtener rutas caminando (con cache)
        walk1 = get_cached_walk_route(origin_coords, coords['o_boarding'])
        walk_transfer = get_cached_walk_route(coords['o_transfer'], coords['d_transfer'])
        walk2 = get_cached_walk_route(coords['d_alighting'], dest_coords)
        
        if not all([walk1, walk_transfer, walk2]):
            return None
        
        # Obtener segmentos de bus
        bus1_segment = get_route_segment_optimized(db, o_route, info['o_boarding'], info['o_transfer'])
        bus2_segment = get_route_segment_optimized(db, d_route, info['d_transfer'], info['d_alighting'])
        
        if not bus1_segment or not bus2_segment:
            return None
        
        total_walk = walk1['distance'] + walk_transfer['distance'] + walk2['distance']
        
        return {
            "total_walking_distance": total_walk,
            "transfer_count": 1,
            "efficiency_score": candidate.bus_distance / max(total_walk, 1),
            "steps": [
                {
                    "type": "WALK",
                    "instructions": f"Camina {walk1['distance']:.0f}m hacia la primera parada",
                    "distance": walk1['distance'],
                    "geometry": walk1['geometry']
                },
                {
                    "type": "BUS",
                    "instructions": f"Toma el bus {o_route.route_identifier}",
                    "route_info": {
                        "id": o_route.route_identifier,
                        "color": o_route.vehicle_color_hex
                    },
                    "distance": info['bus1_distance'],
                    "geometry": bus1_segment
                },
                {
                    "type": "WALK",
                    "instructions": f"Camina {walk_transfer['distance']:.0f}m para el transbordo",
                    "distance": walk_transfer['distance'],
                    "geometry": walk_transfer['geometry']
                },
                {
                    "type": "BUS",
                    "instructions": f"Toma el bus {d_route.route_identifier}",
                    "route_info": {
                        "id": d_route.route_identifier,
                        "color": d_route.vehicle_color_hex
                    },
                    "distance": info['bus2_distance'],
                    "geometry": bus2_segment
                },
                {
                    "type": "WALK",
                    "instructions": f"Camina {walk2['distance']:.0f}m a tu destino",
                    "distance": walk2['distance'],
                    "geometry": walk2['geometry']
                }
            ]
        }
    except Exception as e:
        print(f"Error procesando transbordo: {e}")
        return None

def get_route_segment_optimized(db: Session, route: models.Route, start_point, end_point) -> Optional[List]:
    """Obtiene segmento de ruta optimizado."""
    try:
        fractions = db.query(
            ST_LineLocatePoint(route.path_geometry, start_point).label('start_frac'),
            ST_LineLocatePoint(route.path_geometry, end_point).label('end_frac')
        ).first()
        
        if not fractions or fractions.start_frac >= fractions.end_frac:
            return None
        
        bus_segment = db.query(
            func.ST_AsGeoJSON(
                ST_LineSubstring(route.path_geometry, fractions.start_frac, fractions.end_frac)
            )
        ).scalar()
        
        return json.loads(bus_segment)['coordinates']
    except:
        return None

# --- Endpoint principal optimizado ---

@router.post("/find-solution")
def find_solution(query: RouteQuery, db: Session = Depends(database.get_db)):
    """
    Encuentra la ruta óptima priorizando la MÍNIMA CAMINATA TOTAL,
    con una lógica inteligente para evitar transbordos innecesarios.
    """
    
    print("🚀 INICIANDO BÚSQUEDA OPTIMIZADA - MÍNIMA CAMINATA TOTAL")
    
    origin_coords = (query.origin_lon, query.origin_lat)
    dest_coords = (query.dest_lon, query.dest_lat)
    
    origin_geom = func.ST_SetSRID(func.ST_MakePoint(origin_coords[0], origin_coords[1]), 4326)
    dest_geom = func.ST_SetSRID(func.ST_MakePoint(dest_coords[0], dest_coords[1]), 4326)

    # --- CALCULAR DISTANCIA EN LÍNEA RECTA (IDEAL) ---
    straight_line_distance = db.query(ST_Distance(origin_geom, dest_geom)).scalar() or 0.0
    print(f"📏 Distancia ideal (línea recta): {straight_line_distance:.0f}m")
    
    if len(_walk_cache) > 100:
        _walk_cache.clear()
    
    # --- FASE 1 y 2: Búsqueda de candidatos ---
    print("\n=== FASE 1: Búsqueda de rutas directas ===")
    direct_candidates = find_optimal_direct_candidates(db, origin_geom, dest_geom, straight_line_distance)

    print("\n=== FASE 2: Búsqueda de transbordos ===")
    transfer_candidates = find_optimal_transfer_candidates_improved(db, origin_geom, dest_geom, straight_line_distance)
    
    if not direct_candidates and not transfer_candidates:
        raise HTTPException(
            status_code=404,
            detail="No se encontraron rutas disponibles. Intenta con puntos más cercanos al transporte público."
        )

    # --- FASE 3: Procesamiento de soluciones ---
    print(f"\n=== FASE 3: Procesando candidatos ===")
    
    direct_solutions = []
    if direct_candidates:
        # Ordenar para procesar los mejores primero
        direct_candidates.sort(key=lambda x: x.total_walk_distance)
        for candidate in direct_candidates[:5]: # Procesar los 5 mejores directos
            solution = process_direct_solution_optimized(candidate, origin_coords, dest_coords, db)
            if solution:
                direct_solutions.append(solution)
    
    transfer_solutions = []
    if transfer_candidates:
        # Ordenar para procesar los mejores primero
        transfer_candidates.sort(key=lambda x: x.total_walk_distance)
        for candidate in transfer_candidates[:5]: # Procesar los 5 mejores transbordos
            solution = process_transfer_solution_optimized(candidate, origin_coords, dest_coords, db)
            if solution:
                transfer_solutions.append(solution)

    if not direct_solutions and not transfer_solutions:
        raise HTTPException(
            status_code=404,
            detail="No se pudieron procesar rutas válidas. Verifica la conectividad del área."
        )

    # --- FASE 4: LÓGICA DE DECISIÓN INTELIGENTE ---
    print("\n=== FASE 4: Selección de la mejor solución ===")
    
    best_solution = None
    
    # Encontrar la mejor opción de cada tipo
    best_direct = min(direct_solutions, key=lambda x: x['total_walking_distance']) if direct_solutions else None
    best_transfer = min(transfer_solutions, key=lambda x: x['total_walking_distance']) if transfer_solutions else None

    if best_direct and best_transfer:
        # Ambos tipos de ruta están disponibles. Hora de decidir.
        walk_direct = best_direct['total_walking_distance']
        walk_transfer = best_transfer['total_walking_distance']
        
        print(f"  Comparando: Mejor Directa ({walk_direct:.0f}m) vs. Mejor Transbordo ({walk_transfer:.0f}m)")
        
        # La regla de oro: el transbordo debe ofrecer un ahorro SIGNIFICATIVO
        if walk_direct <= walk_transfer + CONFIG.DIRECT_ROUTE_CONVENIENCE_THRESHOLD:
            # La ruta directa es igual, mejor, o no lo suficientemente peor como para justificar un transbordo.
            best_solution = best_direct
            print(f"  DECISIÓN: Se prefiere RUTA DIRECTA por conveniencia (Umbral: {CONFIG.DIRECT_ROUTE_CONVENIENCE_THRESHOLD}m).")
        else:
            # El ahorro de caminata del transbordo es lo suficientemente grande como para que valga la pena.
            best_solution = best_transfer
            savings = walk_direct - walk_transfer
            print(f"  DECISIÓN: Se elige TRANSBORDO. Ahorra {savings:.0f}m de caminata, superando el umbral.")

    elif best_direct:
        # Solo hay rutas directas
        best_solution = best_direct
        print("  DECISIÓN: Solo se encontraron rutas directas. Seleccionando la mejor.")
    elif best_transfer:
        # Solo hay rutas con transbordo
        best_solution = best_transfer
        print("  DECISIÓN: Solo se encontraron rutas con transbordo. Seleccionando la mejor.")

    if not best_solution:
        # Este caso es improbable si las validaciones anteriores pasaron, pero es una salvaguarda.
        raise HTTPException(status_code=500, detail="Error inesperado al seleccionar la ruta final.")

    # --- RESULTADO FINAL ---
    print(f"\n=== RESULTADO ÓPTIMO ===")
    print(f"Tipo: {'RUTA DIRECTA' if best_solution['transfer_count'] == 0 else 'CON TRANSBORDO'}")
    print(f"🚶‍♂️ CAMINATA TOTAL: {best_solution['total_walking_distance']:.0f}m")
    print(f"🔄 Transbordos: {best_solution['transfer_count']}")
    print(f"📊 Eficiencia: {best_solution.get('efficiency_score', 0):.1f}")
    print("========================")
    
    # Agregar resumen al resultado
    best_solution.update({
        "summary": {
            "total_walking_distance": best_solution['total_walking_distance'],
            "transfer_count": best_solution['transfer_count'],
            "route_type": "direct" if best_solution['transfer_count'] == 0 else "transfer",
            "alternatives_found": len(direct_solutions) + len(transfer_solutions)
        }
    })
    
    return best_solution