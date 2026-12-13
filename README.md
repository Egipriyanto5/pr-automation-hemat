# pr-automation hemat Upstash

Bot asli (ghcr.io/fzrilsh/pr-automation, MIT) dibungkus proxy lokal.
Bot bicara ke proxy di localhost; proxy menyimpan log/state lokal dan
sync data penting ke Upstash asli tiap 10 menit (env
PROXY_SYNC_INTERVAL_SEC). Log tidak disync (PROXY_SYNC_LOGS=0).

Env di Render TIDAK berubah: UPSTASH_REDIS_REST_URL/TOKEN tetap yang
asli. Entrypoint yang mengarahkan bot ke proxy.

Keamanan data: key hanya disync balik kalau berhasil dimuat dari
Upstash minimal sekali. Kalau Upstash sedang limit/tidak terjangkau,
sync ditahan dan dicoba lagi, jadi data lama tidak tertimpa data lokal
yang dibuat tanpa tahu isi database asli.

## Build
Push folder ini ke repo GitHub, workflow Actions membangun dan
menerbitkan ghcr.io/<username>/pr-automation-hemat:latest.
Jadikan package-nya Public (Packages > pr-automation-hemat >
Package settings > Change visibility) supaya Render bisa menariknya
tanpa kredensial.

## Pasang di Render
Service egi > Settings > Build > Source > Edit > ganti image ke
ghcr.io/<username>/pr-automation-hemat:latest > simpan (deploy jalan
otomatis). Env vars jangan diubah.
