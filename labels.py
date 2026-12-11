# labels.py — label tampilan (Bahasa Indonesia) untuk nilai enum aset.
# Satu sumber untuk validasi submit, opsi edit admin, export, dan template.
# Nilai (key) mengikuti docs/schema.dbml & migrations/0002.

DEVICE_TYPE = {
    "laptop": "Laptop",
    "desktop": "PC Desktop",
    "mini_pc": "Mini PC",
    "workstation": "Workstation",
    "all_in_one": "All-in-One PC",
    "other": "Lainnya",
}

OWNERSHIP = {  # kolom laptop_status
    "office_inventory": "Milik perusahaan",
    "personal": "Milik pribadi",
    "rental": "Sewa",
}

ASSET_STATUS = {
    "available": "Tersedia",
    "in_use": "Digunakan",
    "repair": "Dalam perbaikan",
    "inactive": "Tidak aktif",
    "disposed": "Dihapuskan",
    "lost": "Hilang",
}

CONDITION = {  # kolom physical_condition
    "good": "Baik",
    "fair": "Cukup",
    "poor": "Rusak",
}


def options(mapping):
    """dict -> list (value, label) untuk <select>."""
    return list(mapping.items())


def label(mapping, value, default="-"):
    """Label untuk nilai; nilai tak dikenal ditampilkan apa adanya."""
    if value in (None, ""):
        return default
    return mapping.get(value, value)
