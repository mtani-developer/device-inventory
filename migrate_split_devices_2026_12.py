# migrate_split_devices_2026_12.py — pisahkan device yang terlanjur tergabung
# karena pencocokan lewat nomor aset (sudah dihentikan; identitas = serial -> MAC).
#
# Ciri device salah-gabung: submission-nya punya serial_number berbeda-beda
# (atau beda dari serial device). Skrip memindahkan submission ber-serial lain
# ke device sendiri (dicari/dibuat per serial). Submission tanpa serial tetap.
# Merek/model device baru dikosongkan (merek tidak disimpan per submission);
# terisi otomatis saat laptop itu mengirim lagi, atau koreksi lewat admin.
#
# Idempoten. Default DRY-RUN; tambah --apply untuk menulis (backup otomatis).
#   python migrate_split_devices_2026_12.py            # lihat rencana
#   python migrate_split_devices_2026_12.py --apply    # eksekusi
#   python migrate_split_devices_2026_12.py --db path\to\inventory.db

import argparse
import shutil
import sqlite3
from collections import Counter
from datetime import datetime


def plan(conn):
    """Kembalikan list (device_id, serial_target, [submission_id...]) yang harus dipindah."""
    moves = []
    devs = conn.execute("SELECT id, serial_number FROM devices").fetchall()
    for d in devs:
        subs = conn.execute(
            "SELECT id, TRIM(serial_number) AS sn FROM submissions "
            "WHERE device_id = ? AND TRIM(IFNULL(serial_number,'')) <> ''", (d["id"],)
        ).fetchall()
        if not subs:
            continue
        keep = d["serial_number"] or Counter(s["sn"] for s in subs).most_common(1)[0][0]
        by_serial = {}
        for s in subs:
            if s["sn"] != keep:
                by_serial.setdefault(s["sn"], []).append(s["id"])
        for sn, ids in by_serial.items():
            moves.append((d["id"], sn, ids))
    return moves


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="data/inventory.db")
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()

    conn = sqlite3.connect(a.db)
    conn.row_factory = sqlite3.Row
    moves = plan(conn)
    if not moves:
        print("Tidak ada device salah-gabung. Selesai.")
        return
    for dev_id, sn, ids in moves:
        print("device #%s: pindahkan %d submission (serial %s) -> device sendiri" % (dev_id, len(ids), sn))
    if not a.apply:
        print("\nDRY-RUN. Jalankan dengan --apply untuk mengeksekusi.")
        return

    bak = "%s.pre-split-%s.bak" % (a.db, datetime.now().strftime("%Y%m%d-%H%M%S"))
    shutil.copy2(a.db, bak)
    print("Backup:", bak)
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    for dev_id, sn, ids in moves:
        row = conn.execute("SELECT id FROM devices WHERE serial_number = ?", (sn,)).fetchone()
        if row:
            new_id = row["id"]
        else:
            first = conn.execute(
                "SELECT asset_no, mac_address, MIN(submitted_at) AS t FROM submissions WHERE id IN (%s)"
                % ",".join("?" * len(ids)), ids).fetchone()
            cur = conn.execute(
                "INSERT INTO devices (serial_number, asset_no, primary_mac, first_seen_at, last_seen_at) "
                "VALUES (?, ?, ?, ?, ?)", (sn, first["asset_no"], first["mac_address"], first["t"] or now, now))
            new_id = cur.lastrowid
        conn.execute("UPDATE submissions SET device_id = ? WHERE id IN (%s)" % ",".join("?" * len(ids)),
                     [new_id] + ids)
        print("  -> device #%s (serial %s): %d submission dipindah" % (new_id, sn, len(ids)))
    conn.commit()
    print("Selesai.")


if __name__ == "__main__":
    main()
