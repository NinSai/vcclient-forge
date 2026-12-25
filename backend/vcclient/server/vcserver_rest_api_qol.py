"""QOL API: drag-drop install (6), diagnostics (13), update banner (18).

Parent wiring (vcserver_rest_api.py, next to RestAPIBackup):
    from vcclient.server.vcserver_rest_api_qol import RestAPIQol
    app_fastapi.include_router(RestAPIQol().router)
Frontend wiring: mount <DropInstall /> and <UpdateBanner /> near the top
of Controls/App (outside any LazyPanel, like RecoveryBanner) and
<DiagnosticsPanel /> in a LazyPanel. Labels are literal English for now;
parent may move them into ui.svelte.ts i18n (forge.* keys).

Endpoints:
  POST /api/domain/qol/drop-install   multipart files[] (+rights_confirmed,
                                      name) -> 202 job; upload streams to a
                                      capped temp staging dir, validation is
                                      synchronous, conversion runs in a thread
  GET  /api/domain/qol/drop-install/{job_id}
  GET  /api/domain/qol/diagnostics    {text, ...} copyable report (no secrets)
  GET  /api/domain/qol/diagnostics.txt  same report as a .txt download
  GET  /api/domain/qol/update         cached/opt-out GitHub release check
  POST /api/domain/qol/update/check   explicit check now (bypasses cache/opt-out)
  POST /api/domain/qol/update/dismiss {version} dismiss that version only
  PUT  /api/domain/qol/update/settings {update_check_enabled} opt-out toggle

Prefs (opt-out, dismissed version, release cache) persist in qol.json next
to vc_conf.json; FORGE_QOL_CONFIG_PATH overrides it (tests). The OBS
password file is never read; diagnostics sanitize like backups plus
value-level redaction (see domain/qol.py).
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, Response, UploadFile
from pydantic import BaseModel

from vcclient.const import LOG_FILE, VERSION
from vcclient.domain import qol
from vcclient.domain.backup import _atomic_write_json
from vcclient.logger import logger
from vcclient.server.api_common import DomainApiError, DomainApiRoute
from vcclient.voice_changer import voice_changer_const
from vcclient.voice_changer.settings_manager import get_settings, mutate_settings

_CHUNK = 1024 * 1024


def _settings_dir() -> Path:
    return Path(voice_changer_const.ConfigFile).parent


def _config_path() -> Path:
    override = os.environ.get("FORGE_QOL_CONFIG_PATH")
    return Path(override) if override else _settings_dir() / "qol.json"


def _load_prefs() -> qol.UpdatePrefs:
    try:
        path = _config_path()
        if path.exists():
            return qol.UpdatePrefs.model_validate(json.loads(path.read_text(encoding="utf-8")))
    except Exception as exc:
        logger.warning("qol prefs unreadable, using defaults: %s", exc)
    return qol.UpdatePrefs()


def _save_prefs(prefs: qol.UpdatePrefs) -> None:
    _atomic_write_json(_config_path(), prefs.model_dump())


def _commit() -> str | None:
    # Packaged builds embed no commit; CI may stamp one via env.
    return os.environ.get("FORGE_COMMIT") or os.environ.get("GIT_SHA") or None


def _dump(value: Any) -> Any:
    return value.model_dump() if hasattr(value, "model_dump") else value


def collect_diagnostics() -> dict:
    settings, _etag = get_settings()
    compute: list = []
    inputs: list = []
    outputs: list = []
    models: list = []
    try:
        from vcclient.device import get_device_catalog

        compute = [_dump(d) for d in get_device_catalog()]
    except Exception as exc:
        logger.warning("diagnostics: compute devices unavailable: %s", exc)
    try:
        from vcclient.voice_changer.audio_device_manager import (
            get_audio_input_devices,
            get_audio_output_devices,
        )

        inputs = [_dump(d) for d in get_audio_input_devices()]
        outputs = [_dump(d) for d in get_audio_output_devices()]
    except Exception as exc:
        logger.warning("diagnostics: audio devices unavailable: %s", exc)
    try:
        from vcclient.voice_changer.model_catalog.model_catalog_manager import list_models

        fields = ("id", "name", "status", "version", "sample_rate", "embedder", "has_index")
        models = [{k: getattr(m, k, None) for k in fields} for m in list_models()]
    except Exception as exc:
        logger.warning("diagnostics: model inventory unavailable: %s", exc)
    return qol.build_diagnostics(
        version=VERSION,
        commit=_commit(),
        settings=settings.model_dump(),
        compute_devices=compute,
        audio_inputs=inputs,
        audio_outputs=outputs,
        models=models,
        log_tail=qol.read_log_tail(Path(LOG_FILE)),
    )


class DismissRequest(BaseModel):
    version: str


class UpdateSettingsRequest(BaseModel):
    update_check_enabled: bool


class RestAPIQol:
    def __init__(
        self,
        *,
        fetcher: Callable[[], dict] | None = None,
        create_model_fn: Callable[..., tuple] | None = None,
        diagnostics_fn: Callable[[], dict] | None = None,
    ) -> None:
        self._create_model_fn = create_model_fn
        self._diagnostics_fn = diagnostics_fn or collect_diagnostics
        self._checker = qol.UpdateChecker(
            current_version=VERSION,
            load_prefs=_load_prefs,
            save_prefs=_save_prefs,
            fetcher=fetcher,
        )
        self._jobs: dict[str, dict] = {}
        self._jobs_lock = threading.Lock()

        self.router = APIRouter(route_class=DomainApiRoute)
        self.router.add_api_route(
            "/api/domain/qol/drop-install", self.post_drop_install, methods=["POST"], status_code=202
        )
        self.router.add_api_route("/api/domain/qol/drop-install/{job_id}", self.get_drop_job, methods=["GET"])
        self.router.add_api_route("/api/domain/qol/diagnostics", self.get_diagnostics, methods=["GET"])
        self.router.add_api_route("/api/domain/qol/diagnostics.txt", self.get_diagnostics_txt, methods=["GET"])
        self.router.add_api_route("/api/domain/qol/update", self.get_update, methods=["GET"])
        self.router.add_api_route("/api/domain/qol/update/check", self.post_update_check, methods=["POST"])
        self.router.add_api_route("/api/domain/qol/update/dismiss", self.post_update_dismiss, methods=["POST"])
        self.router.add_api_route("/api/domain/qol/update/settings", self.put_update_settings, methods=["PUT"])

    # -- 6: drop install ------------------------------------------------------
    async def post_drop_install(
        self,
        files: list[UploadFile] = File(...),
        rights_confirmed: bool = Form(False),
        name: str = Form(""),
    ) -> dict:
        # Validate names/sizes before streaming a single byte to disk.
        try:
            plan = qol.classify_drop([(f.filename or "", f.size) for f in files])
        except qol.QolError as exc:
            raise DomainApiError(exc.status, exc.code, str(exc)) from exc
        if plan["requires_rights"] and not rights_confirmed:
            raise DomainApiError(403, "rights_not_confirmed", plan["rights_note"] + " Confirm to continue.")

        staging = Path(tempfile.mkdtemp(prefix="vcforge-drop-upload-"))
        staged: dict[str, Path] = {}
        try:
            total = 0
            for upload in files:
                safe_name = Path(upload.filename or "model").name
                suffix = Path(safe_name).suffix.lower()
                kind = (
                    "zip"
                    if suffix == ".zip"
                    else "pth"
                    if suffix == ".pth"
                    else "index"
                    if suffix == ".index"
                    else "icon"
                )
                target = staging / safe_name
                written = 0
                with target.open("wb") as out:
                    while chunk := await upload.read(_CHUNK):
                        written += len(chunk)
                        total += len(chunk)
                        if written > qol.MAX_DROP_FILE_BYTES or total > qol.MAX_DROP_TOTAL_BYTES:
                            raise DomainApiError(413, "too_large", "Dropped files exceed the 2 GB install limit.")
                        out.write(chunk)
                staged[kind] = target
            # Re-validate with real on-disk sizes + strict zip inspection,
            # synchronously, so bad drops fail fast instead of in the job.
            qol.classify_drop([(p.name, p.stat().st_size) for p in staged.values()])
            if plan["kind"] == "zip":
                qol.validate_zip_archive(staged["zip"])
            else:
                qol._check_pth_magic(staged["pth"])
        except DomainApiError:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except qol.QolError as exc:
            shutil.rmtree(staging, ignore_errors=True)
            raise DomainApiError(exc.status, exc.code, str(exc)) from exc

        job_id = uuid.uuid4().hex
        job: dict = {"job_id": job_id, "status": "installing", "name": name.strip() or plan["name"]}
        with self._jobs_lock:
            # Keep only recent jobs; finished ones are small dicts.
            for old in [k for k, v in self._jobs.items() if v.get("status") in ("installed", "failed")][:-20]:
                del self._jobs[old]
            self._jobs[job_id] = job

        def _run() -> None:
            try:
                result = qol.install_dropped_model(
                    staged,
                    name=name.strip() or None,
                    rights_confirmed=rights_confirmed,
                    create_model_fn=self._create_model_fn,
                )
                try:
                    from vcclient.domain.scenes import ModelMeta

                    meta = ModelMeta(tags=[], provenance=result["provenance"])
                    mutate_settings(lambda s: s.model_meta.__setitem__(result["model_id"], meta))
                except Exception as exc:  # provenance is best-effort
                    logger.warning("drop-install provenance not recorded: %s", exc)
                job.update(result)
            except qol.QolError as exc:
                job.update(status="failed", error=str(exc), code=exc.code)
            except Exception as exc:  # create_model validation etc.
                job.update(status="failed", error=qol.sanitize_text(str(exc)), code="install_failed")
            finally:
                shutil.rmtree(staging, ignore_errors=True)

        threading.Thread(target=_run, name=f"drop-install-{job_id[:8]}", daemon=True).start()
        return job

    def get_drop_job(self, job_id: str) -> dict:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None:
            raise DomainApiError(404, "not_found", "Drop-install job not found.")
        return dict(job)

    # -- 13: diagnostics --------------------------------------------------------
    def get_diagnostics(self) -> dict:
        report = self._diagnostics_fn()
        return {
            "text": report["text"],
            "generated_at": report["generated_at"],
            "version": report["version"],
            "contains_secrets": False,
        }

    def get_diagnostics_txt(self) -> Response:
        report = self._diagnostics_fn()
        stamp = datetime.now(tz=UTC).strftime("%Y%m%d-%H%M%S")
        return Response(
            content=report["text"],
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="vcclient-forge-diagnostics-{stamp}.txt"'},
        )

    # -- 18: update check ---------------------------------------------------------
    def get_update(self) -> dict:
        return self._checker.check()

    def post_update_check(self) -> dict:
        return self._checker.check(force=True)

    def post_update_dismiss(self, payload: DismissRequest) -> dict:
        return self._checker.dismiss(payload.version.strip())

    def put_update_settings(self, payload: UpdateSettingsRequest) -> dict:
        return self._checker.set_enabled(payload.update_check_enabled)
