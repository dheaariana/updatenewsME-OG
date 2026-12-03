# Dashboard Komoditas v40 – Otomatis + Pelengkap Manual

Dashboard tetap mengutamakan pengambilan data otomatis dari halaman publik Trading Economics dan ESDM.
Input manual disediakan sebagai pelengkap jika ada data yang kosong, gagal terbaca, atau perlu dikoreksi.

- Komoditas: Latest Price, Day/Month/Year %, Low–High, tanggal Low/High, Reason, dan metadata.
- ICP: melengkapi/mengoreksi harga bulanan, nama crude, dan keterangan.
- HBA: pengambilan data dari JDIH ESDM tetap tersedia; sel yang belum terisi dapat dilengkapi manual untuk HBA 1–3 Periode I/II.
- Pengambilan ulang harga komoditas memperbarui nilai yang berhasil dibaca dan mempertahankan nilai sebelumnya pada kolom yang tidak dikembalikan sumber.
- Backup/restore JSON dan CSV per tabel tersedia untuk menyimpan input tambahan.

Manual input bukan pengganti sumber otomatis; fungsinya hanya sebagai fallback/pelengkap.
