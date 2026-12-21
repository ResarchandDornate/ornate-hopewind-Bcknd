"""Firmware OTA API — staff only. Nothing here publishes to MQTT: the API only
writes campaign/job rows and the run_ota worker acts on them. There are no
delete endpoints; releases and campaigns are permanent records."""

from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.utils import timezone
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from .models import Device, FirmwareRelease, OtaCampaign, OtaJob
from django.http import HttpResponse

from .ota import InvalidFirmware, create_release_from_files


class IsStaff(permissions.BasePermission):
    message = "Only staff can manage firmware updates."

    def has_permission(self, request, view):
        u = request.user
        return bool(u and u.is_authenticated and (u.is_staff or u.is_superuser))


def release_json(r: FirmwareRelease):
    return {
        "id": r.id, "firmware_id": r.firmware_id, "product": r.product,
        "hardware_revision": r.hardware_revision, "version": r.version,
        "file_name": r.file_name, "file_size": r.file_size, "sha256": r.sha256,
        "signed": bool(r.signature), "embedded_version": r.embedded_version,
        "embedded_project": r.embedded_project, "chip": r.chip, "notes": r.notes,
        "assets": [
            {"id": a.id, "kind": a.kind, "file_name": a.file_name, "file_size": a.file_size,
             "sha256": a.sha256}
            for a in r.assets.all().defer("data")
        ],
        "uploaded_by": getattr(r.uploaded_by, "email", None),
        "created_at": r.created_at,
    }


def job_json(j: OtaJob):
    return {
        "id": j.id, "device_id": j.device_id, "serial_number": j.device.serial_number,
        "device_name": j.device.name, "link_state": j.device.link_state,
        "link_state_since": j.device.link_state_since, "last_heard_at": j.device.last_ingest_at,
        "state": j.state, "progress": j.progress,
        "next_chunk": j.next_chunk, "total_chunks": j.total_chunks, "resends": j.resends,
        "attempt": j.attempt, "from_version": j.from_version,
        "reported_version": j.reported_version, "error": j.error,
        "started_at": j.started_at, "last_activity_at": j.last_activity_at,
        "finished_at": j.finished_at,
    }


def campaign_json(c: OtaCampaign, jobs=True):
    data = {
        "id": c.id, "name": c.name, "status": c.status, "chunk_size": c.chunk_size,
        "max_parallel": c.max_parallel, "skip_if_current": c.skip_if_current,
        "release": release_json(c.release), "created_by": getattr(c.created_by, "email", None),
        "created_at": c.created_at, "finished_at": c.finished_at,
    }
    counts = dict(c.jobs.values_list("state").annotate(n=Count("id")))
    data["counts"] = counts
    data["total"] = sum(counts.values())
    if jobs:
        data["jobs"] = [job_json(j) for j in c.jobs.select_related("device")]
    return data


class FirmwareReleaseViewSet(viewsets.ViewSet):
    permission_classes = [IsStaff]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def list(self, request):
        qs = FirmwareRelease.objects.select_related("uploaded_by").defer("data").prefetch_related("assets")
        return Response([release_json(r) for r in qs])

    def retrieve(self, request, pk=None):
        r = FirmwareRelease.objects.defer("data").filter(pk=pk).first()
        if r is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(release_json(r))

    def create(self, request):
        """Multipart. Either `file` (the app .bin) or `files` (several files,
        a whole ESP-IDF build folder, or a .zip of it). The server picks the
        one application image for OTA and stores the rest as assets."""
        uploads = request.FILES.getlist("files") + request.FILES.getlist("file")
        if not uploads:
            return Response({"detail": "Attach the firmware files as 'files' (or 'file')."},
                            status=status.HTTP_400_BAD_REQUEST)
        # Browsers send the folder-relative path as the name for folder picks.
        paths = request.data.getlist("paths") if hasattr(request.data, "getlist") else []
        files = [
            (paths[i] if i < len(paths) and paths[i] else f.name, f.read())
            for i, f in enumerate(uploads)
        ]
        try:
            with transaction.atomic():  # savepoint: a duplicate must not poison the request
                r = create_release_from_files(
                    files=files, user=request.user,
                    version=request.data.get("version", ""),
                    product=request.data.get("product", "") or "SOLAR_DATALOGGER",
                    hardware_revision=request.data.get("hardware_revision", "") or "V1",
                    signature=request.data.get("signature", ""),
                    notes=request.data.get("notes", ""),
                )
        except InvalidFirmware as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except IntegrityError:
            return Response({"detail": "A release with this product, hardware revision and "
                                       "version already exists. Bump the version."},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response(release_json(r), status=status.HTTP_201_CREATED)

    @staticmethod
    def _file(data, name):
        resp = HttpResponse(bytes(data), content_type="application/octet-stream")
        safe = name.replace("\\", "/").rsplit("/", 1)[-1].replace('"', "")
        resp["Content-Disposition"] = f'attachment; filename="{safe}"'
        return resp

    @action(detail=True, methods=["get"])
    def download(self, request, pk=None):
        r = FirmwareRelease.objects.filter(pk=pk).first()
        if r is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return self._file(r.data, r.file_name or f"{r.firmware_id}.bin")

    @action(detail=True, methods=["get"], url_path=r"assets/(?P<asset_id>\d+)/download")
    def asset_download(self, request, pk=None, asset_id=None):
        from .models import FirmwareAsset
        a = FirmwareAsset.objects.filter(pk=asset_id, release_id=pk).first()
        if a is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return self._file(a.data, a.file_name)


class OtaCampaignViewSet(viewsets.ViewSet):
    permission_classes = [IsStaff]

    def _get(self, pk):
        return OtaCampaign.objects.select_related("release", "created_by").filter(pk=pk).first()

    def list(self, request):
        qs = OtaCampaign.objects.select_related("release", "created_by")[:50]
        return Response([campaign_json(c, jobs=False) for c in qs])

    def retrieve(self, request, pk=None):
        c = self._get(pk)
        if c is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(campaign_json(c))

    def create(self, request):
        d = request.data
        if d.get("confirm") is not True:
            return Response({"detail": 'Set "confirm": true to start a firmware update.'},
                            status=status.HTTP_400_BAD_REQUEST)
        release = FirmwareRelease.objects.defer("data").filter(pk=d.get("release")).first()
        if release is None:
            return Response({"detail": "Unknown release."}, status=status.HTTP_400_BAD_REQUEST)
        # Same scope as inverter commands: the caller's own devices.
        devices = Device.objects.filter(user=request.user)
        if d.get("all") is True:
            devices = devices.filter(is_hidden=False)
        else:
            ids = d.get("devices") or []
            if not isinstance(ids, list) or not ids:
                return Response({"detail": 'Pick devices, or send "all": true.'},
                                status=status.HTTP_400_BAD_REQUEST)
            devices = devices.filter(pk__in=ids)
        devices = list(devices.order_by("serial_number"))
        busy = set(OtaJob.objects.filter(
            device__in=devices,
            state__in=(OtaJob.QUEUED,) + OtaJob.ACTIVE_STATES,
        ).values_list("device_id", flat=True))
        targets = [x for x in devices if x.pk not in busy]
        if not targets:
            return Response({"detail": "No eligible devices (none selected, or all are already "
                                       "in a running update)."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            chunk_size = int(d.get("chunk_size") or 4096)
            max_parallel = int(d.get("max_parallel") or 5)
        except (TypeError, ValueError):
            return Response({"detail": "chunk_size and max_parallel must be numbers."},
                            status=status.HTTP_400_BAD_REQUEST)
        if not 256 <= chunk_size <= 65536:
            return Response({"detail": "chunk_size must be 256–65536 bytes."},
                            status=status.HTTP_400_BAD_REQUEST)
        if not 1 <= max_parallel <= 500:
            return Response({"detail": "max_parallel must be 1–500."},
                            status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            c = OtaCampaign.objects.create(
                name=str(d.get("name") or "")[:128], release=release, created_by=request.user,
                chunk_size=chunk_size, max_parallel=max_parallel,
                skip_if_current=d.get("skip_if_current", True) is not False,
            )
            OtaJob.objects.bulk_create([OtaJob(campaign=c, device=x) for x in targets])
        body = campaign_json(c)
        body["skipped_busy"] = [x.serial_number for x in devices if x.pk in busy]
        return Response(body, status=status.HTTP_201_CREATED)

    def _set_status(self, pk, allowed_from, to):
        c = self._get(pk)
        if c is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if c.status not in allowed_from or c.finished_at:
            return Response({"detail": f"Campaign is {c.status}."}, status=status.HTTP_409_CONFLICT)
        c.status = to
        c.save(update_fields=["status"])
        return Response(campaign_json(c))

    @action(detail=True, methods=["post"])
    def pause(self, request, pk=None):
        return self._set_status(pk, (OtaCampaign.RUNNING,), OtaCampaign.PAUSED)

    @action(detail=True, methods=["post"])
    def resume(self, request, pk=None):
        return self._set_status(pk, (OtaCampaign.PAUSED,), OtaCampaign.RUNNING)

    @action(detail=True, methods=["post"])
    def cancel(self, request, pk=None):
        return self._set_status(pk, (OtaCampaign.RUNNING, OtaCampaign.PAUSED), OtaCampaign.CANCELLED)

    @action(detail=True, methods=["post"], url_path="retry-failed")
    def retry_failed(self, request, pk=None):
        c = self._get(pk)
        if c is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        if c.status == OtaCampaign.CANCELLED:
            return Response({"detail": "Campaign is cancelled."}, status=status.HTTP_409_CONFLICT)
        with transaction.atomic():
            n = c.jobs.filter(state__in=(OtaJob.FAILED, OtaJob.ROLLBACK)).update(
                state=OtaJob.QUEUED, finished_at=None)
            if n:
                c.status = OtaCampaign.RUNNING
                c.finished_at = None
                c.save(update_fields=["status", "finished_at"])
        return Response(campaign_json(c))

    @action(detail=True, methods=["get"], url_path=r"jobs/(?P<job_id>\d+)/events")
    def job_events(self, request, pk=None, job_id=None):
        job = OtaJob.objects.filter(pk=job_id, campaign_id=pk).first()
        if job is None:
            return Response({"detail": "Not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response([
            {"at": e.at, "kind": e.kind, "message": e.message, "detail": e.detail}
            for e in job.events.all()[:500]
        ])
