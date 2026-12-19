import tempfile
import unittest
from pathlib import Path

from backend.cmms import CMMSService, CMMSStore, WorkOrderError
from backend.models import MachineSnapshot
from backend.production import MachineError, ProductionLine


class MemoryWriter:
    def __init__(self) -> None:
        self.snapshots: list[MachineSnapshot] = []

    def write_snapshot(self, snapshot: MachineSnapshot) -> None:
        self.snapshots.append(snapshot)


class CMMSTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        database_path = Path(self.temporary_directory.name) / "cmms.sqlite3"
        self.store = CMMSStore(database_path)
        self.line = ProductionLine(MemoryWriter())
        self.line.update_database_status(True, None)
        self.cmms = CMMSService(self.store, self.line)

    def test_work_order_lifecycle_safely_controls_maintenance_state(self) -> None:
        order = self.cmms.create_work_order(
            "Replace marker tip fixture",
            "Inspect and replace the worn assembly fixture.",
            "corrective",
            "high",
        )
        self.assertEqual(order["status"], "OPEN")

        started = self.cmms.start_work_order(order["id"])
        self.assertEqual(started["status"], "IN_PROGRESS")
        self.assertEqual(self.line.status()["machine_state"], "MAINTENANCE")
        with self.assertRaises(MachineError):
            self.line.start()
        with self.assertRaises(MachineError):
            self.line.reset()

        self.line.update_database_status(False, "test outage")
        self.assertEqual(self.line.status()["machine_state"], "MAINTENANCE")
        self.line.update_database_status(True, None)
        with self.assertRaises(MachineError):
            self.line.reset()

        with self.assertRaises(WorkOrderError):
            self.cmms.start_work_order(order["id"])

        completed = self.cmms.complete_work_order(order["id"])
        self.assertEqual(completed["status"], "COMPLETED")
        self.assertEqual(self.line.status()["machine_state"], "IDLE")
        persisted = CMMSStore(Path(self.temporary_directory.name) / "cmms.sqlite3").get(order["id"])
        self.assertEqual(persisted["status"], "COMPLETED")

    def test_in_progress_order_restores_maintenance_after_restart(self) -> None:
        order = self.cmms.create_work_order("Inspect ink pump", "", "PREVENTIVE", "MEDIUM")
        self.cmms.start_work_order(order["id"])

        restarted_line = ProductionLine(MemoryWriter())
        restarted_line.update_database_status(False, "InfluxDB initializing")
        restarted_line.update_database_status(True, None)
        restarted_cmms = CMMSService(self.store, restarted_line)
        restarted_cmms.restore_active_work_order()

        self.assertEqual(restarted_line.status()["machine_state"], "MAINTENANCE")

    def test_in_progress_work_order_prevents_a_second_maintenance_job(self) -> None:
        first = self.cmms.create_work_order("First job", "", "PREVENTIVE", "MEDIUM")
        second = self.cmms.create_work_order("Second job", "", "CORRECTIVE", "LOW")
        self.cmms.start_work_order(first["id"])

        with self.assertRaises(WorkOrderError):
            self.cmms.start_work_order(second["id"])
        self.assertEqual(self.store.get(second["id"])["status"], "OPEN")


if __name__ == "__main__":
    unittest.main()
