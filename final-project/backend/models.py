from typing import TypedDict


class ComponentBins(TypedDict):
    cap: int
    tip: int
    plug: int
    body: int
    wadding: int


class RejectionRecord(TypedDict):
    marker_id: str
    time: str
    station: str
    reason: str


class MachineSnapshot(TypedDict):
    machine_state: str
    current_stage: str
    completed_stages: list[str]
    message: str
    fault_message: str | None
    db_connected: bool
    db_error: str | None
    temperature: float
    marker_number: int
    last_marker_id: str
    last_qc_result: str
    last_defect_reason: str
    parts_produced: int
    good_markers: int
    rejects: int
    in_storage: int
    shipped: int
    component_bins: ComponentBins
    rejections: list[RejectionRecord]
