"""The only module that touches MQT Core's QDMI driver.

Keeping every ``mqt.core.qdmi`` call here means the next MQT Core upgrade
changes one file. The calls are blocking (C code holding the GIL); callers run
them off the event loop.
"""

from __future__ import annotations

from typing import Any

try:
    from mqt.core import qdmi
except ImportError as exc:
    if (exc.name or "").split(".")[0] != "mqt":
        raise
    raise ImportError(
        "Quantum providers need MQT Core: install q99-utils[quantum]", name=exc.name
    ) from exc


def device_ids() -> list[str]:
    """Registered device ids, without loading or starting any device."""
    return list(qdmi.builtin_driver.registered_device_ids())


def open_device(device_id: str) -> Any:
    """Opens this one device only. ``qdmi.open_device`` would start every installed
    device first, and Braket's then waits on the AWS metadata service."""
    return qdmi.builtin_driver.open_device(device_id)


def describe(device: Any) -> dict[str, Any]:
    """The device's fields for ``DeviceInfo``."""
    formats = program_formats(device)
    coupling = device.coupling_map()
    return {
        "id": device.id,
        "name": device.name(),
        "num_qubits": device.qubits_num(),
        "native_gates": [operation.name() for operation in device.operations()],
        "coupling_map": None if coupling is None else [(a.index(), b.index()) for a, b in coupling],
        "program_formats": formats,
        # Description-only devices report no formats (match on this, not on error text).
        "runnable": bool(formats),
    }


def submit_qasm3(device: Any, program: str, shots: int) -> Any:
    return device.submit_job(program, qdmi.ProgramFormat.QASM3, shots)


def retrieve_job(device: Any, job_id: str) -> Any:
    """Finds a job again by id; raises on devices that can't (DDSIM: 'Not supported')."""
    return device.retrieve_job_by_id(job_id)


def cancel(job: Any) -> None:
    """Returns at once on DDSIM; raises if the job has already finished."""
    job.cancel()


def program_formats(device: Any) -> list[str]:
    return [program_format.name for program_format in device.supported_program_formats()]


def job_id(job: Any) -> str:
    return str(job.id)


def job_status(job: Any) -> str:
    """The QDMI status name, e.g. ``"DONE"``."""
    return job.check().name


def job_counts(job: Any) -> dict[str, int]:
    """Counts in QDMI bit order, which is already Qiskit's (rightmost = qubit 0)."""
    return {str(key): int(value) for key, value in job.get_counts().items()}


__all__ = [
    "cancel",
    "describe",
    "device_ids",
    "job_counts",
    "job_id",
    "job_status",
    "open_device",
    "program_formats",
    "retrieve_job",
    "submit_qasm3",
]
