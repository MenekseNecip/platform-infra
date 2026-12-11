# Node siteleri (TYPE=node)

PLAT-15 ile eklendi. Statik sitelerin yanında, Node ile çalışan uygulamaları aynı Nginx'in
arkasında yayınlar:
- Nuxt SSR + BFF gibi tamamen Node olan siteler.
- Statik bir SPA ile yanında küçük bir Node BFF'si.

Statik siteler hiç değişmez: `TYPE` yazılmayan her tanım `static` sayılır. Üretilen Nginx ve
systemd dosyaları bayt bayt aynıdır (test: `test_static_site_output_is_byte_identical_to_before_plat15`).

Altyapı ürüne bağlı değildir. Etking, BOOS ve başka ürünler aynı tanım biçimini kullanır.

## Sunucuda ne olur

```
İnternet ── Nginx (LISTEN_ADDR:443) ──┬── location / veya PROXY_PATHS ─→ 127.0.0.1:<APP_PORT>
                                     │                                platform-<alan>-app.service
                                     │                                (site kullanıcısı, cgroup sınırları)
                                     └── STATIC=yes: diğer yollar ──→ /srv/sites/<alan>/static/current
```

| Parça | Yer | Not |
|---|---|---|
| Uygulama sürümleri | `/srv/sites/<alan>/app/{current,releases,incoming,state}` | `site-x:site-x` 2750/0640. Nginx göremez |
| Statik sürümler (STATIC=yes) | `/srv/sites/<alan>/static/{current,releases,incoming,state}` | `site-x:www-data` 2750/0640 |
| Uygulama birimi | `/etc/systemd/system/platform-<alan-tireli>-app.service` | `add` etkinleştirir; ilk sürüm gelene kadar çalışmaz |
| Yeniden başlatma izni | `/etc/polkit-1/rules.d/60-platform-<alan-tireli>.rules` | Site kullanıcısı yalnız kendi birimini start/stop/restart edebilir |
| Gizli ortam dosyası | `/etc/platform/env/<alan>.env` | root 0600. `add` yoksa boş açar, varsa **dokunmaz**. İçerik hiçbir çıktıya yazılmaz |
| Günlük | journald: `platform-site logs <alan>` (= `journalctl -u platform-<…>-app`) | Nginx günlükleri `/var/log/nginx/<alan>.*.log` |

## Site tanımı

Statik sitedeki anahtarların hepsi geçerlidir: `DOMAIN`, `ALIASES`, `TLS`, `SOURCE`, `AUTO`, `KEEP_RELEASES`, `CSP`, `HSTS` …

| Anahtar | Varsayılan | Anlamı |
|---|---|---|
| `TYPE` | `static` | `node` |
| `APP_PORT` | **zorunlu** | 127.0.0.1 portu. `NODE_PORT_RANGE` içinde olmalı. `FORBIDDEN_PORTS` ve Nginx portları olamaz. Envanterde tek olmalı |
| `APP_ENTRY` | **zorunlu** | Sürüm kökünde `.mjs/.cjs/.js` dosyası (ör. `server/index.mjs`). TypeScript yok: sunucuda derleme yapılmaz |
| `NODE_BIN` | `/usr/bin/node` | Node'un mutlak yolu (booy-prod planı: `/opt/node-26/bin/node`, PLAT-16) |
| `HEALTH_PATH` | `/healthz` | Sağlık ucu. 2xx = sağlıklı. Yönlendirme izlenmez |
| `HEALTH_TIMEOUT` | `30` | Saniye (3–300) |
| `MEMORY_MAX_MB` | `512` | cgroup `MemoryMax`. `MemoryHigh` %90'ı, V8 yığını (`--max-old-space-size`) %75'idir. Takas kapalıdır |
| `CPU_QUOTA_PERCENT` | `100` | `CPUQuota` (100 = bir çekirdek) |
| `TASKS_MAX` | `256` | `TasksMax` |
| `STATIC` | `no` | `yes`: yanında Nginx'in sunduğu statik bileşen |
| `PROXY_PATHS` | `/` (STATIC=no) | STATIC=yes ise Node'a gidecek önekler, ör. `/bff/`. Her önek `/` ile biter |
| `SPA_FALLBACK` | `no` | STATIC=yes ise bilinmeyen yollar `index.html`'e düşer (tarayıcı geçmişli SPA) |
| `ALLOW_CIDRS` | boş | Doluysa yalnız bu ağlar (Nginx `allow/deny`). ACME yolu kısıtsızdır. IPv4 /8'den, IPv6 /32'den geniş blok reddedilir |
| `CLIENT_MAX_BODY_MB` | `1` | İstek gövdesi sınırı |
| `APP_EGRESS` | `localhost` | `localhost`: servis dış ağla hiç paket alışverişi yapamaz (`IPAddressDeny=any`). `any`: dış ağ açık; dinleme yine yalnız kendi portunda |
| `APP_HOST_ENV` | `HOST` | Değeri **zorla** `127.0.0.1` yapılan değişkenler (Nuxt: `HOST NITRO_HOST`; Etking panel BFF'si: `ETKING_LISTEN_HOST`) |
| `APP_PORT_ENV` | `PORT` | Değeri zorla `APP_PORT` yapılan değişkenler (Nuxt: `PORT NITRO_PORT`) |
| `ENV_REQUIRED` | boş | Ortam dosyasında bulunması gereken anahtar **adları**. `status` eksikleri adıyla bildirir, değerleri göstermez |
| `GITHUB_ASSET` | `site.tar.gz` | Uygulama paketi (`app`) |
| `GITHUB_STATIC_ASSET` | `static.tar.gz` | Statik paket (`static`, STATIC=yes) |
| `CSP` | Node sitesinde yok | Yazılırsa Nginx ekler ve uygulamanınkini gizler |

**Sunucu (platform.conf) anahtarları:**

| Anahtar | Varsayılan |
|---|---|
| `NODE_PORT_RANGE` | `3000-3999` |
| `NODE_MEMORY_BUDGET_MB` | `4096` |
| `NODE_CPU_BUDGET_PERCENT` | `200` |
| `POLKIT_RULES_DIR` | `/etc/polkit-1/rules.d` |
| `SYSTEMCTL` | `/usr/bin/systemctl` |

`platform-site check` bütün Node sitelerinin bellek ve CPU toplamını bütçeyle karşılaştırır. booy-prod'un hedefi 4 vCPU / 16 GB'tır ve Etking API'si, PostgreSQL ve geliştirme ortamı da aynı sunucudadır. Bu yüzden bütçe 2048 MB / %200'dür.

## Güvenlik

- **Yalnız localhost'ta dinleme**, üç katmanla sağlanır:
  1. Dinleme adresi ve port `ExecStart=/usr/bin/env …` ile ortam dosyasından **sonra** verilir. Ortam dosyası bunları ezemez (test: `test_first_install_starts_service_with_forced_loopback_env`).
  2. `SocketBindAllow=tcp:<APP_PORT>` + `SocketBindDeny=any`: süreç başka bir portta dinleyemez.
  3. `APP_EGRESS=localhost` iken `IPAddressDeny=any`: süreç yanlışlıkla `0.0.0.0`'da dinlese bile dışarıdan paket ulaşmaz.
- **Gizli bilgiler:**
  - Ortam dosyası root 0600'dür. systemd onu süreci başlatmadan önce root olarak okur.
  - Yayın yapan site kullanıcısı (pull/ingest birimleri) dosyayı okuyamaz.
  - Depoda, sürüm paketinde ve çıktılarda gizli bilgi yoktur.
- **Sertleştirme:**
  - Kullanılanlar: `ProtectSystem=strict` (kod salt okunur), `NoNewPrivileges`, yetenek yok, `PrivateTmp/Devices`, `ProtectProc=invisible`, `SystemCallFilter=@system-service`, `UMask=0077`.
  - `MemoryDenyWriteExecute` kullanılmaz, çünkü V8'in JIT derleyicisi buna ihtiyaç duyar.
- **Polkit kuralı** yalnız şu üçlüye izin verir: `subject.user == SITE_USER`, birim `== platform-<alan>-app.service`, işlem `start/stop/restart`. Başka birim, kullanıcı ya da işlem (enable, reboot …) izinli değildir. Mantık ES5 ile yazılmıştır (polkitd 124, duktape) ve 10 durumla doğrulandı.
- **Nginx:**
  - `X-Forwarded-For` istemciden alınmaz, `$remote_addr` ile yeniden yazılır.
  - Güvenlik başlıkları tek kaynaktan (Nginx) gelir; uygulamanın aynı başlıkları `proxy_hide_header` ile düşürülür.
  - Statik bileşende yalnız GET/HEAD kabul edilir ve gizli dosyalar sunulmaz.

## Yayın, sağlık denetimi ve otomatik geri dönüş

```
arşiv + sha256 ─→ doğrula ─→ releases/<id> ─→ current (atomik) ─→ systemctl restart
        ─→ servis active + GET 127.0.0.1:<port><HEALTH_PATH> = 2xx ─→ 2 sn sonra yine 2xx ─→ BAŞARILI
                                 │ değilse
                                 └─→ sürüm "failed" işaretlenir ─→ current önceki sürüme ─→ restart
                                     ─→ hata kodu 1 (ilk yayında: current kaldırılır, servis durur)
```

- Uygulama ve statik bileşen ayrı sürümlenir, ayrı geri alınır: `--component app|static`.
- `ingest` ve `fetch` iki bileşeni sırayla işler: önce `app`. `app` başarısızsa `static`'e dokunulmaz. Release'te bir dosya eksikse hiçbir bileşen değişmez.
- `rollback` başarısız işaretli sürümleri kendiliğinden seçmez (`--to` ile açıkça seçilebilir). Geri dönülen sürüm de sağlık denetiminden geçer.
- Aynı içerik yeniden yayınlanırsa dizin yeniden kullanılır. Düzeltilmiş paketle tekrar denemek güvenlidir.
- Sınır: tek süreç vardır, bu yüzden geçişte birkaç saniyelik yeniden başlama boşluğu olur (Nginx bu sırada 502 verir). Kesintisiz geçiş (iki port, mavi/yeşil) gerekirse ayrı görevdir.

## Node çalışma ortamı (PLAT-16): `platform-node`

Node sitelerinin `NODE_BIN`'i `/opt/node-<ana sürüm>/bin/node`'dur. Bu ikili, nodejs.org'un resmi
dağıtımından `platform-node` ile kurulur. Sunucuda derleme yapılmaz; PATH'e, `/usr/bin`'e ve servislere
dokunulmaz.

```
/opt/node/v26.15.0/            resmi dağıtım (root:root, başkaları yazamaz)
/opt/node-26 -> node/v26.15.0  kullanılan sürüm; değişimi atomik
/opt/node/.state-26.json       geçiş geçmişi
```

**Hazırlık (root gerekmez):**
- Arşivi, `SHASUMS256.txt` ve `SHASUMS256.txt.sig` dosyalarını `https://nodejs.org/dist/vX.Y.Z/` adresinden indir.
- Yayın anahtarlarını `https://github.com/nodejs/release-keys` deposundan (`gpg-only-active-keys/pubring.kbx`) `release-keys.kbx` adıyla arşivin yanına koy.

**Kurulum:** `platform-node` iki doğrulama yapar:
- `SHASUMS256.txt` imzasını `gpgv` ile yayın anahtarlarına karşı denetler.
- Arşivin sha256 değerini bu dosyayla karşılaştırır.

Ardından eksik sistem kitaplıklarını (`ldd`) ve açılan ikilinin `--version` çıktısını denetler, sonra bağlantıyı çevirir.

Ubuntu 24.04'te resmi Node 26 ikilisi `libatomic.so.1` ister. Bu kitaplık `libatomic1` paketindedir (Ubuntu `main`, 49 KB, servisi yok).

```sh
sudo NEEDRESTART_SUSPEND=1 apt-get install -y --no-install-recommends libatomic1   # yalnız bir kez
platform-node install /yol/node-v26.15.0-linux-x64.tar.xz                          # plan
sudo platform-node install /yol/node-v26.15.0-linux-x64.tar.xz --apply
platform-node status
sudo platform-node rollback --major 26 --apply      # önceki sürüme; ilk kurulumdaysa bağlantı kaldırılır
sudo platform-node remove v26.15.0 --apply          # kullanılmayan sürümü sil
```

**Sürüm uyumu:**
- CI (`actions/setup-node`, `node-version: '26'`) her çalışmada en son 26.x'i kullanır.
- Sunucudaki sürüm, güvenlik sürümlerinde aynı komutla güncellenir. Eski sürüm geri dönüş için yerinde kalır.

## Komutlar

```sh
platform-site check inventory/<sunucu>                       # port, kullanıcı, bütçe denetimi
platform-site render <alan>                                  # Nginx + birimler + polkit kuralı
sudo platform-site add <alan> [--apply]                      # dizinler, env dosyası, birimler, kural, Nginx
sudo -u site-x platform-site release install <alan> ARŞİV --sha256-file ARŞİV.sha256 --component app
sudo -u site-x platform-site release install <alan> PANEL.tar.gz --sha256-file … --component static
sudo -u site-x platform-site release rollback <alan> --component app [--to SÜRÜM]
sudo -u site-x platform-site fetch <alan> [--tag v1.2.3] [--component app]
platform-site release list <alan>                            # * yayında, ! başarısız
sudo platform-site status <alan>                             # sürümler, servis, sağlık, eksik env adları; sağlıksızsa çıkış 2
sudo platform-site logs <alan> [-n 200] [-f]
```

## Paket sözleşmesi (CI üretir, sunucuda derleme yok)

| Bileşen | İçerik | Örnek (etking-web `tools/package-release.mjs`) |
|---|---|---|
| `app` | Çalışmaya hazır Node çıktısı; `APP_ENTRY` arşiv kökünde. Bağımlılıklar pakettedir (sunucuda `npm install` yok) | `etking-web.tar.gz` (Nuxt `.output`: `server/index.mjs`), `etking-admin-bff.tar.gz` (`server.mjs`) |
| `static` | Statik dosyalar; kökte `REQUIRED_FILE` (varsayılan `index.html`) | `etking-admin.tar.gz` |

Arşivde sembolik bağlantı, mutlak yol ve `..` kabul edilmez. Boyut ve dosya sayısı sınırları statik sitelerdekiyle aynıdır.

## Etking için taslaklar (kurulmadı)

- `inventory/booy-prod/sites/admin.etking.com.tr.conf`:
  - `STATIC=yes`, `PROXY_PATHS=/bff/`, port 3001, 256 MB, %50 CPU.
  - `ALLOW_CIDRS` PLAT-17'de yönetici IP'leriyle doldurulur.
- `etking.com.tr`:
  - Bugün statik taslak olarak kalır, çünkü WEBP-04'te statik bir ara adım mümkün.
  - Nuxt'a geçişte eklenecek anahtarlar dosyada yorum olarak hazır: port 3000, `server/index.mjs`, `HEALTH_PATH=/robots.txt`, 768 MB.
  - Tür değişiminde eski statik sürümler `/srv/sites/etking.com.tr/releases` altında kalır; Node bileşenleri `app/` altında açılır.
- Canlı adımlar ayrı görevlerdir ve onay gerektirir: Node kurulumu (PLAT-16), site açma ve sertifika (PLAT-17), DNS (PLAT-18).
