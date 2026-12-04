"""Shared pieces for the quantum tests."""

import asyncio

import pytest

from q99_utils.quantum import JobStatus

BELL = """OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
c = measure q;
"""

FINISHED = {JobStatus.DONE, JobStatus.FAILED, JobStatus.CANCELED}


async def wait_until_finished(provider, job, timeout_s=30.0):
    deadline = asyncio.get_running_loop().time() + timeout_s
    while (status := await provider.get_status(job)) not in FINISHED:
        if asyncio.get_running_loop().time() > deadline:
            pytest.fail(f"job still {status} after {timeout_s} s")
        await asyncio.sleep(0.05)
    return status
