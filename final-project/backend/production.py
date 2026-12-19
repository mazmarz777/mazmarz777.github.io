from __future__ import annotations

import random
import threading
import time
from datetime import datetime
from typing import Protocol

from .influxdb_client import InfluxDBError
from .models import ComponentBins, MachineSnapshot, RejectionRecord


COMPONENTS = ("cap", "tip", "plug", "body", "wadding")
STAGES = ("MAKE", "PART_QC", "PART_BIN", "ASSEMBLY", "FINAL_QC", "PACKAGING", "STORAGE")
BIN_CAPACITY = 100
INITIAL_COMPONENT_STOCK = 20


class SnapshotWriter(Protocol):
    def write_snapshot(self, snapshot: MachineSnapshot) -> None: ...


class MachineError(RuntimeError):
    pass


def defect_reason_for(marker_number: int) -> str | None:
    if marker_number > 0 and marker_number % 13 == 0:
        return "Ink flow below specification"
    return None


class ProductionLine:
    def __init__(
        self,
        database: SnapshotWriter,
        stage_delay: float = 0.35,
        cycle_interval: float = 2.5,
    ) -> None:
        self._database = database
        self._stage_delay = stage_delay
        self._cycle_interval = cycle_interval
        self._lock = threading.RLock()
        self._stop_after_cycle = threading.Event()
        self._worker: threading.Thread | None = None
        self._random = random.Random()

        self.machine_state = "IDLE"
        self.current_stage: str | None = None
        self.completed_stages: list[str] = []
        self.message = "Line is ready. Start the line to assemble markers from available components."
        self.fault_message: str | None = None
        self.db_connected = False
        self.db_error: str | None = "Waiting for InfluxDB connection."
        self.temperature = 22.0
        self.marker_number = 0
        self.parts_produced = 0
        self.good_markers = 0
        self.rejects = 0
        self.in_storage = 0
        self.shipped = 0
        self.component_bins = {name: INITIAL_COMPONENT_STOCK for name in COMPONENTS}
        self.last_marker_id = "—"
        self.last_qc_result = "NOT INSPECTED"
        self.last_defect_reason = ""
        self.rejections: list[RejectionRecord] = []

    def status(self) -> MachineSnapshot:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> MachineSnapshot:
        component_bins: ComponentBins = {
            "cap": self.component_bins["cap"],
            "tip": self.component_bins["tip"],
            "plug": self.component_bins["plug"],
            "body": self.component_bins["body"],
            "wadding": self.component_bins["wadding"],
        }
        rejections = self.rejections[-50:].copy()
        return {
            "machine_state": self.machine_state,
            "current_stage": self.current_stage or "",
            "completed_stages": list(self.completed_stages),
            "message": self.message,
            "fault_message": self.fault_message,
            "db_connected": self.db_connected,
            "db_error": self.db_error,
            "temperature": self.temperature,
            "marker_number": self.marker_number,
            "last_marker_id": self.last_marker_id,
            "last_qc_result": self.last_qc_result,
            "last_defect_reason": self.last_defect_reason,
            "parts_produced": self.parts_produced,
            "good_markers": self.good_markers,
            "rejects": self.rejects,
            "in_storage": self.in_storage,
            "shipped": self.shipped,
            "component_bins": component_bins,
            "rejections": rejections,
        }

    def update_database_status(self, connected: bool, error: str | None) -> None:
        with self._lock:
            changed = self.db_connected != connected or self.db_error != error
            self.db_connected = connected
            self.db_error = error
            if not connected:
                message = f"InfluxDB is unavailable: {error or 'unknown error'}"
                if self.machine_state == "MAINTENANCE":
                    self.fault_message = message
                    self.message = message
                else:
                    self._set_fault_locked(message)
                self._stop_after_cycle.set()
            elif self.machine_state == "MAINTENANCE" and self.fault_message and self.fault_message.startswith(
                "InfluxDB"
            ):
                self.fault_message = None
                self.message = "Maintenance is active. Complete the work order before restarting production."
            elif self.machine_state == "FAULTED" and self.fault_message and self.fault_message.startswith(
                "InfluxDB"
            ):
                self.fault_message = "InfluxDB connection restored. Press Reset to clear the machine fault."
                self.message = self.fault_message
            should_persist = connected and changed
        if should_persist:
            self._persist()

    def start(self) -> str:
        with self._lock:
            if not self.db_connected:
                raise MachineError(self.db_error or "InfluxDB is not connected.")
            if self.machine_state != "IDLE":
                if self.machine_state == "MAINTENANCE":
                    raise MachineError("Complete the active maintenance work order before starting production.")
                raise MachineError(f"Cannot start while machine state is {self.machine_state}.")
            if self._worker is not None and self._worker.is_alive():
                raise MachineError("The previous production cycle is still shutting down. Try again shortly.")
            else:
                self._stop_after_cycle.clear()
                self.current_stage = None
                self.completed_stages = []
                self.last_defect_reason = ""
                self.machine_state = "RUNNING"
                self.message = "Production started."

        if not self._persist():
            raise MachineError(self.fault_message or "Could not save machine state to InfluxDB.")

        worker = threading.Thread(target=self._run, name="marker-production-line", daemon=True)
        with self._lock:
            self._worker = worker
        worker.start()
        return "Production line started."

    def stop(self) -> str:
        with self._lock:
            if self.machine_state != "RUNNING":
                if self.machine_state == "STOPPING":
                    raise MachineError("The line is already stopping.")
                raise MachineError(f"Cannot stop while machine state is {self.machine_state}.")
            self.machine_state = "STOPPING"
            self.message = "Stop requested. The current marker will finish before the line stops."
            self._stop_after_cycle.set()
        if not self._persist():
            raise MachineError(self.fault_message or "Could not save machine state to InfluxDB.")
        return "Stop requested. The current marker will finish first."

    def reset(self) -> str:
        with self._lock:
            if not self.db_connected:
                raise MachineError(self.db_error or "InfluxDB must be connected before resetting.")
            if self.machine_state in ("RUNNING", "STOPPING"):
                raise MachineError("Stop the production line before resetting it.")
            if self.machine_state == "MAINTENANCE":
                raise MachineError("Complete the active maintenance work order before resetting the line.")
            if self._worker is not None and self._worker.is_alive():
                raise MachineError("The previous production cycle is still shutting down. Try again shortly.")
            self._stop_after_cycle.clear()
            self.machine_state = "IDLE"
            self.current_stage = None
            self.completed_stages = []
            self.message = "Line reset. Ready to start production."
            self.fault_message = None
            self.db_error = None
            self.temperature = 22.0
            self.marker_number = 0
            self.parts_produced = 0
            self.good_markers = 0
            self.rejects = 0
            self.in_storage = 0
            self.shipped = 0
            self.component_bins = {name: INITIAL_COMPONENT_STOCK for name in COMPONENTS}
            self.last_marker_id = "—"
            self.last_qc_result = "NOT INSPECTED"
            self.last_defect_reason = ""
            self.rejections.clear()
        if not self._persist():
            raise MachineError(self.fault_message or "Could not save reset state to InfluxDB.")
        return "Production line reset."

    def ship(self) -> str:
        with self._lock:
            if self.machine_state in ("RUNNING", "STOPPING"):
                raise MachineError("Stop the line before shipping markers from the storage bin.")
            if self.machine_state == "MAINTENANCE":
                raise MachineError("Complete maintenance before shipping markers.")
            if not self.db_connected:
                raise MachineError(self.db_error or "InfluxDB must be connected before shipping.")
            if self.in_storage == 0:
                raise MachineError("The storage bin is empty.")
            quantity = self.in_storage
            self.in_storage = 0
            self.shipped += quantity
            self.current_stage = "SHIPMENT"
            self.completed_stages = ["MAKE", "PART_QC", "PART_BIN", "ASSEMBLY", "FINAL_QC", "PACKAGING", "STORAGE"]
            self.message = f"Shipped {quantity} marker{'s' if quantity != 1 else ''} from the storage bin."
        if not self._persist():
            raise MachineError(self.fault_message or "Could not save shipment to InfluxDB.")
        return self.message

    def enter_maintenance(self, reason: str, restore: bool = False) -> str:
        with self._lock:
            if not self.db_connected:
                raise MachineError(self.db_error or "InfluxDB must be connected before maintenance.")
            recoverable_fault = (
                restore
                and self.machine_state == "FAULTED"
                and self.fault_message is not None
                and self.fault_message.startswith("InfluxDB")
            )
            if self.machine_state != "IDLE" and not recoverable_fault:
                raise MachineError(f"Stop or reset the line before starting maintenance ({self.machine_state}).")
            self.machine_state = "MAINTENANCE"
            self.current_stage = "MAINTENANCE"
            self.completed_stages = []
            self.fault_message = None
            self.message = f"Maintenance active: {reason}"
        if not self._persist():
            raise MachineError(self.fault_message or "Could not save maintenance state to InfluxDB.")
        return "Machine placed in maintenance mode."

    def exit_maintenance(self) -> str:
        with self._lock:
            if not self.db_connected:
                raise MachineError(self.db_error or "InfluxDB must be connected before completing maintenance.")
            if self.machine_state != "MAINTENANCE":
                raise MachineError("The machine is not in maintenance mode.")
            self.machine_state = "IDLE"
            self.current_stage = None
            self.completed_stages = []
            self.message = "Maintenance completed. Ready to start production."
        if not self._persist():
            raise MachineError(self.fault_message or "Could not save maintenance state to InfluxDB.")
        return "Machine returned to idle."

    def _set_fault_locked(self, message: str) -> None:
        self.machine_state = "FAULTED"
        self.fault_message = message
        self.message = message

    def _persist(self) -> bool:
        with self._lock:
            snapshot = self._snapshot_locked()
            if not self.db_connected:
                return False
        try:
            self._database.write_snapshot(snapshot)
        except InfluxDBError as error:
            with self._lock:
                self.db_connected = False
                self.db_error = str(error)
                self._set_fault_locked(f"InfluxDB write failed: {error}")
                self._stop_after_cycle.set()
            return False
        return True

    def _run(self) -> None:
        try:
            while not self._stop_after_cycle.is_set():
                if not self._run_one_marker():
                    return
                with self._lock:
                    if self.machine_state == "FAULTED":
                        return
                    if self._stop_after_cycle.is_set():
                        self.machine_state = "IDLE"
                        self.current_stage = None
                        self.completed_stages = []
                        self.message = "Line stopped after completing the current marker."
                        should_stop = True
                    else:
                        if self.current_stage != "SHIPMENT":
                            self.current_stage = None
                            self.completed_stages = []
                            self.message = "Production running. Waiting for the next marker cycle."
                        should_stop = False
                if not self._persist():
                    return
                if should_stop:
                    return
                if self._stop_after_cycle.wait(self._cycle_interval):
                    with self._lock:
                        if self.machine_state == "STOPPING":
                            self.machine_state = "IDLE"
                            self.current_stage = None
                            self.completed_stages = []
                            self.message = "Line stopped after completing the current marker."
                    self._persist()
                    return
        finally:
            with self._lock:
                if self._worker is threading.current_thread():
                    self._worker = None

    def _run_one_marker(self) -> bool:
        with self._lock:
            if self.machine_state not in ("RUNNING", "STOPPING"):
                return False
            self.marker_number += 1
            marker_id = f"MK-{self.marker_number:04d}"
            self.last_marker_id = marker_id
            self.last_qc_result = "PENDING"
            self.last_defect_reason = ""
            self.completed_stages = []

        for stage in STAGES:
            with self._lock:
                if self.machine_state == "FAULTED":
                    return False
                self.current_stage = stage
                self.temperature = round(self._random.uniform(22.0, 27.5), 1)
                self.message = self._stage_message(stage, marker_id)
                if stage == "ASSEMBLY" and any(self.component_bins[name] <= 0 for name in COMPONENTS):
                    missing = [name for name in COMPONENTS if self.component_bins[name] <= 0]
                    self._set_fault_locked("Component bins empty: " + ", ".join(missing) + ".")
                    self._stop_after_cycle.set()
                    return False
            if not self._persist():
                return False
            if self._stage_delay:
                time.sleep(self._stage_delay)

            with self._lock:
                if self.machine_state == "FAULTED":
                    return False
                if stage == "MAKE":
                    self.parts_produced += len(COMPONENTS)
                elif stage == "PART_BIN":
                    for name in COMPONENTS:
                        self.component_bins[name] += 1
                elif stage == "ASSEMBLY":
                    for name in COMPONENTS:
                        self.component_bins[name] -= 1
                elif stage == "FINAL_QC":
                    reason = defect_reason_for(self.marker_number)
                    if reason:
                        self.rejects += 1
                        self.last_qc_result = "REJECT"
                        self.last_defect_reason = reason
                        self.current_stage = "REJECTED"
                        self.message = f"{marker_id} rejected at final quality check: {reason}."
                        rejection: RejectionRecord = {
                            "marker_id": marker_id,
                            "time": datetime.now().astimezone().strftime("%H:%M:%S"),
                            "station": "Final quality check",
                            "reason": reason,
                        }
                        self.rejections.append(rejection)
                    else:
                        self.good_markers += 1
                        self.last_qc_result = "PASS"
                        self.last_defect_reason = ""
                        self.message = f"{marker_id} passed final quality check."
                elif stage == "STORAGE":
                    self.in_storage += 1
                    if self.in_storage == BIN_CAPACITY:
                        quantity = self.in_storage
                        self.in_storage = 0
                        self.shipped += quantity
                        self.current_stage = "SHIPMENT"
                        self.message = f"Storage reached capacity. Automatically shipped {quantity} markers."
                self.completed_stages.append(stage)
                if stage == "STORAGE" and self.current_stage == "SHIPMENT":
                    self.completed_stages.append("SHIPMENT")
            if not self._persist():
                return False
            if stage == "FINAL_QC" and self.last_defect_reason:
                return True
            if self.machine_state == "FAULTED":
                return False
        return True

    @staticmethod
    def _stage_message(stage: str, marker_id: str) -> str:
        messages = {
            "MAKE": f"Making cap, tip, plug, body, and wadding for {marker_id}.",
            "PART_QC": "Quality checking the five marker components.",
            "PART_BIN": "Moving approved marker components into their parts bins.",
            "ASSEMBLY": f"Assembling {marker_id}.",
            "FINAL_QC": f"Checking {marker_id} against final quality standards.",
            "PACKAGING": f"Packaging {marker_id}.",
            "STORAGE": f"Moving {marker_id} into the finished-goods storage bin.",
        }
        return messages[stage]
