# Quantum computers in q99-utils

This page explains how q99-utils sends programs to quantum computers and
simulators: which pieces are involved, what happens when you run a job, which
devices you can use, and what each error means.

Read it before you change `core/qpu.py` or `sources/qdmi.py`, or when you upgrade
MQT Core. The diagrams show up on GitHub; in VS Code, install a Mermaid preview
extension to see them.

---

## The big picture

A host (for example the engine) never talks to a quantum vendor directly. It
talks to **one contract**, `QPUIntegration`, which is the same for every vendor.
Behind it, one **adapter** per vendor does the translating.

```mermaid
flowchart TD
    host["<b>Host</b><br/>the engine, or any service using q99-utils"]
    contract["<b>core/qpu.py</b> · the contract<br/>QPUIntegration · DeviceInfo · JobRef · JobStatus · JobResult<br/><i>our own types, the same for every vendor</i>"]
    adapter["<b>sources/qdmi.py</b> · the QDMI adapter<br/>QDMIIntegration<br/><i>the only code that knows MQT Core</i>"]
    driver["<b>MQT Core's driver</b><br/>lists and opens devices<br/><i>handed in, not hard-coded</i>"]
    ddsim["DDSIM<br/>free simulator"]
    sc["mqt.sc.* chips<br/>descriptions only"]
    later["Braket · IBM<br/><i>later tickets</i>"]

    host --> contract
    contract --> adapter
    adapter --> driver
    driver --> ddsim
    driver --> sc
    driver -.-> later
```

Why it's split like this:

- **The host only knows our types.** It never sees anything from MQT. If we
  change vendor, or add one that isn't reached through QDMI (IonQ, SCRUM-857),
  the host doesn't change.
- **Only `qdmi.py` knows MQT.** When MQT changes, that's the one file to fix.
- **The driver is handed in, not hard-coded.** Almost always it's MQT's real
  driver, in tests too. A test hands in a small stub only for the rare case
  MQT can't create on demand (see [Tests](#tests)).
- **Two small helpers inside `qdmi.py` each own one job.** `InstalledDevices`
  opens devices through the driver, and describes them or submits to them.
  `InMemoryJobRegistry` keeps the jobs this integration submitted, to find them
  again. Opening a device and finding a job each happen in one place.

### What the adapter needs from MQT

`qdmi.py` describes, in two small Protocols, exactly what it uses from MQT's
driver and devices. MQT's real objects already fit them. Jobs are MQT's own
`qdmi.Job`.

```mermaid
classDiagram
    class QDMIDriver {
        registered_device_ids() list
        open_device(id) QDMIDevice
    }
    class QDMIDevice {
        name() str
        qubits_num() int
        supported_program_formats() list
        submit_job(program, format, num_shots) Job
    }
    class Job {
        <<MQT's qdmi.Job>>
        id str
        check() status
        get_counts() dict
        cancel()
    }
    QDMIDriver --> QDMIDevice : opens
    QDMIDevice --> Job : creates
```

One more detail: MQT's calls block while they work, so every call runs in a
worker thread (`asyncio.to_thread`). The host's event loop never waits on MQT.

---

## Devices

### Where the list comes from

The list of devices is **not in our code**. MQT reports whichever devices are
installed on the machine:

- the ones that ship inside the `mqt-core` package;
- plus any device package added to the `quantum` extra later, like
  `amazon-braket-qdmi` (SCRUM-858) or `ibm-qdmi` (SCRUM-860). Installing one adds
  its devices to the list, with no change to our code.

### How listing works

```mermaid
sequenceDiagram
    participant Host
    participant Q as QDMIIntegration
    participant MQT as MQT driver

    Host->>Q: list_devices()
    Q->>MQT: registered_device_ids()
    MQT-->>Q: 6 ids (opens nothing, about 0.01 s)
    loop for each id, one at a time
        Q->>MQT: open_device(id)
        alt it opens and answers
            MQT-->>Q: the device
            Q->>Q: describe it: name, qubits, runnable?
        else it won't open, or fails while being described
            MQT-->>Q: an error
            Q->>Q: leave it out, log a WARNING
        end
    end
    Q-->>Host: a list of DeviceInfo
```

Three choices here are deliberate:

- **Devices are opened one at a time,** with MQT's `builtin_driver`. MQT's other
  way in, `qdmi.Session` (`qdmi.open_device` before 4.3), sets up the whole
  driver at once. On 4.2.1 that started *every* installed device, and the
  Braket device then waited a long time looking for AWS credentials. Not
  re-checked on 4.3 yet, because no vendor device is installed (SCRUM-858).
- **Runnable** means "the device accepts OpenQASM 3". That's the only format our
  `submit` sends, so it's the honest answer to "can I run my job here?".
- **A device that won't open, or opens but fails while being described** (a
  timeout reading its name, say), **is left out of the list,** with a WARNING
  that names it and says why. One broken device library must not hide all the
  others. Asking for that device directly (`get_device`) still raises.

### The devices today

What `list_devices()` returns with mqt-core 4.3.0 (checked 2026-12-29; the
same as on 4.2.1):

| Device id | Name | Qubits | Can run jobs? |
|---|---|---|---|
| `mqt.ddsim.default` | MQT Core DDSIM QDMI Device | 65535 | **yes** |
| `mqt.sc.default` | MQT SC Default QDMI Device | 100 | no |
| `mqt.sc.ibm.heron` | IBM Heron 156 | 156 | no |
| `mqt.sc.ibm.nighthawk` | IBM Nighthawk 120 | 120 | no |
| `mqt.sc.iqm.emerald` | IQM Emerald | 54 | no |
| `mqt.sc.iqm.garnet` | IQM Garnet | 20 | no |

- **DDSIM** is a free simulator that runs on our own machine. 65535 is the most
  qubits it accepts, not the size of a real chip.
- **The `mqt.sc.*` devices** describe real chips from IBM and IQM: their size and
  wiring. They're useful for preparing a program for that chip, but they can't
  run anything.

The test `test_list_the_installed_devices` checks this exact
list. If it fails after an upgrade, the list changed: update the test and this
table together.

`DeviceInfo` only has `id`, `name`, `num_qubits` and `runnable` for now. More
details (native gates, how the qubits are wired, other program formats) will be
added when a feature needs them.

---

## Running a job

Quantum jobs can wait in a vendor's queue for minutes or hours. So sending a job
and getting its result are separate steps: `submit` gives you a ticket (a
`JobRef`) straight away, and you use that ticket later.

```mermaid
sequenceDiagram
    participant Host
    participant Q as QDMIIntegration
    participant D as Device

    Host->>Q: submit(device id, program, shots)
    Q->>D: submit_job(program, OpenQASM 3, shots)
    D-->>Q: a job
    Q-->>Host: JobRef (device id + job id + shots)

    loop until the job is DONE
        Host->>Q: get_status(JobRef)
        Q->>D: check()
        D-->>Q: QUEUED / RUNNING / DONE ...
        Q-->>Host: JobStatus
    end

    Host->>Q: get_result(JobRef)
    Q->>D: check()
    D-->>Q: DONE
    Q->>D: get_counts()
    D-->>Q: counts, e.g. 00 seen 51 times, 11 seen 49 times
    Q-->>Host: JobResult
```

`get_result` checks the job's status before reading its counts, so its error
can say why there is no result: the job failed, was cancelled, or isn't done
yet.

`cancel(JobRef)` stops a job that is still on its way. Cancelling a job that has
already ended (DONE, FAILED or CANCELED) does nothing and raises nothing: the
host may cancel late. The integration doesn't check first. It asks MQT to
cancel, and only if MQT refuses does it ask how the job is doing. A job can end
between a check and a cancel, so checking first would still fail now and then.

### The states a job goes through

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> SUBMITTED
    SUBMITTED --> QUEUED
    QUEUED --> RUNNING
    RUNNING --> DONE
    RUNNING --> FAILED
    QUEUED --> CANCELED
    RUNNING --> CANCELED
    DONE --> [*]
    FAILED --> [*]
    CANCELED --> [*]
```

These are QDMI's own states. Another vendor's states would be translated into
these, so the host always sees the same seven.

### Things worth knowing about jobs

- **A job is found by its device and its job id together.** Two devices can
  hand out the same job id, so the id alone isn't enough.
- **Results use Qiskit's bit order:** the rightmost character is qubit 0. For
  example, flipping only qubit 0 gives `"01"`.
- **A failed program isn't refused at submit.** DDSIM accepts a malformed
  program, and the job then ends FAILED. The host learns it from `get_status`.
- **Only a DONE job has a result.** `get_result` on a job that failed, was
  cancelled, or isn't done yet raises an error that says which of the three.
- **Jobs live in memory only.** `InMemoryJobRegistry` remembers the jobs this
  integration submitted, but a restart or a new instance forgets them. Finding
  a job again by its id, with the caller's credentials, is SCRUM-936.

---

## Errors

MQT's own errors never reach the host. Every failure becomes one of the
library's errors from `core/exceptions.py`, and each one tells the host what to
do next.

| What happened | Error you get | Example message | What the host can do |
|---|---|---|---|
| The device id isn't installed | `ResourceNotFound` | No QDMI device 'does.not.exist'. | Stop asking for it; retrying won't help. |
| The device is installed but won't open (for example Braket without credentials) | `IntegrationError` | QDMI device 'amazon.braket.sv1' could not be opened: … | Fix the device or its setup, then retry. |
| The device opens, but fails while we read its name, qubits or formats | `IntegrationError` | QDMI device 'x' could not be described: Querying device property: Timeout. | Retry later. `list_devices` leaves it out with a WARNING. |
| The device only describes a chip (`runnable` is false) | `IntegrationError` | QDMI device 'mqt.sc.iqm.garnet' only describes a chip: it can't run jobs. | Pick a device that can run jobs. |
| The device refuses the job | `IntegrationError` | QDMI device 'x' did not accept the job: … | Pick another device, or fix the program. |
| `shots` is 0 or negative | `ValueError` | shots must be positive, got 0 | Fix the call. Nothing was sent to the device. |
| A job this integration never submitted | `ResourceNotFound` | No job x on mqt.ddsim.default. | See the note below. |
| The result of a job that isn't DONE | `IntegrationError` | Job x on mqt.ddsim.default failed: it has no result. (or "was cancelled", "is not done yet") | Check the status first; only DONE has a result. |
| A DONE job whose result can't be read | `IntegrationError` | Job x on y is done, but its result could not be read: … | Retry later; the result may still be there. |
| The vendor doesn't answer about a job (a timeout, say) | `IntegrationError` | Job x on y could not be checked: … | Retry later. |
| The vendor won't cancel a job that is still running | `IntegrationError` | Job x on y could not be cancelled: … | Check its status; it may still run and cost money. |

Most of these come from the real MQT, and their tests use it. The exceptions
are "won't open", "can't be described", "refuses the job", and the last three
rows about a job: none of the bundled devices does them, and DDSIM always
answers. Their tests use MQT's real driver plus a stand-in device that fails
the way MQT does ("won't open" checked on 2026-12-19 with a real broken device
library; "can't be described" is the timeout Mati saw in review).

### How the integration decides which error to raise

```mermaid
flowchart TD
    start(["submit or get_device"]) --> shots{"shots greater than 0?<br/><i>submit only</i>"}
    shots -- no --> valueerror["ValueError<br/><i>the caller's mistake</i>"]
    shots -- yes --> installed{"Is the device id<br/>in MQT's installed list?"}
    installed -- no --> notfound["ResourceNotFound"]
    installed -- yes --> opens{"Does the device open?"}
    opens -- no --> notopened["IntegrationError<br/>could not be opened"]
    opens -- yes --> answers{"Does it say what it is?<br/><i>name, qubits, formats</i>"}
    answers -- no --> notdescribed["IntegrationError<br/>could not be described"]
    answers -- yes --> accepts{"Does it accept the job?<br/><i>submit only</i>"}
    accepts -- no --> refused["IntegrationError<br/>did not accept the job"]
    accepts -- yes --> ok(["JobRef, or DeviceInfo"])
```

Why it works this way:

- **We check the installed list before opening anything.** If we just tried to
  open an unknown device, MQT would raise the same `RuntimeError` it raises for
  a device that exists but is broken. The only difference would be the words in
  the message, and MQT can change those words in any release. Checking the list
  first means we never have to read MQT's error text.
- **MQT reports failures as three kinds of Python error:** `RuntimeError` for
  most, `ValueError` for "invalid argument" and `IndexError` for "out of range".
  `_MQT_ERRORS` in `qdmi.py` catches exactly those three, and turns them into
  an `IntegrationError` that names the device (and the job, for calls about a
  job) and keeps MQT's message. Every call to MQT goes through one context
  manager, `_mqt_errors_reported_as`, so a new call can't forget it. The
  contract tests check that MQT still refuses with only these three.
- **A wrong `shots` value is the caller's mistake,** so it's a plain
  `ValueError`, and the check happens before anything reaches the device.
- **A note on "unknown job":** today this only means "this object doesn't have it
  in memory". The job might still be running at the vendor, so don't submit it
  again. Finding a job again by its id is SCRUM-936.

---

## Logging

Through `q99_utils.logger`, under `q99_utils.integrations.sources.qdmi`:

| When | Level | What the line says |
|---|---|---|
| A job is submitted | INFO | job id, device, shots. **Never the program**: it can be a customer's work |
| A result is read | INFO | job id, device, number of outcomes |
| Devices are listed | INFO | how many were found, how many can run jobs |
| A device is left out of the list | WARNING | the device, why, and the traceback |
| A job is cancelled | INFO | job id, device |
| A job to cancel had already ended | INFO | job id, device, how it ended (DONE, FAILED or CANCELED) |
| A status check finds a job that FAILED | WARNING | job id, device |
| Any other status check | nothing | pollers check often |
| Something fails and is raised | nothing | the host gets the error and decides what to log |

---

## Tests

| File | What it covers |
|---|---|
| `tests/integrations/sources/test_qdmi.py` | Running jobs: submit, status, results, failures, cancel, refusals, and their logging |
| `tests/integrations/sources/test_qdmi_devices.py` | The device catalogue: describing, listing, unknown and broken devices, and their logging |
| `tests/integrations/sources/test_mqt_core_contract.py` | What `qdmi.py` relies on MQT to do (see [Contract tests](#contract-tests)) |
| `tests/integrations/sources/quantum_programs.py` | The device ids and OpenQASM programs the three files share (`SIMULATOR`, `BELL`, `SLOW`, ...) |

- **The tests use the real MQT.** It runs offline, fast and for free, and its
  bundled devices create almost every case for real: DDSIM runs jobs, and
  `mqt.sc.iqm.garnet` refuses them. A test against the real thing also notices
  when an MQT upgrade changes something we rely on.
- **A stub only where MQT can't create the case,** written in the test file
  that needs it:
  - `RealDriverPlus` (in `test_qdmi_devices.py`): MQT's real driver plus extra
    installed devices, each one a stand-in device or the error MQT raises when
    it can't open it. MQT can only add a real extra device before it's first
    used. The tests add one that fails when it's opened, and one that opens
    but times out when asked for its name, qubits or formats.
  - **Stand-ins for MQT's devices and jobs** (`stand_in_mqt_job` and
    `stand_in_device_that_hands_out` in `test_qdmi.py`), for what DDSIM never does:
    two devices that hand out the same job id (DDSIM's are random), a device
    that refuses a job, a device that can't say which formats it takes, a
    vendor that stops answering, a job that ends just as it's cancelled, a
    done job whose counts can't be read, and a running job the vendor won't
    cancel. Each test sets what the calls do, right where
    you read it.
  - They're built with `create_autospec` from MQT's own `Job` and `Device`, so
    they only have the methods the real ones have: a misspelled or removed
    method fails the test. MQT's methods are compiled, so their arguments
    aren't checked. The errors they raise copy MQT's types and texts
    (measured for the cancel refusal).
  - Tests check what the host gets back, never which calls were made.
- **No fakes that imitate MQT.** An earlier version had them; they kept drifting
  from what MQT really does, and needed tests of their own to stay honest. What
  we assume about MQT itself is checked by the contract tests below.

### Contract tests

`test_mqt_core_contract.py` checks MQT, not our code. Each test pins one thing
`qdmi.py` relies on, and its name says what that is, so a failure after an MQT
upgrade (SCRUM-925) reads as "this changed". When one fails: read what changed
in MQT, fix `qdmi.py`, then update the test and this table together.

| Test | What `qdmi.py` relies on | What would break without it |
|---|---|---|
| `the_driver_lists_installed_device_ids_as_strings` | `registered_device_ids()` lists ids without opening anything | The installed-list check before opening, `list_devices` |
| `the_driver_opens_an_installed_device_by_its_id` | `open_device(id)` gives a `Device` | Every call |
| `a_device_tells_its_name_and_number_of_qubits` | `name()` and `qubits_num()` | `DeviceInfo` |
| `a_device_lists_the_program_formats_it_takes_and_the_simulator_takes_openqasm_3` | `supported_program_formats()`, `ProgramFormat.QASM3` | `runnable`, and the check before submit |
| `the_chip_only_devices_accept_no_program_formats` | The `mqt.sc.*` devices take no format | They'd show as runnable, then fail at submit |
| `a_device_takes_an_openqasm_3_program_and_hands_back_a_job_with_an_id` | `submit_job(program, QASM3, shots)` and `job.id` | `submit`, `JobRef` |
| `a_job_has_exactly_the_seven_states_the_host_knows` | MQT's states match `JobStatus` by name | `get_status` would crash on a new state |
| `checking_a_job_answers_with_one_of_those_states` | `check()` gives a `Job.Status` | `get_status`, `get_result`, `cancel` |
| `a_done_job_hands_back_its_counts_by_bitstring` | `get_counts()` gives bitstring → count | `get_result` |
| `a_malformed_program_is_accepted_and_the_job_ends_failed` | A bad program fails the job, not the submit | The host learns it from the status |
| `asking_a_running_job_for_its_counts_raises`, `asking_a_job_that_ended_without_finishing_for_its_counts_raises` | No counts, rather than empty counts, for a job that isn't done | The host could take `{}` for a result |
| `a_running_job_can_be_cancelled` | `cancel()` stops a running job | `cancel` |
| `cancelling_a_job_that_has_ended_leaves_it_as_it_ended` | Cancelling late keeps how the job ended (a done or failed job refuses with `ValueError`; a cancelled one raises nothing) | `cancel` reports how the job ended |
| `jobs_submitted_to_the_same_device_get_different_ids` | Job ids don't repeat on a device, even when it's opened again for each job | `InMemoryJobRegistry` keys jobs by device and id: a repeat would hide the earlier job |
| `a_job_keeps_working_after_its_device_is_let_go` | A job works on its own once its device object is gone | `submit` opens the device, keeps only the job, and lets the device go |
| `a_job_answers_from_threads_other_than_the_one_that_submitted_it` | A job can be checked, read and cancelled from any thread | Every MQT call runs in `asyncio.to_thread`, so it lands on whichever worker is free |
| `ddsim_cannot_find_a_job_by_its_id` | `retrieve_job_by_id` says "Not supported" | Why jobs are kept in memory; when it fails, see SCRUM-936 |
| `mqt_refuses_only_with_the_errors_qdmi_py_translates` | Refusals are `RuntimeError`, `ValueError` or `IndexError` | Any other type would reach the host raw |

- **They fail only when something we use changes, never because MQT adds
  something.** No test compares MQT's whole API (Res-Dev experiment 19 recorded
  4.2.1's in `qdmi_api_4.2.1.json`, as a reference), and none asks for an exact
  list of devices or formats. The one exact match, the seven states, is there
  because every state MQT has reaches the host.
- **Each one was seen failing.** Checked on 2026-12-29 by running them against a
  deliberately broken MQT, one break at a time (ids that aren't text, a
  renamed method, the simulator without OpenQASM 3, a chip that takes it, an
  eighth state, counts of the wrong type or empty, a cancel that does nothing,
  a new error type, and more). A break that only adds things passes them all.
- **Bit order** is our own promise, so its test is in `test_qdmi.py`:
  `results_use_qiskits_bit_order_where_the_rightmost_bit_is_qubit_0`.
- **The slow program has to entangle its qubits.** Tests that need a job still
  running use `SLOW`: 24 qubits with an H and a CX on each, which DDSIM takes
  about 6 s to run and a cancel stops at once. With H gates only, the qubits
  stay independent and DDSIM finishes in a few milliseconds, so a cancel test
  would race it. Tests that mean "running" wait until the job is RUNNING.
  The fixtures that hand out such a job (`unfinished_job`, `running_job`)
  cancel it when the test ends, even if it fails, so it can't keep DDSIM busy.

## Upgrading MQT Core

We're on **mqt-core 4.3.0** (SCRUM-925). To upgrade:

1. Wait until the release is 7 days old: `exclude-newer = "7 days"` in
   `pyproject.toml` keeps newer packages out. Don't bypass it.
2. Change the pin in the `quantum` extra and run `uv lock`. The vendor device
   packages (Braket, IBM, IQM) don't declare which mqt-core they need, so
   upgrade them in the same change.
3. Run the checks below. The contract tests say what changed, if anything.
4. Run `Res-Dev/Munich-Quantum-Toolkit/21_contract_test_breaks/run_breaks.py`
   to make sure the contract tests can still fail on the new version.
5. Write down every change on the ticket and in the list below.

### What changed from 4.2.1 to 4.3.0

Checked on 2026-12-29. Nothing that `qdmi.py` relies on changed: every
contract test passed as it was.

- **Submitting to a chip-only device** fails with a different message:
  "Creating job: Permission denied." instead of "Setting programs". It's still
  a `RuntimeError`, and our own check stops the job before MQT sees it anyway.
- **`qdmi.open_device` and `qdmi.device_ids` are gone.** `qdmi.Session` replaces
  them. We never used them; we use `builtin_driver`, which is unchanged.
- **Opening a device takes named session settings**:
  `builtin_driver.open_device(id, token=..., ...)`. IBM and Braket will need
  them (SCRUM-860, SCRUM-858).
- **`submit_job` takes new optional keywords**: `seed`, `reservation_id` and
  `custom_parameters`. Calls that pass the program, format and shots by position
  work as before.
- **DDSIM's job ids are longer** (a 19-digit number, as text). DDSIM still can't
  find a job by its id.
- **Unchanged:** the seven job states, the other refusal messages ("Element not
  found", "Bad state", "Invalid argument", "Not supported"), cancelling a
  cancelled job raising nothing, `shots=0` being accepted, and the bundled
  devices with their names, qubits and formats.
- **MQT's own compiler** (`mqt.core.mlir`, for SCRUM-935): `CompilerTarget.from_device`
  and `compile_program` still work. A Bell circuit compiled for IQM Garnet and
  IBM Heron comes out slightly different (rounding in the last digit of some
  angles, one redundant rotation removed), but `mlir.verify` says the 4.2.1 and
  4.3.0 programs give the same measurement probabilities. `mlir.sample` with
  the same seed gives the same counts on both versions.

## Checks

Run these before committing a change to the quantum code (`core/qpu.py`,
`sources/qdmi.py`, their tests, or MQT's version). They're for the quantum
part only: the rest of q99-utils isn't pyright-clean yet.

verify (quantum): `USER_MANAGER_URL=http://um.test uv run pytest -q && uv run pyright q99_utils/integrations/sources/qdmi.py q99_utils/integrations/core/qpu.py tests/integrations/sources/test_qdmi.py tests/integrations/sources/test_qdmi_devices.py tests/integrations/sources/test_mqt_core_contract.py tests/integrations/sources/quantum_programs.py`

- The whole suite, because the quantum code shares the registry and the base
  classes with every other integration. It takes about 3 s.
- `USER_MANAGER_URL` only has to be set; nothing calls it.
- Install the environment with `uv sync --all-extras`. A plain `uv sync`
  leaves out the extras, and the Google Drive and app platform tests then
  fail to import.

---

## Where this is going

The quantum work is the epic **SCRUM-818**, split into these tickets:

| Ticket | What it adds |
|---|---|
| 851 | A Bell circuit runs on the simulator (the first end-to-end slice) |
| 852 | The device catalogue (this page's "Devices" section) |
| 853 | Failed and cancelled jobs, and cancel |
| 854 | One bit order everywhere; tests that catch MQT upgrades ([Contract tests](#contract-tests)) |
| 943 | A device that opens but can't be described no longer takes down `list_devices` |
| 855 | Cost estimates before submitting |
| 856 | Onboard IBM Quantum and Amazon Braket through QDMI (reworks SCRUM-819's checks without Qiskit or boto3) |
| 857 | IonQ, reached directly |
| 858–859 | Amazon Braket, and keeping AWS credentials apart |
| 860 | IBM Quantum |
| 925 | Upgrade MQT Core to 4.3, which the new IBM and Braket QDMI devices need |
| 935 | Compile a program for a specific chip before submitting (IBM runs only compiled programs) |
| 936 | Follow a job by its id with the provider's credentials |

The planned order from here: 925 (in review), 856, 936, 935, then 860 and 858.
