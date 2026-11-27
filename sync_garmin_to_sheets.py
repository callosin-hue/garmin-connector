"""Sincroniza Garmin Connect con la hoja Plan_Epic_2027.

Escribe SOLO estas celdas de las pestañas "Sem N" (lo demás es manual y no se toca):
    Sueño (h) | FC media | Peso (kg)                  -> datos del día
    Datos Garmin... | Tiempo total | Ritmo medio...   -> actividades del día

Además, si existe la pestaña "Garmin diario" la actualiza (o la crea) con
FC en reposo, HRV, sueño y peso, una fila por fecha.

Opcional: sube a una carpeta de Drive el fichero original (.fit en zip) y un
JSON con resumen + vueltas de cada actividad (variable DRIVE_FOLDER_ID).

Variables de entorno:
    SHEET_ID            ID de la hoja de Google
    GOOGLE_SA_JSON      JSON de la cuenta de servicio (contenido completo)
    GARMIN_TOKENS_B64   salida de get_garmin_token.py
    DAYS_BACK           opcional, por defecto 3
    DRY_RUN             opcional, "1" = solo imprime, no escribe nada
    DRIVE_FOLDER_ID     opcional, carpeta de Drive donde archivar las actividades

Dependencias: gspread, garminconnect, google-api-python-client, google-auth
"""
import base64
import io
import json
import os
import tarfile
import tempfile
from datetime import date, datetime, timedelta

import gspread
from garminconnect import Garmin
from gspread.utils import rowcol_to_a1

SHEET_ID = os.environ["SHEET_ID"]
DAYS_BACK = int(os.environ.get("DAYS_BACK", "3"))
DRY_RUN = os.environ.get("DRY_RUN") == "1"
DRIVE_FOLDER_ID = os.environ.get("DRIVE_FOLDER_ID")
HEADER_ROW = 5          # fila de cabeceras en cada pestaña "Sem N"
FIRST_DAY_ROW = 6       # fila del lunes (el domingo es FIRST_DAY_ROW + 6)
DAILY_SHEET = "Garmin diario"

# Cabecera de la hoja -> clave interna
SIMPLE_COLS = {"Sueño (h)": "sueno", "FC media": "fc", "Peso (kg)": "peso",
               "RPE (1-10)": "rpe"}

LABELS = {
    "running": "CARRERA", "trail_running": "CARRERA", "treadmill_running": "CARRERA",
    "lap_swimming": "NATACIÓN", "open_water_swimming": "NATACIÓN",
    "cycling": "BICI", "road_biking": "BICI", "gravel_cycling": "BICI",
    "indoor_cycling": "RODILLO", "virtual_ride": "RODILLO",
    "strength_training": "GYM", "walking": "ANDAR",
}


# ----------------------------------------------------------------- formato
def mmss(sec: float) -> str:
    sec = int(round(sec))
    h, rem = divmod(sec, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def num(x, d=1) -> str:
    return f"{x:.{d}f}".replace(".", ",")


def pace_km(speed) -> str:
    return f"{mmss(1000 / speed)}/km" if speed else "-"


def pace_100(speed) -> str:
    return f"{mmss(100 / speed)}/100 m" if speed else "-"


def kind_of(act: dict) -> str:
    return LABELS.get(((act.get("activityType") or {}).get("typeKey") or ""), "OTRO")


def lap_line(kind: str, i: int, lap: dict) -> str:
    dur = lap.get("duration") or 0
    speed = lap.get("averageSpeed") or 0
    dist = lap.get("distance") or 0
    hr = lap.get("averageHR")
    pw = lap.get("averagePower")
    hr_txt = f" · {round(hr)} lpm" if hr else ""
    if kind == "NATACIÓN":
        return f"{i}) {mmss(dur)} · {pace_100(speed)} · {round(dist)} m{hr_txt}"
    if kind == "CARRERA":
        return f"{i}) {mmss(dur)} · {pace_km(speed)} · {num(dist / 1000, 2)} km{hr_txt}"
    pw_txt = f" · {round(pw)} W" if pw else ""
    return f"{i}) {mmss(dur)} · {num(speed * 3.6)} km/h{pw_txt}{hr_txt}"


def describe(act: dict, laps: list) -> dict:
    """Devuelve las tres cadenas que van a las columnas P, Q y R."""
    kind = kind_of(act)
    dur = act.get("duration") or 0
    dist = act.get("distance") or 0
    speed = act.get("averageSpeed") or 0
    hr, hrmax = act.get("averageHR"), act.get("maxHR")
    pw, npw = act.get("avgPower"), act.get("normPower")

    lines = [lap_line(kind, i, lap) for i, lap in enumerate(laps, 1)]
    if kind == "NATACIÓN":
        main = f"{pace_100(speed)} · {round(dist)} m"
    elif kind == "CARRERA":
        main = f"{pace_km(speed)} · {num(dist / 1000, 2)} km"
    else:
        main = f"{num(speed * 3.6)} km/h · {num(dist / 1000, 2)} km"
        if pw:
            main += f" · {round(pw)} W" + (f" (NP {round(npw)})" if npw else "")
    if hr:
        main += f" · FC {round(hr)}" + (f"/{round(hrmax)}" if hrmax else "")
    return {"kind": kind, "laps": "\n".join(lines), "time": mmss(dur), "main": main}


# ----------------------------------------------------------------- Garmin
def garmin_client() -> Garmin:
    tmp = tempfile.mkdtemp()
    raw = base64.b64decode(os.environ["GARMIN_TOKENS_B64"])
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
        tar.extractall(tmp, filter="data")
    api = Garmin()
    api.login(tmp)
    return api


def day_metrics(api: Garmin, d: date, acts: list) -> dict:
    ds = d.isoformat()
    out = {}

    try:  # sueño de la noche que termina ese día
        sleep = (api.get_sleep_data(ds) or {}).get("dailySleepDTO") or {}
        if sleep.get("sleepTimeSeconds"):
            out["sueno"] = round(sleep["sleepTimeSeconds"] / 3600, 1)
        score = ((sleep.get("sleepScores") or {}).get("overall") or {}).get("value")
        if score:
            out["sleep_score"] = score
    except Exception as e:
        print(f"  [{ds}] sueño: {e}")

    # FC media del día = media de las actividades ponderada por duración
    pairs = [(a["averageHR"], a.get("duration") or 0) for a in acts if a.get("averageHR")]
    total = sum(w for _, w in pairs)
    if total:
        out["fc"] = round(sum(h * w for h, w in pairs) / total)

    # RPE que apuntas en el reloj al terminar (se queda el más alto del día).
    # Garmin lo guarda normalmente en décimas (70 = RPE 7); se acepta también 1-10.
    rpes = [a["directWorkoutRpe"] for a in acts if a.get("directWorkoutRpe")]
    if rpes:
        top = max(rpes)
        out["rpe"] = round(top / 10) if top > 10 else top

    try:  # peso (Garmin lo devuelve en gramos)
        lst = (api.get_body_composition(ds) or {}).get("dateWeightList") or []
        if lst and lst[0].get("weight"):
            out["peso"] = round(lst[0]["weight"] / 1000, 1)
    except Exception as e:
        print(f"  [{ds}] peso: {e}")

    try:  # FC en reposo
        rhr = ((api.get_rhr_day(ds) or {}).get("allMetrics") or {}).get("metricsMap") or {}
        val = (rhr.get("WELLNESS_RESTING_HEART_RATE") or [{}])[0].get("value")
        if val:
            out["fc_reposo"] = round(val)
    except Exception as e:
        print(f"  [{ds}] FC reposo: {e}")

    try:  # HRV de la noche
        hrv = (api.get_hrv_data(ds) or {}).get("hrvSummary") or {}
        if hrv.get("lastNightAvg"):
            out["hrv"] = hrv["lastNightAvg"]
            out["hrv_estado"] = hrv.get("status", "")
    except Exception as e:
        print(f"  [{ds}] HRV: {e}")

    return out


def day_activities(api: Garmin, d: date) -> list:
    """Actividades del día con vueltas y descripción lista para la hoja."""
    ds = d.isoformat()
    result = []
    for act in api.get_activities_by_date(ds, ds) or []:
        try:
            splits = api.get_activity_splits(act["activityId"]) or {}
            laps = splits.get("lapDTOs") or []
        except Exception as e:
            print(f"  [{ds}] vueltas de {act.get('activityId')}: {e}")
            splits, laps = {}, []
        result.append({"act": act, "splits": splits, "desc": describe(act, laps)})
    return result


def day_cells(items: list) -> dict:
    """Une varias actividades del mismo día en una sola celda por columna."""
    if not items:
        return {}
    multi = len(items) > 1
    tag = (lambda k: f"[{k}] ") if multi else (lambda k: "")
    return {
        "laps": "\n\n".join(tag(i["desc"]["kind"]) + i["desc"]["laps"] for i in items),
        "time": " + ".join(i["desc"]["time"] for i in items),
        "main": "\n".join(tag(i["desc"]["kind"]) + i["desc"]["main"] for i in items),
    }


# ------------------------------------------------------------------- Hoja
def parse_date(v) -> date:
    if isinstance(v, (int, float)):  # número de serie de Sheets
        return date(1899, 12, 30) + timedelta(days=int(v))
    return datetime.strptime(str(v).strip(), "%d/%m/%Y").date()


def find_col(header: list, startswith: str):
    for i, name in enumerate(header, 1):
        if name.startswith(startswith):
            return i
    return None


def write_week_sheets(sh, metrics: dict, cells: dict) -> None:
    for ws in sh.worksheets():
        if not ws.title.startswith("Sem "):
            continue
        try:
            monday = parse_date(
                ws.acell("B3", value_render_option="UNFORMATTED_VALUE").value)
        except Exception as e:
            print(f"{ws.title}: no se pudo leer el lunes ({e})")
            continue

        header = ws.row_values(HEADER_ROW)
        simple = {key: find_col(header, name) for name, key in SIMPLE_COLS.items()}
        garmin = {"laps": find_col(header, "Datos Garmin"),
                  "time": find_col(header, "Tiempo total"),
                  "main": find_col(header, "Ritmo medio")}

        updates = []
        for d in metrics:
            off = (d - monday).days
            if not 0 <= off <= 6:      # nunca fuera de lunes-domingo (no toca los totales)
                continue
            row = FIRST_DAY_ROW + off
            for key, col in simple.items():
                if col and key in metrics[d]:
                    updates.append({"range": rowcol_to_a1(row, col),
                                    "values": [[metrics[d][key]]]})
            for key, col in garmin.items():
                if col and key in cells.get(d, {}):
                    updates.append({"range": rowcol_to_a1(row, col),
                                    "values": [[cells[d][key]]]})
        if updates:
            if DRY_RUN:
                print(f"[DRY_RUN] {ws.title}: {len(updates)} celdas")
            else:
                ws.batch_update(updates, value_input_option="RAW")
                print(f"{ws.title}: {len(updates)} celdas actualizadas")


def write_daily_sheet(sh, metrics: dict) -> None:
    head = ["Fecha", "FC reposo", "HRV noche (ms)", "Estado HRV",
            "Sueño (h)", "Puntuación sueño", "Peso (kg)"]
    try:
        ws = sh.worksheet(DAILY_SHEET)
    except gspread.WorksheetNotFound:
        if DRY_RUN:
            print(f"[DRY_RUN] se crearía la pestaña {DAILY_SHEET}")
            return
        ws = sh.add_worksheet(DAILY_SHEET, rows=400, cols=len(head))
        ws.update(range_name="A1", values=[head], value_input_option="RAW")
    rows = ws.get_all_values()
    index = {r[0]: i for i, r in enumerate(rows, 1) if r}
    for d, m in sorted(metrics.items()):
        vals = [m.get("fc_reposo", ""), m.get("hrv", ""), m.get("hrv_estado", ""),
                m.get("sueno", ""), m.get("sleep_score", ""), m.get("peso", "")]
        if not any(v != "" for v in vals):
            continue
        ds = d.isoformat()
        r = index.get(ds)
        if DRY_RUN:
            print(f"[DRY_RUN] {DAILY_SHEET} {ds}: {vals}")
        elif r:
            ws.update(range_name=f"B{r}", values=[vals], value_input_option="RAW")
        else:
            ws.append_row([ds] + vals, value_input_option="RAW")


# ------------------------------------------------------------------ Drive
def drive_service(info: dict):
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build
    creds = Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/drive"])
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def drive_upload(svc, name: str, data: bytes, mime: str) -> None:
    from googleapiclient.http import MediaIoBaseUpload
    q = f"name = '{name}' and '{DRIVE_FOLDER_ID}' in parents and trashed = false"
    found = svc.files().list(q=q, fields="files(id)", supportsAllDrives=True,
                             includeItemsFromAllDrives=True).execute()
    if found.get("files"):
        return  # ya subido
    media = MediaIoBaseUpload(io.BytesIO(data), mimetype=mime)
    svc.files().create(body={"name": name, "parents": [DRIVE_FOLDER_ID]},
                       media_body=media, supportsAllDrives=True).execute()
    print(f"  Drive: subido {name}")


def archive_activities(api: Garmin, info: dict, d: date, items: list) -> None:
    if not DRIVE_FOLDER_ID or DRY_RUN or not items:
        return
    try:
        svc = drive_service(info)
    except Exception as e:  # p. ej. falta google-api-python-client
        print(f"  Drive: no se pudo conectar: {e}")
        return
    for it in items:
        act = it["act"]
        aid = act["activityId"]
        base = f"{d.isoformat()}_{it['desc']['kind'].lower()}_{aid}"
        try:
            blob = {"resumen": act, "vueltas": it["splits"]}
            drive_upload(svc, base + ".json",
                         json.dumps(blob, ensure_ascii=False, indent=1).encode(),
                         "application/json")
            fit_zip = api.download_activity(
                aid, dl_fmt=api.ActivityDownloadFormat.ORIGINAL)
            drive_upload(svc, base + "_fit.zip", fit_zip, "application/zip")
        except Exception as e:
            # Típico: "Service Accounts do not have storage quota" si la carpeta
            # está en Mi unidad y no en una unidad compartida. No rompe la hoja.
            print(f"  Drive: no se pudo archivar {base}: {e}")


# ------------------------------------------------------------------- Main
def main() -> None:
    api = garmin_client()
    info = json.loads(os.environ["GOOGLE_SA_JSON"])
    gc = gspread.service_account_from_dict(info)
    sh = gc.open_by_key(SHEET_ID)

    today = date.today()
    days = [today - timedelta(days=i) for i in range(DAYS_BACK)]
    metrics, cells, found = {}, {}, {}
    for d in days:
        items = day_activities(api, d)
        found[d] = items
        metrics[d] = day_metrics(api, d, [i["act"] for i in items])
        cells[d] = day_cells(items)
        print(d.isoformat(), metrics[d], "| actividades:", len(items))

    write_week_sheets(sh, metrics, cells)
    write_daily_sheet(sh, metrics)

    # Drive va al final: un fallo aquí no puede impedir que se actualice la hoja
    if not DRIVE_FOLDER_ID:
        print("Drive: DRIVE_FOLDER_ID vacío, no se archiva nada")
    for d, items in found.items():
        archive_activities(api, info, d, items)


if __name__ == "__main__":
    main()
