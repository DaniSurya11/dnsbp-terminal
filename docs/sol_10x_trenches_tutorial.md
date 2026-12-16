# Tutorial Lengkap Berburu 10x Solana Pra-Trending (Dari Trenches \$15K–\$80K ke Trending)

> [!NOTE]
> **Catatan Arsip / Playbook Manual Historis (Bukan Spesifikasi Engine V4.3+):**  
> Dokumen ini adalah catatan edukasi manual pra-trending micro-cap (`$15K–$80K` MC). Engine otomatis **DNSBP Terminal V4.3.4** berfokus 100% pada **Pure Mid-Cap Swing (`$250K–$15M` MC)** — lihat [`GLOSSARY.md`](../GLOSSARY.md) dan [`docs/adr/`](adr/) untuk aturan teknis engine.

Panduan ini adalah pasangan lanjutan dari [sol_trading_playbook.md](sol_trading_playbook.md) (yang fokus pada target `+30%` s/d `1x` di mid-cap). Di sini kita membedah cara kerja khusus **berburu 10x sebelum sebuah koin masuk papan Trending** — lengkap dengan **praktek langsung live pasar Solana tanggal 12 Desember 2026 pukul 13:24–13:31 WIB**.

> [!WARNING]
> **Realita Jujur Berburu 10x di Trenches (\$15K–\$80K MC):**
> Di area pra-trending, **60%–70% percobaan akan gagal atau kena Cut Loss**. Kunci profitnya bukan menebak benar 100%, melainkan **matematika asimetris**: rugi kecil saat salah (-\$10 s/d -\$14 per peluru), tetapi **1 pemenang 5x–10x (+\$140 s/d +\$315) langsung menutup 8–10 kali Cut Loss sekaligus**.

---

## Peta Alur Kerja 10x Pra-Trending

```mermaid
flowchart TD
    A["1. Buka 4 Radar Pra-Trending<br/>(Trenches, Signals, Hot-Search &lt;95K, KOL/SM Track)"] --> B["2. Pengecualian Wajib<br/>Coret Semua Koin yang Sudah di Trending 1h"]
    B --> C["3. Filter 3 Katalis 10x Awal<br/>(Meta Pemimpin + Catalyst Stack + Visiting Count Tinggi)"]
    C --> D["4. Kill-Switch Anti-Rug Micro-Cap<br/>(LP &gt;= $8K, Bundler &lt; 25%, Del-Post = 0, Dev Spam = 0)"]
    D --> E["5. Forensik On-Chain &amp; Chart 5m<br/>(Security, Top 15 Holder, Cek Narasi, Entry di Pullback)"]
    E --> F{"Lolos Semua?"}
    F -- "Tidak" --> G["Skip / Watchlist<br/>(Simpan Cash SOL)"]
    F -- "Ya" --> H["6. Scout Entry ($25-$40)<br/>SL Ketat -35% s/d -40%"]
    H --> I["TP1 (2x-3x): Jual 50% -> Tarik 100% Modal Awal"]
    I --> J["Free Moonbag (50% Sisa): Biarkan Lari ke Trending (5x-10x+)"]
```

---

## Bagian 1 — Kenapa 10x Hanya Ada di \$15K–\$80K MC & Cara Bagi Modal Rp 5 Juta

### 1.1 Zona Manis Pra-Trending
Kalau sebuah koin sudah masuk `#1 Trending` di MC \$800K–\$2M (contoh live hari ini: `BEAT` di \$844K MC), untuk naik 10x lagi ia butuh tembus \$8M–\$20M — sangat berat dan justru di zona itulah Smart Money mulai jualan ke ritel.

Sebaliknya, jalur 10x paling realistis di Solana terjadi di **3 fase pra-trending**:
1. **Near Completion (\$15K–\$35K MC):** Bonding curve Pump.fun/launchpad mendekati 80%–99% dengan arus beli organik dan sosial sudah aktif.
2. **Fresh Graduation (\$35K–\$65K MC):** Baru migrasi ke `pump_amm` / Raydium (LP awal ~\$10K–\$12K burned).
3. **Post-Grad First Dip / Revival (\$25K–\$80K MC):** Baru mengalami lonjakan pertama lalu **pullback -35% s/d -55%** sambil menggugurkan sniper/bundler awal, sementara holder organik & Smart Money bertambah (**titik entry paling ideal!**).

### 1.2 Aturan Ukuran Posisi "Scout / Peluru" (Modal Rp 5 Juta ≈ \$300)

> [!IMPORTANT]
> **Jangan pernah masukkan \$100–\$150 ke satu koin \$30K MC!** Jika koin itu rug atau jebol `-40%`, modal kamu langsung terpangkas parah dan mental rusak sebelum sempat menemukan pemenang 10x.

Gunakan skema **Peluru Terukur** dari total \$300:

| Kantong | Alokasi | Fungsi | Aturan Main |
| :--- | :--- | :--- | :--- |
| **Dana Inti / Cash SOL** | **\$160 (53%)** | Cadangan aman atau swing mid-cap 1x | Tidak boleh disentuh untuk degen < \$90K MC |
| **Dana Berburu 10x (4 Peluru)** | **\$140 (47%)** | **4 peluru × \$35** (rentang \$25–\$40/koin) | Maksimal 1 peluru per koin; cut loss wajib -35% s/d -40% (-\$12 s/d -\$14 max/peluru) |

**Simulasi Matematika Asimetris (4 Peluru × \$35 = \$140):**
- Peluru 1 gagal (SL -35%): rugi -\$12.25
- Peluru 2 gagal (SL -35%): rugi -\$12.25
- Peluru 3 gagal (SL -35%): rugi -\$12.25
- Peluru 4 menang **10x** (pakai tangga keluar di Bagian 5): cuan bersih **+\$160 s/d +\$245**
- **Total bersih 4 peluru meski 3 kali salah:** masih **PROFIT TEBAL +\$123 s/d +\$208**!

---

## Bagian 2 — Buka 4 Radar Pra-Trending (Bukan Papan Trending!)

Langkah pertama adalah membalik kebiasaan ritel: **Trending 1h kita buka HANYA sebagai "daftar coret" dan "peta meta"**, bukan tempat belanja.

### 4 Layar yang Wajib Dibuka Bersamaan di GMGN
1. **Trending 1h (Sebagai Peta Meta & Daftar Pengecualian):**
   - Catat tema apa yang sedang menguasai `#1–#3` Trending (hari ini: **`BEAT` / Heartbeat** di \$844K MC, tema *automated creator-fee loop & buyback-burn*).
   - **Coret semua CA yang sudah ada di Trending 1h** dari daftar buruan pra-trending.
2. **Trenches (`near_completion` & `completed`):**
   - Filter preset `safe` dan `smart-money`, rentang MC \$12K–\$95K, urutkan berdasarkan `swaps_1h` atau `smart_degen_count`.
3. **Early Signals (\$12K–\$95K MC):**
   - Pantau sinyal awal yang sering mendahului lonjakan ke Trending:
     - `3` = DexScreener Update Link (dev/komunitas bayar \$299)
     - `11` = CTO (Community Takeover)
     - `12` = Burn / Event Pool
     - `13` = Smart Money / KOL Signal
     - `17` & `18` = Klaim Creator Fee (Bags / Pump.fun — tanda proyek aktif mengelola fee)
4. **KOL Track + Smart Money Track + Hot-Searches (`5m` / `1h` di bawah \$95K):**
   - Cari dompet KOL / Smart Money dengan win-rate bagus yang baru membuka posisi baru (`side: buy`) pada token di bawah \$80K MC **saat token belum masuk Trending 1h**.

### Perintah `gmgn-cli` Siap Pakai untuk Radar Pra-Trending

```powershell
# 0. Ambil Trending 1h sebagai daftar pengecualian + peta meta
gmgn-cli market trending --chain sol --interval 1h --raw

# 1. Trenches near_completion & completed (filter safe + smart-money)
gmgn-cli market trenches --chain sol --type near_completion --type completed --filter-preset safe --sort-by swaps_1h --limit 80 --raw
gmgn-cli market trenches --chain sol --type near_completion --type completed --filter-preset smart-money --sort-by smart_degen_count --limit 80 --raw

# 2. Sinyal katalis awal ($12K - $95K MC)
gmgn-cli market signal --chain sol --signal-type 3 --signal-type 11 --signal-type 12 --signal-type 13 --mc-min 12000 --mc-max 95000 --raw
gmgn-cli market signal --chain sol --signal-type 17 --signal-type 18 --mc-min 15000 --mc-max 95000 --raw

# 3. Hot-Searches mikro + Arus real-time Smart Money & KOL
gmgn-cli market hot-searches --chain sol --interval 1h --max-marketcap 95000 --min-marketcap 15000 --min-liquidity 8000 --filter renounced --filter frozen --filter has_social --limit 50 --raw
gmgn-cli track smartmoney --chain sol --raw
gmgn-cli track kol --chain sol --raw
```

---

## Bagian 3 — 3 Katalis yang Mendorong Koin \$30K Masuk Trending (\$300K–\$1M)

Koin murah (\$15K–\$50K MC) yang sepi tidak akan pernah naik 10x dengan sendirinya. Harus ada minimal **2 dari 3 katalis** berikut:

1. **Katalis 1 — Selaras dengan Meta Pemimpin Hari Ini (Sympathy / OG Utility Play):**
   - Lihat kenapa `BEAT` (*Heartbeat*, `3yEaiiDX...pump`) meledak dari sinyal pertama \$72.7K MC ke ATH \$1.11M (15x+) hari ini: narasi *automated creator-fee loop* sedang menjadi pusat perhatian pasar.
   - Koin pra-trending dengan produk nyata di meta yang sama (atau OG-nya) punya bahan bakar jauh lebih besar dibanding koin acak tanpa konteks.
2. **Katalis 2 — Tumpukan Sinyal On-Chain (Catalyst Stack):**
   - Kombinasi: DexScreener sudah di-update (`dexscr_update_link = 1`) + fee creator terkunci/diklaim (`is_locked: true`) + masuknya beberapa dompet Smart Money & KOL yang **masih hold** (bukan beli lalu langsung buang dalam 30 detik).
3. **Katalis 3 — Rasio `visiting_count` Tinggi terhadap MC Rendah + Volume Hidup:**
   - Ini indikator "calon Trending" paling akurat di GMGN: ketika rata-rata koin \$20K–\$70K MC cuma punya `visiting_count` 10–18 dan volume 1h \$5K, tiba-tiba ada 1 koin di MC \$40K–\$60K dengan **`visiting_count` 80–125+** dan **volume 1h > \$100K**. Itu tandanya kerumunan sedang berkumpul tepat sebelum algoritma Trending menaikkan peringkatnya.

> [!TIP]
> **Bukti Nyata Kenapa Harus Masuk SEBELUM Trending (Anatomi `BEAT` Hari Ini):**
> `BEAT` pertama kali memicu sinyal di \$72.7K MC lalu melonjak ke ATH \$1.11M (15x). Namun pada pukul 13:26 WIB saat `BEAT` sudah bertengger di `#1 Trending` (\$844K–\$901K MC), data `track smartmoney` menunjukkan Smart Money justru **buang barang berat** (5 beli \$925 vs **12 jual \$5,193**)! Yang membeli di `#1 Trending` jadi exit liquidity.

---

## Bagian 4 — Kill-Switch Anti-Rug Khusus Micro-Cap (< \$95K MC)

Sebelum berani pasang satu peluru pun, jalankan **Audit 4 Lapis** ini. Satu saja gagal merah -> **LANGSUNG CORET!**

| Lapis | Syarat Wajib Lolos (Micro-Cap < \$95K) | Red Flag = Langsung Coret! |
| :--- | :--- | :--- |
| **1. Likuiditas & Kontrak** | `renounced_mint = true`, `renounced_freeze = true`, tax `0/0`, LP burned >= 95%, **LP >= \$8K–\$10K** (rasio MC/LP < 6x), pair **SOL** | LP \$0 atau \$1.2K di MC \$60K (rasio 50x), pair `PUMP`/`WETH` sepi tanpa likuiditas |
| **2. Bundler & Dev** | `bundler` < 25% (ideal < 15%), `dev_hold` < 3%, `creator_created_count` wajar (bukan spam bot ribuan token) | Bundler >= 25%, `creator_created_count` ratusan/ribuan (spam deployer), dev masih pegang >5% |
| **3. Rekam Jejak Sosial** | Ada web/produk/X jelas yang bisa dicek, **`twitter_del_post_token_count = 0`**, `image_dup < 3`, rename X terbaru = 0 | X pernah hapus banyak post token (`del_post >= 3` = serial farmer!), gambar kopian (`image_dup >= 3`) |
| **4. Forensik Top 15 Holder** | Top 10 non-LP < 28%, tak ada 1 dompet pribadi >5%, `transfer_in` minim (<= 2 dompet / < 5%), ada KOL/SM masih hold | Banyak dompet `transfer_in` gratis (>= 4 dompet atau > 10% supply), atau volume 5m sudah mati (< \$500) |

### Perintah `gmgn-cli` Audit Mendalam (Per Kandidat Finalis)

```powershell
# Ganti <CA> dengan alamat token finalis
gmgn-cli token info --chain sol --address <CA> --raw
gmgn-cli token security --chain sol --address <CA> --raw
gmgn-cli token holders --chain sol --address <CA> --limit 15 --raw
gmgn-cli market kline --chain sol --address <CA> --resolution 5m --from <UNIX_START> --to <UNIX_END> --raw
```

---

## Bagian 5 — Strategi Keluar 10x: "Initial Out + Free Moonbag"

Kesalahan terbesar pemburu 10x ada dua: (1) jual semua di `+40%` lalu menyesal melihatnya terbang 10x, atau (2) tidak pernah ambil profit sampai balik minus `-70%`. Solusinya adalah tangga keluar **3 tahap wajib**:

| Tahap | Target Harga / MC | Aksi | Tujuan Psikologis & Matematis |
| :--- | :--- | :--- | :--- |
| **Cut Loss (Invalidasi)** | **-35% s/d -40%** dari entry (atau jebol support struktur 5m) | Jual **100%** tanpa tawar-menawar | Batasi rugi maksimal hanya -\$12 s/d -\$14 per peluru \$35 |
| **TP1 — Initial Out** | **2x – 2.5x** (+100% s/d +150%) | Jual **50%** posisi | **100% modal awal (\$35) kembali aman ke dompet SOL!** Sisa 50% token = **GRATIS** |
| **TP2 — Masuk Trending** | **4x – 5x** (saat mulai masuk radar Trending \$150K–\$250K MC) | Jual **25%** posisi | Kunci profit bersih nyata (sudah menutup 2–3 kali SL peluru lain) |
| **TP3 — Moonbag 10x** | **8x – 10x+** (saat euforia Trending \$350K–\$500K+ MC & Smart Money mulai jualan) | Jual sisa **25%** (atau trailing stop -25% dari puncak) | Menangkap lonjakan 10x tanpa rasa takut karena modal sudah keluar di TP1 |

> [!IMPORTANT]
> **Jangan pernah beli di puncak candle hijau vertikal!** Bahkan di koin 10x pra-trending, selalu tunggu **pullback pertama `-25%` s/d `-45%`** lalu masuk saat 1 candle `1m/5m` hijau menahan support dan volume beli kembali muncul.

---

## Bagian 6 — Praktek Langsung Live Hari Ini (12 Des 2026, 13:24–13:31 WIB)

Berikut rekam jejak utuh praktek nyata dari 4 radar GMGN hari ini — dari puluhan koin hingga menyisakan **1 kandidat pra-trending yang lolos untuk scout**:

### Langkah 1 & 2 — Saring Daftar Trending 1h & Coret 22 Jebakan Trenches
- **Peta Trending 1h (13:31 WIB — Daftar Pengecualian):**
  `#1 BEAT` (\$843.8K, bnd 32.0%), `#2 ADAM` (\$102.9K, bnd 37.4%), `#3 SCAT` (*Snowfall Cat*, \$17.3K), `#4 GRAVITY` (\$11.4K), `#5 HCAT` (\$8.2K), `#6 FAUCAT` (\$8.8K, bnd 41.7%), `#7 stranger` (\$9.4K), `#8 HEART` (\$140.9K, bnd 65.7%), `#9 Pablo` (\$16.4K), `#10 MLM` (\$10.0K, bnd 32.9%).
  -> **Meta hari ini jelas:** *Heartbeat / Snowfall automated creator-fee loop* (`BEAT`, `SCAT`, `HCAT`, `HEART` mendominasi papan Trending!).
- **Contoh Jebakan < \$95K MC yang Langsung Dicoret di 30 Detik Pertama:**
  - 3 kopian palsu `ADAM` (`4giYYu...`, `Hi41Vz...`, `8yZWMy...`): **LP \$0**, dev hold `8.9%–14.8%`, `image_dup 3–4`.
  - Kopian `ADAM` (`2ZwJT3...pump`, \$65.7K): **Top 10 = 54.9%**.
  - Umpan nama merek `TESLA`, `NVIDIA`, `GOOGLE`, `TIKTOK`, `PORNHUB` (\$59K–\$62K MC): semua **LP cuma \$1,200** (rasio 50x = jebakan illiquid!).
  - `MEMATI` (\$13.7K): **Top 10 = 70.6%**. `xQc` (`258Aex...pump`, \$51K): **bundler 29.8% & Top 10 28.3%**.

### Langkah 3 — Audit 6 Finalis Pra-Trending (3 Gugur, 2 Watchlist, 1 Lolos Scout)

| Token (CA) | MC Live | Hasil Audit On-Chain | Keputusan |
| :--- | :--- | :--- | :--- |
| **`Glyph`** (`3mrGGk...sdSD`) | \$22.9K | Bundler **27.21%** (>25%), Top 10 30.0%, pair `PUMP`, vol 5m mati (\$10) | ❌ **CORET** |
| **`niggly`** (`2terCB...pump`) | \$18.3K | **`twitter_del_post_token_count: 12`** (12 post token dihapus!), LP turun ke \$6.9K, vol 5m \$138 | ❌ **CORET** |
| **`Hamunigiri`** (`8QopQT...uoxS`) | \$25.3K | **`creator_created_count: 16,412`** (bot mass-deployer!), vol 5m \$232 (0 beli) | ❌ **CORET** |
| **`COOP`** (`8RMbtp...pump`) | \$16.2K | Bundler rendah (8.76%), bot 15.12%, TAPI narasi "Claude's Coop TIME" **tidak terverifikasi**, dev pegang 2.71% (+401%), `dexscr_update = 0`, LP tipis \$6.66K, vol 5m mati (\$45–\$328) | ⏸️ **SKIP / WATCHLIST** |
| **`METH`** (`2enanS...NbETH`) | \$71.4K | Kontrak bersih (95% burn, LP \$18K pair `WETH`, bnd 1.45%, boost \$99), TAPI **5/14 (12.48%) `transfer_in`**, vol 1h menyusut ke \$5.3K, 0 smart wallet, `visiting: 12` | ⏸️ **WATCHLIST** (tunggu volume meledak lagi) |
| **`SNOWFALL`** (`22QLka...pump`) | **\$38.5K** | **BELUM di Trending 1h** (padahal kopiannya `SCAT` sudah `#3`!), produk nyata `snowfall.bot` (meta sama persis dengan `#1 BEAT`!), 100% fee terkunci & diklaim, `renounced`, `0/0`, LP \$11.4K SOL (95% burn), **bundler turun 11.14% → 8.57%** saat pullback dari ATH \$68K, **`visiting: 98`** (puncak 125), **vol 1h \$140.7K**, **46 Smart Wallets & 7 KOL** (termasuk `@0GAntD` masih hold 100% di `TOP11` 1.60%), `transfer_in` cuma 2/14 (4.40%), dev hold 0.01% | ✅ **LOLOS SCOUT #1** (tunggu konfirmasi pantulan support!) |

### Langkah 4 — Rencana Eksekusi Live `SNOWFALL` (Contoh Nyata Ukuran Peluru)
- **Token:** `SNOWFALL` (*Snowfall* — `snowfall.bot`) | [GMGN SOL — SNOWFALL](https://gmgn.ai/sol/token/22QLkaa8ojmW2gq681VTAAeVKPMHwk4w56CVzXCNpump)
- **CA:** `22QLkaa8ojmW2gq681VTAAeVKPMHwk4w56CVzXCNpump`
- **Harga Live (13:31 WIB):** `$0.00004179` (MC ~\$38.5K | LP \$11.4K SOL | sedang pullback -43% dari ATH `$0.00007382` / \$68K MC)
- **Ukuran Peluru (dari Modal \$300):** **\$30–\$35** (maksimal 1 peluru; **JANGAN** all-in!)
- **Zona Entry Disiplin:** `$0.000034 – $0.000045` (MC ~\$31K–\$41.5K) — **wajib tunggu 1 candle 1m/5m hijau** yang menahan area support ini (jangan tangkap saat candle merah masih jebol lurus ke bawah).
- **Cut Loss Wajib:** `< $0.000025` (MC ~\$23K, -35% s/d -40% → rugi maksimal -\$12 s/d -\$14).
- **Tangga Keluar (Initial Out + Free Moonbag):**
  - **TP1 (2x — Initial Out):** `$0.000080 – $0.000085` (MC ~\$74K–\$78K, breakout ATH) → **jual 50%**, modal \$35 balik 100% ke SOL.
  - **TP2 (4x–5x — Masuk Trending):** `$0.000165 – $0.000210` (MC ~\$152K–\$194K) → **jual 25%** lagi.
  - **TP3 (10x — Moonbag Trending):** `$0.000420` (MC ~\$387K, masih < 50% dari MC `BEAT` \$844K) → jual sisa **25%** atau trailing stop.
- **Catatan Risiko Jujur:** `SNOWFALL` baru bangun cepat dari MC \$1.5K ke \$68K dalam 30 menit sehingga holder paling awal (`TOP2–TOP7`) masih profit +134% s/d +705% (rawan ayunan liar ±30%), dan akun X dev `@corpdevv` tercatat punya 2 riwayat rename lama (>6 bulan lalu) serta 14 token kreasi (9 lulus, ATH `CHAR` \$461.8K). Karena itulah **Scout Sizing \$30–\$35 + Cut Loss ketat `< $0.000025` wajib dipatuhi**.
