from __future__ import annotations

import json
import os
import threading
from collections.abc import Mapping
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from .cmms import CMMSService, CMMSStore, CMMSStoreError, WorkOrderError
from .influxdb_client import InfluxDBClient
from .production import MachineError, ProductionLine


ROOT = Path(__file__).resolve().parent.parent
INDEX_FILE = ROOT / "index.html"


class ProductionHandler(BaseHTTPRequestHandler):
    server_version = "MarkerLine/1.0"

    @property
    def line(self) -> ProductionLine:
        if not isinstance(self.server, ProductionHTTPServer):
            raise RuntimeError("Production HTTP server was not configured.")
        return self.server.production_line

    @property
    def cmms(self) -> CMMSService:
        if not isinstance(self.server, ProductionHTTPServer):
            raise RuntimeError("Production HTTP server was not configured.")
        return self.server.cmms_service

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            self._serve_index()
        elif path == "/api/status":
            self._send_json(HTTPStatus.OK, self.line.status())
        elif path == "/api/cmms":
            try:
                self._send_json(HTTPStatus.OK, self.cmms.status())
            except CMMSStoreError as error:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(error)})
        elif path == "/api/health":
            status = self.line.status()
            code = HTTPStatus.OK if status["db_connected"] else HTTPStatus.SERVICE_UNAVAILABLE
            self._send_json(code, {"api": "ok", "database": status["db_connected"], "error": status["db_error"]})
        else:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/work-orders":
            self._create_work_order()
            return
        work_order_action = self._work_order_action(path)
        if work_order_action is not None:
            order_id, action = work_order_action
            self._update_work_order(order_id, action)
            return

        actions = {
            "/api/start": self.line.start,
            "/api/stop": self.line.stop,
            "/api/reset": self.line.reset,
            "/api/ship": self.line.ship,
        }
        action = actions.get(path)
        if action is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Not found."})
            return
        try:
            message = action()
        except MachineError as error:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(error)})
            return
        self._send_json(HTTPStatus.OK, {"message": message})

    def _create_work_order(self) -> None:
        payload = self._read_json_body()
        if payload is None:
            return
        try:
            order = self.cmms.create_work_order(
                self._string_field(payload, "title"),
                self._string_field(payload, "description"),
                self._string_field(payload, "work_type"),
                self._string_field(payload, "priority"),
            )
        except WorkOrderError as error:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(error)})
            return
        except CMMSStoreError as error:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(error)})
            return
        self._send_json(HTTPStatus.CREATED, {"work_order": order})

    def _update_work_order(self, order_id: int, action: str) -> None:
        try:
            if action == "start":
                order = self.cmms.start_work_order(order_id)
            else:
                order = self.cmms.complete_work_order(order_id)
        except (WorkOrderError, MachineError) as error:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(error)})
            return
        except CMMSStoreError as error:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(error)})
            return
        self._send_json(HTTPStatus.OK, {"work_order": order})

    @staticmethod
    def _work_order_action(path: str) -> tuple[int, str] | None:
        parts = path.strip("/").split("/")
        if len(parts) != 4 or parts[:2] != ["api", "work-orders"] or parts[3] not in ("start", "complete"):
            return None
        try:
            order_id = int(parts[2])
        except ValueError:
            return None
        if order_id <= 0:
            return None
        return order_id, parts[3]

    def _read_json_body(self) -> dict[str, object] | None:
        try:
            content_length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid Content-Length header."})
            return None
        if content_length <= 0 or content_length > 16_384:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Request body must be between 1 and 16,384 bytes."})
            return None
        try:
            payload = json.loads(self.rfile.read(content_length))
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Request body must contain valid JSON."})
            return None
        if not isinstance(payload, dict):
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Request body must be a JSON object."})
            return None
        return payload

    @staticmethod
    def _string_field(payload: Mapping[str, object], key: str) -> str:
        value = payload.get(key, "")
        return value if isinstance(value, str) else ""

    def _serve_index(self) -> None:
        try:
            content = INDEX_FILE.read_bytes()
        except OSError as error:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": f"Could not read HMI: {error}"})
            return
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def _send_json(self, status: HTTPStatus, payload: Mapping[str, object]) -> None:
        content = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    def log_message(self, format_string: str, *args: object) -> None:
        print(f"{self.address_string()} - {format_string % args}")


def _monitor_database(
    line: ProductionLine,
    database: InfluxDBClient,
    cmms: CMMSService,
    stop_event: threading.Event,
) -> None:
    interval = float(os.environ.get("INFLUXDB_HEALTH_INTERVAL", "3"))
    while not stop_event.is_set():
        connected, error = database.check_health()
        line.update_database_status(connected, error)
        if connected:
            try:
                cmms.restore_active_work_order()
            except (CMMSStoreError, MachineError) as failure:
                print(f"CMMS maintenance recovery failed: {failure}")
        stop_event.wait(interval)


class ProductionHTTPServer(ThreadingHTTPServer):
    production_line: ProductionLine
    cmms_service: CMMSService


def main() -> None:
    database = InfluxDBClient()
    line = ProductionLine(
        database=database,
        stage_delay=float(os.environ.get("STAGE_DELAY_SECONDS", "0.35")),
        cycle_interval=float(os.environ.get("CYCLE_INTERVAL_SECONDS", "2.5")),
    )
    cmms_path = os.environ.get("CMMS_DATABASE_PATH", str(ROOT / "data" / "cmms.sqlite3"))
    cmms = CMMSService(CMMSStore(cmms_path), line)
    monitor_stop = threading.Event()
    monitor = threading.Thread(
        target=_monitor_database,
        args=(line, database, cmms, monitor_stop),
        name="influxdb-health-monitor",
        daemon=True,
    )
    monitor.start()

    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8000"))
    server = ProductionHTTPServer((host, port), ProductionHandler)
    server.production_line = line
    server.cmms_service = cmms
    print(f"Ink marker HMI listening on http://localhost:{port}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Shutting down the ink marker production line.")
    finally:
        monitor_stop.set()
        server.server_close()
        monitor.join(timeout=2)


if __name__ == "__main__":
    main()
