"""
Setup station page and API: one column per port, plus the job board with
running and finished jobs (setup runs and fleet updates).
"""
from flask import Blueprint, render_template, request

from services import station as st
from utils import station_credentials as creds
from utils.response import error, ok

bp = Blueprint("station", __name__)
_station = None


def station():
    global _station
    if _station is None:
        _station = st.Station()
    return _station


@bp.route("/station")
def station_page():
    return render_template("station.html")


@bp.route("/api/station/overview", methods=["GET"])
def station_overview():
    return ok({"ports": station().overview(), "jobs": [j.as_dict() for j in station().board.all()]})


@bp.route("/api/station/run", methods=["POST"])
def station_run():
    data = request.json or {}
    try:
        job = station().start_setup(data.get("port"), str(data.get("mode") or "dry"), data.get("options") or {})
    except (st.StationError, TypeError, ValueError) as exc:
        return error(str(exc), 400)
    return ok(job.as_dict())


@bp.route("/api/station/job/<int:job_id>", methods=["GET"])
def station_job(job_id):
    job = station().board.get(job_id)
    if not job:
        return error("Vorgang nicht gefunden.", 404)
    return ok(job.as_dict(with_log=True))


@bp.route("/api/station/credentials", methods=["GET"])
def station_credentials_status():
    return ok(creds.status())


@bp.route("/api/station/credentials", methods=["POST"])
def station_credentials_save():
    data = request.json or {}
    try:
        creds.save(data.get("webservice_user"), data.get("webservice_password"))
    except (ValueError, OSError) as exc:
        return error(str(exc), 400)
    return ok(creds.status())


@bp.route("/api/station/clients", methods=["GET"])
def station_client_search():
    from services.setup.factory import build_webservice
    from services.setup.model import SetupError
    q = (request.args.get("q") or "").strip()
    if len(q) < 3:
        return error("mindestens 3 Zeichen", 400)
    ws = build_webservice()
    if not hasattr(ws, "search_clients"):
        return error("Kundensuche nur fuer webservice(ws1)", 400)
    try:
        return ok(ws.search_clients(q))
    except SetupError as exc:
        return error(str(exc), 502)


@bp.route("/api/station/credentials/test", methods=["POST"])
def station_credentials_test():
    from services.setup.factory import build_webservice
    ws = build_webservice()
    if not hasattr(ws, "check_login"):
        return ok({"ok": None, "detail": "Pruefung nur fuer webservice(ws1)"})
    good, detail = ws.check_login()
    return ok({"ok": good, "detail": detail})


@bp.route("/api/station/credentials", methods=["DELETE"])
def station_credentials_clear():
    creds.clear()
    return ok(creds.status())


SWITCHES = {"milesight_enabled": "Milesight-Plattform beim Einrichten beschreiben"}


@bp.route("/api/station/switches", methods=["GET"])
def station_switches():
    return ok({k: dict(zip(("value", "source"), creds.switch(k)), label=v) for k, v in SWITCHES.items()})


@bp.route("/api/station/switches", methods=["POST"])
def station_switches_set():
    data = request.json or {}
    for k, v in data.items():
        if k not in SWITCHES or not isinstance(v, bool):
            return error(f"Schalter {k!r} unbekannt oder kein true/false", 400)
        creds.set_switch(k, v)
    return station_switches()
