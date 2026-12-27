import csv
import io
import json
import os
import urllib.request
import zipfile
from collections import Counter, defaultdict
from datetime import datetime, timezone

NAP_API_KEY = os.environ["NAP_API_KEY"].strip()
NAP_FICHERO_ID = os.environ.get("NAP_FICHERO_ID", "1177").strip()
NAP_URL = f"https://nap.transportes.gob.es/api/Fichero/download/{NAP_FICHERO_ID}"

OUT_GTFS = "latest_tuc_gtfs.zip"
OUT_SHAPES = "latest_route_shapes.json"
OUT_META = "sync_meta.json"


def map_route(raw_id: str, short_name: str):
    sn = short_name.strip().upper()
    if raw_id == "13" or sn == "L13":
        return "R_A", "A"
    if sn.startswith("L") and sn[1:].isdigit():
        num = str(int(sn[1:]))
        return f"R_L{num}", f"L{num}"
    if sn.startswith("N") and sn[1:].isdigit():
        num = str(int(sn[1:]))
        return f"R_N{num}", f"N{num}"
    return f"R_{sn}", sn


def pick_canonical_services(cal_dates_rows):
    """Picks 4 canonical future/current dates (Mon-Thu, Fri, Sat, Sun) preferring normal non-holiday weekdays."""
    by_dow = defaultdict(list)
    for row in cal_dates_rows:
        if row.get("exception_type", "1").strip() != "1":
            continue
        d_str = row["date"].strip()
        sid = row["service_id"].strip()
        try:
            dt = datetime.strptime(d_str, "%Y%m%d").date()
        except ValueError:
            continue
        by_dow[dt.weekday()].append((dt, sid))

    for k in by_dow:
        by_dow[k].sort()

    def pick_mid(dows):
        cands = []
        for dow in dows:
            cands.extend(by_dow.get(dow, []))
        cands.sort()
        if not cands:
            return None
        # Pick from the second half of the feed window to avoid holiday anomalies
        return cands[len(cands) // 2][1]

    mapping = {}
    lab = pick_mid([0, 1, 2, 3])
    fri = pick_mid([4])
    sat = pick_mid([5])
    sun = pick_mid([6])
    if lab:
        mapping[lab] = "LABORABLE"
    if fri and fri not in mapping:
        mapping[fri] = "VIERNES"
    if sat and sat not in mapping:
        mapping[sat] = "SABADO"
    if sun and sun not in mapping:
        mapping[sun] = "FESTIVO"
    return mapping


def main():
    print(f"Downloading official Infotuc NAP GTFS (ficheroId={NAP_FICHERO_ID})...")
    req = urllib.request.Request(
        NAP_URL,
        headers={
            "ApiKey": NAP_API_KEY,
            "Accept": "application/octet-stream",
            "User-Agent": "VillavesaAlert-GitHubActions/1.0",
        },
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        raw_bytes = resp.read()
    print(f"Downloaded {len(raw_bytes) / (1024 * 1024):.2f} MB")

    with zipfile.ZipFile(io.BytesIO(raw_bytes), "r") as z:
        with io.TextIOWrapper(z.open("calendar_dates.txt"), encoding="utf-8-sig") as f:
            cal_rows = list(csv.DictReader(f))
        service_map = pick_canonical_services(cal_rows)
        print(f"Selected canonical services: {service_map}")
        if not service_map:
            raise RuntimeError("No valid service_ids found in calendar_dates.txt")

        raw_routes = {}
        with io.TextIOWrapper(z.open("routes.txt"), encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                raw_routes[row["route_id"].strip()] = row

        kept_trips = set()
        kept_trip_rows = []
        used_raw_routes = set()
        shape_votes = defaultdict(Counter)

        with io.TextIOWrapper(z.open("trips.txt"), encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                sid = row["service_id"].strip()
                if sid not in service_map:
                    continue
                raw_rid = row["route_id"].strip()
                if raw_rid not in raw_routes:
                    continue
                new_rid, _ = map_route(raw_rid, raw_routes[raw_rid]["route_short_name"])
                used_raw_routes.add(raw_rid)
                tid = row["trip_id"].strip()
                did = row.get("direction_id", "0").strip() or "0"
                shid = row.get("shape_id", "").strip()
                if shid:
                    shape_votes[(new_rid, did)][shid] += 1
                kept_trips.add(tid)
                kept_trip_rows.append(
                    (new_rid, service_map[sid], tid, row.get("trip_headsign", "").strip(), did)
                )

        used_stops = set()
        st_out = io.StringIO()
        st_writer = csv.writer(st_out, lineterminator="\n")
        st_writer.writerow(["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"])
        st_count = 0
        with io.TextIOWrapper(z.open("stop_times.txt"), encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                tid = row["trip_id"].strip()
                if tid not in kept_trips:
                    continue
                stop_id = row["stop_id"].strip()
                used_stops.add(stop_id)
                st_writer.writerow(
                    [tid, row["arrival_time"].strip(), row["departure_time"].strip(), stop_id, row["stop_sequence"].strip()]
                )
                st_count += 1

        stops_out = io.StringIO()
        stops_writer = csv.writer(stops_out, lineterminator="\n")
        stops_writer.writerow(["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"])
        stop_count = 0
        with io.TextIOWrapper(z.open("stops.txt"), encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                sid = row["stop_id"].strip()
                if sid not in used_stops:
                    continue
                stops_writer.writerow(
                    [sid, sid, row["stop_name"].strip(), f"{float(row['stop_lat']):.6f}", f"{float(row['stop_lon']):.6f}"]
                )
                stop_count += 1

        routes_out = io.StringIO()
        routes_writer = csv.writer(routes_out, lineterminator="\n")
        routes_writer.writerow(["route_id", "route_short_name", "route_long_name", "route_color", "route_text_color"])
        route_count = 0
        for raw_rid in sorted(used_raw_routes, key=lambda x: int(x) if x.isdigit() else 999):
            row = raw_routes[raw_rid]
            new_rid, new_short = map_route(raw_rid, row["route_short_name"])
            long_name = row["route_long_name"].strip()
            if new_short == "A":
                long_name = "A Pamplona - Aeropuerto"
            elif not long_name.upper().startswith(new_short):
                long_name = f"{new_short} {long_name}"
            color = row.get("route_color", "").strip().lstrip("#") or ("1E3A5F" if new_short.startswith("N") else "0E8A4E")
            text_color = row.get("route_text_color", "").strip().lstrip("#") or "FFFFFF"
            routes_writer.writerow([new_rid, new_short, long_name, color, text_color])
            route_count += 1

        trips_out = io.StringIO()
        trips_writer = csv.writer(trips_out, lineterminator="\n")
        trips_writer.writerow(["route_id", "service_id", "trip_id", "trip_headsign", "direction_id"])
        trips_writer.writerows(kept_trip_rows)

        cal_out = io.StringIO()
        cal_writer = csv.writer(cal_out, lineterminator="\n")
        cal_writer.writerow(["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "start_date", "end_date"])
        cal_writer.writerow(["LABORABLE", 1, 1, 1, 1, 0, 0, 0, "20260101", "20301231"])
        cal_writer.writerow(["VIERNES", 0, 0, 0, 0, 1, 0, 0, "20260101", "20301231"])
        cal_writer.writerow(["SABADO", 0, 0, 0, 0, 0, 1, 0, "20260101", "20301231"])
        cal_writer.writerow(["FESTIVO", 0, 0, 0, 0, 0, 0, 1, "20260101", "20301231"])

        chosen_shapes = {}
        needed_shapes = set()
        for (new_rid, did), cnt in shape_votes.items():
            best_shid = cnt.most_common(1)[0][0]
            chosen_shapes[f"{new_rid}_{did}"] = best_shid
            needed_shapes.add(best_shid)

        shape_pts = defaultdict(list)
        with io.TextIOWrapper(z.open("shapes.txt"), encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                shid = row["shape_id"].strip()
                if shid not in needed_shapes:
                    continue
                shape_pts[shid].append(
                    (int(row["shape_pt_sequence"]), round(float(row["shape_pt_lat"]), 5), round(float(row["shape_pt_lon"]), 5))
                )

        shapes_json = {}
        for key, shid in sorted(chosen_shapes.items()):
            pts = sorted(shape_pts[shid], key=lambda x: x[0])
            clean = []
            for _, la, lo in pts:
                if not clean or clean[-1][0] != la or clean[-1][1] != lo:
                    clean.append([la, lo])
            if len(clean) >= 2:
                shapes_json[key] = clean

    with zipfile.ZipFile(OUT_GTFS, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as outz:
        outz.writestr("routes.txt", routes_out.getvalue().encode("utf-8"))
        outz.writestr("stops.txt", stops_out.getvalue().encode("utf-8"))
        outz.writestr("calendar.txt", cal_out.getvalue().encode("utf-8"))
        outz.writestr("trips.txt", trips_out.getvalue().encode("utf-8"))
        outz.writestr("stop_times.txt", st_out.getvalue().encode("utf-8"))

    with open(OUT_SHAPES, "w", encoding="utf-8") as sf:
        json.dump(shapes_json, sf, separators=(",", ":"))

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    version_tag = datetime.now(timezone.utc).strftime("%Y%m%d")
    meta = {
        "version": int(version_tag),
        "updatedAtUtc": now_iso,
        "source": "NAP Ministerio de Transportes · Infotuc (ficheroId=1177)",
        "routes": route_count,
        "stops": stop_count,
        "trips": len(kept_trip_rows),
        "stopTimes": st_count,
        "shapes": len(shapes_json),
        "gtfsUrl": "https://raw.githubusercontent.com/mikelromeromoncayo1-svg/villavesa-alert-releases/main/latest_tuc_gtfs.zip",
        "shapesUrl": "https://raw.githubusercontent.com/mikelromeromoncayo1-svg/villavesa-alert-releases/main/latest_route_shapes.json",
    }
    with open(OUT_META, "w", encoding="utf-8") as mf:
        json.dump(meta, mf, indent=2)

    print(f"Sync complete: {meta}")


if __name__ == "__main__":
    main()
