# routes_public.py — blueprint publik (form pengisian + submit + unduh collector).
#
#   GET  /form           -> wizard pengisian (auto-prefill dari URL + inject token)
#   POST /api/submit     -> validasi token, cocokkan device, skor, simpan
#   GET  /dl/<os_name>   -> unduh file collector (windows/mac/linux)
#   GET  /terima-kasih   -> halaman konfirmasi
#
# ACUAN NAMA FIELD: docs/schema.dbml (kolom DB) & docs/architecture.md (param URL).
# Pemetaan param-URL/form -> kolom DB dipusatkan di SPEC_MAP agar 1 sumber kebenaran.

import io
import json
import os
import zipfile
from datetime import date, datetime

from flask import (Blueprint, Response, current_app, jsonify, render_template,
                   request)

import db
import labels
import scoring_config
from scoring import build_insights, get_profiles, score_fields

public_bp = Blueprint("public", __name__)

BASE_DIR = os.path.dirname(os.path.abspath(__file__))


def _active_groups():
    """Daftar kelompok kerja AKTIF (list dict key+label) untuk dropdown form.

    Data-driven dari tabel work_groups (scoring_config). 'other' selalu disertakan
    sebagai pilihan teks bebas.
    """
    return [{"key": g["key"], "label": g["label"]}
            for g in scoring_config.all_groups(active_only=True)]


def _valid_group_keys():
    """Set key kelompok yang sah untuk validasi submit (termasuk 'other')."""
    keys = {g["key"] for g in scoring_config.all_groups(active_only=True)}
    keys.add("other")
    return keys

# Param URL/form (architecture.md)  ->  kolom DB submissions (schema.dbml).
SPEC_MAP = {
    "hostname": "hostname",
    "mac": "mac_address",
    "serial": "serial_number",
    "cpu": "cpu_model",
    "cpu_cores": "cpu_cores",
    "cpu_threads": "cpu_threads",
    "cpu_arch": "cpu_arch",
    "cpu_speed_mhz": "cpu_speed_mhz",
    "cpu_usage_pct": "cpu_usage_pct",
    "gpu": "gpu",
    "ram_gb": "ram_gb",
    "ram_type": "ram_type",
    "ram_speed_mhz": "ram_speed_mhz",
    "ram_usage_pct": "ram_usage_pct",
    "ram_usage_gb": "ram_usage_gb",
    "ssd_gb": "ssd_gb",
    "ssd_type": "ssd_type",
    "hdd_gb": "hdd_gb",
    "os": "os_name",
    "os_total_gb": "os_total_gb",
    "os_free_gb": "os_free_gb",
    "battery_pct": "battery_pct",
    "battery_wh_full": "battery_wh_full",
    "battery_wh_design": "battery_wh_design",
    # Spek tambahan (board, slot RAM, kesehatan disk, keamanan/firmware, kesiapan Win11).
    "motherboard": "motherboard",
    "ram_slots_total": "ram_slots_total",
    "ram_slots_used": "ram_slots_used",
    "ram_max_gb": "ram_max_gb",
    "disk_health_pct": "disk_health_pct",
    "disk_health_raw": "disk_health_raw",
    "tpm_version": "tpm_version",
    "secure_boot": "secure_boot",
    "win11_ready": "win11_ready",
    "win11_blockers": "win11_blockers",
}

# Kolom yang dipaksa integer / float saat simpan. (cpu_arch tetap teks.)
_INT_COLS = {"cpu_cores", "cpu_threads", "cpu_speed_mhz", "ram_speed_mhz", "purchase_year",
             "ram_slots_total", "ram_slots_used", "secure_boot", "win11_ready"}
_FLOAT_COLS = {"ram_gb", "ram_usage_pct", "ram_usage_gb", "cpu_usage_pct", "ssd_gb", "hdd_gb",
               "os_total_gb", "os_free_gb", "battery_pct", "battery_wh_full", "battery_wh_design",
               "ram_max_gb", "disk_health_pct"}

_OS_FAMILY_SOURCE = {"windows": "windows_script", "macos": "mac_script", "linux": "linux_script"}


def _to_int(v):
    try:
        return int(float(str(v).replace(",", ".")))
    except (TypeError, ValueError):
        return None


def _to_float(v):
    try:
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


def _os_family(os_name):
    s = (os_name or "").lower()
    if "windows" in s:
        return "windows"
    if "mac" in s or "darwin" in s or "os x" in s:
        return "macos"
    if "linux" in s or "ubuntu" in s or "debian" in s or "fedora" in s:
        return "linux"
    return None


# ---------------------------------------------------------------------------
# GET /form  — render wizard dengan prefill dari query string.
# ---------------------------------------------------------------------------
@public_bp.route("/")
def index():
    # Halaman landing: konteks + unduh collector. Form pengisian ada di /form.
    return render_template("landing.html",
                           base_url=current_app.config.get("SERVER_BASE_URL", ""))


@public_bp.route("/form")
def form():
    # Ambil hanya param spek yang dikenal (architecture.md), abaikan sisanya.
    prefill = {k: request.args.get(k, "").strip()
               for k in SPEC_MAP if request.args.get(k, "").strip()}
    # brand/model juga boleh di-prefill (level device).
    for k in ("brand", "model"):
        val = request.args.get(k, "").strip()
        if val:
            prefill[k] = val
    return render_template("index.html", prefill=prefill,
                           submit_token=current_app.config["SUBMIT_TOKEN"],
                           work_groups=_active_groups())


@public_bp.route("/thank-you")
def thank_you():
    return render_template("thank_you.html")


# ---------------------------------------------------------------------------
# GET /laptop/<id>  — halaman publik laporan 1 laptop (untuk dibagikan ke
# pemegang). Read-only, tanpa login. ID urut BISA ditebak (/laptop/1, /2, ...),
# jadi halaman ini HANYA boleh berisi info perangkat: data pribadi pengguna &
# keluhan dibuang di server (bukan sekadar disembunyikan di template).
# Data lengkap tetap ada di halaman admin.
# ---------------------------------------------------------------------------
PUBLIC_HIDDEN_FIELDS = (
    "holder_name", "holder_position", "holder_company", "holder_location",
    "assigned_at", "employee_id", "issues",
)


def _public_safe(row):
    """Salinan dict tanpa kolom pribadi (PUBLIC_HIDDEN_FIELDS)."""
    if not row:
        return row
    return {k: v for k, v in dict(row).items() if k not in PUBLIC_HIDDEN_FIELDS}


@public_bp.route("/laptop/<int:device_id>")
def public_detail(device_id):
    data = db.device_with_history(device_id)
    device = _public_safe(data.get("device"))
    if not device:
        return Response("Laptop tidak ditemukan.", status=404)
    latest = _public_safe(data["submissions"][0]) if data["submissions"] else None
    insights = build_insights(latest, current_year=datetime.now().year) if latest else None
    reasons = []
    if latest and latest.get("status_reasons"):
        try:
            val = json.loads(latest["status_reasons"])
            reasons = val if isinstance(val, list) else [str(val)]
        except (ValueError, TypeError):
            reasons = [latest["status_reasons"]]
    return render_template("public_detail.html", device=device, latest=latest,
                           insights=insights, reasons=reasons,
                           profile=get_profiles().get(latest.get("work_group")) if latest else None)


# ---------------------------------------------------------------------------
# POST /api/submit
# ---------------------------------------------------------------------------
@public_bp.route("/api/submit", methods=["POST"])
def api_submit():
    payload = request.get_json(silent=True) or request.form.to_dict()

    # 1. Validasi token (header atau body).
    token = request.headers.get("X-Submit-Token") or payload.get("token")
    if token != current_app.config["SUBMIT_TOKEN"]:
        return jsonify(ok=False, error="Token tidak valid."), 403

    def _s(key):
        return str(payload.get(key) or "").strip()

    # 2. Validasi. Wajib = informasi aset + pengguna aset (cermin form). Tanggal
    #    penyerahan & kategori kerja OPSIONAL (tanpa kategori -> belum dinilai).
    holder_name = _s("holder_name")
    work_group = _s("work_group")
    work_group_other = _s("work_group_other")
    required_enums = (
        ("device_type", labels.DEVICE_TYPE, "Pilih jenis perangkat."),
        ("laptop_status", labels.OWNERSHIP, "Pilih kepemilikan."),
        ("asset_status", labels.ASSET_STATUS, "Pilih status aset."),
    )
    for key, allowed, msg in required_enums:
        if _s(key) not in allowed:
            return jsonify(ok=False, error=msg), 400
    if not _s("asset_company"):
        return jsonify(ok=False, error="Isi nama perusahaan."), 400
    for key, msg in (
        ("holder_name", "Isi nama karyawan."),
        ("holder_position", "Isi jabatan karyawan."),
        ("holder_company", "Isi perusahaan karyawan."),
        ("holder_location", "Isi lokasi penempatan karyawan."),
    ):
        if not _s(key):
            return jsonify(ok=False, error=msg), 400
    if _s("physical_condition") and _s("physical_condition") not in labels.CONDITION:
        return jsonify(ok=False, error="Kondisi fisik tidak valid."), 400
    if work_group and work_group not in _valid_group_keys():
        return jsonify(ok=False, error="Kategori kebutuhan kerja tidak valid."), 400
    if work_group == "other" and not work_group_other:
        return jsonify(ok=False, error="Tuliskan kategori kebutuhan kerja pada pilihan Lainnya."), 400
    purchase_year = _to_int(payload.get("purchase_year")) if _s("purchase_year") else None
    if _s("purchase_year") and not (purchase_year and 1900 <= purchase_year <= 2100):
        return jsonify(ok=False, error="Tahun pembelian tidak valid (1900–2100)."), 400
    assigned_at = _s("assigned_at")
    if assigned_at:
        try:
            assigned_at = date.fromisoformat(assigned_at).isoformat()
        except ValueError:
            return jsonify(ok=False, error="Tanggal penyerahan tidak valid."), 400

    # 3. Bangun dict submission (kolom DB).
    sub = {}
    for param, col in SPEC_MAP.items():
        if param in payload and str(payload[param]).strip() != "":
            sub[col] = str(payload[param]).strip()

    # Field aset, pemegang & kondisi (nama field = nama kolom).
    cols = ["device_type", "laptop_status", "asset_company", "asset_location",
            "asset_status", "asset_no", "physical_condition", "accessories", "issues"]
    cols += ["holder_name", "holder_position", "holder_company", "holder_location"]
    for col in cols:
        if _s(col):
            sub[col] = _s(col)
    sub["assigned_at"] = assigned_at or None
    sub["work_group"] = work_group or None
    sub["work_group_other"] = work_group_other if work_group == "other" else None
    sub["purchase_year"] = purchase_year

    # Koersi numerik.
    for col in list(sub.keys()):
        if col in _INT_COLS:
            sub[col] = _to_int(sub[col])
        elif col in _FLOAT_COLS:
            sub[col] = _to_float(sub[col])

    # 4. Tentukan os_family + source.
    os_family = _os_family(sub.get("os_name"))
    source = (payload.get("source") or "").strip()
    if source not in ("windows_script", "mac_script", "linux_script", "manual"):
        # Bila ada spek otomatis terisi -> dianggap dari script OS terkait.
        has_auto = any(payload.get(p) for p in ("cpu", "serial", "ram_gb"))
        source = _OS_FAMILY_SOURCE.get(os_family, "manual") if has_auto else "manual"
    sub["source"] = source

    # 5. Cocokkan / buat device.
    try:
        device_id = db.find_or_create_device(
            serial=sub.get("serial_number"),
            asset_no=sub.get("asset_no"),
            mac=sub.get("mac_address"),
            brand=payload.get("brand"),
            model=payload.get("model"),
            os_family=os_family,
        )
    except db.DeviceConflict as e:
        return jsonify(ok=False, error=str(e)), 409
    sub["device_id"] = device_id

    # 5b. Cocokkan / buat KARYAWAN (by name_key + company). Tiap submission =
    #     ikatan 1 karyawan + 1 device pada satu waktu (lihat docs/architecture.md).
    #     Tanpa pemegang -> employee_id NULL (aset belum punya pengguna).
    sub["employee_id"] = db.find_or_create_employee(
        holder_name,
        sub.get("holder_company"),
        sub.get("holder_position"),
        work_group or None,
    ) if holder_name else None

    # 6. Skor kelayakan (PassMark CPU di-resolve di dalam score_fields).
    #    Tanpa kategori kerja -> kolom skor None ("Kelayakan belum dinilai").
    current_year = datetime.now().year
    sub.update(score_fields(sub, current_year=current_year))

    # 7. Simpan submission.
    submission_id = db.insert_submission(sub)

    scored = sub.get("status") is not None
    _profiles = get_profiles()
    reasons = json.loads(sub["status_reasons"]) if sub.get("status_reasons") else []

    return jsonify(
        ok=True,
        device_id=device_id,
        submission_id=submission_id,
        score_total=sub.get("score_total"),
        score_spec=sub.get("score_spec"),
        score_load=sub.get("score_load"),
        status=sub.get("status"),
        status_reasons=reasons,
        eol_year=sub.get("eol_year"),
        work_group=work_group or None,
        ram_usage_pct=sub.get("ram_usage_pct"),
        profile=_profiles.get(work_group) if scored else None,
        insights=build_insights(sub, current_year=current_year) if scored else None,
    )


# ---------------------------------------------------------------------------
# GET /dl/<os_name>  — unduh collector (1 file, alamat server otomatis dibaked).
# ---------------------------------------------------------------------------
def _collector_with_base_url(path):
    """Baca file collector & ganti URL default localhost dengan SERVER_BASE_URL
    yang aktif, supaya file yang diunduh karyawan menunjuk ke server produksi."""
    with open(path, "r", encoding="utf-8") as f:
        text = f.read()
    base_url = (current_app.config.get("SERVER_BASE_URL") or "").rstrip("/")
    if base_url and "127.0.0.1:8080" not in base_url:
        text = text.replace("http://127.0.0.1:8080", base_url)
    return text.encode("utf-8")


@public_bp.route("/dl/<os_name>")
def download_collector(os_name):
    os_name = os_name.lower()
    if os_name in ("windows", "win"):
        # Satu file .bat self-contained (polyglot batch+PowerShell) — cukup klik 2x.
        fp = os.path.join(BASE_DIR, "windows", "Check-Laptop.bat")
        if os.path.exists(fp):
            return Response(
                _collector_with_base_url(fp),
                mimetype="application/octet-stream",
                headers={"Content-Disposition": "attachment; filename=Check-Laptop.bat"},
            )
    # Mac: file .command bisa di-double-click dari Finder (padanan .bat Windows).
    # Isinya sama dgn check-laptop.sh, hanya beda nama supaya Finder menjalankannya.
    # Dibungkus ZIP karena izin eksekusi (chmod +x) hilang saat file diunduh
    # langsung; di dalam ZIP izin tsb tersimpan & ikut saat di-extract, sehingga
    # double-click langsung jalan tanpa perlu Terminal.
    if os_name in ("mac-command", "command", "mac-klik"):
        fp = os.path.join(BASE_DIR, "mac-linux", "check-laptop.sh")
        if os.path.exists(fp):
            data = _collector_with_base_url(fp)
            info = zipfile.ZipInfo("Check-Laptop.command")
            # 0o755 (rwxr-xr-x) di 16 bit atas + flag "Unix" agar +x terbawa.
            info.external_attr = (0o755 << 16) | 0x10  # 0x10 = arsip Unix
            info.create_system = 3  # 3 = Unix
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(info, data)
            return Response(
                buf.getvalue(),
                mimetype="application/zip",
                headers={"Content-Disposition": "attachment; filename=Check-Laptop.zip"},
            )
    if os_name in ("mac", "macos", "linux", "mac-linux"):
        fp = os.path.join(BASE_DIR, "mac-linux", "check-laptop.sh")
        if os.path.exists(fp):
            return Response(
                _collector_with_base_url(fp),
                mimetype="text/x-shellscript",
                headers={"Content-Disposition": "attachment; filename=check-laptop.sh"},
            )
    return Response("Collector tidak ditemukan.", status=404)
