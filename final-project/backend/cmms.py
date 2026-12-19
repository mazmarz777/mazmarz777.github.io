from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Literal, TypedDict

from .production import MachineError, ProductionLine


WorkOrderStatus = Literal["OPEN", "IN_PROGRESS", "COMPLETED"]
WorkOrderPriority = Literal["LOW", "MEDIUM", "HIGH", "CRITICAL"]
WorkOrderType = Literal["PREVENTIVE", "CORRECTIVE"]


class WorkOrder(TypedDict):
    id: int
    title: str
    description: str
    work_type: WorkOrderType
    priority: WorkOrderPriority
    status: WorkOrderStatus
    created_at: str
    updated_at: str


class CMMSStoreError(RuntimeError):
    pass


class WorkOrderError(ValueError):
    pass


class CMMSStore:
    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with self._connect() as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS work_orders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        title TEXT NOT NULL,
                        description TEXT NOT NULL,
                        work_type TEXT NOT NULL CHECK (work_type IN ('PREVENTIVE', 'CORRECTIVE')),
                        priority TEXT NOT NULL CHECK (priority IN ('LOW', 'MEDIUM', 'HIGH', 'CRITICAL')),
                        status TEXT NOT NULL CHECK (status IN ('OPEN', 'IN_PROGRESS', 'COMPLETED')),
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
        except sqlite3.Error as error:
            raise CMMSStoreError(f"Could not initialize CMMS work-order database: {error}") from error

    def create(
        self,
        title: str,
        description: str,
        work_type: str,
        priority: str,
    ) -> WorkOrder:
        title = title.strip()
        description = description.strip()
        normalized_type = work_type.upper()
        normalized_priority = priority.upper()
        if not title or len(title) > 120:
            raise WorkOrderError("Enter a work-order title between 1 and 120 characters.")
        if len(description) > 1000:
            raise WorkOrderError("Work-order details must be 1,000 characters or fewer.")
        if normalized_type not in ("PREVENTIVE", "CORRECTIVE"):
            raise WorkOrderError("Work-order type must be Preventive or Corrective.")
        if normalized_priority not in ("LOW", "MEDIUM", "HIGH", "CRITICAL"):
            raise WorkOrderError("Choose a valid work-order priority.")

        now = datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    """
                    INSERT INTO work_orders (title, description, work_type, priority, status, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 'OPEN', ?, ?)
                    """,
                    (title, description, normalized_type, normalized_priority, now, now),
                )
                order_id = cursor.lastrowid
        except sqlite3.Error as error:
            raise CMMSStoreError(f"Could not create work order: {error}") from error
        if order_id is None:
            raise CMMSStoreError("SQLite did not return an ID for the new work order.")
        return self.get(int(order_id))

    def get(self, order_id: int) -> WorkOrder:
        try:
            with self._connect() as connection:
                row = connection.execute(
                    "SELECT * FROM work_orders WHERE id = ?",
                    (order_id,),
                ).fetchone()
        except sqlite3.Error as error:
            raise CMMSStoreError(f"Could not load work order {order_id}: {error}") from error
        if row is None:
            raise WorkOrderError(f"Work order {order_id} was not found.")
        return self._to_work_order(row)

    def list_orders(self) -> list[WorkOrder]:
        try:
            with self._connect() as connection:
                rows = connection.execute(
                    "SELECT * FROM work_orders ORDER BY id DESC"
                ).fetchall()
        except sqlite3.Error as error:
            raise CMMSStoreError(f"Could not list maintenance work orders: {error}") from error
        return [self._to_work_order(row) for row in rows]

    def transition(self, order_id: int, new_status: WorkOrderStatus) -> WorkOrder:
        order = self.get(order_id)
        expected_status: WorkOrderStatus = "OPEN" if new_status == "IN_PROGRESS" else "IN_PROGRESS"
        if order["status"] != expected_status:
            raise WorkOrderError(
                f"Work order {order_id} must be {expected_status.replace('_', ' ').lower()} before it can be "
                f"{new_status.replace('_', ' ').lower()}."
            )
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        try:
            with self._connect() as connection:
                cursor = connection.execute(
                    "UPDATE work_orders SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
                    (new_status, now, order_id, expected_status),
                )
                if cursor.rowcount != 1:
                    raise WorkOrderError(f"Work order {order_id} changed while the action was being processed.")
        except sqlite3.Error as error:
            raise CMMSStoreError(f"Could not update work order {order_id}: {error}") from error
        return self.get(order_id)

    @staticmethod
    def _to_work_order(row: sqlite3.Row) -> WorkOrder:
        return {
            "id": int(row["id"]),
            "title": str(row["title"]),
            "description": str(row["description"]),
            "work_type": row["work_type"],
            "priority": row["priority"],
            "status": row["status"],
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(str(self.path), timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            yield connection
            connection.commit()
        except sqlite3.Error:
            connection.rollback()
            raise
        finally:
            connection.close()


class CMMSService:
    def __init__(self, store: CMMSStore, line: ProductionLine) -> None:
        self.store = store
        self.line = line

    def status(self) -> dict[str, object]:
        work_orders = self.store.list_orders()
        machine_status = self.line.status()
        return {
            "work_orders": work_orders,
            "open_count": sum(order["status"] == "OPEN" for order in work_orders),
            "in_progress_count": sum(order["status"] == "IN_PROGRESS" for order in work_orders),
            "completed_count": sum(order["status"] == "COMPLETED" for order in work_orders),
            "machine_state": machine_status["machine_state"],
            "db_connected": machine_status["db_connected"],
        }

    def create_work_order(
        self,
        title: str,
        description: str,
        work_type: str,
        priority: str,
    ) -> WorkOrder:
        return self.store.create(title, description, work_type, priority)

    def start_work_order(self, order_id: int) -> WorkOrder:
        order = self.store.get(order_id)
        if order["status"] != "OPEN":
            raise WorkOrderError("Only open work orders can be started.")
        if any(item["status"] == "IN_PROGRESS" for item in self.store.list_orders()):
            raise WorkOrderError("Finish the current maintenance work order first.")

        self.line.enter_maintenance(f"WO-{order_id:04d}: {order['title']}")
        try:
            return self.store.transition(order_id, "IN_PROGRESS")
        except (CMMSStoreError, WorkOrderError):
            self.line.exit_maintenance()
            raise

    def complete_work_order(self, order_id: int) -> WorkOrder:
        order = self.store.get(order_id)
        if order["status"] != "IN_PROGRESS":
            raise WorkOrderError("Only in-progress work orders can be completed.")
        machine_status = self.line.status()
        if not machine_status["db_connected"]:
            raise MachineError("InfluxDB must be connected before completing maintenance.")
        if machine_status["machine_state"] != "MAINTENANCE":
            raise MachineError("The machine must be in maintenance mode to complete this work order.")

        completed = self.store.transition(order_id, "COMPLETED")
        remaining = any(item["status"] == "IN_PROGRESS" for item in self.store.list_orders())
        if not remaining:
            self.line.exit_maintenance()
        return completed

    def restore_active_work_order(self) -> None:
        active_orders = [order for order in self.store.list_orders() if order["status"] == "IN_PROGRESS"]
        if not active_orders:
            return
        if len(active_orders) > 1:
            raise CMMSStoreError("Multiple in-progress work orders exist; resolve the CMMS records before resuming.")

        machine_status = self.line.status()
        if not machine_status["db_connected"]:
            return
        if machine_status["machine_state"] == "MAINTENANCE":
            return
        if machine_status["machine_state"] not in ("IDLE", "FAULTED"):
            raise CMMSStoreError(
                f"Work order {active_orders[0]['id']} is active while the line is "
                f"{machine_status['machine_state']}."
            )
        self.line.enter_maintenance(
            f"WO-{active_orders[0]['id']:04d}: {active_orders[0]['title']}",
            restore=machine_status["machine_state"] == "FAULTED",
        )
