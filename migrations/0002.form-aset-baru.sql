-- 0002 — Form "Tambah Aset IT" (UI baru).
--   * holder_name & work_group jadi opsional (aset boleh tanpa pengguna / belum dinilai)
--   * laptop_status boleh 'rental' (Sewa)
--   * kolom baru: device_type, asset_company, asset_location, asset_status, assigned_at
-- SQLite tak bisa ubah NOT NULL/CHECK -> rebuild tabel (yoyo: 1 transaksi, gagal = rollback).

CREATE TABLE submissions_new (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    device_id          INTEGER NOT NULL REFERENCES devices(id),
    employee_id        INTEGER REFERENCES employees(id),
    submitted_at       TIMESTAMP NOT NULL,
    source             TEXT CHECK (source IN ('windows_script','mac_script','linux_script','manual')),
    holder_name        TEXT,
    holder_position    TEXT,
    holder_company     TEXT,
    holder_location    TEXT,
    work_group         TEXT,
    work_group_other   TEXT,
    laptop_status      TEXT CHECK (laptop_status IN ('office_inventory','personal','rental')),
    hostname           TEXT,
    mac_address        TEXT,
    serial_number      TEXT,
    asset_no           TEXT,
    cpu_model          TEXT,
    cpu_cores          INTEGER,
    cpu_threads        INTEGER,
    cpu_arch           TEXT,
    cpu_speed_mhz      INTEGER,
    cpu_passmark       INTEGER,
    cpu_usage_pct      REAL,
    gpu                TEXT,
    motherboard        TEXT,
    ram_gb             REAL,
    ram_type           TEXT,
    ram_speed_mhz      INTEGER,
    ram_usage_pct      REAL,
    ram_usage_gb       REAL,
    ram_slots_total    INTEGER,
    ram_slots_used     INTEGER,
    ram_max_gb         REAL,
    ssd_gb             REAL,
    ssd_type           TEXT,
    hdd_gb             REAL,
    disk_raw           TEXT,
    os_total_gb        REAL,
    os_free_gb         REAL,
    disk_health_pct    REAL,
    disk_health_raw    TEXT,
    battery_pct        REAL,
    battery_wh_full    REAL,
    battery_wh_design  REAL,
    battery_health_pct REAL,
    os_name            TEXT,
    tpm_version        TEXT,
    secure_boot        INTEGER,
    win11_ready        INTEGER,
    win11_blockers     TEXT,
    physical_condition TEXT CHECK (physical_condition IN ('good','fair','poor')),
    accessories        TEXT,
    purchase_year      INTEGER,
    issues             TEXT,
    score_spec         INTEGER,
    score_load         INTEGER,
    score_total        INTEGER,
    status             TEXT CHECK (status IN ('eligible','upgrade','replace')),
    status_reasons     TEXT,
    eol_year           INTEGER,
    device_type        TEXT CHECK (device_type IN ('laptop','desktop','mini_pc','workstation','all_in_one','other')),
    asset_company      TEXT,
    asset_location     TEXT,
    asset_status       TEXT CHECK (asset_status IN ('available','in_use','repair','inactive','disposed','lost')),
    assigned_at        TEXT
);

INSERT INTO submissions_new (
    id, device_id, employee_id, submitted_at, source,
    holder_name, holder_position, holder_company, holder_location,
    work_group, work_group_other, laptop_status,
    hostname, mac_address, serial_number, asset_no,
    cpu_model, cpu_cores, cpu_threads, cpu_arch, cpu_speed_mhz, cpu_passmark, cpu_usage_pct,
    gpu, motherboard,
    ram_gb, ram_type, ram_speed_mhz, ram_usage_pct, ram_usage_gb,
    ram_slots_total, ram_slots_used, ram_max_gb,
    ssd_gb, ssd_type, hdd_gb, disk_raw, os_total_gb, os_free_gb,
    disk_health_pct, disk_health_raw,
    battery_pct, battery_wh_full, battery_wh_design, battery_health_pct,
    os_name, tpm_version, secure_boot, win11_ready, win11_blockers,
    physical_condition, accessories, purchase_year, issues,
    score_spec, score_load, score_total, status, status_reasons, eol_year
)
SELECT
    id, device_id, employee_id, submitted_at, source,
    holder_name, holder_position, holder_company, holder_location,
    work_group, work_group_other, laptop_status,
    hostname, mac_address, serial_number, asset_no,
    cpu_model, cpu_cores, cpu_threads, cpu_arch, cpu_speed_mhz, cpu_passmark, cpu_usage_pct,
    gpu, motherboard,
    ram_gb, ram_type, ram_speed_mhz, ram_usage_pct, ram_usage_gb,
    ram_slots_total, ram_slots_used, ram_max_gb,
    ssd_gb, ssd_type, hdd_gb, disk_raw, os_total_gb, os_free_gb,
    disk_health_pct, disk_health_raw,
    battery_pct, battery_wh_full, battery_wh_design, battery_health_pct,
    os_name, tpm_version, secure_boot, win11_ready, win11_blockers,
    physical_condition, accessories, purchase_year, issues,
    score_spec, score_load, score_total, status, status_reasons, eol_year
FROM submissions;

DROP TABLE submissions;

ALTER TABLE submissions_new RENAME TO submissions;

CREATE INDEX IF NOT EXISTS idx_submissions_device_time ON submissions (device_id, submitted_at);
