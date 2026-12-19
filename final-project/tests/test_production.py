import time
import unittest

from backend.models import MachineSnapshot
from backend.production import ProductionLine


class MemoryWriter:
    def __init__(self) -> None:
        self.snapshots: list[MachineSnapshot] = []

    def write_snapshot(self, snapshot: MachineSnapshot) -> None:
        self.snapshots.append(snapshot)


class ProductionLineTests(unittest.TestCase):
    def make_line(self) -> tuple[ProductionLine, MemoryWriter]:
        writer = MemoryWriter()
        line = ProductionLine(writer, stage_delay=0.005, cycle_interval=5)
        line.update_database_status(True, None)
        return line, writer

    def test_thirteenth_marker_is_rejected_with_reason(self) -> None:
        line, _ = self.make_line()
        with line._lock:
            line.machine_state = "RUNNING"

        for _ in range(13):
            self.assertTrue(line._run_one_marker())

        status = line.status()
        self.assertEqual(status["rejects"], 1)
        self.assertEqual(status["good_markers"], 12)
        self.assertEqual(status["in_storage"], 12)
        self.assertEqual(status["last_defect_reason"], "Ink flow below specification")
        self.assertEqual(status["last_qc_result"], "REJECT")
        self.assertEqual(status["rejections"][-1]["marker_id"], "MK-0013")

    def test_start_stop_and_shipment_update_backend_state(self) -> None:
        line, writer = self.make_line()
        line.start()
        deadline = time.monotonic() + 3
        while line.status()["in_storage"] == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreater(line.status()["in_storage"], 0)

        line.stop()
        deadline = time.monotonic() + 3
        while line.status()["machine_state"] != "IDLE" and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(line.status()["machine_state"], "IDLE")
        self.assertEqual(line.ship(), "Shipped 1 marker from the storage bin.")
        self.assertEqual(line.status()["shipped"], 1)
        self.assertEqual(line.status()["in_storage"], 0)
        self.assertTrue(any(snapshot["machine_state"] == "RUNNING" for snapshot in writer.snapshots))


    def test_full_storage_bin_ships_automatically_and_production_continues(self) -> None:
        line, writer = self.make_line()
        with line._lock:
            line.machine_state = "RUNNING"
            line.in_storage = 99

        self.assertTrue(line._run_one_marker())

        status = line.status()
        self.assertEqual(status["shipped"], 100)
        self.assertEqual(status["in_storage"], 0)
        self.assertEqual(status["machine_state"], "RUNNING")
        self.assertEqual(status["current_stage"], "SHIPMENT")
        self.assertIn("Automatically shipped 100 markers", status["message"])
        self.assertEqual(status["completed_stages"][-2:], ["STORAGE", "SHIPMENT"])
        self.assertEqual(writer.snapshots[-1]["shipped"], 100)


if __name__ == "__main__":
    unittest.main()
