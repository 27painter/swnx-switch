"""The conversion pipeline: native -> exchange -> native, then verify.

A conversion is five steps, and every one of them can fail on its own:

1. **read the source** into the neutral IR (this is also what the AI layer shows
   the model, and what the verification compares against);
2. **export** the source part to an exchange format from its own application;
3. **import** that file into the other application and **save** the native file;
4. **read the target** back into the IR;
5. **compare** source and target within tolerance and write a report.

Doing (1) and (4) through the *applications'* own APIs rather than by parsing the
exchange file is deliberate: the report then says "SolidWorks says this part is
31.4 cm3 and NX says the imported part is 31.4 cm3", which is the claim a user
actually cares about.  Parsing STEP text would only prove the file is text.

Reliability features that came out of a real user report
-------------------------------------------------------
* **Progress milestones** (``progress`` callback): a 30 s – 5 min conversion must
  not be a black box.  Stages are emitted as ``source_read``, ``export``,
  ``import``, ``target_read``, ``validate``, ``report``.
* **Request validation before any CAD starts**: a target that already exists, a
  same-format source/target pair, or a ``mode`` that contradicts the target
  extension fails in milliseconds instead of after a conversion.
* **``keep_app``**: leave the CAD application running between jobs so the next
  job attaches instead of cold-starting it (the failure mode where SolidWorks
  refuses to start after repeated COM start/stop).
* **Report next to the target**: a copy of ``validation.md`` is written beside
  the produced part, so the user does not have to dig through ``work/``.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import ir, wire
from .backends import BackendRegistry, Job, detect_format, format_owner
from .errors import ConversionError, SwnxError
from .paths import ensure_outdir, ensure_workdir

EXCHANGE_EXT = {"step": ".step", "parasolid": ".x_t"}

#: Progress callback: ``cb(stage, info)``; never raises into the pipeline.
Progress = Callable[[str, dict], None]


@dataclass
class ConversionAttempt:
    exchange: str
    ok: bool = False
    export_ok: bool = False
    import_ok: bool = False
    export_seconds: float = 0.0
    import_seconds: float = 0.0
    file: str | None = None
    error: str | None = None
    log: str | None = None

    def as_dict(self) -> dict:
        return {
            "exchange": self.exchange,
            "ok": self.ok,
            "export_ok": self.export_ok,
            "import_ok": self.import_ok,
            "export_seconds": round(self.export_seconds, 2),
            "import_seconds": round(self.import_seconds, 2),
            "file": self.file,
            "error": self.error,
            "log": self.log,
        }


@dataclass
class ConversionResult:
    ok: bool
    source: Path
    target: Path
    source_format: str
    target_format: str
    run_dir: Path
    reference_ir: dict | None = None
    candidate_ir: dict | None = None
    comparison: dict | None = None
    verdict: str = "unknown"
    attempts: list[ConversionAttempt] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    paths: dict = field(default_factory=dict)
    error: str | None = None
    seconds: float = 0.0

    def summary(self) -> dict:
        return {
            "ok": self.ok,
            "verdict": self.verdict,
            "mode": f"{self.source_format}->{self.target_format}",
            "source": str(self.source),
            "target": str(self.target),
            "target_written": self.paths.get("target_written"),
            "target_sha256": self.paths.get("target_sha256"),
            "run_dir": str(self.run_dir),
            "reference_ir": self.paths.get("reference_ir"),
            "candidate_ir": self.paths.get("candidate_ir"),
            "report_json": self.paths.get("report_json"),
            "report_md": self.paths.get("report_md"),
            "report_md_near": self.paths.get("report_md_near"),
            "report_json_near": self.paths.get("report_json_near"),
            "attempts": [a.as_dict() for a in self.attempts],
            "warnings": self.warnings,
            "error": self.error,
            "seconds": round(self.seconds, 2),
            "comparison": self.comparison,
        }


class Pipeline:
    """Orchestrates drivers, IR sidecars, verification and reporting."""

    def __init__(
        self,
        *,
        workdir: str | os.PathLike | None = None,
        outdir: str | os.PathLike | None = None,
        timeout: float | None = None,
        registry: BackendRegistry | None = None,
    ) -> None:
        self.workdir = ensure_workdir(workdir)
        self.outdir = ensure_outdir(outdir)
        raw_timeout = os.environ.get("SWNX_TIMEOUT") if timeout is None else timeout
        if raw_timeout in (None, ""):
            parsed_timeout = 900.0
        else:
            try:
                parsed_timeout = float(raw_timeout)
            except (TypeError, ValueError) as exc:
                raise SwnxError(f"invalid timeout {raw_timeout!r}: must be a positive number") from exc
        if not math.isfinite(parsed_timeout) or parsed_timeout <= 0:
            raise SwnxError(f"invalid timeout {parsed_timeout!r}: must be > 0")
        self.timeout = parsed_timeout
        self.registry = registry or BackendRegistry()
        # Per-thread active run state so concurrent calls on one Pipeline don't clash.
        self._local = threading.local()

    def _run_attr(self, name: str, default: Any = None) -> Any:
        return getattr(self._local, name, default)

    @property
    def _progress(self) -> Progress | None:
        return getattr(self._local, "progress", None)

    @_progress.setter
    def _progress(self, value: Progress | None) -> None:
        self._local.progress = value

    @property
    def _keep_app(self) -> bool:
        return bool(getattr(self._local, "keep_app", False))

    @_keep_app.setter
    def _keep_app(self, value: bool) -> None:
        self._local.keep_app = bool(value)

    @property
    def _report_dir(self) -> Path | None:
        return getattr(self._local, "report_dir", None)

    @_report_dir.setter
    def _report_dir(self, value: Path | None) -> None:
        self._local.report_dir = value

    def _set_run_state(
        self,
        *,
        progress: Progress | None = None,
        keep_app: bool = False,
        report_dir: Path | None = None,
        report_near: bool = True,
        force: bool = False,
        stage_log: Path | None = None,
        intermediates: list[Path] | None = None,
    ) -> None:
        self._local.progress = progress
        self._local.keep_app = bool(keep_app)
        self._local.report_dir = report_dir
        self._local.report_near = bool(report_near)
        self._local.force = bool(force)
        self._local.stage_log = stage_log
        self._local.intermediates = intermediates if intermediates is not None else []

    def _clear_run_state(self) -> None:
        for attr in ("progress", "keep_app", "report_dir", "report_near", "force", "stage_log", "intermediates"):
            if hasattr(self._local, attr):
                delattr(self._local, attr)

    # ------------------------------------------------------------------ #
    # reading
    # ------------------------------------------------------------------ #
    def read(
        self,
        path: str | os.PathLike,
        *,
        via: str | None = None,
        label: str = "read",
        keep_app: bool = False,
    ) -> dict:
        """Read any supported file into the IR.

        Native files go straight to their own application.  Exchange files
        (STEP/Parasolid) are imported into a temporary native part by ``via``
        (default: whichever app is available), because both applications can
        describe a STEP file far better than any Python parser in this repo can.
        """
        source = Path(path).resolve()
        if not source.exists():
            raise SwnxError(f"input file not found: {source}")
        if not source.is_file():
            raise SwnxError(f"input path is not a file: {source}")
        self._set_run_state(keep_app=bool(keep_app))
        try:
            fmt = detect_format(source)
            if fmt in ("step", "parasolid"):
                backend = self._pick_backend(via)
                run_dir = self._run_dir(f"{label}-import")
                native = run_dir / f"{source.stem}.{'prt' if backend.name == 'nx' else 'SLDPRT'}"
                native_fmt = "prt" if backend.name == "nx" else "sldprt"
                before_native = _file_fingerprint(native)
                result = backend.run(
                    Job(
                        "import",
                        input=str(source),
                        output=str(native),
                        format=native_fmt,
                        options=self._options(),
                    ),
                    workdir=run_dir / backend.name,
                    timeout=self.timeout,
                )
                result.require_ok()
                written_native, prov_err = _verify_written_output(native, before_native, result.outputs)
                if written_native is None:
                    raise ConversionError(prov_err or "driver reported success but no file was written")
                doc = self._read_native(backend, written_native, run_dir)
                doc["source"]["original_path"] = str(source)
                doc["source"]["via"] = f"{source.suffix} imported into {native_fmt}"
                return doc

            backend = self.registry.for_format(fmt)
            run_dir = self._run_dir(label)
            return self._read_native(backend, source, run_dir)
        finally:
            self._clear_run_state()

    def _read_native(self, backend, path: Path, run_dir: Path) -> dict:
        result = backend.run(
            Job("read", input=str(path), output=None, format=None, options=self._options()),
            workdir=run_dir / backend.name,
            timeout=self.timeout,
        )
        result.require_ok()
        doc = result.ir
        if not isinstance(doc, dict):
            raise SwnxError(f"{backend.name} returned no IR for {path}")
        problems = ir.validate(doc)
        if problems:
            raise SwnxError(
                f"{backend.name} returned a malformed IR for {path}",
                detail="; ".join(problems),
                hint=f"driver log: {result.log}",
            )
        for warning in result.warnings:
            ir.warn(doc, warning)
        doc.setdefault("diagnostics", {}).setdefault("driver", {})["log"] = result.log
        return doc

    # ------------------------------------------------------------------ #
    # conversion
    # ------------------------------------------------------------------ #
    def convert(
        self,
        source: str | os.PathLike,
        target: str | os.PathLike,
        *,
        mode: str = "auto",
        step_variant: str = "ap242",
        force: bool = False,
        keep_intermediate: bool = True,
        tolerances: dict | None = None,
        report: bool = True,
        task: str | None = None,
        keep_app: bool = False,
        preflight: bool = False,
        report_dir: str | os.PathLike | None = None,
        report_near: bool = True,
        progress: Progress | None = None,
    ) -> ConversionResult:
        started = time.time()
        src = Path(source).resolve()
        dst = Path(target).resolve()
        preexisting_dst = dst.exists()
        raw_src_fmt = src.suffix.lower().lstrip(".") or "unknown"
        raw_dst_fmt = dst.suffix.lower().lstrip(".") or "unknown"
        result = ConversionResult(
            ok=False,
            source=src,
            target=dst,
            source_format=raw_src_fmt,
            target_format=raw_dst_fmt,
            run_dir=self.workdir,
            paths={},
        )
        intermediates: list[Path] = []
        self._set_run_state(
            progress=progress,
            keep_app=bool(keep_app),
            report_dir=Path(report_dir).resolve() if report_dir else None,
            report_near=bool(report_near),
            force=bool(force),
            intermediates=intermediates,
        )

        run_dir_created = False
        try:
            src_fmt = detect_format(src)
            dst_fmt = detect_format(dst)
            result.source_format = src_fmt
            result.target_format = dst_fmt
            self._validate_request(src, dst, src_fmt, dst_fmt, mode, force, step_variant=step_variant)
            dst.parent.mkdir(parents=True, exist_ok=True)
            run_dir = self._run_dir(f"convert-{src_fmt}-to-{dst_fmt}")
            run_dir_created = True
            result.run_dir = run_dir
            self._local.stage_log = run_dir / "stage.jsonl"
            self._emit("request_validated", source=src_fmt, target=dst_fmt, mode=mode)

            if preflight:
                self._preflight(src_fmt, dst_fmt)

            written_target: Path | None = None
            if src_fmt in ("step", "parasolid"):
                written_target = self._import_only(src, dst, dst_fmt, step_variant, run_dir, result)
            elif dst_fmt in ("step", "parasolid"):
                written_target = self._export_only(src, src_fmt, dst, dst_fmt, step_variant, run_dir, result)
            else:
                written_target = self._native_to_native(
                    src, dst, src_fmt, dst_fmt, mode, step_variant, run_dir, result, keep_intermediate
                )

            if result.ok and written_target is not None and written_target.exists():
                self._resolve_written_target(result, actual_override=written_target)
                self._warn_sibling_files(result)
                written = Path(result.paths.get("target_written") or written_target)
                try:
                    result.paths["target_sha256"] = ir.sha256_of(written)
                except OSError as exc:  # pragma: no cover - unreadable target
                    result.warnings.append(f"could not hash the target: {exc}")
            result.seconds = round(time.time() - started, 3)
            self._verify(result, tolerances=tolerances, report=report, task=task)
            result.seconds = round(time.time() - started, 3)
        except SwnxError as exc:
            result.error = exc.message
            result.warnings.extend(filter(None, [exc.detail, exc.hint]))
            result.ok = False
            result.verdict = "fail"
            result.seconds = round(time.time() - started, 3)
            if report and run_dir_created and "report_json" not in result.paths:
                self._write_report(result, task=task)
        except Exception as exc:
            result.error = f"unexpected {type(exc).__name__}: {exc}"
            result.ok = False
            result.verdict = "fail"
            result.seconds = round(time.time() - started, 3)
            if report and run_dir_created and "report_json" not in result.paths:
                self._write_report(result, task=task)
        finally:
            if not keep_intermediate:
                for attempt in result.attempts:
                    if attempt.file and Path(attempt.file) != src and Path(attempt.file) != dst:
                        try:
                            Path(attempt.file).unlink(missing_ok=True)
                        except OSError:
                            pass
                for item in intermediates:
                    if item != src and item != dst:
                        try:
                            item.unlink(missing_ok=True)
                        except OSError:
                            pass
            if not preexisting_dst and not result.ok and dst.exists() and dst.is_file():
                try:
                    dst.unlink(missing_ok=True)
                except OSError as exc:
                    result.warnings.append(f"could not remove partial target {dst.name}: {exc}")
            result.warnings = list(dict.fromkeys(w for w in result.warnings if w))
            if run_dir_created:
                self._write_run_state(result)
            self._clear_run_state()
        if result.ok:
            self._emit("done", verdict=result.verdict, seconds=result.seconds)
        return result

    # -- the three shapes of a conversion --------------------------------- #
    def _native_to_native(
        self, src, dst, src_fmt, dst_fmt, mode, step_variant, run_dir, result, keep_intermediate: bool = True
    ) -> Path | None:
        src_backend = self.registry.for_format(src_fmt)
        dst_backend = self.registry.for_format(dst_fmt)
        result.reference_ir = self._dump_ir(src_backend, src, run_dir, "source", result)
        result.paths["reference_ir"] = str(run_dir / "ir-source.json")
        self._emit("source_read", app=src_backend.name)

        exchanges = choose_exchanges(mode, src_fmt, dst_fmt)
        produced_target: Path | None = None
        for exchange in exchanges:
            attempt = ConversionAttempt(exchange=exchange)
            exchange_file = run_dir / f"exchange-{exchange}{EXCHANGE_EXT[exchange]}"
            self._track_intermediate(exchange_file)
            attempt.file = str(exchange_file)
            try:
                before_ex = _file_fingerprint(exchange_file)
                exported = src_backend.run(
                    Job(
                        "export",
                        input=str(src),
                        output=str(exchange_file),
                        format=exchange,
                        options=self._options({"step_variant": step_variant}),
                    ),
                    workdir=run_dir / src_backend.name,
                    timeout=self.timeout,
                )
                attempt.export_ok = exported.ok
                attempt.export_seconds = exported.duration_s
                attempt.log = exported.log
                result.warnings.extend(f"export {exchange}: {w}" for w in exported.warnings)
                self._emit(
                    "export",
                    exchange=exchange,
                    ok=exported.ok,
                    seconds=round(exported.duration_s, 2),
                    error=exported.error,
                )
                if not exported.ok:
                    attempt.error = exported.error or "export failed"
                    result.attempts.append(attempt)
                    continue
                # Trust the file the driver actually wrote: when a driver falls
                # back (e.g. NX writes a metadata-only STEP and switches to
                # Parasolid) the useful artefact is the one in ``outputs``, not
                # the path we asked for.
                exported_path, ex_err = _verify_written_output(exchange_file, before_ex, exported.outputs)
                if exported_path is None:
                    attempt.export_ok = False
                    attempt.error = ex_err or "driver reported success but no exchange file was written"
                    result.attempts.append(attempt)
                    continue
                attempt.file = str(exported_path)
                self._track_intermediate(exported_path)
                before_dst = _file_fingerprint(dst)
                imported = dst_backend.run(
                    Job(
                        "import",
                        input=str(exported_path),
                        output=str(dst),
                        format=dst_fmt,
                        options=self._options(),
                    ),
                    workdir=run_dir / dst_backend.name,
                    timeout=self.timeout,
                )
                attempt.import_ok = imported.ok
                attempt.import_seconds = imported.duration_s
                attempt.log = imported.log or attempt.log
                result.warnings.extend(f"import {exchange}: {w}" for w in imported.warnings)
                self._emit(
                    "import",
                    exchange=exchange,
                    ok=imported.ok,
                    seconds=round(imported.duration_s, 2),
                    error=imported.error,
                )
                if not imported.ok:
                    attempt.error = imported.error or "import failed"
                    result.attempts.append(attempt)
                    continue
                written_target, prov_err = _verify_written_output(dst, before_dst, imported.outputs)
                if written_target is None:
                    attempt.import_ok = False
                    attempt.error = prov_err or "driver reported success but no file was written"
                    result.attempts.append(attempt)
                    continue
                produced_target = written_target
                attempt.ok = True
                result.attempts.append(attempt)
                break
            except SwnxError as exc:
                attempt.error = exc.message
                result.attempts.append(attempt)
                continue

        if not any(a.ok for a in result.attempts) or produced_target is None:
            tried = ", ".join(a.exchange for a in result.attempts) or "none"
            last_err = next((a.error for a in reversed(result.attempts) if a.error), None)
            result.error = (
                f"no exchange route succeeded ({tried}): {last_err}"
                if last_err
                else f"no exchange route succeeded ({tried})"
            )
            result.ok = False
            result.verdict = "fail"
            return None
        result.ok = True

        try:
            candidate = self._read_native(dst_backend, produced_target, run_dir)
            result.candidate_ir = candidate
            result.paths["candidate_ir"] = str(ir.dump(candidate, run_dir / "ir-target.json"))
            self._emit("target_read", app=dst_backend.name)
        except SwnxError as exc:
            result.warnings.append(f"could not read the converted part back: {exc.message}")

        if not keep_intermediate:
            for attempt in result.attempts:
                if attempt.file and Path(attempt.file).exists():
                    Path(attempt.file).unlink(missing_ok=True)
        return produced_target

    def _import_only(self, src, dst, dst_fmt, step_variant, run_dir, result) -> Path | None:
        dst_backend = self.registry.for_format(dst_fmt)
        before_dst = _file_fingerprint(dst)
        imported = dst_backend.run(
            Job(
                "import",
                input=str(src),
                output=str(dst),
                format=dst_fmt,
                options=self._options({"step_variant": step_variant}),
            ),
            workdir=run_dir / dst_backend.name,
            timeout=self.timeout,
        )
        imported.require_ok()
        written_target, prov_err = _verify_written_output(dst, before_dst, imported.outputs)
        if written_target is None:
            err_msg = prov_err or "driver reported success but no file was written"
            result.attempts.append(
                ConversionAttempt(
                    exchange=src.suffix.lstrip("."),
                    ok=False,
                    import_ok=False,
                    import_seconds=imported.duration_s,
                    file=str(src),
                    error=err_msg,
                    log=imported.log,
                )
            )
            result.error = err_msg
            result.ok = False
            result.verdict = "fail"
            return None
        self._emit("import", exchange=src.suffix.lstrip("."), ok=True, seconds=round(imported.duration_s, 2))
        result.ok = True
        result.attempts.append(
            ConversionAttempt(exchange=src.suffix.lstrip("."), ok=True, import_ok=True, import_seconds=imported.duration_s, file=str(src), log=imported.log)
        )
        candidate = self._read_native(dst_backend, written_target, run_dir)
        result.candidate_ir = candidate
        result.paths["candidate_ir"] = str(ir.dump(candidate, run_dir / "ir-target.json"))
        self._emit("target_read", app=dst_backend.name)
        result.warnings.append("source is an exchange format: no independent reference part, so property comparison is informational only")
        return written_target

    def _export_only(self, src, src_fmt, dst, dst_fmt, step_variant, run_dir, result) -> Path | None:
        src_backend = self.registry.for_format(src_fmt)
        result.reference_ir = self._dump_ir(src_backend, src, run_dir, "source", result)
        result.paths["reference_ir"] = str(run_dir / "ir-source.json")
        self._emit("source_read", app=src_backend.name)
        before_dst = _file_fingerprint(dst)
        exported = src_backend.run(
            Job(
                "export",
                input=str(src),
                output=str(dst),
                format=dst_fmt,
                options=self._options({"step_variant": step_variant, "export_only": True}),
            ),
            workdir=run_dir / src_backend.name,
            timeout=self.timeout,
        )
        exported.require_ok()
        written_target, prov_err = _verify_written_output(dst, before_dst, exported.outputs)
        if written_target is None:
            err_msg = prov_err or "driver reported success but no file was written"
            result.attempts.append(
                ConversionAttempt(
                    exchange=dst_fmt,
                    ok=False,
                    export_ok=False,
                    export_seconds=exported.duration_s,
                    file=str(dst),
                    error=err_msg,
                    log=exported.log,
                )
            )
            result.error = err_msg
            result.ok = False
            result.verdict = "fail"
            return None
        self._emit("export", exchange=dst_fmt, ok=True, seconds=round(exported.duration_s, 2))
        result.ok = True
        result.attempts.append(
            ConversionAttempt(exchange=dst_fmt, ok=True, export_ok=True, export_seconds=exported.duration_s, file=str(written_target), log=exported.log)
        )
        result.warnings.append("target is an exchange format: the parametric history is not carried, only the B-Rep")
        return written_target

    # ------------------------------------------------------------------ #
    # post-flight: the file that actually landed on disk
    # ------------------------------------------------------------------ #
    def _resolve_written_target(
        self, result: ConversionResult, *, actual_override: Path | None = None
    ) -> None:
        """Record the on-disk spelling of the target and warn when it differs.

        Windows is case-insensitive, so asking for ``part.sldprt`` may produce
        ``part.SLDPRT``; a script that greps the exact requested name then fails
        for a reason that has nothing to do with the conversion.
        """
        target = result.target
        base = actual_override if actual_override is not None else target
        actual = base
        try:
            for entry in base.parent.iterdir():
                if entry.name.lower() == base.name.lower():
                    actual = entry
                    break
        except OSError:  # pragma: no cover - unreadable output directory
            pass
        result.paths["target_written"] = str(actual)
        if not _same_path_target(actual, target):
            result.warnings.append(
                f"目标实际写入路径是 {actual}（请求的是 {target}）"
            )
        elif actual.name != target.name:
            result.warnings.append(
                f"目标实际写入名是 {actual.name}（请求的是 {target.name}；Windows 不区分大小写，脚本按名字匹配时注意）"
            )

    def _warn_sibling_files(self, result: ConversionResult) -> None:
        """Warn about same-stem files with another CAD extension.

        A folder where ``switch_test1.prt`` (a previous run) sits beside the new
        ``switch_test1.SLDPRT`` is the easiest way to open the wrong file.
        """
        target = Path(result.paths.get("target_written") or result.target)
        try:
            for entry in target.parent.iterdir():
                if not entry.is_file() or entry == target:
                    continue
                if _same_path_target(entry, result.source):
                    continue
                if entry.stem.lower() != target.stem.lower():
                    continue
                if entry.suffix.lower() == target.suffix.lower():
                    continue
                result.warnings.append(
                    f"同目录还有同名不同后缀的文件: {entry.name}（可能是上一次转换的旧产物，别点错）"
                )
        except OSError:  # pragma: no cover - unreadable output directory
            pass

    # ------------------------------------------------------------------ #
    # verification + reporting
    # ------------------------------------------------------------------ #
    def _verify(self, result: ConversionResult, *, tolerances: dict | None, report: bool, task: str | None) -> None:
        if not result.ok:
            result.verdict = "fail"
            if report and "report_json" not in result.paths:
                self._write_report(result, task=task)
            return
        if result.target_format in ("step", "parasolid"):
            result.verdict = "pass"
            result.ok = True
            self._emit("validated", verdict=result.verdict)
            if report:
                self._write_report(result, task=task)
            return
        if not result.candidate_ir:
            result.verdict = "fail"
            result.ok = False
            result.error = result.error or "could not read converted part back into IR"
            if report:
                self._write_report(result, task=task)
            return
        if not result.reference_ir:
            result.verdict = "warn"
            self._emit("validated", verdict=result.verdict)
            if report:
                self._write_report(result, task=task)
            return
        try:
            from .validate import compare  # noqa: PLC0415 - optional layer during development
        except ImportError:
            result.verdict = "unverified"
            result.warnings.append("validation layer is not installed (src/swnx_switch/validate.py missing)")
            return
        self._emit("validate")
        comparison = compare(result.reference_ir, result.candidate_ir, tolerances=tolerances)
        result.comparison = comparison
        result.verdict = comparison.get("verdict", "unknown")
        result.ok = result.verdict in ("pass", "warn")
        self._emit("validated", verdict=result.verdict)
        if report:
            self._write_report(result, task=task)

    def _write_report(self, result: ConversionResult, *, task: str | None) -> None:
        self._emit("report")
        meta = {
            "source": str(result.source),
            "target": result.paths.get("target_written") or str(result.target),
            "target_sha256": result.paths.get("target_sha256"),
            "mode": f"{result.source_format} -> {result.target_format}",
            "task": task,
            "attempts": [a.as_dict() for a in result.attempts],
            "warnings": result.warnings,
            "run_dir": str(result.run_dir),
            "seconds": round(result.seconds, 2),
        }
        report_json = result.run_dir / "report.json"
        payload = {
            "schema": "swnx.convert-report/1",
            "ok": result.ok,
            "verdict": result.verdict,
            "meta": meta,
            "comparison": result.comparison,
        }
        report_json.write_text(wire.dumps(payload, indent=2) + "\n", encoding="utf-8", newline="\n")
        result.paths["report_json"] = str(report_json)
        if result.comparison is None:
            return
        try:
            from .report import write_report  # noqa: PLC0415
        except ImportError:
            return
        try:
            written = write_report(result.comparison, meta, out_dir=result.run_dir, stem="validation")
        except Exception as exc:  # a broken report must not lose the conversion
            result.warnings.append(f"report renderer failed: {exc}")
            return
        if isinstance(written, dict):
            for key in ("markdown", "json"):
                if written.get(key):
                    result.paths[f"report_{'md' if key == 'markdown' else 'json'}"] = str(written[key])
        elif written:
            result.paths["report_md"] = str(written)

        if not self._run_attr("report_near", True):
            return

        # A copy beside the produced part: a user should not have to dig into
        # work/<run-id>/ to find out whether the conversion was good (report P2-1).
        target_path = Path(result.paths.get("target_written") or result.target).resolve()
        near_dir = self._run_attr("report_dir") or target_path.parent
        near_dir.mkdir(parents=True, exist_ok=True)
        stem = _near_report_stem(near_dir, target_path)
        for key, suffix in (("report_md_near", ".validation.md"), ("report_json_near", ".validation.json")):
            source_path = result.paths.get("report_md" if suffix.endswith(".md") else "report_json")
            if not source_path:
                continue
            try:
                destination = near_dir / f"{stem}{suffix}"
                shutil.copyfile(source_path, destination)
                result.paths[key] = str(destination)
            except OSError as exc:  # pragma: no cover - unwritable target dir
                result.warnings.append(f"could not copy the report next to the target: {exc}")

    # ------------------------------------------------------------------ #
    # request validation / preflight
    # ------------------------------------------------------------------ #
    def _validate_request(
        self,
        src: Path,
        dst: Path,
        src_fmt: str,
        dst_fmt: str,
        mode: str,
        force: bool,
        *,
        step_variant: str = "ap242",
    ) -> None:
        """Fail in milliseconds for requests that cannot possibly work.

        Everything here used to surface only after both CAD applications had
        started (report P2-2), which turns a typo into a two-minute wait.
        """
        if not src.exists():
            raise SwnxError(f"source file not found: {src}")
        if not src.is_file():
            raise SwnxError(f"source path is not a file: {src}")
        if dst.exists() and dst.is_dir():
            raise ConversionError(f"target path is a directory: {dst}")
        if dst.name != dst.name.rstrip():
            raise ConversionError(f"target filename has trailing whitespace: {dst.name!r}")
        try:
            same_target = _same_path_target(src, dst) or (dst.exists() and os.path.samefile(src, dst))
        except OSError:
            same_target = _same_path_target(src, dst)
        if same_target:
            raise ConversionError("source and target are the same file", hint="choose a different target path")
        if dst.exists() and not force:
            raise ConversionError(f"target already exists: {dst}", hint="pass force=true / --force to overwrite")
        if src_fmt == dst_fmt:
            raise ConversionError(
                f"source and target are both {src_fmt}; there is nothing to convert",
                hint="target must be a different format (e.g. .sldprt -> .prt)",
            )
        if src_fmt in ("step", "parasolid") and dst_fmt in ("step", "parasolid"):
            raise ConversionError("source and target are both exchange formats; nothing to convert")
        if mode not in ("auto", *EXCHANGE_EXT):
            raise ConversionError(f"unknown conversion mode {mode!r}", hint="mode: auto | step | parasolid")
        if step_variant not in ("ap203", "ap214", "ap242"):
            raise ConversionError(f"unknown step_variant {step_variant!r}", hint="step_variant: ap203 | ap214 | ap242")
        if dst_fmt in EXCHANGE_EXT and mode != "auto" and mode != dst_fmt:
            raise ConversionError(
                f"mode={mode} cannot produce a .{EXCHANGE_EXT[dst_fmt].lstrip('.')} target",
                hint=f"use mode={dst_fmt} or mode=auto",
            )

    def _preflight(self, src_fmt: str, dst_fmt: str) -> None:
        """Ask each involved driver for a *deep* probe before doing any work.

        A deep probe only reports what the driver can actually do; it is the
        cheapest way to turn "starts, runs for 90 s, fails" into "fails in 5 s
        with the reason" (report P0-2/P0-3).
        """
        from .backends.base import format_owner  # noqa: PLC0415

        wanted = {format_owner(src_fmt), format_owner(dst_fmt)} - {None}
        for name in sorted(wanted):
            backend = self.registry.get(name)
            if not backend.available():
                raise SwnxError(
                    f"preflight: {name} is not available",
                    hint="run `swnx-switch probe --deep` for details",
                )
            try:
                probe = backend.run(
                    # keep_app: a successful deep probe should leave the instance it
                    # started for the conversion that follows, otherwise preflight
                    # pays for one cold start and the conversion pays for another.
                    Job("probe", options={"deep": True, "keep_app": True}),
                    workdir=self.workdir / f"preflight-{name}",
                    timeout=min(self.timeout, 180.0),
                )
            except SwnxError as exc:
                raise SwnxError(f"preflight: {name} is not usable: {exc.message}") from exc
            if not probe.ok:
                raise SwnxError(
                    f"preflight: {name} is not usable: {probe.error}",
                    hint=f"driver log: {probe.log}",
                )
            self._emit("preflight", backend=name, ok=True)

    # ------------------------------------------------------------------ #
    # helpers
    # ------------------------------------------------------------------ #
    def _track_intermediate(self, path: Path) -> None:
        items = self._run_attr("intermediates")
        if isinstance(items, list) and path not in items:
            items.append(path)

    def _write_run_state(self, result: ConversionResult) -> None:
        state_file = result.run_dir / "state.json"
        try:
            state_file.write_text(
                wire.dumps(
                    {
                        "schema": "swnx.run-state/1",
                        "ok": result.ok,
                        "verdict": result.verdict,
                        "seconds": result.seconds,
                        "error": result.error,
                        "source": str(result.source),
                        "target": str(result.target),
                        "paths": result.paths,
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
                newline="\n",
            )
        except OSError:
            pass

    def _emit(self, stage: str, **info: Any) -> None:
        stage_log = self._run_attr("stage_log")
        if isinstance(stage_log, Path):
            try:
                entry = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "stage": stage, **info}
                with open(stage_log, "a", encoding="utf-8", newline="\n") as handle:
                    handle.write(wire.dumps(entry) + "\n")
            except OSError:
                pass
        progress = self._run_attr("progress")
        if progress is None:
            return
        try:
            progress(stage, dict(info))
        except Exception:  # pragma: no cover - a bad callback must not break conversion
            pass

    def _options(self, extra: dict | None = None) -> dict:
        options = dict(extra or {})
        if self._run_attr("keep_app", False):
            options["keep_app"] = True
        if self._run_attr("force", False):
            options["force"] = True
        return options

    def _dump_ir(self, backend, path: Path, run_dir: Path, label: str, result: ConversionResult) -> dict:
        """Read a native part into the IR and keep the JSON next to the run."""
        doc = self._read_native(backend, path, run_dir)
        ir.dump(doc, run_dir / f"ir-{label}.json")
        return doc

    def _pick_backend(self, via: str | None):
        if via:
            return self.registry.get(via)
        for name in ("solidworks", "nx"):
            backend = self.registry.get(name)
            if backend.available():
                return backend
        raise SwnxError("neither SolidWorks nor NX is available to import an exchange file")

    def _run_dir(self, label: str) -> Path:
        stamp = time.strftime("%Y%m%d-%H%M%S")
        path = self.workdir / f"{label}-{stamp}-{uuid.uuid4().hex[:6]}"
        path.mkdir(parents=True, exist_ok=True)
        return path


def _near_report_stem(near_dir: Path, target_path: Path) -> str:
    """Avoid clobbering a sibling target's validation report when stems match across formats."""
    default_stem = target_path.stem
    existing_json = near_dir / f"{default_stem}.validation.json"
    if existing_json.exists():
        try:
            prev = json.loads(existing_json.read_text(encoding="utf-8-sig"))
            prev_target = (prev.get("meta") or {}).get("target")
            if prev_target and Path(prev_target).name.lower() != target_path.name.lower():
                ext = target_path.suffix.lstrip(".") or "target"
                return f"{default_stem}.{ext}"
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            pass
    return default_stem


def _file_fingerprint(path: Path) -> tuple[int, int, str | None] | None:
    """Snapshot size, mtime_ns and content digest so stale files cannot spoof writes."""
    try:
        st = path.stat()
    except OSError:
        return None
    if not path.is_file():
        return None
    digest: str | None = None
    if 0 < st.st_size < (256 << 20):
        try:
            digest = ir.sha256_of(path)
        except OSError:
            digest = None
    return (st.st_size, st.st_mtime_ns, digest)


def _same_path_target(a: Path, b: Path) -> bool:
    """True when two Paths refer to the same file slot (case-insensitive on Windows)."""
    try:
        if os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve())):
            return True
    except OSError:
        pass
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _verify_written_output(
    requested: Path,
    before: tuple[int, int, str | None] | None,
    outputs: list[str] | None,
) -> tuple[Path | None, str | None]:
    """Verify the driver actually wrote a non-empty file during this run."""
    reported: Path | None = None
    if outputs and outputs[0]:
        try:
            reported = Path(outputs[0]).resolve()
        except OSError:
            reported = Path(outputs[0])
    if reported is not None and not _same_path_target(reported, requested):
        try:
            if reported.is_file():
                if reported.stat().st_size <= 0:
                    return None, f"driver reported success but wrote an empty file: {reported}"
                return reported, None
        except OSError:
            pass

    after = _file_fingerprint(requested)
    if after is None:
        return None, "driver reported success but no file was written"
    if after[0] <= 0:
        return None, f"driver reported success but wrote an empty file: {requested}"
    if before is not None and after == before:
        return (
            None,
            f"driver reported success but target file was not updated (stale pre-existing file): {requested}",
        )
    chosen = reported if (reported is not None and reported.is_file()) else requested
    return chosen, None


def choose_exchanges(mode: str, src_fmt: str, dst_fmt: str) -> list[str]:
    """Exchange formats to try, in order.

    ``auto`` is deliberately asymmetric once NX is involved: NX's *batch* STEP
    translator is unreliable (on NX 2406 it writes a metadata-only STEP and
    imports zero bodies, because the STEP translator needs a licence/feature the
    batch session does not have).  Parasolid needs no translator at all — it is
    NX's own kernel format — so every route through NX tries Parasolid first and
    keeps STEP as the fallback.  Pairs that do not involve NX still prefer STEP,
    which carries names, colours and PMI that Parasolid does not.

    An explicit ``mode`` always wins: the user asked for that format, so trying
    the other one first would be second-guessing them.
    """
    if mode == "auto":
        if format_owner(src_fmt) == "nx" or format_owner(dst_fmt) == "nx":
            return ["parasolid", "step"]
        return ["step", "parasolid"]
    if mode in EXCHANGE_EXT:
        return [mode]
    raise ConversionError(f"unknown conversion mode {mode!r}", hint="mode: auto | step | parasolid")


def probe_environment(deep: bool = False, timeout: float = 180.0) -> dict:
    """Full environment report used by ``swnx-switch probe`` and the MCP layer.

    ``deep=True`` runs a ``probe`` job in each available driver: that is the only
    honest way to answer "can this application actually start right now" — the
    shallow check only proves the executable and ProgID exist (report P1-3).

    Backends that implement an honest tri-state (``capabilities(deep=True)``, see
    :mod:`swnx_switch.backends.sw`) are asked directly; the others get a plain
    ``probe`` job whose payload is attached as ``deep_probe``.
    """
    from .paths import describe_environment  # noqa: PLC0415

    env = describe_environment()
    registry = BackendRegistry()
    backends: list[dict] = []
    for name in ("nx", "solidworks"):
        try:
            backend = registry.get(name)
        except SwnxError as exc:  # pragma: no cover - broken install
            backends.append({"backend": name, "available": False, "error": exc.message})
            continue
        info: dict | None = None
        if deep:
            try:
                info = backend.capabilities(deep=True)  # type: ignore[call-arg]
            except TypeError:
                info = None
        if info is None:
            info = backend.capabilities()
            if deep and info.get("available"):
                try:
                    probe = backend.run(
                        Job("probe", options={"deep": True}),
                        workdir=ensure_workdir() / f"probe-{name}",
                        timeout=timeout,
                    )
                    info["deep_probe"] = {
                        "ok": probe.ok,
                        "seconds": round(probe.duration_s, 2),
                        "error": probe.error,
                        "log": probe.log,
                        "payload": probe.raw.get("probe") if isinstance(probe.raw, dict) else None,
                    }
                except SwnxError as exc:  # pragma: no cover - driver start failure
                    info["deep_probe"] = {"ok": False, "error": exc.message}
        backends.append(info)
    env["backends"] = backends
    env["deep"] = bool(deep)
    try:
        from . import __version__

        env["swnx_switch"] = __version__
    except Exception:  # pragma: no cover - version is cosmetic
        pass
    return env


def supported_pairs() -> list[dict]:
    """Which (source, target) pairs are meaningful, for docs and tool schemas."""
    return [
        {"source": "sldprt", "target": "prt", "route": "SolidWorks -> STEP/Parasolid -> NX"},
        {"source": "prt", "target": "sldprt", "route": "NX -> STEP/Parasolid -> SolidWorks"},
        {"source": "sldprt", "target": "step|parasolid", "route": "SolidWorks export"},
        {"source": "prt", "target": "step|parasolid", "route": "NX export"},
        {"source": "step|parasolid", "target": "sldprt|prt", "route": "import into the target app"},
    ]


def detect_direction(source: str | os.PathLike, target: str | os.PathLike) -> str:
    src, dst = detect_format(source), detect_format(target)
    return f"{format_owner(src) or 'exchange'}->{format_owner(dst) or 'exchange'}"


__all__ = [
    "Pipeline",
    "ConversionResult",
    "ConversionAttempt",
    "choose_exchanges",
    "probe_environment",
    "supported_pairs",
    "detect_direction",
]
