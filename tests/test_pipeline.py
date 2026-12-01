"""Pipeline tests that need no CAD application.

The conversion itself needs SolidWorks/NX, but the wiring around it — format
detection, route choice, tolerance aliases, and the report hand-off — is where a
silent integration bug would hide, and all of it is pure Python.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from swnx_switch import cli, ir  # noqa: E402
from swnx_switch.backends import Backend, Job, JobResult, detect_format, format_owner  # noqa: E402
from swnx_switch.errors import BackendTimeout, SwnxError, UnsupportedFormat  # noqa: E402
from swnx_switch.lock import backend_lock  # noqa: E402
from swnx_switch.pipeline import ConversionAttempt, ConversionResult, Pipeline, choose_exchanges  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
SCRATCH = REPO / "work" / "test-pipeline"


def _fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_detect_format_and_owner() -> None:
    assert detect_format("a.SLDPRT") == "sldprt"
    assert detect_format("b.prt") == "prt"
    assert detect_format("c.step") == "step"
    assert detect_format("d.x_t") == "parasolid"
    assert format_owner("sldprt") == "solidworks"
    assert format_owner("prt") == "nx"
    assert format_owner("step") is None
    try:
        detect_format("notes.txt")
    except UnsupportedFormat:
        pass
    else:
        raise AssertionError("txt must be rejected")


def test_choose_exchanges() -> None:
    # Any route through NX prefers Parasolid: NX's batch STEP translator is
    # unreliable (metadata-only export, 0-body import) while Parasolid needs no
    # translator. A non-NX pair still prefers STEP.
    assert choose_exchanges("auto", "sldprt", "prt") == ["parasolid", "step"]
    assert choose_exchanges("auto", "prt", "sldprt") == ["parasolid", "step"]
    assert choose_exchanges("auto", "sldprt", "step") == ["step", "parasolid"]
    assert choose_exchanges("step", "sldprt", "prt") == ["step"]
    assert choose_exchanges("parasolid", "prt", "sldprt") == ["parasolid"]
    try:
        choose_exchanges("dwg", "prt", "sldprt")
    except SwnxError:
        pass
    else:
        raise AssertionError("unknown mode must be rejected")


def test_tolerance_short_names_map_to_validator_keys() -> None:
    parsed = cli._parse_tolerances(["volume=2e-3", "bbox_abs=0.2", "centroid=0.01"])
    assert parsed == {"volume_rel": 2e-3, "bbox_abs_mm": 0.2, "centroid_abs_mm": 0.01}
    # canonical names pass through unchanged
    assert cli._parse_tolerances(["area_rel=5e-3"]) == {"area_rel": 5e-3}
    for bad in (["volume"], ["nope=1"], ["volume=abc"]):
        try:
            cli._parse_tolerances(bad)
        except SwnxError:
            continue
        raise AssertionError(f"{bad} should be rejected")


def test_verify_wires_validate_and_report() -> None:
    """The pipeline must turn two IR docs into a verdict AND two report files."""
    SCRATCH.mkdir(parents=True, exist_ok=True)
    pipeline = Pipeline(workdir=SCRATCH / "work", outdir=SCRATCH / "out")
    run_dir = SCRATCH / "run"
    run_dir.mkdir(parents=True, exist_ok=True)

    result = ConversionResult(
        ok=True,
        source=run_dir / "a.sldprt",
        target=run_dir / "a.prt",
        source_format="sldprt",
        target_format="prt",
        run_dir=run_dir,
    )
    result.reference_ir = _fixture("ref_part.json")
    result.candidate_ir = _fixture("candidate_volume_5pct.json")
    result.attempts.append(ConversionAttempt(exchange="step", ok=True, export_ok=True, import_ok=True))

    pipeline._verify(result, tolerances=None, report=True, task="unit-test")

    assert result.comparison is not None
    assert result.verdict == "fail", "a 5% volume loss must fail"
    assert result.ok is False
    reports = sorted(path.name for path in run_dir.iterdir())
    assert "report.json" in reports, reports
    assert any(name.startswith("validation") for name in reports), reports
    payload = json.loads((run_dir / "report.json").read_text(encoding="utf-8"))
    assert payload["schema"] == "swnx.convert-report/1"
    assert payload["verdict"] == "fail"


def test_verify_passes_a_clean_conversion() -> None:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    pipeline = Pipeline(workdir=SCRATCH / "work2", outdir=SCRATCH / "out2")
    run_dir = SCRATCH / "run-ok"
    run_dir.mkdir(parents=True, exist_ok=True)
    result = ConversionResult(
        ok=True,
        source=run_dir / "a.sldprt",
        target=run_dir / "a.prt",
        source_format="sldprt",
        target_format="prt",
        run_dir=run_dir,
    )
    result.reference_ir = _fixture("ref_part.json")
    result.candidate_ir = _fixture("candidate_identical.json")
    pipeline._verify(result, tolerances=None, report=True, task=None)
    assert result.verdict == "pass", result.comparison
    assert result.ok is True


def test_ir_roundtrip_through_pipeline_scratch() -> None:
    """IR JSON written by one stage must load in the next (schema check included)."""
    SCRATCH.mkdir(parents=True, exist_ok=True)
    doc = _fixture("ref_part.json")
    path = SCRATCH / "ref.ir.json"
    ir.dump(doc, path)
    loaded = ir.load(path)
    assert loaded["schema"] == ir.SCHEMA
    assert ir.summarize(loaded)["bodies"] >= 1


def test_request_validation_rejects_impossible_requests() -> None:
    """Bad requests must fail before any CAD process starts (report P2-2)."""
    SCRATCH.mkdir(parents=True, exist_ok=True)
    pipeline = Pipeline(workdir=SCRATCH / "work-validate", outdir=SCRATCH / "out-validate")
    src = SCRATCH / "source.SLDPRT"
    src.write_bytes(b"placeholder")
    other_sldprt = SCRATCH / "other.SLDPRT"
    existing = SCRATCH / "already.prt"
    existing.write_bytes(b"x")
    a_step = SCRATCH / "a.step"
    a_step.write_bytes(b"ISO-10303-21;")
    b_step = SCRATCH / "b.step"

    cases = [
        ((src, src, "sldprt", "sldprt", "auto", False), "same file"),
        ((src, existing, "sldprt", "prt", "auto", False), "already exists"),
        ((src, other_sldprt, "sldprt", "sldprt", "auto", False), "both sldprt"),
        ((a_step, b_step, "step", "step", "auto", False), "both step"),
        ((a_step, Path("c.x_t"), "step", "parasolid", "auto", False), "both exchange formats"),
        ((src, Path("c.x_t"), "sldprt", "parasolid", "step", False), "cannot produce"),
        ((src, Path("c.prt"), "sldprt", "prt", "dwg", False), "unknown conversion mode"),
    ]
    for args, needle in cases:
        try:
            pipeline._validate_request(*args)
        except SwnxError as exc:
            assert needle in exc.message, (needle, exc.message)
        else:
            raise AssertionError(f"{args} should have been rejected with {needle!r}")


def test_report_is_copied_next_to_the_target() -> None:
    """The user must find validation.md beside the part, not only under work/ (P2-1)."""
    from swnx_switch.validate import compare

    SCRATCH.mkdir(parents=True, exist_ok=True)
    pipeline = Pipeline(workdir=SCRATCH / "work-report", outdir=SCRATCH / "out-report")
    run_dir = SCRATCH / "run-report"
    run_dir.mkdir(parents=True, exist_ok=True)
    deliver = SCRATCH / "deliver"
    target = deliver / "switch_test.prt"

    reference = _fixture("ref_part.json")
    comparison = compare(reference, _fixture("candidate_identical.json"))
    result = ConversionResult(
        ok=True,
        source=SCRATCH / "source.SLDPRT",
        target=target,
        source_format="sldprt",
        target_format="prt",
        run_dir=run_dir,
        comparison=comparison,
        verdict=comparison["verdict"],
    )
    pipeline._write_report(result, task="unit-test")

    assert (deliver / "switch_test.validation.md").exists(), "Markdown copy missing beside target"
    assert (deliver / "switch_test.validation.json").exists(), "JSON copy missing beside target"
    assert result.paths["report_md_near"].endswith("switch_test.validation.md")
    assert Path(result.paths["report_md"]).exists()


def test_progress_callback_and_keep_app_options() -> None:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    pipeline = Pipeline(workdir=SCRATCH / "work-progress", outdir=SCRATCH / "out-progress")
    events: list[tuple[str, dict]] = []
    pipeline._progress = lambda stage, info: events.append((stage, info))
    pipeline._emit("source_read", app="solidworks")
    pipeline._emit("export", exchange="parasolid", ok=True)
    assert [stage for stage, _ in events] == ["source_read", "export"]
    assert events[0][1] == {"app": "solidworks"}

    pipeline._progress = None
    pipeline._emit("ignored")
    assert len(events) == 2, "no callback means no work"

    assert pipeline._options() == {}
    pipeline._keep_app = True
    assert pipeline._options({"step_variant": "ap242"}) == {"step_variant": "ap242", "keep_app": True}


def test_probe_environment_is_shallow_by_default() -> None:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    env = __import__("swnx_switch.pipeline", fromlist=["probe_environment"]).probe_environment(deep=False)
    assert env["deep"] is False
    assert isinstance(env["backends"], list) and env["backends"]


def test_metadata_only_mismatch_is_warn_not_fail() -> None:
    """Density is material metadata: a mismatch must not fail an exact B-Rep.

    Real case (2026-11-14): a SolidWorks session exported density 1 instead of
    1000, so NX mass came out 1000x smaller while every geometry check passed.
    Reporting that as ``fail`` would have hidden a perfect geometry conversion.
    """
    from swnx_switch.validate import compare

    reference = _fixture("ref_part.json")
    candidate = _fixture("candidate_identical.json")
    candidate["model"]["mass_properties"]["mass_kg"] = 0.00046173637094563085
    candidate["model"]["mass_properties"]["density_kg_m3"] = 1.0
    comparison = compare(reference, candidate)
    assert comparison["verdict"] == "warn", comparison["verdict_basis"]
    checks = {check["id"]: check for check in comparison["checks"]}
    assert checks["volume"]["status"] == "pass"
    assert checks["mass"]["status"] == "fail"
    assert comparison["summary"]["failed_optional"]


def test_written_target_case_and_sibling_warning() -> None:
    """Report the on-disk spelling and flag same-name files (suggestions 4/5)."""
    SCRATCH.mkdir(parents=True, exist_ok=True)
    outdir = SCRATCH / "case-target"
    outdir.mkdir(parents=True, exist_ok=True)
    actual = outdir / "switch_test1.SLDPRT"
    actual.write_bytes(b"solidworks saved this")
    sibling = outdir / "switch_test1.prt"
    sibling.write_bytes(b"old run output")

    pipeline = Pipeline(workdir=SCRATCH / "work-case", outdir=SCRATCH / "out-case")
    result = ConversionResult(
        ok=True,
        source=SCRATCH / "source.SLDPRT",
        target=outdir / "switch_test1.sldprt",  # requested lowercase
        source_format="prt",
        target_format="sldprt",
        run_dir=SCRATCH / "run-case",
    )
    pipeline._resolve_written_target(result)
    pipeline._warn_sibling_files(result)

    assert Path(result.paths["target_written"]).name == "switch_test1.SLDPRT"
    assert any("实际写入名" in warning for warning in result.warnings), result.warnings
    assert any("switch_test1.prt" in warning for warning in result.warnings), result.warnings


def test_import_that_writes_nothing_fails() -> None:
    """P0-1: a stale pre-existing target must never be validated as a fresh pass."""
    case_root = SCRATCH / f"p0-1-{uuid.uuid4().hex[:8]}"
    case_root.mkdir(parents=True, exist_ok=True)
    ref_doc = _fixture("ref_part.json")
    cand_doc = _fixture("candidate_identical.json")

    class _FakeBackend:
        def __init__(self, name: str, *, on_import=None, on_export=None) -> None:
            self.name = name
            self.on_import = on_import
            self.on_export = on_export

        def available(self) -> bool:
            return True

        def capabilities(self) -> dict:
            return {"backend": self.name, "available": True}

        def run(self, job: Job, *, workdir: Path, timeout: float = 600.0) -> JobResult:
            base = dict(
                kind=job.kind,
                backend=self.name,
                app=self.name,
                app_version="fake",
                warnings=[],
                duration_s=0.01,
                exit_code=0,
                raw={},
            )
            if job.kind == "read":
                doc = ref_doc if self.name == "solidworks" else cand_doc
                return JobResult(ok=True, ir=json.loads(json.dumps(doc)), **base)
            if job.kind == "export":
                if self.on_export is not None:
                    outputs = self.on_export(Path(job.output))
                else:
                    out = Path(job.output)
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(b"ISO-10303-21;\nfake exchange\n")
                    outputs = [str(out)]
                return JobResult(ok=True, outputs=outputs, **base)
            if job.kind == "import":
                outputs = self.on_import(Path(job.output)) if self.on_import else []
                return JobResult(ok=True, outputs=outputs, **base)
            return JobResult(ok=False, error=f"unexpected job kind: {job.kind}", **base)

    class _FakeRegistry:
        def __init__(self, sw_backend, nx_backend) -> None:
            self.backends = {"solidworks": sw_backend, "nx": nx_backend}

        def for_format(self, fmt: str):
            return self.backends["solidworks" if fmt.startswith("sld") else "nx"]

        def get(self, name: str):
            return self.backends[name]

    def _run_case(label: str, *, src_name: str, dst_name: str, stale_bytes: bytes | None, sw_be, nx_be) -> tuple[ConversionResult, Path]:
        sub = case_root / label
        sub.mkdir(parents=True, exist_ok=True)
        src = sub / src_name
        src.write_bytes(b"source cad bytes")
        dst = sub / dst_name
        if stale_bytes is not None:
            dst.write_bytes(stale_bytes)
        pipeline = Pipeline(
            workdir=sub / "work",
            outdir=sub / "out",
            registry=_FakeRegistry(sw_be, nx_be),
        )
        res = pipeline.convert(src, dst, force=True, report=True)
        return res, dst

    # 1. Native->native: stale file on disk, import returns ok=True with outputs=[] (writes nothing)
    res_empty_out, _ = _run_case(
        "stale-no-outputs",
        src_name="part.SLDPRT",
        dst_name="part.prt",
        stale_bytes=b"STALE FILE FROM A PREVIOUS RUN",
        sw_be=_FakeBackend("solidworks"),
        nx_be=_FakeBackend("nx", on_import=lambda _p: []),
    )
    assert res_empty_out.ok is False
    assert res_empty_out.verdict == "fail"
    assert res_empty_out.error
    assert res_empty_out.paths.get("target_written") is None
    assert res_empty_out.paths.get("target_sha256") is None

    # 2. Native->native: stale file on disk, import lies with outputs=[str(dst)] without updating it
    res_lying_out, _ = _run_case(
        "stale-lying-outputs",
        src_name="part.SLDPRT",
        dst_name="part.prt",
        stale_bytes=b"STALE FILE FROM A PREVIOUS RUN",
        sw_be=_FakeBackend("solidworks"),
        nx_be=_FakeBackend("nx", on_import=lambda p: [str(p)]),
    )
    assert res_lying_out.ok is False
    assert res_lying_out.verdict == "fail"
    assert "stale" in (res_lying_out.error or "").lower()
    assert res_lying_out.paths.get("target_written") is None
    assert res_lying_out.paths.get("target_sha256") is None

    # 3. Native->native: driver writes a 0-byte empty file
    def _write_zero(p: Path) -> list[str]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"")
        return [str(p)]

    res_zero_bytes, _ = _run_case(
        "zero-byte-file",
        src_name="part.SLDPRT",
        dst_name="part.prt",
        stale_bytes=None,
        sw_be=_FakeBackend("solidworks"),
        nx_be=_FakeBackend("nx", on_import=_write_zero),
    )
    assert res_zero_bytes.ok is False
    assert res_zero_bytes.verdict == "fail"
    assert "empty" in (res_zero_bytes.error or "").lower()

    # 4. Import-only (step->prt) and export-only (sldprt->step) writing nothing over stale dst
    res_import_only, _ = _run_case(
        "import-only-stale",
        src_name="part.step",
        dst_name="part.prt",
        stale_bytes=b"OLD IMPORT TARGET",
        sw_be=_FakeBackend("solidworks"),
        nx_be=_FakeBackend("nx", on_import=lambda _p: []),
    )
    assert res_import_only.ok is False
    assert res_import_only.verdict == "fail"
    assert res_import_only.error

    res_export_only, _ = _run_case(
        "export-only-stale",
        src_name="part.SLDPRT",
        dst_name="part.step",
        stale_bytes=b"OLD EXPORT TARGET",
        sw_be=_FakeBackend("solidworks", on_export=lambda _p: []),
        nx_be=_FakeBackend("nx"),
    )
    assert res_export_only.ok is False
    assert res_export_only.verdict == "fail"
    assert res_export_only.error

    # 5. Positive control A: overwriting stale dst with DIFFERENT content of the EXACT SAME byte length succeeds
    stale_payload = b"OLD_BYTES_123456"
    fresh_payload = b"NEW_BYTES_654321"
    assert len(stale_payload) == len(fresh_payload)

    def _overwrite_same_len(p: Path) -> list[str]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(fresh_payload)
        return [str(p)]

    res_same_len, _ = _run_case(
        "overwrite-same-length",
        src_name="part.SLDPRT",
        dst_name="part.prt",
        stale_bytes=stale_payload,
        sw_be=_FakeBackend("solidworks"),
        nx_be=_FakeBackend("nx", on_import=_overwrite_same_len),
    )
    assert res_same_len.ok is True, res_same_len.error
    assert res_same_len.verdict == "pass"
    assert res_same_len.paths.get("target_sha256") == ir.sha256_of(Path(res_same_len.paths["target_written"]))

    # 6. Positive control B: driver writes to an alternate path listed in outputs[0]
    alt_holder: list[Path] = []

    def _write_alt(p: Path) -> list[str]:
        alt = p.with_name("actual_written_alt.prt")
        alt.parent.mkdir(parents=True, exist_ok=True)
        alt.write_bytes(b"ALTERNATE TARGET CONTENT")
        alt_holder.append(alt)
        return [str(alt)]

    res_alt, _ = _run_case(
        "alternate-output",
        src_name="part.SLDPRT",
        dst_name="part.prt",
        stale_bytes=None,
        sw_be=_FakeBackend("solidworks"),
        nx_be=_FakeBackend("nx", on_import=_write_alt),
    )
    assert res_alt.ok is True, res_alt.error
    assert res_alt.verdict == "pass"
    assert Path(res_alt.paths["target_written"]).resolve() == alt_holder[0].resolve()
    assert res_alt.paths["target_sha256"] == ir.sha256_of(alt_holder[0])


def test_backend_lock_serialises_across_different_run_dirs() -> None:
    """P0-2: two Backend.run() calls with distinct run_dirs must serialise via lockdir."""
    case_root = SCRATCH / f"p0-2-{uuid.uuid4().hex[:8]}"
    case_root.mkdir(parents=True, exist_ok=True)
    lockdir = case_root / "shared-locks"
    child_script = case_root / "slow_driver.py"
    child_script.write_text(
        "import json, os, pathlib, time\n"
        "req = json.loads(pathlib.Path(os.environ['SWNX_REQUEST']).read_text(encoding='utf-8'))\n"
        "tag = (req.get('options') or {}).get('tag', '?')\n"
        "delay = float((req.get('options') or {}).get('delay', 0.4))\n"
        "events = pathlib.Path(req['output'])\n"
        "t0 = time.monotonic()\n"
        "time.sleep(delay)\n"
        "t1 = time.monotonic()\n"
        "with open(events, 'a', encoding='utf-8') as handle:\n"
        "    handle.write(json.dumps({'tag': tag, 'start': t0, 'end': t1}) + '\\n')\n"
        "pathlib.Path(os.environ['SWNX_RESULT']).write_text(\n"
        "    json.dumps({'ok': True, 'kind': req['kind'], 'backend': 'nx'}),\n"
        "    encoding='utf-8',\n"
        ")\n",
        encoding="utf-8",
    )

    class _SlowFakeBackend(Backend):
        name = "nx"
        app = "Fake NX"

        def available(self) -> bool:
            return True

        def app_version(self) -> str:
            return "2406"

        def _command(self, request: Path, workdir: Path) -> list[str]:
            return [sys.executable, str(child_script)]

    events_file = case_root / "events.jsonl"
    run_a = case_root / "run-a" / "nx"
    run_b = case_root / "run-b" / "nx"
    run_c = case_root / "run-c" / "nx"
    backend = _SlowFakeBackend()

    # Use SWNX_LOCKDIR so Backend.run() without explicit lockdir still resolves to shared lockdir
    saved_lockdir = os.environ.get("SWNX_LOCKDIR")
    os.environ["SWNX_LOCKDIR"] = str(lockdir)
    errors: list[Exception] = []
    try:
        def _run_a() -> None:
            backend.run(
                Job("probe", output=str(events_file), options={"tag": "A", "delay": 0.45}),
                workdir=run_a,
                timeout=30.0,
            )

        def _run_b() -> None:
            time.sleep(0.08)
            backend.run(
                Job("probe", output=str(events_file), options={"tag": "B", "delay": 0.15}),
                workdir=run_b,
                timeout=30.0,
            )

        def _run_c_timeout() -> None:
            time.sleep(0.08)
            try:
                backend.run(
                    Job("probe", output=str(events_file), options={"tag": "C", "delay": 0.05}),
                    workdir=run_c,
                    timeout=30.0,
                    lock_timeout=0.15,
                )
            except BackendTimeout as exc:
                errors.append(exc)

        t_a = threading.Thread(target=_run_a)
        t_b = threading.Thread(target=_run_b)
        t_a.start()
        t_b.start()
        t_a.join(timeout=30.0)
        t_b.join(timeout=30.0)

        rows = [json.loads(line) for line in events_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(rows) == 2, rows
        rows.sort(key=lambda r: r["start"])
        assert rows[1]["start"] >= rows[0]["end"] - 0.02, f"runs overlapped despite shared lockdir: {rows}"

        # Now verify short lock_timeout fails promptly while another run holds the lock
        t_a2 = threading.Thread(target=_run_a)
        t_c = threading.Thread(target=_run_c_timeout)
        t_a2.start()
        t_c.start()
        t_c.join(timeout=10.0)
        t_a2.join(timeout=30.0)
        assert len(errors) == 1 and isinstance(errors[0], BackendTimeout), errors
    finally:
        if saved_lockdir is None:
            os.environ.pop("SWNX_LOCKDIR", None)
        else:
            os.environ["SWNX_LOCKDIR"] = saved_lockdir

    # Cross-process exclusion + strict deadline enforcement (never overshoot and succeed at 1.0s)
    ready_file = case_root / "holder.ready"
    holder_script = case_root / "hold_lock.py"
    holder_script.write_text(
        "import sys, time\n"
        "from pathlib import Path\n"
        f"sys.path.insert(0, {str(REPO / 'src')!r})\n"
        "from swnx_switch.lock import backend_lock\n"
        f"with backend_lock('nx', lockdir={str(lockdir)!r}, timeout=10.0):\n"
        f"    Path({str(ready_file)!r}).write_text('held', encoding='utf-8')\n"
        "    time.sleep(1.2)\n",
        encoding="utf-8",
    )
    proc = subprocess.Popen(
        [sys.executable, str(holder_script)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        wait_deadline = time.monotonic() + 10.0
        while not ready_file.exists():
            if proc.poll() is not None:
                raise AssertionError(f"cross-proc lock holder exited early with {proc.returncode}")
            assert time.monotonic() < wait_deadline, "timed out waiting for child to acquire lock"
            time.sleep(0.02)

        t0 = time.monotonic()
        try:
            with backend_lock("nx", lockdir=lockdir, timeout=0.25):
                raise AssertionError("cross-process lock must not be acquired while held")
        except BackendTimeout:
            elapsed = time.monotonic() - t0
            assert elapsed < 0.6, f"BackendTimeout took too long: {elapsed:.2f}s"

        t1 = time.monotonic()
        try:
            with backend_lock("nx", lockdir=lockdir, timeout=0.45):
                raise AssertionError("timeout=0.45 must not overshoot and acquire lock")
        except BackendTimeout:
            elapsed2 = time.monotonic() - t1
            assert elapsed2 < 0.75, f"BackendTimeout overshoot: {elapsed2:.2f}s"
    finally:
        proc.wait(timeout=15.0)


def test_p1_p2_export_pass_readback_fail_cleanup_reports_and_cli() -> None:
    case_root = SCRATCH / f"p1p2-{uuid.uuid4().hex[:8]}"
    case_root.mkdir(parents=True, exist_ok=True)
    ref_doc = _fixture("ref_part.json")
    cand_doc = _fixture("candidate_identical.json")

    class _MockBackend(Backend):
        name = "mock"
        app = "MockCAD"

        def __init__(self, be_name: str, *, mode: str = "ok") -> None:
            self.name = be_name
            self.app = be_name
            self.mode = mode

        def available(self) -> bool:
            return True

        def app_version(self) -> str:
            return "1.0"

        def _command(self, request: Path, workdir: Path) -> list[str]:
            return ["true"]

        def run(self, job: Job, *, workdir: Path, timeout: float = 600.0) -> JobResult:
            base = dict(
                kind=job.kind,
                backend=self.name,
                app=self.app,
                app_version="1.0",
                warnings=[],
                duration_s=0.01,
                exit_code=0,
                raw={},
            )
            if job.kind == "read":
                if self.mode == "read_fail" and self.name == "nx":
                    return JobResult(ok=False, error="readback boom", **base)
                doc = ref_doc if self.name == "solidworks" else cand_doc
                return JobResult(ok=True, ir=json.loads(json.dumps(doc)), **base)
            if job.kind == "export":
                out = Path(job.output)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"PARASOLID;\nfake\n")
                return JobResult(ok=True, outputs=[str(out)], **base)
            if job.kind == "import":
                out = Path(job.output)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"partial-or-converted")
                if self.mode == "import_fail":
                    return JobResult(ok=False, error="import boom", **base)
                return JobResult(ok=True, outputs=[str(out)], **base)
            return JobResult(ok=False, error="bad", **base)

    class _Reg:
        def __init__(self, sw_be, nx_be) -> None:
            self.map = {"solidworks": sw_be, "nx": nx_be}

        def for_format(self, fmt: str):
            return self.map["solidworks" if fmt.startswith("sld") else "nx"]

        def get(self, name: str):
            return self.map[name]

    # 1) timeout validation
    for bad_t in (0, -5, "abc"):
        try:
            Pipeline(workdir=case_root / "w", outdir=case_root / "o", timeout=bad_t)  # type: ignore[arg-type]
        except SwnxError:
            pass
        else:
            raise AssertionError(f"expected SwnxError for timeout={bad_t!r}")

    # 2) Export-only returns verdict='pass' (P1-2) + stage.jsonl + state.json
    src = case_root / "bracket.SLDPRT"
    src.write_bytes(b"sw bytes")
    pipe_ok = Pipeline(
        workdir=case_root / "work",
        outdir=case_root / "out",
        registry=_Reg(_MockBackend("solidworks"), _MockBackend("nx")),
    )
    step_out = case_root / "bracket.step"
    res_exp = pipe_ok.convert(src, step_out, force=True)
    assert res_exp.ok is True and res_exp.verdict == "pass"
    assert (res_exp.run_dir / "stage.jsonl").exists()
    assert (res_exp.run_dir / "state.json").exists()

    # 3) Native->native readback fail sets ok=False and writes report.json (P1-1)
    pipe_rf = Pipeline(
        workdir=case_root / "work",
        outdir=case_root / "out",
        registry=_Reg(_MockBackend("solidworks"), _MockBackend("nx", mode="read_fail")),
    )
    res_rf = pipe_rf.convert(src, case_root / "out1.prt", force=True)
    assert res_rf.ok is False and res_rf.verdict == "fail"
    assert Path(res_rf.paths["report_json"]).exists()

    # 4) keep_intermediate=False cleans up exchange file on failed import AND removes newly-created partial dst
    pipe_if = Pipeline(
        workdir=case_root / "work",
        outdir=case_root / "out",
        registry=_Reg(_MockBackend("solidworks"), _MockBackend("nx", mode="import_fail")),
    )
    partial_dst = case_root / "should_not_remain.prt"
    res_if = pipe_if.convert(src, partial_dst, keep_intermediate=False)
    assert res_if.ok is False
    assert not partial_dst.exists()
    assert not any(a.file and Path(a.file).exists() for a in res_if.attempts)

    # 5) Unknown format inside convert() returns fail instead of raising (P2-7)
    res_bad_ext = pipe_ok.convert(src, case_root / "bad.unknown", force=True)
    assert res_bad_ext.ok is False and res_bad_ext.verdict == "fail"

    # 6) report_near=False suppresses side-by-side copy; same-stem in source dir does NOT warn about source (P2-5)
    same_dir_prt = case_root / "bracket.prt"
    res_near_off = pipe_ok.convert(src, same_dir_prt, force=True, report_near=False)
    assert res_near_off.ok is True
    assert "report_md_near" not in res_near_off.paths
    assert not any("bracket.SLDPRT" in w for w in res_near_off.warnings)

    # 7) CLI --json error output returns exit=1 + valid JSON, and brief renders cleanly
    import io
    from contextlib import redirect_stdout

    buf = io.StringIO()
    with redirect_stdout(buf):
        code = cli.main(["convert", str(case_root / "missing.sldprt"), str(case_root / "out.prt"), "--json"])
    assert code == cli.EXIT_FAIL
    err_payload = json.loads(buf.getvalue())
    assert err_payload["ok"] is False and "not found" in err_payload["error"]

    brief_buf = io.StringIO()
    with redirect_stdout(brief_buf):
        b_code = cli.main(["brief", str(FIXTURES / "ref_part.json")])
    assert b_code == cli.EXIT_OK and "mm" in brief_buf.getvalue()


if __name__ == "__main__":  # pragma: no cover
    failures = 0
    for name, func in sorted(globals().items()):
        if name.startswith("test_") and callable(func):
            try:
                func()
                print(f"ok   {name}")
            except Exception as exc:  # noqa: BLE001 - plain runner
                failures += 1
                print(f"FAIL {name}: {exc}")
    raise SystemExit(1 if failures else 0)
