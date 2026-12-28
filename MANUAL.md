# Manual Penggunaan & Operasional — `dandelion-trade-core v1.3.0`

**`dandelion-trade-core`** adalah mesin *algorithmic trading* multi-akun yang **deterministik, berbasis aturan matematis (*rule-based*), dan non-diskresioner** khusus untuk **CEX Linear Perpetual Futures** (`USDT`-margined swap).

Pada versi **`v1.3.0` (Model A — Laptop-First)**, seluruh alur mulai dari jelajah pasar tanpa API key, penghubungan 5 bursa, kalkulasi risiko **USDT/Rupiah**, hingga tombol darurat dapat dijalankan secara lokal dari **Local Web UI (`http://127.0.0.1:8765`)** tanpa Docker, tanpa Node.js, dan tanpa database eksternal.

---

## Daftar Isi
1. [Aturan Inti & Pengaman Sistem](#1-aturan-inti--pengaman-sistem)
2. [Instalasi & Verifikasi Lokal](#2-instalasi--verifikasi-lokal)
3. [Menjalankan Local Web UI (Cara Paling Mudah)](#3-menjalankan-local-web-ui-cara-paling-mudah)
4. [Panduan Halaman Web UI (Untuk Pengguna Umum)](#4-panduan-halaman-web-ui-untuk-pengguna-umum)
5. [Aturan Khusus 5 Bursa Target (2026)](#5-aturan-khusus-5-bursa-target-2026)
6. [Keamanan Kredensial & Penyimpanan Lokal (SQLite WAL)](#6-keamanan-kredensial--penyimpanan-lokal-sqlite-wal)
7. [Validasi Strategi di Lab Backtest (Walk-Forward)](#7-validasi-strategi-di-lab-backtest-walk-forward)
8. [SOP Kondisi Darurat & Tutup Laptop](#8-sop-kondisi-darurat--tutup-laptop)
9. [Arsitektur Sistem & Control Plane API](#9-arsitektur-sistem--control-plane-api)

---

## 1. Aturan Inti & Pengaman Sistem

| Aturan | Implementasi Teknis |
|---|---|
| **Zero Generative AI** | Tidak ada LLM atau AI generatif di dalam pemindaian pasar, penilaian sinyal, manajemen risiko, maupun eksekusi order. |
| **Strict Market Isolation** | Hanya mendukung **CEX Linear Perpetual Futures** (`BASE/QUOTE:USDT`). Spot, options, inverse swap, dan DEX (*benchmark-only*) ditolak pada eksekusi live. |
| **Guardrail Likuiditas 5%** | Total volume agregat seluruh akun dalam satu *signal wave* dibatasi maks. **5%** dari likuiditas orderbook pada pita spread **0,5%** (`min(bid, ask)`), dengan pemecahan batch, jitter **50–300 ms**, dan *mid-wave re-quote*. |
| **Presisi `Decimal` Lossless** | Seluruh harga, kuantitas, fee, notional, funding, dan slippage dihitung dengan **`Decimal`**, disimpan sebagai **`TEXT`** di SQLite (bukan float) dan **`NUMERIC`** di PostgreSQL. |
| **Keamanan Localhost Ketat** | Local Web UI hanya mengikat `127.0.0.1`, menolak header `Host` non-loopback (anti DNS-rebinding), memakai token sesi + cookie `HttpOnly; SameSite=Strict`, CSRF token per sesi, dan `html.escape()`. |
| **Anti Duplikat Klik 2×** | `SingleInstanceLock` (`msvcrt` Windows / `fcntl` Linux & macOS) memblokir instance kedua agar tidak pernah mengirim order ganda. |

---

## 2. Instalasi & Verifikasi Lokal

### Prasyarat
* **Python 3.11+** dan **`uv`** (untuk build reproducible dari `uv.lock`).

### Instalasi & Tes Lengkap
```bash
git clone https://github.com/Hylmi123/Dandelion-Trade-Core.git
cd Dandelion-Trade-Core

uv sync --locked --extra dev
uv run ruff check src tests
uv run mypy src
uv run pytest -v --cov=src --cov-report=term-missing --cov-fail-under=80
```

## 3. Menjalankan Local Web UI (Cara Paling Mudah)

### Cara Termudah (Tanpa Mengetik Command)
* **Windows:** Klik 2× **`Start-Dandelion.bat`** di folder proyek.
* **macOS:** Klik 2× **`Start-Dandelion.command`**.

### A. Mode Cepat (Jelajah / Uji Tanpa Simpan Kunci Permanen)
```bash
uv run python -m src.web.launcher
```
Browser default Anda akan otomatis terbuka ke:
`http://127.0.0.1:8765/?token=<SESSION_TOKEN>&lang=id`

### B. Mode dengan Master Passphrase (Direkomendasikan untuk Menyimpan API Key Terenkripsi)
Setel passphrase lokal di sesi terminal sebelum menjalankan launcher (jangan simpan ke file Git!):
* **Windows PowerShell:**
  ```powershell
  $env:DANDELION_MASTER_PASSPHRASE="passphrase-rahasia-minimal-8-karakter"
  uv run python -m src.web.launcher
  ```
* **Linux / macOS:**
  ```bash
  DANDELION_MASTER_PASSPHRASE="passphrase-rahasia-minimal-8-karakter" uv run python -m src.web.launcher
  ```

### Opsi CLI Launcher (`src.web.launcher`)
* `--data-dir <path>` : lokasi penyimpanan `dandelion.db` & `dandelion.lock` (default: `~/.dandelion`)
* `--port <angka>` : port awal yang dicoba (default: `8765`, otomatis mencari port kosong jika terpakai)
* `--lang id|en` : bahasa awal antarmuka (`id` atau `en`)
* `--no-browser` : jalankan server tanpa membuka browser otomatis

---

## 4. Panduan Halaman Web UI (Untuk Pengguna Umum)

1. **Beranda (`/`):**
   * **Banner Tutup Laptop:**
     * 🟢 **`AMAN UNTUK TUTUP LAPTOP`**: tidak ada order entry limit yang menggantung.
     * 🔴 **`JANGAN TUTUP — ADA ORDER ENTRY AKTIF`**: tunggu atau jeda/batalkan dulu sebelum menutup laptop.
   * **Badge Mode:** `JELAJAH (TANPA API KEY)`, `SIMULASI LIVE (SHADOW)`, atau `AKUN NYATA (LIVE)`.
   * **Kontrol Cepat:** `Jeda Entry Baru` / `Lanjutkan Entry`, tombol **`Kill-Switch Darurat`** (butuh konfirmasi eksplisit `CONFIRM_KILL`), serta tombol ganti bahasa **`ID / EN`** di pojok kanan atas navigasi.
   * **Daftar Akun Terhubung:** hanya menampilkan nama akun, bursa, dan **12-karakter `api_key_fingerprint`** — tidak pernah menampilkan API key atau secret plaintext.

2. **Hubungkan Bursa (`/onboarding` — Wizard 3 Langkah):**
   * Menampilkan **IPv4 Publik Laptop saat ini** untuk disalin ke IP Whitelist bursa.
   * Menampilkan **Checklist Khusus Bursa** yang dipilih (`One-Way Mode`, `passphrase`, dll.).
   * Memvalidasi format kunci (`HMAC_SHA256`, `ED25519` PEM, `RSA >= 2048` PEM, `CDP_JWT`), menolak izin `Withdraw`, dan mewajibkan IP Whitelist sebelum mengenkripsi ke SQLite.
   * Tersedia tombol **"Coba Dulu Tanpa API Key (Mode Jelajah)"** bagi pemula.

3. **Kalkulator Risiko (`/risk`):**
   * 3 Preset aman: **Konservatif** (`0,25%` / `2×`), **Seimbang** (`0,50%` / `3×`), dan **Kustom (Lanjutan)** (batas maksimal UI `2%` risiko & `10×` leverage).
   * Otomatis menerjemahkan angka fraksi menjadi estimasi rugi nyata dalam **USDT dan Rupiah** (mis. `0,50%` dari `$100` = **`$0.50` / `~Rp8.000`**).
   * Memilih leverage **di atas `5×`** wajib mencentang kotak konfirmasi sadar risiko.

4. **Biaya Platform (`/fees`):**
   * Membandingkan biaya entry/exit *maker-first*, total *round-trip bps*, dan interval *funding* antar bursa.

5. **Mode Jelajah (`/explore`):**
   * Ringkasan aturan teknis 2026 dari seluruh 5 bursa target tanpa perlu login API key.

6. **Lab Backtest (`/backtest`):**
   * Menampilkan **Smart Venue Hint** (bursa CEX berbiaya total efektif + funding paling rendah saat ini).
   * Tempel data OHLCV CSV Anda, tentukan `Train Bars`, `Purge Gap`, `Test Bars`, dan `Sealed Holdout`, lalu klik **Jalankan Walk-Forward Evaluator** untuk melihat status `LULUS` / `OVERFIT`, **WFE**, **DSR**, dan tabel **Cost-Stress Ladder**.

---

## 5. Aturan Khusus 5 Bursa Target (2026)

Pastikan akun bursa Anda memenuhi syarat berikut sebelum menghubungkan API key nyata (`src/adapters/venue_drivers.py`):

| Bursa (`ccxt` ID) | Pengaturan Wajib di Akun Bursa | Catatan Penting 2026 |
|---|---|---|
| **Binance USDS-M** (`binanceusdm`) | Aktifkan akun Futures dulu → **`One-Way Mode`** & **`Single-Asset Mode`**; Read + Futures Trade; wajib IP Whitelist. | Stop-loss memakai Algo Order API (`trigger=True`); WS terbagi `/public`, `/market`, `/private`; mode demo memakai `enable_demo_trading(True)` (`demo.binance.com`). |
| **Bybit** (`bybit`) | Akun Unified Trading → **`One-Way Mode`**; Read + Trade Derivatives; wajib IP Whitelist. | Diskon MNT **tidak** berlaku untuk API bot; key tanpa IP Whitelist kedaluwarsa setelah **90 hari**. |
| **OKX** (`okx`) | Wajib siapkan **`passphrase`** API; **`One-Way Mode`**; wajib IP Whitelist. | Port WS `:8443` sudah pensiun (pakai `:443`); ukuran orderbook dalam kontrak (`ctVal`); key tanpa IP dihapus setelah **14 hari** inaktif. |
| **Coinbase INTX** (`coinbaseinternational`) | Gunakan **CDP API key** (`Ed25519`/`ES256 JWT`) dengan izin Read + Trade portfolio. | INTX perpetual routed via gateway Deribit (`params.route`); perhatikan tier biaya aktual agar lolos *Cost Gate*. |
| **Kraken Futures** (`krakenfutures`) | Buat API key **terpisah dari Kraken Spot**; aktifkan Futures Trade saja. | Mendukung Unified WS & *dead-man's switch* (`cancelAllOrdersAfter`). |

---

## 6. Keamanan Kredensial & Penyimpanan Lokal (SQLite WAL)

* **Lokasi Data Default:** `~/.dandelion/dandelion.db` (SQLite mode `WAL`) dan `~/.dandelion/dandelion.lock`.
* **Enkripsi Kredensial:**
  * Jika `DANDELION_MASTER_PASSPHRASE` disetel, KEK 256-bit diturunkan di RAM memakai **Scrypt** (`salt` disimpan terpisah di `runtime_kv_state`), lalu tiap akun dienkripsi dengan **DEK acak + AES-256-GCM + AAD** (`account_id|exchange_id|key_version`).
  * Jika passphrase tidak diisi, sesi berjalan memakai KEK sementara di RAM (*ephemeral*) — cocok untuk **Mode Jelajah**.
* **Tabel Append-Only:** `decision_log`, `wave_allocation_log`, `execution_telemetry_log`, dan `security_audit_log` dilindungi trigger SQLite agar tidak bisa di-`UPDATE` atau di-`DELETE`.
* **Backup Aman:** Gunakan `SQLiteAuditStorage.backup_to(dest_path)` untuk menyalin database secara online tanpa merusak file `WAL`.
* **Peringatan Kedaluwarsa:** Gunakan `evaluate_api_key_expiry_warning()` untuk memantau batas 14 hari (OKX) dan 90 hari (Bybit).

---

## 7. Validasi Strategi di Lab Backtest (Walk-Forward)

**Jangan pernah menaikkan modal strategi yang belum lolos lab ilmiah (`src/backtest/walk_forward.py`):**

1. Bungkus histori OHLCV, `mark_price`, `funding_rate`, serta opsional `orderbook` dan `FootprintBarStats` ke dalam `BacktestBar`.
2. Kunci jendela terakhir sebagai **`sealed_holdout_bars`** dan pasang **`purge_gap_bars`** (`>= 2×` durasi tahanan posisi maksimal).
3. Gunakan asumsi realistis di `BacktestConfig`: **`touch_through_ticks >= 1`** agar limit *postOnly* hanya dianggap terisi bila harga benar-benar menembus antrian.
4. **Kriteria Lulus (`is_overfit == False`):**
   * `aggregated_oos_metrics.net_profit_usdt > 0`
   * `mean_wfe >= 0.5`
   * `deflated_sharpe_ratio >= 0.95`
   * Tier `STANDARD` pada `evaluate_cost_stress_ladder()` tetap profit
   * `run_circular_shift_placebo()` menghasilkan `p_value < 0.05`
