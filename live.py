# Trenes en vivo: si el tren que toca coger ya esta en servicio, se usan las
# horas que publica la propia MTA en su feed GTFS-Realtime en vez de la
# prediccion del modelo.

import functools
import io
import re
import time
import urllib.request
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
from google.transit import gtfs_realtime_pb2

NY = ZoneInfo('America/New_York')
_BASE_FEED = 'https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/nyct%2Fgtfs'
FEEDS = {r: _BASE_FEED + sufijo for sufijo, rutas in {
    '': '1234567', '-ace': 'ACE', '-bdfm': 'BDFM', '-g': 'G',
    '-jz': 'JZ', '-nqrw': 'NQRW', '-l': 'L'}.items() for r in rutas}
# horario vigente (incluye obras y desvios de los proximos dias)
URL_HORARIOS = 'https://rrgtfsfeeds.s3.amazonaws.com/gtfs_supplemented.zip'

MARGEN_HORARIO_MIN = 12    # si falta un tren en el feed (cancelado), vale el siguiente
TRANSBORDO_MIN = 3
RETRASO_MAXIMO_MIN = 30    # mas que esto suele ser un emparejamiento erroneo
_CLAVE_TREN = re.compile(r'(\d{6}_\w+\.\.[NS])')


def _pedido(fecha, hora_str):
    h, m = (int(x) for x in hora_str.split(':')[:2])
    return datetime(fecha.year, fecha.month, fecha.day, h, m, tzinfo=NY)


def merece_consultar(fecha, hora_str, ahora=None):
    """Evita descargas inutiles: el feed no tiene trenes en servicio para horas
    pasadas ni para dentro de varias horas. Quien decide es el propio feed."""
    ahora = ahora or datetime.now(NY)
    dif = (_pedido(fecha, hora_str) - ahora).total_seconds() / 60
    return -5 <= dif <= 180


@functools.lru_cache(maxsize=1)
def _zip_horarios(hora_cache):
    with urllib.request.urlopen(URL_HORARIOS, timeout=30) as r:
        return r.read()


def _servicios_activos(z, dia):
    hoy = int(dia.strftime('%Y%m%d'))
    columna = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday'][dia.weekday()]
    cal = pd.read_csv(z.open('calendar.txt'))
    activos = set(cal[(cal[columna] == 1) & (cal.start_date <= hoy) & (cal.end_date >= hoy)].service_id)
    if 'calendar_dates.txt' in z.namelist():
        exc = pd.read_csv(z.open('calendar_dates.txt'))
        exc = exc[exc.date == hoy]
        activos |= set(exc[exc.exception_type == 1].service_id)
        activos -= set(exc[exc.exception_type == 2].service_id)
    return activos


def _horarios(paradas, dia):
    """{(clave_tren, stop_id): (llegada_min, salida_min)} solo de esas paradas.
    stop_times pesa >100MB: se recorre linea a linea sin cargarlo entero."""
    z = zipfile.ZipFile(io.BytesIO(_zip_horarios(int(time.time() // 3600))))
    activos = _servicios_activos(z, dia)
    trips = pd.read_csv(z.open('trips.txt'), usecols=['trip_id', 'service_id'])
    trips_hoy = set(trips[trips.service_id.isin(activos)].trip_id)

    def minutos(texto):
        h, m, s = (int(x) for x in texto.split(':'))
        return h * 60 + m + s / 60

    horarios = {}
    with io.TextIOWrapper(z.open('stop_times.txt'), encoding='utf-8-sig') as f:
        cab = f.readline().strip().split(',')
        i_trip, i_stop = cab.index('trip_id'), cab.index('stop_id')
        i_lleg, i_sal = cab.index('arrival_time'), cab.index('departure_time')
        for linea in f:
            campos = linea.rstrip('\r\n').split(',')
            if campos[i_stop] not in paradas or campos[i_trip] not in trips_hoy:
                continue
            m = _CLAVE_TREN.search(campos[i_trip])
            if m:
                horarios[(m.group(1), campos[i_stop])] = (minutos(campos[i_lleg]), minutos(campos[i_sal]))
    return horarios


def _trenes_en_ruta(ruta):
    """Trenes de esa linea que ya circulan (tienen posicion) y sus horas previstas."""
    feed = gtfs_realtime_pb2.FeedMessage()
    with urllib.request.urlopen(FEEDS[ruta], timeout=15) as r:
        feed.ParseFromString(r.read())
    circulando = {e.vehicle.trip.trip_id for e in feed.entity if e.HasField('vehicle')}
    trenes = []
    for e in feed.entity:
        if not e.HasField('trip_update'):
            continue
        viaje = e.trip_update.trip
        m = _CLAVE_TREN.search(viaje.trip_id)
        if viaje.route_id != ruta or viaje.trip_id not in circulando or not m:
            continue
        paradas = [(u.stop_id, u.arrival.time or u.departure.time, u.departure.time or u.arrival.time)
                   for u in e.trip_update.stop_time_update]
        trenes.append((m.group(1), paradas))
    return trenes


def _salida_programada(horarios, linea, origen, destino, desde_min):
    """Hora (en minutos) del tren que por horario toca coger a partir de desde_min."""
    mejor = None
    for (clave, stop), (_, sale) in horarios.items():
        if stop[:-1] != origen or clave.split('_')[1].split('..')[0] != linea:
            continue
        llegada = horarios.get((clave, destino + stop[-1]))
        if not llegada or not 0 < (llegada[0] - sale) % 1440 < 180:
            continue
        espera = (sale - desde_min + 720) % 1440 - 720
        if espera >= 0 and (mejor is None or espera < mejor):
            mejor = espera
    return None if mejor is None else desde_min + mejor


def _siguiente_tren(trenes, horarios, linea, origen, destino, desde, desde_prog, medianoche):
    """Tren en servicio que toca coger, o None si el que toca aun no ha salido.
    desde: momento real a partir del cual se puede subir. desde_prog: lo mismo
    en minutos de horario, para saber que tren tocaba."""
    toca = _salida_programada(horarios, linea, origen, destino, desde_prog)
    if toca is None:
        return None
    candidatos = []
    for clave, paradas in trenes:
        ids = [p[0][:-1] for p in paradas]
        if origen not in ids or destino not in ids[ids.index(origen) + 1:]:
            continue
        i = ids.index(origen)
        j = i + 1 + ids[i + 1:].index(destino)
        (stop_o, _, sale), (stop_d, llega, _) = paradas[i], paradas[j]
        if not sale or not llega or sale < desde:
            continue
        prog_o, prog_d = horarios.get((clave, stop_o)), horarios.get((clave, stop_d))
        if not prog_o or not prog_d:
            continue
        salida = (sale - medianoche) / 60
        llegada = (llega - medianoche) / 60
        retraso = (salida - prog_o[1] + 720) % 1440 - 720
        if abs(retraso) > RETRASO_MAXIMO_MIN:
            continue
        # si el programado que toca aun no esta en servicio, no vale uno posterior
        if (prog_o[1] - toca + 720) % 1440 - 720 > MARGEN_HORARIO_MIN:
            continue
        candidatos.append((sale, llega, salida, llegada, retraso, prog_o[1], prog_d[0]))
    return min(candidatos) if candidatos else None


def _hm(minutos):
    return int(minutos // 60) % 24, int(minutos % 60)


def opciones_en_vivo(opcion, stops_df, fecha, hora_str, n_opciones=3):
    """Rehace con trenes en vivo el mismo camino que `opcion` (calculada con el
    horario). Devuelve una lista como la de calcular_opciones_dijkstra, o None si
    falta un tren en vivo para algun tramo (entonces se usa el modelo)."""
    # tramos con viaje real (los de una sola parada son transbordos vacios)
    tramos = [(t['linea'], paradas) for t, paradas in zip(opcion['detalles_tramos'], opcion['tramos_stops'])
              if len(paradas) > 1]
    if not tramos or any(linea not in FEEDS for linea, _ in tramos):
        return None

    ahora = datetime.now(NY)
    pedido = max(_pedido(fecha, hora_str), ahora)
    medianoche = datetime(ahora.year, ahora.month, ahora.day, tzinfo=NY).timestamp()
    minutos = lambda epoch: (epoch - medianoche) / 60
    horarios = _horarios({p + s for _, paradas in tramos for p in (paradas[0], paradas[-1]) for s in 'NS'},
                         ahora.date())
    trenes = {linea: _trenes_en_ruta(linea) for linea in {l for l, _ in tramos}}
    nombre = lambda sid: stops_df.loc[stops_df['stop_id'] == sid, 'stop_name'].iloc[0]

    opciones, desde = [], pedido.timestamp()
    desde_prog = minutos(desde)
    while len(opciones) < n_opciones:
        detalles, transbordos, espera, espera_prog = [], [], desde, desde_prog
        for i, (linea, paradas) in enumerate(tramos):
            tren = _siguiente_tren(trenes[linea], horarios, linea, paradas[0], paradas[-1],
                                   espera, espera_prog, medianoche)
            if not tren:
                break
            sale, llega, salida, llegada, retraso, prog_sal, prog_lleg = tren
            if i == 0:
                primera_salida, primera_prog = sale, prog_sal
            else:
                transbordos.append({'estacion': nombre(paradas[0]), 'de_linea': tramos[i - 1][0],
                                    'a_linea': linea, 'tiempo': float(TRANSBORDO_MIN)})
            detalles.append({'linea': linea, 'origen': nombre(paradas[0]), 'destino': nombre(paradas[-1]),
                             'tiempo_prog': (prog_lleg - prog_sal) % 1440, 'delay': retraso,
                             'hora_salida_tramo': _hm(prog_sal), 'salida_est': salida, 'llegada_est': llegada})
            espera = llega + TRANSBORDO_MIN * 60
            espera_prog = minutos(espera)
        if len(detalles) < len(tramos):
            break
        salida, llegada = detalles[0]['salida_est'], detalles[-1]['llegada_est']
        opciones.append({
            'vivo': True, 'route_id': tramos[0][0], 'camino_str': opcion['camino_str'],
            'origen_nom': opcion['origen_nom'], 'destino_nom': opcion['destino_nom'],
            'hora_salida': _hm(salida), 'hora_llegada': _hm(llegada),
            'tiempo_programado': sum(d['tiempo_prog'] for d in detalles),
            'retraso_predicho': detalles[-1]['delay'], 'tiempo_total': llegada - salida,
            'transbordos': transbordos, 'detalles_tramos': detalles,
            'tramos_stops': [paradas for _, paradas in tramos],
            'hora_llegada_abs': llegada, 'hora_llegada_real': llegada,
        })
        desde, desde_prog = primera_salida + 60, primera_prog + 0.5
    return opciones or None
