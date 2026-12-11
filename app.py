# app.py — entry point Flask (app-factory).
#
# Tanggung jawab Sesi 1:
#   - create_app() factory: muat config, init DB, register blueprint.
#   - init_db() saat start agar file SQLite + tabel siap.
#   - Register public_bp (form/submit/unduh) & admin_bp (dashboard/export).
#
# Catatan: endpoint lama /api/diagnostik dan semua kode Google Apps Script /
# ekspor PDF-CSV berbasis spek server SUDAH DIHAPUS. Deteksi spek kini dilakukan
# collector di laptop karyawan (lihat docs/architecture.md).

from datetime import datetime
from urllib.parse import urlparse

from flask import Flask
from werkzeug.middleware.proxy_fix import ProxyFix

import db
from config import config
from routes_admin import admin_bp
from routes_public import public_bp

_BULAN_ID = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun",
             "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def _fmt_dt(value, with_time=True):
    """Format timestamp ISO -> '24 Jun 2026, 17:14' (gaya Indonesia)."""
    if not value:
        return "—"
    try:
        dt = datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return str(value)
    s = f"{dt.day} {_BULAN_ID[dt.month - 1]} {dt.year}"
    if with_time:
        s += f", {dt.hour:02d}:{dt.minute:02d}"
    return s


# Nilai default dev di config.py. Di produksi nilai ini TIDAK boleh dipakai:
# siapa pun yang membaca repo bisa login admin / memalsukan cookie session.
_DEV_SECRET_DEFAULTS = {
    "ADMIN_PASSWORD": "admin-dev",
    "SUBMIT_TOKEN": "dev-submit-token",
    "FLASK_SECRET_KEY": "dev-secret-key-ganti-di-produksi",
}
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}


def _check_production_secrets():
    """Tolak start bila server non-lokal masih memakai secret default/kosong.

    "Lokal" = SERVER_BASE_URL menunjuk localhost (default dev). Di produksi
    SERVER_BASE_URL selalu domain publik, jadi secret wajib diisi via .env/env.
    """
    host = (urlparse(config.SERVER_BASE_URL or "").hostname or "").lower()
    if host in _LOCAL_HOSTS:
        return
    current = {
        "ADMIN_PASSWORD": config.ADMIN_PASSWORD,
        "SUBMIT_TOKEN": config.SUBMIT_TOKEN,
        "FLASK_SECRET_KEY": config.SECRET_KEY,
    }
    bad = [name for name, val in current.items()
           if not (val or "").strip() or val == _DEV_SECRET_DEFAULTS[name]]
    if bad:
        raise RuntimeError(
            "Konfigurasi tidak aman untuk produksi (SERVER_BASE_URL=%s): %s masih "
            "kosong/default. Isi nilai acak kuat di .env, mis. "
            "python -c \"import secrets; print(secrets.token_urlsafe(32))\""
            % (config.SERVER_BASE_URL, ", ".join(bad)))


def _warn_pending_migrations(app):
    """Log peringatan bila ada migrasi yoyo yang belum diterapkan (TIDAK apply).
    Migrasi dijalankan manual: `python migrate.py apply` (lihat docs/deploy.md)."""
    try:
        from migrate import _backend_and_migrations
        backend, migrations = _backend_and_migrations()
        pending = [m.id for m in backend.to_apply(migrations)]
    except Exception as exc:  # noqa: BLE001 — cek ini tak boleh menggagalkan start
        app.logger.warning("Tidak bisa cek status migrasi: %s", exc)
        return
    if pending:
        app.logger.warning(
            "MIGRASI BELUM DITERAPKAN: %s — jalankan `python migrate.py apply` "
            "(submit form bisa gagal sebelum itu).", ", ".join(pending))


def create_app():
    """Buat & konfigurasi instance Flask."""
    _check_production_secrets()
    app = Flask(__name__)
    app.config["SECRET_KEY"] = config.SECRET_KEY
    app.config["SERVER_BASE_URL"] = config.SERVER_BASE_URL
    app.config["SUBMIT_TOKEN"] = config.SUBMIT_TOKEN
    app.config["ADMIN_PASSWORD"] = config.ADMIN_PASSWORD
    app.config["DB_PATH"] = config.DB_PATH

    # Daftarkan teardown koneksi DB per-request + buat tabel bila belum ada.
    db.init_app(app)
    db.init_db()

    # Seed tabel cpu_benchmarks (idempoten) agar scoring punya acuan PassMark.
    # Defensif: bila modul/seed belum lengkap, scoring tetap jalan via fallback CSV.
    try:
        from scoring import seed_cpu_benchmarks
        seed_cpu_benchmarks()
    except Exception as exc:  # noqa: BLE001
        app.logger.warning("Lewati seed cpu_benchmarks: %s", exc)

    # Filter Jinja: format timestamp gaya Indonesia.
    app.jinja_env.filters["fmt_dt"] = _fmt_dt

    # Global Jinja: icon('nama', 'kelas') -> markup <svg> Heroicons dari registry
    # tunggal (icons.py). Hentikan penyalinan SVG inline di banyak template.
    from icons import render_icon
    app.jinja_env.globals["icon"] = render_icon

    # Global Jinja: labels.DEVICE_TYPE / OWNERSHIP / ASSET_STATUS / CONDITION + label().
    import labels
    app.jinja_env.globals["labels"] = labels

    _warn_pending_migrations(app)

    # Register blueprint.
    app.register_blueprint(public_bp)
    app.register_blueprint(admin_bp)

    # Hormati header dari reverse proxy (nginx): proto HTTPS + sub-path mount.
    # X-Forwarded-Prefix membuat url_for() & redirect ikut prefix (mis.
    # /laptop-inventory) saat app dipasang di sub-path. Tanpa proxy → no-op.
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_prefix=1)

    return app


app = create_app()


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8080, debug=True)
