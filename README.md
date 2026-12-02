# Pengumpul UMKM dari Google Maps

Skrip ini membuka satu jendela Chromium yang terlihat (headed), memakai satu tab, dan memproses hasil secara berurutan. Hasil disimpan segera setelah satu tempat selesai agar data yang sudah terkumpul tetap ada bila proses berhenti. Skrip tidak memakai login Google dan tidak membuat nilai pengganti untuk data yang gagal dibaca.

Sebelum menggunakan pengumpulan otomatis, pastikan penggunaan Anda sesuai dengan ketentuan Google Maps dan ketentuan organisasi Anda. Jika Google menampilkan CAPTCHA, `unusual traffic`, atau halaman blokir lain, skrip langsung berhenti, menyimpan progres, dan tidak mencoba melewatinya.

## Yang perlu disiapkan

1. Instal Python versi 3.10 atau lebih baru dari [python.org](https://www.python.org/downloads/). Saat memasang di Windows, centang **Add Python to PATH**.
2. Buka PowerShell. Masuk ke folder proyek:

   ```powershell
   cd F:\scraping-umkm-test
   ```

3. Buat lingkungan Python terpisah:

   ```powershell
   py -m venv .venv
   ```

4. Aktifkan lingkungan tersebut:

   ```powershell
   .\.venv\Scripts\Activate.ps1
   ```

   Jika PowerShell menolak menjalankan file skrip, jalankan perintah ini sekali pada jendela PowerShell tersebut lalu ulangi perintah aktivasi:

   ```powershell
   Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
   ```

5. Instal paket Python dan browser Chromium yang dipakai Playwright:

   ```powershell
   python -m pip install -r requirements.txt
   python -m playwright install chromium
   ```

## Mengisi konfigurasi

Buka `config.json` dengan Notepad. Isi array `categories` hanya dengan kategori yang benar-benar ingin Anda cari. File ini sengaja tidak berisi kategori buatan atau contoh data. Daftar kecamatan Jakarta sudah disediakan dan dapat Anda kurangi bila perlu.

Pengaturan penting:

- `max_results_per_query`: batas hasil setiap kombinasi kategori–kecamatan; nilai awal 40.
- `action_delay_seconds`: jeda acak setelah tindakan di browser; nilai awal 2 sampai 5 detik.
- `query_delay_seconds`: jeda acak setelah satu query selesai; nilai awal 8 sampai 16 detik.

Jangan menambahkan nilai selain teks ke `categories` atau `kecamatan`. Simpan berkas setelah mengubahnya.

## Menjalankan

Dengan lingkungan Python masih aktif, jalankan:

```powershell
python .\scrape_umkm_maps.py
```

Jendela browser akan tampil. Jangan gunakan jendela atau tab itu selama skrip bekerja. Untuk menghentikan secara manual, tekan `Ctrl+C` di PowerShell; data yang sudah ditulis dan daftar query selesai tetap tersimpan.

## Berkas hasil dan melanjutkan proses

- `umkm_jakarta.csv` adalah keluaran utama. Header menggunakan label Bahasa Indonesia: `Rating` adalah nilai bintang, `Jumlah ulasan` adalah total ulasan, dan `Jam operasional`, `Jam buka`, serta `Jam tutup` diisi hanya dari informasi jam yang benar-benar ditampilkan Google Maps. `Kategori pencarian` berasal dari konfigurasi, sedangkan `Kategori Google Maps` adalah kategori yang tampil di detail tempat.
- `progress.json` berisi query yang sudah benar-benar selesai. Saat dijalankan lagi, query tersebut tidak diulang.
- `scraper.log` menjelaskan query, field yang tidak tersedia, duplikat, dan penyebab penghentian.

Tempat bertanda **tutup permanen** tidak dimasukkan ke CSV. Duplikat dicek memakai URL Google Maps, lalu pasangan nama dan alamat apabila keduanya tersedia. Bila suatu field tidak terlihat di Maps, nilainya kosong dan alasannya dicatat pada log; skrip tidak menebak atau mengisi data buatan.

Jika ada CAPTCHA atau blokir, tutup browser bila masih terbuka dan periksa `scraper.log`. Setelah Anda memutuskan bahwa akses dapat dilanjutkan secara sah, jalankan perintah yang sama lagi; CSV dan query yang sudah selesai tetap dipertahankan.

Catatan untuk Windows: skrip menulis waktu pengambilan dengan offset WIB `+07:00` dan tidak memerlukan paket zona-waktu tambahan.

Jika log menyatakan panel detail tempat belum tersedia, itu berarti Google Maps belum selesai menampilkan detail satu hasil. Skrip versi ini tidak berhenti: hasil tersebut dicatat, query tidak ditandai selesai, lalu dapat dicoba lagi saat skrip dijalankan ulang.

## Melengkapi kolom detail yang sudah telanjur kosong

Jika CSV sudah dibuat dengan versi skrip sebelumnya, gunakan perintah berikut. Skrip membuka satu browser headed dan hanya mengunjungi ulang URL Google Maps yang sudah tersimpan untuk melengkapi `Kategori Google Maps`, `Rating`, `Jumlah ulasan`, `Jam operasional`, `Jam buka`, dan `Jam tutup`. Baris tidak diduplikasi.

```powershell
python .\scrape_umkm_maps.py --lengkapi-csv
```

Jika perintah `python` tidak menunjuk ke lingkungan `.venv`, gunakan bentuk yang pasti ini:

```powershell
.\.venv\Scripts\python.exe .\scrape_umkm_maps.py --lengkapi-csv
```
