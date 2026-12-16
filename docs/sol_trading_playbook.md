# Playbook & Tutorial Lengkap: Cara Analisa dan Memilih Koin Solana di GMGN

> [!NOTE]
> **Catatan Referensi Playbook Manual (Bukan Spesifikasi Parameter Engine V4.3+):**  
> Dokumen ini adalah catatan riset manual GMGN. Parameter engine otomatis DNSBP Terminal V4.3.4 (Pure Mid-Cap `$250K–$15M`, LP `>=$30K`, Top10 `<=24%`, 0–100 two-pillar score) didefinisikan di `db.py` (`DEFAULT_SETTINGS`), [`GLOSSARY.md`](../GLOSSARY.md), dan [`docs/adr/`](adr/).

Panduan ini adalah **standar kerja lengkap 5 langkah** yang saya pakai untuk menyaring ratusan koin Solana menjadi 1–2 pilihan siap beli — baik untuk **micro-cap *trenches* (`< $200K` MC)** maupun **mid-cap berlikuiditas tebal (`$500K – $20M` MC)**.

Tujuannya bukan mencari "koin yang pasti 100x", melainkan **membuang 90% jebakan (*rug*, *bundler farm*, *split-wallet dev*, dan *exit liquidity*)** agar setiap kali kamu klik **Buy**, keputusanmu berbasis data on-chain yang terukur dan punya *risk-reward* yang jelas.

---

## Peta Alur Kerja (5 Langkah)

```mermaid
flowchart TD
    A["Langkah 1: Buka 3 Radar Pasar SOL (Trending, Hot-Searches, Smart Money)"] --> B["Langkah 2: Kill-Switch 30 Detik (Bundler > 25%, Bot > 70%, LP Tipis)"]
    B -- "Kena Red Flag" --> X1["CORET / SKIP"]
    B -- "Lolos Angka Dasar" --> C["Langkah 3: Verifikasi Narasi, Sosial X & Rekam Jejak Dev"]
    C -- "Akun Rename / Farm / Tanpa Narasi" --> X2["CORET / SKIP"]
    C -- "Narasi & Dev Valid" --> D["Langkah 4: Audit Security & Forensik Top 15 Holder"]
    D -- "Transfer-in Dev / LP Tidak Aman" --> X3["CORET / SKIP"]
    D -- "Holder & Kontrak Bersih" --> E["Langkah 5: Baca Chart 15m/5m (Support vs Pisau Jatuh)"]
    E -- "Masih Downtrend / Pucuk FOMO" --> W["WATCHLIST (Tunggu Dip / Konfirmasi)"]
    E -- "Di Support / Pullback Uptrend" --> F["EKSEKUSI: Entry Cicil + TP1 (+40-50%) + SL Ketat"]
```

---

## Persiapan Awal: Manajemen Modal (Contoh Modal Rp 5 Juta / `~$300`)

Sebelum menyentuh chart, kunci dulu aturan uangnya — karena analisa sebagus apa pun tetap bisa rugi jika manajemen modalnya berantakan:

* **Jangan pernah *all-in* 1 koin:** Pecah modal `\$300` menjadi maksimal **2–3 slot** (misal `\$100–\$120` per koin) dan **wajib sisakan `\$80–\$100` (25%–35%) dalam bentuk cash `SOL`**. Cash cadangan menjaga psikologi tetap tenang kalau 1 koin kena Cut Loss.
* **Sesuaikan ekspektasi dengan Market Cap:**
  * **Micro-Cap Trenches (`$50K – $200K` MC):** Bisa naik `1x – 3x` dalam hitungan jam, tapi risiko turun `-30%` dalam 10 menit juga sangat nyata. Ukuran posisi lebih kecil (`\$75–\$100`), wajib *cut loss* cepat.
  * **Mid-Cap (`$500K – $3M` MC):** Likuiditas jauh lebih tebal (`\$80K–\$200K` LP), lebih tahan banting, masih sangat realistis untuk target `+50%` s/d `+100%` (1x).
  * **Large-Cap Meme/AI (`$5M – $20M+` MC):** Cocok untuk *swing* lebih tenang (`+30%` s/d `+80%`), slippage sangat kecil, tidak cocok untuk cari `5x` dalam semalam.
* **Cek Pair Likuiditas (*Quote Token*):** Paling ideal adalah pair langsung **`SOL`**. Jika pool utamanya paired dengan **`WBTC`** (misal ekosistem `Etchy.fun`), **`PUMP`**, atau token lain, **wajib swap melalui aggregator (GMGN / Jupiter)** supaya SOL otomatis ter-route dan perhatikan *price impact* sebelum konfirmasi.

---

## LANGKAH 1 — Membuka 3 Radar Pasar Solana (Jangan Asal Beli dari Trending!)

Buka **GMGN (`https://gmgn.ai/?chain=sol`)** dan biasakan membaca **3 tab/sumber** ini sebelum memilih satu pun koin:

### 1. Tab `Trending` (`1h`, `6h`, dan `24h`) — *Untuk Membaca Peta Narasi*
* **Fungsi sebenarnya:** Bukan untuk langsung membeli koin nomor `#1` yang sudah naik `+5,000%`, melainkan untuk membaca **tema/narasi apa yang sedang menyedot volume terbesar hari ini**.
* **Cara baca:** Jika di Top 10 Trending `6h` ada 3–4 koin dari ekosistem yang sama (contoh: koin berakhiran `...ETCH` dari `Etchy.fun`, atau koin bertema *AI Agent / Formal Verification*), artinya **uang pasar sedang mengalir ke narasi itu**. Cari koin terbersih atau proyek utamanya yang **belum terlalu telat**, bukan mengejar pucuk koin yang sudah lari.

### 2. Tab `Hot Searches` (`5m`, `1h`, `6h`) — *Untuk Mendeteksi Koin Sebelum Meledak*
* `Hot Searches` mengurutkan koin berdasarkan **`visiting_count` (berapa banyak trader yang sedang membuka/mencari koin itu)** — ini sering jadi sinyal awal sebelum koin masuk papan Trending utama.
* **Setting filter dasar yang wajib dipasang:**
  * **Security filter:** `Mint Renounced` ✅, `Freeze Renounced` ✅, `Has Social` ✅.
  * **Mode Micro-Cap (*Pre-Trending*):** `MC $30K – $200K`, `Liquidity >= $15K`, `Volume 1h >= $5K`.
  * **Mode Mid/Large-Cap (Lebih Aman):** Tanpa batas atas MC, `Liquidity >= $50K – $80K`, `Volume 6h >= $100K`, `Smart Money >= 10`.

### 3. Tab `Smart Money` & `KOL Track` — *Untuk Cek Arah Uang Pintar*
* Lihat **Net Flow** (total beli vs total jual), bukan cuma melihat satu nama KOL masuk.
* > [!WARNING]
  > **Jebakan umum pemula:** Melihat banyak transaksi KOL di suatu koin lalu ikut beli, padahal jika dicek ternyata KOL tersebut sedang **net jual** ke ritel. Contoh nyata pada studi kasus **`BEAT` (*Heartbeat*)**: saat harga ramai di `\$335K` MC, data `KOL Track` justru menunjukkan KOL net jual **`-\$2,420`** (`\$815` beli vs `\$3,235` jual).

---

## LANGKAH 2 — Memasang *Kill-Switch* 30 Detik (Filter Anti-Nyangkut)

Begitu dapat 10–15 koin dari Langkah 1, langsung saring cepat memakai tabel *Kill-Switch* di bawah. **Kalau kena zona merah, langsung tutup tabnya — jangan sayang!**

| Metrik di GMGN | Zona Hijau (Lanjut Audit) | Zona Kuning (Waspada) | Zona Merah (*Kill-Switch* — CORET!) |
| :--- | :--- | :--- | :--- |
| **Bundler Rate** | `< 15%` | `15% – 25%` | **`> 25%`** (rawan *bundled dump*) |
| **Bot / Degen Rate** | `< 45%` | `45% – 65%` | **`> 70%`** (volume palsu/bot) |
| **Top 10 Holder** | `< 20%` | `20% – 25%` | **`> 28%`** (kecuali LP/Burn/CEX) |
| **Liquidity (LP)** | `>= $20K` (micro) / `>= $80K` (mid) | `$12K – $20K` | **`< $10K`** (terlalu tipis) |
| **Smart Money & KOL** | Ada SM (`>= 10`) & KOL aktif | `3 – 9` SM | **`0` SM & `0` KOL** padahal *visit* tinggi |
| **Rat Trader / Insider** | `0%` | `< 3%` | **`> 5%`** |

> [!CAUTION]
> **Bukti nyata kenapa *Kill-Switch* ini menyelamatkan modal:**
> Koin **`Up`** (sempat `#1` Trending 1h di `\$181K` MC) saya coret karena **`bundler 43%` & `bot 75%`**. Sepuluh jam kemudian, harganya **anjlok `-95%` ke `\$8.3K` MC**. Pola serupa langsung terlihat di **`ADAM`** (`bundler 53%`, `bot 72%`) dan **`CALYPSO`** (`bundler 38%`).

---

## LANGKAH 3 — Verifikasi Keaslian Narasi, Sosial X, & Rekam Jejak Dev

Banyak koin menempel link website atau akun X asal-asalan biar terlihat seperti "proyek serius". Cek 4 hal ini di panel info token GMGN + browser:

1. **Riwayat Ganti Nama Twitter (`Twitter Rename History`):**
   * Target ideal: **`0` kali ganti nama**.
   * Jika akun X pernah ganti nama berkali-kali (apalagi `5x – 15x` seperti kasus *Justice for punch* yang punya **15 riwayat nama akun** `solopteng` → `realcookz` → `yungx0x`), itu hampir pasti akun *shill/farm* daur ulang → **SKIP!**
2. **Jumlah Token yang Pernah Dibuat Dev (`Creator Created Count`):**
   * **Dev proyek asli:** Biasanya hanya membuat **`1 – 5` token** (contoh: `LDR`, `TWO`, `INSCRIBOOR`, `ETCHY` semuanya `creator_created_count: 1`).
   * **Deployer bot massal (`100 – 10,000+` token):** Hanya boleh dipertimbangkan **JIKA** status dev sudah `creator_close` (`0%` token di tangan dev) **DAN** komunitas mengambil alih secara resmi (`CTO = Yes`).
3. **Bukti On-Chain & Produk Nyata:**
   * Klik website & X-nya: apakah produknya benar-benar bisa diakses dan dipakai?
   * **Nilai plus super kuat (langka di trenches):**
     * **Pump.fun Creator Fee terkunci ke GitHub developer asli** (contoh nyata: **`LDR`** terkunci ke GitHub `kaylum54`, dan **`CLAUDIA`** terkunci ke GitHub `anabologyco-maker`). Ini membuktikan kreator asli mengklaim & terhubung langsung dengan tokennya.
     * **Sudah ada dompet CEX** di daftar holder (contoh: `MEXC` muncul di Top 10 **`TWO`**).
4. **Cek Duplikat Gambar & Link (`Image Dup` / `Social Dup`):**
   * Jika `image_dup` atau `website_dup` tinggi sekali, pastikan koin yang kamu lihat adalah **versi asli/utama** (yang LP dan volumenya terbesar), bukan koin tiruan (*copycat*).

---

## LANGKAH 4 — Audit Keamanan Kontrak & Forensik Top 15 Holder

Ini adalah tahap yang membedakan trader profesional dari trader asal tebak. Banyak koin lolos Langkah 1–3, tapi baru ketahuan jebakannya saat isi dompet Top 15 dibedah.

### A. Audit Kontrak (`Security` Panel di GMGN)
Pastikan seluruh indikator inti aman:
* `Mint Auth Disabled / Renounced` = **Yes** (dev tidak bisa cetak token baru seenaknya).
* `Freeze Auth Disabled / Renounced` = **Yes** (dev tidak bisa membekukan dompetmu biar tidak bisa jual).
* `LP Burned / Locked` = **Yes (`>= 95%`)** (dev tidak bisa menarik likuiditas / *LP rug*).
* `Buy/Sell Tax` = **`0%`** (di Solana, koin normal nyaris selalu `0%`).
* *Catatan teknis pool `Meteora DAMM v2`:* Sebagian koin yang lulus dari `meteora_virtual_curve` kadang tampil `lock_percent: 0` di ringkasan GMGN meski pool-nya dipegang oleh Meteora Pool Authority. Jika kamu belum nyaman menilai pool Meteora, utamakan pool `PumpSwap (pump_amm)` atau `Raydium` yang status **`LP Burned 95%+`**-nya tertulis jelas.

### B. Forensik Top 15 Holder (4 Pola Wajib Dikenali)
Buka tab **`Holders`** di halaman token GMGN, lalu cek satu per satu dompet `TOP1` sampai `TOP15`:

1. **Identifikasi `TOP1` (Harus Pool DEX atau Kontrak Lock, Bukan Pribadi!)**
   * Di koin normal, `TOP1` adalah alamat pool (`pump_amm`, `ray_v4`, `meteora_damm_v2`).
   * Jika `TOP1` bukan pool tapi persentasenya besar (contoh **`ETCHY`** `TOP1 = 17.17%`), cocokkan dengan kolom **`Locked Ratio`**. Di `ETCHY`, `locked_ratio` juga persis `17.17%` — artinya itu *vault* token terkunci, bukan dompet siap jual.
2. **Deteksi Jebakan `transfer_in` (Insider & *Split-Wallet* Dev)**
   * Ikon/tag **`transfer_in`** berarti dompet tersebut **tidak membeli token di market**, melainkan **dikirimi token dari dompet lain** (sering kali dari wallet dev untuk menyembunyikan kepemilikan besar).
   * **Aturan keras:**
     * Jika ada 1–2 dompet `transfer_in` langsung dari dev dengan porsi total **`> 5% – 10%`** → **LANGSUNG CORET!** *(Contoh nyata: **`PERPUP`** gugur karena `TOP2 14.03%` + `TOP3 6.01%` = `20%` suplai dikirim langsung dari wallet dev).*
     * Jika **`>= 6` dari 14 dompet teratas** bertanda `transfer_in` → **CORET!** *(Contoh nyata: **`SATS`** punya `9/14` dompet `transfer_in` → akhirnya anjlok `-44%`).*
     * Jika `TOP2` sampai `TOP10` memegang **persentase kembar identik** (contoh **`SCHROD`**: semuanya `1.26% – 1.28%`) → itu *split-wallet cabal* → **CORET!**
3. **Baca Psikologi `uPnL` (Unrealized Profit/Loss) Top Holder**
   * **Kondisi sehat untuk beli di support:** Sebagian besar top holder sedang **floating minus (`-5%` s/d `-50%`)** atau untung tipis (`< +50%`). Contoh: **`MOONCAT`** (`11/14` top holder minus) & **`LDR`** (`7/14` top holder minus). Mereka cenderung menahan barang daripada rugi *cut loss* di lantai bawah.
   * **Kondisi bahaya (rawan jadi *exit liquidity*):** **`0/14` top holder minus** — semuanya sedang profit **`+300%` s/d `+1,400%`**, sementara harga lagi turun lurus (contoh nyata: **`MERKLE`**). Jika kamu beli di sana, kamu hanya menampung aksi ambil untung mereka.
4. **Cek Ukuran Dompet Pribadi Terbesar**
   * Idealnya tidak ada satu pun dompet pribadi di luar LP/Lock/CEX yang memegang **`> 3.5% – 4%`** suplai (contoh super sehat: **`TWO`** dompet terbesar cuma `2.73%`, **`CLAUDIA`** cuma `2.36%`).

---

## LANGKAH 5 — Membaca Chart `15m` & `5m` untuk Menentukan Entry, TP, dan Cut Loss

Koin yang bagus secara fundamental dan on-chain **tetap bisa bikin rugi kalau timing masuknya salah**. Selalu buka timeframe **`15m`** (untuk lihat tren 6–12 jam terakhir) dan **`5m`** (untuk timing klik beli).

### A. Kenali 3 Bentuk Chart Ini
* **1. *Uptrend Pullback* (Paling Aman ✅):**
  * Harga membentuk puncak yang makin tinggi (*higher high*) dan lembah yang makin tinggi (*higher low*), lalu sedang koreksi tipis 1–3 candle merah ke area lembah sebelumnya (contoh: **`CLAUDIA`** naik bertahap `$0.0100` → `$0.01246`, pullback ke `$0.01216`).
  * *Aksi:* Beli saat koreksi melambat dan muncul candle `5m` hijau penahan.
* **2. *Double Bottom / Support Base* (Favorit *Risk-Reward* 1x ✅):**
  * Harga turun dari puncak, lalu **minimal 2 kali memantul di lantai harga yang sama** (contoh: **`TWO`** di lantai `$0.00109 – $0.00115`, **`MOONCAT`** di `$0.000134 – $0.000136`).
  * *Aksi:* Masuk dekat area support setelah tekanan jual `5m` mereda (`buy volume >= sell volume`).
* **3. *Parabolic Spike* / *Pisau Jatuh* (WAJIB HINDARI ❌):**
  * Candle hijau tegak lurus `+80%` dalam 5 menit (rawan *retrace* instan `-30%`), ATAU candle merah jatuh beruntun membentuk *lower low* terus-menerus (contoh: **`ETCHY`** saat turun dari `$0.00578` → `$0.00406`).
  * *Aksi:* Masukkan ke *Watchlist*, tunggu sampai terbentuk lantai support yang jelas.

### B. Rumus Eksekusi Entry, TP, dan Cut Loss
Jangan pernah klik **Buy** sebelum kamu mencatat 4 angka ini di kepala/catatanmu:

1. **Entry Cicil (50% + 50%):**
   * Misal jatahmu `\$100` untuk 1 koin. Masuk **`\$50` pertama** saat konfirmasi pantulan di batas atas zona entry, dan siapkan **`\$50` kedua** di batas bawah zona support. Jangan pernah *all-in* di 1 harga.
2. **TP1 — Amankan Modal (`+40%` s/d `+50%` untuk Micro/Mid-Cap, `+30%` untuk Large-Cap):**
   * Begitu menyentuh TP1 (biasanya di area *resistance* 12h atau mendekati ATH sebelumnya), **jual 50% posisi**.
   * Setelah TP1 kena, **geser Cut Loss sisa 50% posisi ke harga Entry (BEP)**. Mulai titik ini, trade kamu **tidak mungkin rugi lagi**.
3. **TP2 — Target Penuh (`+100%` / 1x atau area ATH):**
   * Selalu cek apakah target `1x` masih masuk akal terhadap **ATH historis** (koin yang punya ruang `2x–3x` menuju ATH jauh lebih mudah naik dibanding koin yang harus tembus *all-time high* baru tanpa katalis).
4. **Cut Loss Ketat (`-15%` s/d `-25%`):**
   * Letakkan **tepat di bawah *swing low* (ekor bawah) `15m` terakhir**.
   * > [!IMPORTANT]
     > Jika harga menembus batas Cut Loss, **langsung jual tanpa tawar-menawar**. Jangan pernah *average down* (tambah beli) pada koin micro-cap yang sudah jebol support!

---

## Scorecard Penilaian Cepat 60 Detik (Checklist Sebelum Klik Buy)

Gunakan tabel ini setiap kali mau menilai 1 koin SOL. Hitung berapa poin yang dapat tanda **✅**:

| No | Syarat Wajib | Lulus (1 Poin) | Gagal (0 Poin) |
| :-: | :--- | :--- | :--- |
| 1 | **Keamanan Kontrak** | Mint & Freeze renounced, Tax `0%`, LP burned/locked `>= 95%` | Salah satu tidak aman |
| 2 | **Anti-Bundler** | `Bundler < 25%` (ideal `< 15%`) | `Bundler >= 25%` (*Auto-Skip!*) |
| 3 | **Anti-Bot** | `Bot rate < 70%` | `Bot rate >= 70%` (*Auto-Skip!*) |
| 4 | **Distribusi Top 10** | `Top 10 < 22%`, tak ada dompet pribadi `> 4%` | Terkonsentrasi di sedikit dompet |
| 5 | **Kebersihan Top 15** | `< 5` dompet `transfer_in`, bukan *split-wallet* dev | Banyak `transfer_in` / dev kirim token |
| 6 | **Sosial & Dev** | `0` ganti nama X, narasi/produk terverifikasi, dev `0%` / kecil | Akun X sering rename / tanpa narasi |
| 7 | **Smart Money & LP** | Ada SM/KOL aktif + LP `>= $20K` (micro) atau `>= $80K` (mid) | Nihil SM atau LP terlalu tipis |
| 8 | **Psikologi Holder** | Tidak semua holder awal profit `> +500%` siap dump | Semua holder awal untung gila & mulai jual |
| 9 | **Struktur Chart `15m`** | Di area *support / pullback uptrend* (bukan pisau jatuh) | Sedang jatuh bebas atau di pucuk FOMO |
| 10 | **Order Flow `5m/1h`** | Tekanan jual mereda / mulai ada dominasi buy | Candle merah besar masih menekan |

**Cara mengambil keputusan dari skor:**
* **`8 – 10` Poin:** ✅ **Layak Beli** (eksekusi sesuai rencana Entry Cicil + TP1/TP2 + SL).
* **`6 – 7` Poin:** 🟡 **Watchlist** (tunggu pullback/konfirmasi candle hijau, jangan buru-buru).
* **`<= 5` Poin (atau kena *Auto-Skip* poin 1, 2, 3, 5):** ❌ **SKIP!** Cari koin lain — pasar Solana buka 24 jam, tidak perlu memaksa beli.

---

## Lampiran: Perintah `gmgn-cli` (Jika Ingin Menjalankan Scan Otomatis Persis Seperti Saya)

Kalau kamu juga ingin menjalankan perintah CLI yang persis saya pakai dari terminal:

```powershell
# 1. Baca peta narasi (Trending 1h & 6h)
gmgn-cli market trending --chain sol --interval 1h --raw
gmgn-cli market trending --chain sol --interval 6h --raw

# 2. Cari koin yang ramai dicari (Hot-Searches) — ubah --max-marketcap sesuai kebutuhan
gmgn-cli market hot-searches --chain sol --interval 1h `
  --min-liquidity 30000 --min-volume 20000 `
  --filter renounced --filter frozen --filter has_social --limit 50 --raw

# 3. Pantau aliran Smart Money & KOL real-time
gmgn-cli track smartmoney --chain sol --raw
gmgn-cli track kol --chain sol --raw

# 4. Audit mendalam 1 kandidat (ganti <CA> dengan alamat kontrak token)
gmgn-cli token info --chain sol --address <CA> --raw
gmgn-cli token security --chain sol --address <CA> --raw
gmgn-cli token holders --chain sol --address <CA> --limit 15 --raw

# 5. Cek chart 15 menit (ganti <FROM_TS> & <TO_TS> dengan Unix timestamp detik)
gmgn-cli market kline --chain sol --address <CA> --resolution 15m --from <FROM_TS> --to <TO_TS> --raw
```

> [!TIP]
> **Pengingat kecil saat pakai `gmgn-cli`:**
> Selalu gunakan flag `--address` (bukan `--token`), dan saat memanggil `market signal`, **jangan** sertakan `--signal-type` `14`, `15`, atau `16` karena API akan mengembalikan error `400`.
