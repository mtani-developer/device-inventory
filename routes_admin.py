# routes_admin.py — blueprint admin (dashboard 3 tab: Inventaris/Karyawan/Analisis IT, dua detail, export PDF+XLSX).
#
#   GET  /admin                       -> dashboard: ?view=laptop (Inventaris, default)|karyawan|analysis
#   GET  /admin/laptop/<device_id>    -> detail + riwayat 1 laptop
#   GET  /admin/device/<id>           -> redirect 302 ke /admin/laptop/<id> (back-compat)
#   GET  /admin/karyawan/<employee_id>-> detail + riwayat 1 karyawan
#   GET  /admin/laptop/<id>/export.pdf    -> PDF laporan 1 laptop
#   GET  /admin/karyawan/<id>/export.pdf  -> PDF laporan 1 karyawan
#   GET  /admin/export-simple.xlsx[?company=X] -> daftar aset polos (tanpa skoring), filter perusahaan
#   GET  /admin/export-list.xlsx[?filter] -> Daftar Inventaris (1 sheet, ikut filter aktif)
#   GET  /admin/export.xlsx           -> export 4 sheet (Master·Perhitungan·Ringkasan·Per Karyawan)
#   GET/POST /admin/login             -> login 1 password bersama (ADMIN_PASSWORD)
#   GET  /admin/logout                -> keluar
#
# Auth: 1 password bersama (env ADMIN_PASSWORD) + Flask session. Tanpa tabel user.

import hmac
import io
import json
import re
import threading
import time
from datetime import datetime
from functools import wraps

from flask import (Blueprint, Response, current_app, flash, redirect,
                   render_template, request, session, url_for)

import db
import scoring_config
import labels
from scoring import (build_insights, cpu_passmark, get_profiles,
                     score_fields, score_submission, suggest_placement,
                     PASSMARK_PER_THREAD)

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


def wg_labels():
    """Peta {key: label} kelompok kerja (data-driven dari tabel work_groups)."""
    return scoring_config.get_labels()


def group_label(row):
    """Label kelompok kerja untuk tampilan; pakai teks bebas bila 'Lainnya'."""
    wg = row.get("work_group")
    if wg == "other" and (row.get("work_group_other") or "").strip():
        return row["work_group_other"].strip()
    return wg_labels().get(wg, wg or "-")
STATUS_LABEL = {"eligible": "Layak", "upgrade": "Upgrade", "replace": "Ganti"}
_STATUS_RANK = {"replace": 0, "upgrade": 1, "eligible": 2}


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("admin"):
            # Simpan path LENGKAP (termasuk prefix sub-path) agar redirect balik benar.
            return redirect(url_for("admin.login", next=request.script_root + request.path))
        return view(*args, **kwargs)
    return wrapped


def _parse_reasons(raw):
    if not raw:
        return []
    try:
        val = json.loads(raw)
        return val if isinstance(val, list) else [str(val)]
    except (ValueError, TypeError):
        return [raw]


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
# Batas tebak password per IP: maks LOGIN_MAX_FAILS gagal dalam LOGIN_WINDOW_SEC,
# lalu ditolak (429) sampai percobaan tertua keluar dari jendela waktu.
# Disimpan di memori proses: dengan gunicorn N worker, batas efektif <= N x
# LOGIN_MAX_FAILS per jendela — tetap memperlambat brute-force secara drastis.
# IP asli diambil dari request.remote_addr (ProxyFix membaca X-Forwarded-For nginx).
LOGIN_MAX_FAILS = 5
LOGIN_WINDOW_SEC = 15 * 60
_login_fails = {}  # ip -> [timestamp gagal, ...]
_login_lock = threading.Lock()


def _recent_fails(ip, now):
    """Daftar timestamp gagal `ip` yang masih dalam jendela (sekalian prune)."""
    fails = [t for t in _login_fails.get(ip, []) if now - t < LOGIN_WINDOW_SEC]
    if fails:
        _login_fails[ip] = fails
    else:
        _login_fails.pop(ip, None)
    return fails


def _password_ok(given):
    expected = current_app.config["ADMIN_PASSWORD"] or ""
    return hmac.compare_digest((given or "").encode("utf-8"), expected.encode("utf-8"))


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        ip = request.remote_addr or "?"
        now = time.time()
        with _login_lock:
            fails = _recent_fails(ip, now)
            if len(fails) >= LOGIN_MAX_FAILS:
                wait_min = max(1, int((LOGIN_WINDOW_SEC - (now - fails[0])) // 60) + 1)
                error = ("Terlalu banyak percobaan login. "
                         f"Coba lagi dalam {wait_min} menit.")
                return render_template("admin/login.html", error=error), 429

        if _password_ok(request.form.get("password")):
            with _login_lock:
                _login_fails.pop(ip, None)
            session.clear()
            session["admin"] = True
            nxt = request.args.get("next") or ""
            # Hanya izinkan path lokal (cegah open-redirect ke domain luar;
            # "/\evil.com" dinormalisasi browser jadi "//evil.com").
            if not nxt.startswith("/") or nxt.startswith("//") or nxt.startswith("/\\"):
                nxt = url_for("admin.dashboard")
            return redirect(nxt)

        with _login_lock:
            _login_fails.setdefault(ip, []).append(now)
        error = "Password salah."
    return render_template("admin/login.html", error=error)


@admin_bp.route("/logout")
def logout():
    session.pop("admin", None)
    return redirect(url_for("admin.login"))


# ---------------------------------------------------------------------------
# Dashboard + list
# ---------------------------------------------------------------------------
# Tab dashboard: Inventaris (view=laptop, default) · Karyawan · Analisis IT.
# `pengadaan` dipertahankan sebagai alias lama -> bagian Pengadaan di Analisis IT.
DASH_VIEWS = ("laptop", "karyawan", "analysis")
INVENTORY_PER_PAGE = 50
_OWNERSHIP_ALIAS = {"rent": "rental"}  # nilai lama -> nilai baku di labels.OWNERSHIP

# Sortir tabel Inventaris (hanya data aset, tanpa skor).
_INVENTORY_SORTS = {
    "last_seen": lambda r: r.get("submitted_at") or "",
    "asset_no": lambda r: (r.get("asset_no") or r.get("device_asset_no") or "").lower(),
    "device": lambda r: ((r.get("device_brand") or "") + " " + (r.get("device_model") or "")).strip().lower(),
    "company": lambda r: (r.get("asset_company") or "").lower(),
    "location": lambda r: (r.get("asset_location") or "").lower(),
    "asset_status": lambda r: r.get("asset_status") or "",
    "holder": lambda r: (r.get("holder_name") or "").lower(),
}
# Sortir tabel skor kelayakan (Analisis IT).
_ANALYSIS_SORTS = {
    "score": lambda r: r.get("score_total") if r.get("score_total") is not None else -1,
    "status": lambda r: _STATUS_RANK.get(r.get("status"), -1),
    "holder": lambda r: (r.get("holder_name") or "").lower(),
    "group": lambda r: r.get("work_group") or "",
    "last_seen": lambda r: r.get("submitted_at") or "",
}


def _norm_ownership(v):
    return _OWNERSHIP_ALIAS.get(v, v)


def _inventory_filters(args):
    """Ambil parameter filter inventaris dari query string (tanpa halaman/sortir)."""
    keys = ("q", "company", "device_type", "location", "asset_status", "ownership")
    return {k: (args.get(k) or "").strip() for k in keys}


def _filter_inventory(rows, f):
    """Filter server-side daftar aset. `asset_status` (operasional) dan
    `laptop_status` (kepemilikan) ditangani terpisah dari `status` (kelayakan);
    `asset_company` (pemilik aset) terpisah dari `holder_company` (pengguna)."""
    q = f["q"].lower()
    out = []
    for r in rows:
        if f["company"] and (r.get("asset_company") or "").strip().lower() != f["company"].lower():
            continue
        if f["device_type"] and (r.get("device_type") or "") != f["device_type"]:
            continue
        if f["location"] and (r.get("asset_location") or "").strip().lower() != f["location"].lower():
            continue
        if f["asset_status"] and (r.get("asset_status") or "") != f["asset_status"]:
            continue
        if f["ownership"] and _norm_ownership(r.get("laptop_status") or "") != f["ownership"]:
            continue
        if q:
            hay = " ".join(str(r.get(k) or "") for k in (
                "asset_no", "device_asset_no", "serial_number", "device_serial",
                "device_brand", "device_model", "asset_company", "asset_location",
                "holder_name", "cpu_model", "hostname"))
            if q not in hay.lower():
                continue
        out.append(r)
    return out


def _sort_rows(rows, sorts, sort, direction, default):
    if sort not in sorts:
        sort = default
    rows.sort(key=sorts[sort], reverse=(direction != "asc"))
    return sort


def inventory_rows(args):
    """Baris tabel Inventaris (+ ekspor daftar): 1 aset = submission terbaru,
    sudah terfilter & tersortir. Dipakai bersama oleh dashboard dan
    export_list_xlsx agar hasilnya selalu identik."""
    f = _inventory_filters(args)
    rows = _filter_inventory(db.latest_per_device(), f)
    direction = "asc" if args.get("dir") == "asc" else "desc"
    sort = _sort_rows(rows, _INVENTORY_SORTS, args.get("sort", ""), direction, "last_seen")
    return rows, f, sort, direction


def _asset_summary(rows):
    """Ringkasan kartu Inventaris: dari SELURUH aset berdasarkan asset_status."""
    s = {"total": len(rows), "in_use": 0, "available": 0, "repair": 0}
    for r in rows:
        st = r.get("asset_status")
        if st in ("in_use", "available", "repair"):
            s[st] += 1
    return s


def _inventory_options(rows):
    """Opsi dropdown filter dari data aset yang ada (distinct, urut abjad)."""
    def distinct(key):
        seen = {}
        for r in rows:
            v = (r.get(key) or "").strip()
            if v:
                seen.setdefault(v.lower(), v)
        return sorted(seen.values(), key=str.lower)
    present_types = {r.get("device_type") for r in rows}
    return {
        "companies": distinct("asset_company"),
        "locations": distinct("asset_location"),
        "device_types": [(k, v) for k, v in labels.DEVICE_TYPE.items() if k in present_types],
    }


def _analysis_context(rows, current_year):
    """Semua data Analisis IT. Mengisi insight/saran per baris (tidak untuk Inventaris)."""
    for r in rows:
        r["_reasons"] = _parse_reasons(r.get("status_reasons"))
        r["_insight"] = build_insights(r, current_year=current_year)
        r["_suggest"] = suggest_placement(r, current_year=current_year)

    summary = {"total": len(rows), "eligible": 0, "upgrade": 0, "replace": 0,
               "unscored": 0, "per_group": {}}
    attention = {"need_action": 0, "ram_kurang": 0, "belum_ssd": 0, "baterai_lemah": 0}
    win11 = {"ready": 0, "not_ready": 0, "unknown": 0}
    disk = {"good": 0, "fair": 0, "poor": 0, "unknown": 0}
    for r in rows:
        st = r.get("status")
        summary[st if st in ("eligible", "upgrade", "replace") else "unscored"] += 1
        grp = r.get("work_group") or "-"
        summary["per_group"][grp] = summary["per_group"].get(grp, 0) + 1
        if st in ("upgrade", "replace"):
            attention["need_action"] += 1
        for c in r["_insight"]["components"]:
            if c["tone"] != "bad":
                continue
            if c["label"] == "RAM":
                attention["ram_kurang"] += 1
            elif c["label"] == "Penyimpanan":
                attention["belum_ssd"] += 1
            elif c["label"] == "Baterai":
                attention["baterai_lemah"] += 1
        os_l = (r.get("os_name") or "").lower()
        r["_win11"] = ("ready" if ("windows" in os_l and "11" in os_l) or r.get("win11_ready") in (1, "1")
                       else "not_ready" if r.get("win11_ready") in (0, "0") else "unknown")
        win11[r["_win11"]] += 1
        dh = _num_or_none(r.get("disk_health_pct"))
        disk["unknown" if dh is None else "poor" if dh < 50 else "fair" if dh < 70 else "good"] += 1
    return {"summary": summary, "attention": attention, "win11": win11, "disk": disk,
            "pengadaan": _build_pengadaan(rows, current_year)}


_ELIGIBILITY_FILTERS = ("eligible", "upgrade", "replace", "unscored")


@admin_bp.route("/")
@login_required
def dashboard():
    view = request.args.get("view", "laptop")
    if view == "pengadaan":  # alias lama
        return redirect(url_for("admin.dashboard", view="analysis") + "#pengadaan")
    if view not in DASH_VIEWS:
        view = "laptop"

    current_year = datetime.now().year
    ctx = {"view": view, "current_year": current_year, "wg_label": wg_labels(),
           "group_label": group_label, "status_label": STATUS_LABEL,
           "groups": scoring_config.all_groups(active_only=True),
           "q": request.args.get("q", "").strip(),
           "sort": request.args.get("sort", ""), "dir": "asc" if request.args.get("dir") == "asc" else "desc"}

    all_rows = db.latest_per_device()
    # Kartu ringkasan Inventaris selalu dari seluruh aset (bukan hasil filter).
    ctx["asset_summary"] = _asset_summary(all_rows)

    if view == "laptop":
        rows, filters, sort, direction = inventory_rows(request.args)
        total_filtered = len(rows)
        pages = max(1, -(-total_filtered // INVENTORY_PER_PAGE))
        try:
            page = min(max(1, int(request.args.get("page", 1))), pages)
        except ValueError:
            page = 1
        start = (page - 1) * INVENTORY_PER_PAGE
        ctx.update(rows=rows[start:start + INVENTORY_PER_PAGE], filters=filters,
                   sort=sort, dir=direction, total_filtered=total_filtered,
                   page=page, pages=pages, options=_inventory_options(all_rows),
                   filtered=any(filters.values()))
        # Parameter query tanpa `page` untuk tautan paginasi / ekspor.
        ctx["query_args"] = {k: v for k, v in filters.items() if v}
        ctx["query_args"].update(sort=sort, dir=direction)
    elif view == "karyawan":
        try:
            employees = db.latest_per_employee()
        except AttributeError:
            employees = []  # migrasi belum jalan — tab kosong
        q = ctx["q"].lower()
        if q:
            employees = [e for e in employees if q in " ".join(str(e.get(k) or "") for k in (
                "emp_full_name", "emp_company", "emp_current_position", "device_brand",
                "device_model", "device_serial")).lower()]
        ctx["employees"] = employees
    else:  # analysis
        a = _analysis_context(all_rows, current_year)
        elig = request.args.get("eligibility", "")
        if elig not in _ELIGIBILITY_FILTERS:
            elig = ""
        rows = all_rows
        if elig:
            rows = [r for r in rows if (r.get("status") or "unscored") == elig]
        q = ctx["q"].lower()
        if q:
            rows = [r for r in rows if q in " ".join(str(r.get(k) or "") for k in (
                "holder_name", "serial_number", "device_serial", "device_brand",
                "device_model", "asset_no", "work_group")).lower()]
        sort = _sort_rows(rows, _ANALYSIS_SORTS, ctx["sort"], ctx["dir"], "score")
        ctx.update(a, rows=rows, sort=sort, eligibility=elig)
    return render_template("admin/dashboard.html", **ctx)


def _months_since(ts):
    """Berapa bulan (perkiraan) sejak timestamp ISO; None bila tak terbaca."""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "").split(".")[0])
    except (ValueError, TypeError):
        return None
    now = datetime.now()
    return (now.year - dt.year) * 12 + (now.month - dt.month)


def _build_pengadaan(rows, current_year):
    """Agregat keputusan pengadaan (kartu actionable) dari latest_per_device().

    Tiap kategori menyimpan daftar singkat unit (nama + laptop) agar bisa
    ditindaklanjuti, bukan sekadar angka.
    """
    def unit(r):
        return {
            "device_id": r.get("device_id"),
            "holder_name": r.get("holder_name") or "-",
            "laptop": ((r.get("device_brand") or "-") + " "
                       + (r.get("device_model") or "")).strip(),
            "serial": r.get("serial_number") or r.get("device_serial") or "-",
            "group_label": group_label(r),
            "detail": "",
        }

    perlu_ganti, mendekati_pensiun, belum_win11, disk_lemah, kedaluwarsa = [], [], [], [], []
    per_group = {}  # kelompok -> jumlah perlu tindakan (upgrade+replace)

    for r in rows:
        st = r.get("status")
        if st in ("upgrade", "replace"):
            grp = group_label(r)
            per_group[grp] = per_group.get(grp, 0) + 1
        if st == "replace":
            perlu_ganti.append(unit(r))
        eol = r.get("eol_year")
        if eol is not None and eol <= current_year + 1:
            u = unit(r); u["detail"] = f"Pensiun {eol}"; mendekati_pensiun.append(u)
        # Lewati bila OS sudah Windows 11 (flag tak relevan; cegah false negative
        # collector tanpa admin yang gagal baca TPM/Secure Boot).
        os_name = (r.get("os_name") or "").lower()
        already_win11 = "windows" in os_name and "11" in os_name
        if r.get("win11_ready") in (0, "0") and not already_win11:
            u = unit(r)
            u["detail"] = (r.get("win11_blockers") or "Belum memenuhi syarat").strip()
            belum_win11.append(u)
        dh = r.get("disk_health_pct")
        if dh is not None and dh < 50:
            u = unit(r); u["detail"] = f"Disk {round(dh)}%"; disk_lemah.append(u)
        months = _months_since(r.get("submitted_at"))
        if months is not None and months > 6:
            u = unit(r); u["detail"] = f"{months} bln lalu"; kedaluwarsa.append(u)

    return {
        "perlu_ganti": perlu_ganti,
        "mendekati_pensiun": mendekati_pensiun,
        "belum_win11": belum_win11,
        "disk_lemah": disk_lemah,
        "kedaluwarsa": kedaluwarsa,
        "per_group": per_group,
    }


def _num_or_none(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _build_report(rows, current_year):
    """Agregat siap-laporan dari latest_per_device(): ringkasan armada, rincian per
    kelompok, daftar prioritas tindakan, dan rencana EOL/pengadaan."""
    profiles = scoring_config.get_profiles()
    labels = scoring_config.get_labels()

    # 1) Ringkasan armada.
    per_status = {"eligible": 0, "upgrade": 0, "replace": 0}
    score_sum = score_n = 0
    for r in rows:
        st = r.get("status")
        if st in per_status:
            per_status[st] += 1
        sc = r.get("score_total")
        if sc is not None:
            score_sum += sc; score_n += 1
    total = len(rows)
    unscored = sum(1 for r in rows if r.get("status") not in per_status)
    summary = {
        "total": total, "per_status": per_status,
        "unscored": unscored,  # tanpa kategori kerja -> belum dinilai
        "pct_unscored": round(100 * unscored / total) if total else 0,
        "pct": {k: (round(100 * v / total) if total else 0) for k, v in per_status.items()},
        "avg_score": round(score_sum / score_n) if score_n else None,
    }

    # 2) Rincian per kelompok kerja.
    groups = {}
    for r in rows:
        key = r.get("work_group") or "-"
        g = groups.setdefault(key, {
            "key": key, "label": labels.get(key, key) if key != "-" else "Belum ditentukan",
            "count": 0, "eligible": 0, "upgrade": 0, "replace": 0,
            "score_sum": 0, "score_n": 0, "ram_low": 0, "cpu_low": 0})
        g["count"] += 1
        st = r.get("status")
        if st in ("eligible", "upgrade", "replace"):
            g[st] += 1
        sc = r.get("score_total")
        if sc is not None:
            g["score_sum"] += sc; g["score_n"] += 1
        prof = profiles.get(key)
        if prof:
            ram = _num_or_none(r.get("ram_gb"))
            if ram is not None and ram < prof["ram_min"]:
                g["ram_low"] += 1
            pm = _num_or_none(r.get("cpu_passmark"))
            if pm is not None and pm > 0 and pm < prof["cpu_floor"]:
                g["cpu_low"] += 1
    per_group = []
    for g in groups.values():
        g["avg_score"] = round(g["score_sum"] / g["score_n"]) if g["score_n"] else None
        per_group.append(g)
    per_group.sort(key=lambda g: (-g["replace"], -g["upgrade"], g["label"]))

    # 3) Daftar prioritas tindakan (Upgrade/Ganti).
    priority = []
    for r in rows:
        st = r.get("status")
        if st not in ("upgrade", "replace"):
            continue
        priority.append({
            "holder": r.get("holder_name") or "-",
            "group": labels.get(r.get("work_group"), r.get("work_group") or "-"),
            "laptop": ((r.get("device_brand") or "-") + " "
                       + (r.get("device_model") or "")).strip(),
            "serial": r.get("serial_number") or r.get("device_serial") or "-",
            "score": r.get("score_total"), "status": st,
            "reasons": _parse_reasons(r.get("status_reasons")),
            "device_id": r.get("device_id"),
        })
    priority.sort(key=lambda p: (_STATUS_RANK.get(p["status"], 9),
                                 p["score"] if p["score"] is not None else 999))

    # 4) Rencana pengadaan & EOL.
    eol_rows = []
    eol_by_year = {}
    for r in rows:
        eol = r.get("eol_year")
        if eol is None:
            continue
        eol_by_year[eol] = eol_by_year.get(eol, 0) + 1
        eol_rows.append({
            "holder": r.get("holder_name") or "-",
            "group": labels.get(r.get("work_group"), r.get("work_group") or "-"),
            "laptop": ((r.get("device_brand") or "-") + " "
                       + (r.get("device_model") or "")).strip(),
            "purchase_year": r.get("purchase_year"), "eol_year": eol,
            "overdue": eol <= current_year, "status": r.get("status"),
        })
    eol_rows.sort(key=lambda e: (e["eol_year"] or 9999, e["holder"]))
    no_eol = sum(1 for r in rows if r.get("eol_year") is None)

    return {
        "summary": summary, "per_group": per_group, "priority": priority,
        "eol_rows": eol_rows, "eol_by_year": sorted(eol_by_year.items()),
        "no_eol": no_eol,
    }


@admin_bp.route("/report")
@login_required
def report():
    """Halaman laporan ringkas (copy-paste ke Word): ringkasan armada, per kelompok,
    prioritas tindakan, rencana EOL, metodologi perhitungan, & sumber."""
    rows = db.latest_per_device()
    current_year = datetime.now().year
    report = _build_report(rows, current_year)

    # Lampiran: satu baris per karyawan terdata (+ laptop terbarunya).
    try:
        employees = db.latest_per_employee()
    except (AttributeError, Exception):
        employees = []
    for e in employees:
        e["_reasons"] = _parse_reasons(e.get("status_reasons"))

    # "Belum terdata" tak bisa dinamai (tak ada roster master) — tampilkan selisih
    # terhadap target headcount bila admin memberikannya via ?target=NN.
    target = _to_int(request.args.get("target"))
    coverage = None
    if target and target > 0:
        coverage = {"target": target, "terdata": len(employees),
                    "belum": max(0, target - len(employees))}

    return render_template(
        "admin/report.html",
        report=report, employees=employees, coverage=coverage,
        current_year=current_year,
        profiles=scoring_config.all_profiles(),
        members=scoring_config.profile_members(),
        settings=scoring_config.get_settings(),
        status_label=STATUS_LABEL, group_label=group_label,
        emp_status_label={"active": "Aktif", "resigned": "Resign"},
        generated=datetime.now().strftime("%d-%m-%Y %H:%M"),
    )


@admin_bp.route("/laptop/<int:device_id>")
@login_required
def laptop_detail(device_id):
    data = db.device_with_history(device_id)
    if not data.get("device"):
        return Response("Laptop tidak ditemukan.", status=404)
    for s in data["submissions"]:
        s["_reasons"] = _parse_reasons(s.get("status_reasons"))
    latest = data["submissions"][0] if data["submissions"] else None
    current_year = datetime.now().year
    insights = build_insights(latest, current_year=current_year) if latest else None
    suggest = suggest_placement(latest, current_year=current_year) if latest else None
    return render_template("admin/detail.html", device=data["device"],
                           submissions=data["submissions"], latest=latest,
                           wg_label=wg_labels(), group_label=group_label,
                           status_label=STATUS_LABEL, profiles=get_profiles(),
                           insights=insights, suggest=suggest)


@admin_bp.route("/device/<int:device_id>")
@login_required
def device_detail(device_id):
    # Back-compat: slug lama -> redirect 302 ke /admin/laptop/<id>.
    return redirect(url_for("admin.laptop_detail", device_id=device_id), code=302)


@admin_bp.route("/karyawan/<int:employee_id>")
@login_required
def employee_detail(employee_id):
    data = db.employee_with_history(employee_id)
    if not data.get("employee"):
        return Response("Karyawan tidak ditemukan.", status=404)
    for s in data["submissions"]:
        s["_reasons"] = _parse_reasons(s.get("status_reasons"))
    latest = data["submissions"][0] if data["submissions"] else None
    current_year = datetime.now().year
    insights = build_insights(latest, current_year=current_year) if latest else None
    suggest = suggest_placement(latest, current_year=current_year) if latest else None
    return render_template("admin/employee_detail.html", employee=data["employee"],
                           submissions=data["submissions"], latest=latest,
                           wg_label=wg_labels(), group_label=group_label,
                           status_label=STATUS_LABEL, profiles=get_profiles(),
                           insights=insights, suggest=suggest)


# ---------------------------------------------------------------------------
# EDIT submission (admin-only) + Hitung ulang skor (per laptop & massal)
# ---------------------------------------------------------------------------
# Kolom yang boleh diedit admin, dikelompokkan untuk render form (label, kind).
# kind: "text" | "number" | "date" | "textarea" | "group" | list[(value,label)] (select)
_LAPTOP_STATUS_OPTS = [("", "—")] + labels.options(labels.OWNERSHIP)
_PHYS_OPTS = [("", "—")] + labels.options(labels.CONDITION)
_DEVICE_TYPE_OPTS = [("", "—")] + labels.options(labels.DEVICE_TYPE)
_ASSET_STATUS_OPTS = [("", "—")] + labels.options(labels.ASSET_STATUS)
_YESNO_OPTS = [("", "Tak diketahui"), ("1", "Ya"), ("0", "Tidak")]

EDIT_SECTIONS = [
    ("Informasi Aset", [
        ("device_type", "Jenis Perangkat", _DEVICE_TYPE_OPTS),
        ("laptop_status", "Kepemilikan", _LAPTOP_STATUS_OPTS),
        ("asset_company", "Perusahaan Aset", "text"),
        ("asset_location", "Lokasi Aset", "text"),
        ("asset_status", "Status Aset", _ASSET_STATUS_OPTS),
        ("work_group", "Kategori Kebutuhan Kerja", "group"),
        ("work_group_other", "Kategori (bila Lainnya)", "text"),
    ]),
    ("Pengguna Aset", [
        ("holder_name", "Nama", "text"),
        ("holder_position", "Jabatan", "text"),
        ("holder_company", "Perusahaan", "text"),
        ("holder_location", "Lokasi/Cabang", "text"),
        ("assigned_at", "Tanggal Penyerahan", "date"),
    ]),
    ("Identitas Perangkat", [
        ("serial_number", "Nomor Seri", "text"),
        ("asset_no", "No. Aset", "text"),
        ("hostname", "Hostname", "text"),
        ("mac_address", "MAC Address", "text"),
    ]),
    ("CPU & GPU", [
        ("cpu_model", "CPU / Prosesor", "text"),
        ("cpu_cores", "Core CPU", "number"),
        ("cpu_threads", "Thread CPU", "number"),
        ("cpu_speed_mhz", "Kecepatan CPU (MHz)", "number"),
        ("gpu", "GPU / Kartu Grafis", "text"),
        ("motherboard", "Motherboard", "text"),
    ]),
    ("RAM", [
        ("ram_gb", "RAM (GB)", "number"),
        ("ram_type", "Tipe RAM", "text"),
        ("ram_speed_mhz", "Kecepatan RAM (MHz)", "number"),
        ("ram_usage_pct", "Pemakaian RAM saat cek (%)", "number"),
        ("ram_slots_total", "Slot RAM Total", "number"),
        ("ram_slots_used", "Slot RAM Terisi", "number"),
        ("ram_max_gb", "RAM Maksimum (GB)", "number"),
    ]),
    ("Penyimpanan & OS", [
        ("ssd_gb", "SSD (GB)", "number"),
        ("ssd_type", "Tipe SSD (NVMe/SATA)", "text"),
        ("hdd_gb", "HDD (GB)", "number"),
        ("os_total_gb", "Total Disk OS (GB)", "number"),
        ("os_free_gb", "Sisa Disk OS (GB)", "number"),
        ("disk_health_pct", "Kesehatan Disk (%)", "number"),
        ("os_name", "Sistem Operasi", "text"),
    ]),
    ("Windows 11 & Keamanan", [
        ("tpm_version", "Versi TPM", "text"),
        ("secure_boot", "Secure Boot", _YESNO_OPTS),
        ("win11_ready", "Siap Windows 11 (indikasi)", _YESNO_OPTS),
        ("win11_blockers", "Kendala Windows 11", "text"),
    ]),
    ("Baterai", [
        ("battery_pct", "Daya saat cek (%)", "number"),
        ("battery_health_pct", "Kesehatan Baterai (%)", "number"),
        ("battery_wh_full", "Kapasitas Penuh (Wh)", "number"),
        ("battery_wh_design", "Kapasitas Desain (Wh)", "number"),
    ]),
    ("Kondisi & Kelengkapan", [
        ("physical_condition", "Kondisi Fisik", _PHYS_OPTS),
        ("accessories", "Kelengkapan", "text"),
        ("purchase_year", "Tahun Pembelian", "number"),
        ("issues", "Keluhan / Kerusakan", "textarea"),
    ]),
]

_EDIT_INT_COLS = {"cpu_cores", "cpu_threads", "cpu_speed_mhz", "ram_speed_mhz",
                  "ram_slots_total", "ram_slots_used", "secure_boot", "win11_ready",
                  "purchase_year"}
_EDIT_FLOAT_COLS = {"ram_gb", "ram_usage_pct", "ram_max_gb", "ssd_gb", "hdd_gb",
                    "os_total_gb", "os_free_gb", "disk_health_pct", "battery_pct",
                    "battery_health_pct", "battery_wh_full", "battery_wh_design"}
# Semua kolom yang boleh diset dari form edit.
_EDIT_COLS = [c for _sec, fields in EDIT_SECTIONS for (c, _l, _k) in fields]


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


def _valid_date(v):
    try:
        datetime.strptime(str(v), "%Y-%m-%d")
        return True
    except ValueError:
        return False


def _rescore_fields(sub):
    """Hitung ulang skor untuk dict `sub` (kolom DB) -> dict kolom skor utk update.

    cpu_passmark SELALU diturunkan ulang dari cpu_model (sama seperti saat submit
    di routes_public): tak ada jalur input manual untuk PassMark, sehingga nilai
    tersimpan hanyalah cache turunan. Menurunkan ulang membuat 'Hitung ulang semua'
    ikut MEMPERBAIKI baris lama yang skornya menggelembung akibat pencocokan lama.
    Bila model tak dikenali -> estimasi kasar dari thread/core (§6).
    """
    # Tanpa work_group -> belum dinilai (kolom skor None). Lihat scoring.score_fields.
    return score_fields(sub, current_year=datetime.now().year)


@admin_bp.route("/submission/<int:submission_id>/edit", methods=["GET", "POST"])
@login_required
def edit_submission(submission_id):
    sub = db.get_submission(submission_id)
    if not sub:
        return Response("Submission tidak ditemukan.", status=404)

    if request.method == "POST":
        valid_keys = {g["key"] for g in scoring_config.all_groups()}
        valid_keys.add("other")
        data = {}
        for col in _EDIT_COLS:
            if col not in request.form:
                continue
            raw = (request.form.get(col) or "").strip()
            if col in _EDIT_INT_COLS:
                data[col] = _to_int(raw) if raw != "" else None
            elif col in _EDIT_FLOAT_COLS:
                data[col] = _to_float(raw) if raw != "" else None
            else:
                data[col] = raw or None

        # Validasi & normalisasi kelompok kerja.
        wg = data.get("work_group")
        if wg and wg not in valid_keys:
            flash("Kelompok kerja tidak valid.", "error")
            return redirect(url_for("admin.edit_submission", submission_id=submission_id))
        if wg != "other":
            data["work_group_other"] = None
        # Pemegang & kategori opsional (aset boleh tanpa pengguna / belum dinilai).
        if data.get("assigned_at") and not _valid_date(data["assigned_at"]):
            flash("Tanggal penyerahan tidak valid.", "error")
            return redirect(url_for("admin.edit_submission", submission_id=submission_id))

        # Gabung data lama + perubahan, lalu hitung ulang skor.
        merged = {**sub, **data}
        data.update(_rescore_fields(merged))
        db.update_submission(submission_id, data)
        flash("Perubahan tersimpan & skor dihitung ulang.", "ok")
        return redirect(url_for("admin.laptop_detail", device_id=sub["device_id"]))

    return render_template(
        "admin/edit_submission.html", sub=sub, sections=EDIT_SECTIONS,
        groups=scoring_config.all_groups(active_only=False),
        status_label=STATUS_LABEL,
    )


@admin_bp.route("/laptop/<int:device_id>/recalc", methods=["POST"])
@login_required
def recalc_laptop(device_id):
    data = db.device_with_history(device_id)
    if not data.get("device"):
        return Response("Laptop tidak ditemukan.", status=404)
    n = 0
    for s in data["submissions"]:
        db.update_submission(s["id"], _rescore_fields(s))
        n += 1
    flash(f"Skor {n} riwayat laptop ini diperbarui.", "ok")
    return redirect(url_for("admin.laptop_detail", device_id=device_id))


@admin_bp.route("/bulk-placement", methods=["POST"])
@login_required
def bulk_placement():
    """Ubah PENEMPATAN (kelompok kerja / perusahaan / lokasi) untuk banyak laptop
    terpilih sekaligus. Bekerja pada submission TERBARU tiap laptop (id dikirim dari
    checkbox di tab Laptop). Hanya field yang diisi yang diterapkan; field kosong
    dibiarkan. Skor dihitung ulang (kelompok memengaruhi profil/skor)."""
    ids = []
    for raw in request.form.getlist("ids"):
        v = _to_int(raw)
        if v is not None:
            ids.append(v)
    if not ids:
        flash("Tidak ada laptop yang dipilih.", "error")
        return redirect(url_for("admin.dashboard"))

    # Susun perubahan dari field yang DIISI saja (kosong = jangan ubah).
    changes = {}
    wg = (request.form.get("set_work_group") or "").strip()
    if wg:
        valid_keys = {g["key"] for g in scoring_config.all_groups()}
        valid_keys.add("other")
        if wg not in valid_keys:
            flash("Kelompok kerja tidak valid.", "error")
            return redirect(url_for("admin.dashboard"))
        changes["work_group"] = wg
        if wg == "other":
            other = (request.form.get("set_work_group_other") or "").strip()
            changes["work_group_other"] = other or None
        else:
            changes["work_group_other"] = None
    company = (request.form.get("set_holder_company") or "").strip()
    if company:
        changes["holder_company"] = company
    location = (request.form.get("set_holder_location") or "").strip()
    if location:
        changes["holder_location"] = location
    for key in ("asset_company", "asset_location"):
        val = (request.form.get("set_" + key) or "").strip()
        if val:
            changes[key] = val
    asset_status = (request.form.get("set_asset_status") or "").strip()
    if asset_status:
        if asset_status not in labels.ASSET_STATUS:
            flash("Status aset tidak valid.", "error")
            return redirect(url_for("admin.dashboard"))
        changes["asset_status"] = asset_status

    if not changes:
        flash("Tidak ada field penempatan yang diisi untuk diubah.", "error")
        return redirect(url_for("admin.dashboard"))

    n = 0
    for sid in ids:
        sub = db.get_submission(sid)
        if not sub:
            continue
        merged = {**sub, **changes}
        data = dict(changes)
        data.update(_rescore_fields(merged))  # kelompok memengaruhi skor
        db.update_submission(sid, data)
        n += 1

    fields_txt = ", ".join(
        lbl for key, lbl in (("work_group", "kelompok"),
                             ("holder_company", "perusahaan"),
                             ("holder_location", "lokasi"),
                             ("asset_company", "perusahaan aset"),
                             ("asset_location", "lokasi aset"),
                             ("asset_status", "status aset"))
        if key in changes)
    flash(f"Penempatan ({fields_txt}) diperbarui untuk {n} laptop & skor dihitung ulang.", "ok")
    return redirect(url_for("admin.dashboard"))


@admin_bp.route("/bulk-placement-employee", methods=["POST"])
@login_required
def bulk_placement_employee():
    """Ubah PENEMPATAN karyawan terpilih (kelompok / perusahaan / jabatan / status)
    dari tab Karyawan. Bila kelompok diubah, submission TERBARU karyawan ikut
    diselaraskan & skornya dihitung ulang agar penilaian konsisten."""
    ids = []
    for raw in request.form.getlist("ids"):
        v = _to_int(raw)
        if v is not None:
            ids.append(v)
    if not ids:
        flash("Tidak ada karyawan yang dipilih.", "error")
        return redirect(url_for("admin.dashboard", view="karyawan"))

    emp_changes = {}
    wg = (request.form.get("set_work_group") or "").strip()
    wg_other = (request.form.get("set_work_group_other") or "").strip()
    if wg:
        valid_keys = {g["key"] for g in scoring_config.all_groups()}
        valid_keys.add("other")
        if wg not in valid_keys:
            flash("Kelompok kerja tidak valid.", "error")
            return redirect(url_for("admin.dashboard", view="karyawan"))
        emp_changes["current_work_group"] = wg
    company = (request.form.get("set_holder_company") or "").strip()
    if company:
        emp_changes["company"] = company
    position = (request.form.get("set_holder_position") or "").strip()
    if position:
        emp_changes["current_position"] = position
    status = (request.form.get("set_status") or "").strip()
    if status in ("active", "resigned"):
        emp_changes["status"] = status

    if not emp_changes:
        flash("Tidak ada field penempatan yang diisi untuk diubah.", "error")
        return redirect(url_for("admin.dashboard", view="karyawan"))

    n = 0
    for eid in ids:
        hist = db.employee_with_history(eid)
        if not hist.get("employee"):
            continue
        db.update_employee(eid, emp_changes)
        # Kelompok berubah -> selaraskan submission terbaru + hitung ulang skor.
        if wg and hist["submissions"]:
            latest = hist["submissions"][0]
            sdata = {"work_group": wg,
                     "work_group_other": (wg_other or None) if wg == "other" else None}
            sdata.update(_rescore_fields({**latest, **sdata}))
            db.update_submission(latest["id"], sdata)
        n += 1

    fields_txt = ", ".join(
        lbl for key, lbl in (("current_work_group", "kelompok"),
                             ("company", "perusahaan"),
                             ("current_position", "jabatan"),
                             ("status", "status"))
        if key in emp_changes)
    flash(f"Penempatan ({fields_txt}) diperbarui untuk {n} karyawan.", "ok")
    return redirect(url_for("admin.dashboard", view="karyawan"))


@admin_bp.route("/recalc-all", methods=["POST"])
@login_required
def recalc_all():
    n = 0
    for s in db.all_submissions():
        db.update_submission(s["id"], _rescore_fields(s))
        n += 1
    flash(f"Skor {n} submission diperbarui sesuai parameter terbaru.", "ok")
    return redirect(url_for("admin.dashboard", view="analysis"))


# ---------------------------------------------------------------------------
# Parameter skoring & kelola kelompok kerja (/admin/skoring)
# ---------------------------------------------------------------------------
@admin_bp.route("/skoring")
@login_required
def scoring_page():
    return render_template(
        "admin/scoring.html",
        profiles=scoring_config.all_profiles(),
        groups=scoring_config.all_groups(active_only=False),
        members=scoring_config.profile_members(),
        settings=scoring_config.get_settings(),
    )


@admin_bp.route("/skoring/profil/<key>", methods=["POST"])
@login_required
def scoring_update_profile(key):
    """Edit angka 1 profil — memengaruhi SEMUA kelompok yang menunjuk ke profil ini."""
    fields = {"label": request.form.get("label")}
    for col in ("cpu_floor", "cpu_ideal", "ram_min", "ram_ideal", "sort_order"):
        fields[col] = _to_int(request.form.get(col))
    for col in ("w_cpu", "w_ram", "w_storage", "w_battery"):
        fields[col] = _to_float(request.form.get(col))
    scoring_config.update_profile(key, fields)
    flash(f"Profil '{key}' diperbarui. Klik 'Hitung ulang semua' agar skor ikut berubah.", "ok")
    return redirect(url_for("admin.scoring_page"))


@admin_bp.route("/skoring/profil", methods=["POST"])
@login_required
def scoring_create_profile():
    profile = {}
    for col in ("cpu_floor", "cpu_ideal", "ram_min", "ram_ideal", "sort_order"):
        v = _to_int(request.form.get(col))
        if v is not None:
            profile[col] = v
    for col in ("w_cpu", "w_ram", "w_storage", "w_battery"):
        v = _to_float(request.form.get(col))
        if v is not None:
            profile[col] = v
    ok, msg = scoring_config.create_profile(
        request.form.get("key"), request.form.get("label"), profile)
    flash(("Profil baru ditambahkan." if ok else msg), "ok" if ok else "error")
    return redirect(url_for("admin.scoring_page"))


@admin_bp.route("/skoring/grup/<key>", methods=["POST"])
@login_required
def scoring_update_group(key):
    fields = {
        "label": request.form.get("label"),
        "profile_key": request.form.get("profile_key"),
        "sort_order": _to_int(request.form.get("sort_order")),
        "is_active": request.form.get("is_active") == "on",
    }
    scoring_config.update_group(key, fields)
    flash(f"Kelompok '{key}' diperbarui.", "ok")
    return redirect(url_for("admin.scoring_page"))


@admin_bp.route("/skoring/grup", methods=["POST"])
@login_required
def scoring_create_group():
    ok, msg = scoring_config.create_group(
        request.form.get("key"), request.form.get("label"),
        request.form.get("profile_key"), _to_int(request.form.get("sort_order")))
    flash(("Kelompok baru ditambahkan." if ok else msg), "ok" if ok else "error")
    return redirect(url_for("admin.scoring_page"))


@admin_bp.route("/skoring/ambang", methods=["POST"])
@login_required
def scoring_update_settings():
    fields = {}
    for k in ("status_eligible_min", "status_upgrade_min", "base_lifespan_years",
              "blend_spec", "blend_load"):
        v = _to_float(request.form.get(k))
        if v is not None:
            fields[k] = v
    scoring_config.update_settings(fields)
    flash("Ambang skoring diperbarui. Klik 'Hitung ulang semua' agar skor ikut berubah.", "ok")
    return redirect(url_for("admin.scoring_page"))


# ---------------------------------------------------------------------------
# Export PDF (fpdf2) — laporan per laptop & per karyawan.
# ---------------------------------------------------------------------------
def _ascii_filename(text, fallback):
    """Slug nama file ASCII aman untuk header Content-Disposition."""
    import re
    s = (text or "").strip()
    s = s.encode("ascii", "ignore").decode("ascii")
    s = re.sub(r"[^A-Za-z0-9._-]+", "-", s).strip("-")
    return s or fallback


@admin_bp.route("/laptop/<int:device_id>/export.pdf")
@login_required
def laptop_export_pdf(device_id):
    import pdf_export
    data = db.device_with_history(device_id)
    if not data.get("device"):
        return Response("Laptop tidak ditemukan.", status=404)
    latest = data["submissions"][0] if data["submissions"] else None
    insights = build_insights(latest, current_year=datetime.now().year) if latest else None
    pdf_bytes = pdf_export.laptop_pdf(data["device"], data["submissions"], latest, insights)
    serial = data["device"].get("serial_number") or f"id{device_id}"
    fname = f"laptop-{_ascii_filename(serial, 'laptop')}.pdf"
    return Response(pdf_bytes, mimetype="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename={fname}"})


@admin_bp.route("/karyawan/<int:employee_id>/export.pdf")
@login_required
def employee_export_pdf(employee_id):
    import pdf_export
    data = db.employee_with_history(employee_id)
    if not data.get("employee"):
        return Response("Karyawan tidak ditemukan.", status=404)
    latest = data["submissions"][0] if data["submissions"] else None
    insights = build_insights(latest, current_year=datetime.now().year) if latest else None
    pdf_bytes = pdf_export.employee_pdf(data["employee"], data["submissions"], latest, insights)
    nama = data["employee"].get("full_name") or f"id{employee_id}"
    fname = f"karyawan-{_ascii_filename(nama, 'karyawan')}.pdf"
    return Response(pdf_bytes, mimetype="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename={fname}"})


def _row_company(r):
    """Perusahaan efektif sebuah baris (sama dengan agregat dashboard)."""
    return (r.get("asset_company") or r.get("holder_company") or "").strip()


@admin_bp.route("/export-simple.xlsx")
@login_required
def export_simple_xlsx():
    """Export XLSX polos: daftar aset apa adanya, TANPA skoring. Opsional ?company=
    untuk membatasi ke satu perusahaan (cocok persis, tak peduli huruf besar/kecil)."""
    import xlsx_export

    rows = db.latest_per_device()
    company = (request.args.get("company") or "").strip()
    if company:
        rows = [r for r in rows if _row_company(r).lower() == company.lower()]
    wb = xlsx_export.build_plain_workbook(rows, wg_labels=wg_labels())

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    slug = re.sub(r"[^A-Za-z0-9]+", "-", company).strip("-").lower() if company else "semua"
    fname = f"daftar-aset-{slug}-{datetime.now().strftime('%Y%m%d')}.xlsx"
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@admin_bp.route("/export-list.xlsx")
@login_required
def export_list_xlsx():
    """Ekspor Daftar Inventaris: query & filter sama persis dengan tabel Inventaris
    (tanpa batas halaman), 1 baris per aset, tanpa skor/riwayat."""
    import xlsx_export

    rows, filters, _sort, _dir = inventory_rows(request.args)
    wb = xlsx_export.build_inventory_list_workbook(rows)
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f"daftar-inventaris-{datetime.now().strftime('%Y%m%d')}.xlsx"
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )


@admin_bp.route("/export.xlsx")
@login_required
def export_xlsx():
    """Export XLSX 4 sheet: Parameter (acuan) · Data & Perhitungan (semua masukan +
    parameter + poin komponen + skor, sebagai NILAI) · Ringkasan (bahasa manusia) ·
    Per Karyawan. Nilai dihitung di Python (mesin scoring yang sama) agar selalu
    tampil — rumus openpyxl kosong di Protected View. Lihat xlsx_export.py."""
    import xlsx_export

    rows = db.latest_per_device()
    try:
        employees = db.latest_per_employee()
    except AttributeError:
        employees = []
    wb = xlsx_export.build_workbook(
        rows,
        groups=scoring_config.all_groups(active_only=False),
        settings=scoring_config.get_settings(),
        employees=employees,
        wg_labels=wg_labels(),
        status_label=STATUS_LABEL,
    )

    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    fname = f"inventaris-laptop-{datetime.now().strftime('%Y%m%d')}.xlsx"
    return Response(
        buf.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename={fname}"},
    )
