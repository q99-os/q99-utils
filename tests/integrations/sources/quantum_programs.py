"""The devices and OpenQASM programs the quantum tests use, in one place."""

# MQT Core's free simulator: runs jobs.
SIMULATOR = "mqt.ddsim.default"
# Describes an IQM chip, but can't run jobs.
CHIP_ONLY = "mqt.sc.iqm.garnet"

# Measures one qubit that was never touched: always "0".
ONE_QUBIT = 'OPENQASM 3.0; include "stdgates.inc"; qubit[1] q; bit[1] c; c = measure q;'

# Two entangled qubits: only "00" and "11" come up.
BELL = """OPENQASM 3.0;
include "stdgates.inc";
qubit[2] q;
bit[2] c;
h q[0];
cx q[0], q[1];
c = measure q;
"""

# DDSIM accepts it, and the job then ends FAILED.
MALFORMED = "this is not OpenQASM"

# Entangles 24 qubits, so DDSIM takes about 6 s on it, and a cancel stops it at
# once. (With only H gates the qubits stay independent and DDSIM is done in a
# few milliseconds, before a test can cancel it.)
SLOW = (
    'OPENQASM 3.0; include "stdgates.inc"; qubit[24] q; bit[24] c; '
    + " ".join(f"h q[{i}]; cx q[{i}], q[{(i + 1) % 24}];" for i in range(24)) * 30
    + " c = measure q;"
)


def flip_only(qubit: int) -> str:
    """A 2-qubit program that flips one qubit and measures both."""
    return f'OPENQASM 3.0; include "stdgates.inc"; qubit[2] q; bit[2] c; x q[{qubit}]; c = measure q;'
