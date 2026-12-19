from __future__ import annotations

import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .models import MachineSnapshot


class InfluxDBError(RuntimeError):
    pass


STATE_CODES = {"IDLE": 0, "RUNNING": 1, "STOPPING": 2, "FAULTED": 3, "MAINTENANCE": 4}


def _escape_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'


class InfluxDBClient:
    def __init__(self) -> None:
        self.url = os.environ.get("INFLUXDB_URL", "http://localhost:8086").rstrip("/")
        self.org = os.environ.get("INFLUXDB_ORG", "markerworks")
        self.bucket = os.environ.get("INFLUXDB_BUCKET", "production")
        self.token = os.environ.get("INFLUXDB_TOKEN", "")
        self.timeout = float(os.environ.get("INFLUXDB_TIMEOUT", "2"))

    def check_health(self) -> tuple[bool, str | None]:
        if not self.token:
            return False, "INFLUXDB_TOKEN is not configured."

        url = f"{self.url}/api/v2/buckets?org={quote(self.org, safe='')}"
        request = Request(url, headers={"Authorization": f"Token {self.token}"})
        try:
            with urlopen(request, timeout=self.timeout) as response:
                if response.status != 200:
                    return False, f"InfluxDB returned HTTP {response.status}."
        except HTTPError as error:
            details = error.read().decode("utf-8", errors="replace").strip()
            return False, f"InfluxDB returned HTTP {error.code}: {details or error.reason}"
        except (URLError, TimeoutError, OSError) as error:
            return False, f"InfluxDB connection failed: {error}"
        return True, None

    def write_snapshot(self, snapshot: MachineSnapshot) -> None:
        fields = {
            "machine_state": _escape_string(str(snapshot["machine_state"])),
            "machine_state_code": f"{STATE_CODES[str(snapshot['machine_state'])]}i",
            "current_stage": _escape_string(str(snapshot["current_stage"] or "")),
            "temperature": f"{float(snapshot['temperature']):.2f}",
            "parts_produced": f"{int(snapshot['parts_produced'])}i",
            "good_markers": f"{int(snapshot['good_markers'])}i",
            "defective_products": f"{int(snapshot['rejects'])}i",
            "qc_result": _escape_string(snapshot["last_qc_result"]),
            "stored_markers": f"{int(snapshot['in_storage'])}i",
            "shipped_markers": f"{int(snapshot['shipped'])}i",
            "defect_reason": _escape_string(str(snapshot["last_defect_reason"] or "")),
            "cap_bin": f"{int(snapshot['component_bins']['cap'])}i",
            "tip_bin": f"{int(snapshot['component_bins']['tip'])}i",
            "plug_bin": f"{int(snapshot['component_bins']['plug'])}i",
            "body_bin": f"{int(snapshot['component_bins']['body'])}i",
            "wadding_bin": f"{int(snapshot['component_bins']['wadding'])}i",
        }
        line = "production_line,line=marker-line-01 " + ",".join(
            f"{key}={value}" for key, value in fields.items()
        ) + f" {time.time_ns()}"
        url = (
            f"{self.url}/api/v2/write?org={quote(self.org, safe='')}"
            f"&bucket={quote(self.bucket, safe='')}&precision=ns"
        )
        request = Request(
            url,
            data=line.encode("utf-8"),
            headers={
                "Authorization": f"Token {self.token}",
                "Content-Type": "text/plain; charset=utf-8",
            },
            method="POST",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                if response.status != 204:
                    raise InfluxDBError(f"InfluxDB write returned HTTP {response.status}.")
        except HTTPError as error:
            details = error.read().decode("utf-8", errors="replace").strip()
            raise InfluxDBError(
                f"InfluxDB write returned HTTP {error.code}: {details or error.reason}"
            ) from error
        except (URLError, TimeoutError, OSError) as error:
            raise InfluxDBError(f"InfluxDB write failed: {error}") from error
