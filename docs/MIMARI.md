# Mimari

Kaynak analiz Etking deposunda: `docs/PLATFORM-01-MERKEZI-WEB-YAYIN.md` (PLATFORM-01, kabul 2026-12-11).

## Trafik yolu (booy-prod)

```
İnternet :443/:80 ── FortiGate (bugün .111'e; PLAT-09'da .2'ye) ── 192.168.100.2:443/:80
                                                                     │
                                                        sistem Nginx'i (tek süreç)
        ┌──────────────────────────────┬─────────────────────────────┴──────────────┐
  booy-api dosyası (Etking)      platform-etking.com.tr.conf            platform-<başka alan>.conf
  api.booy.com.tr → 127.0.0.1:5080   /srv/sites/etking.com.tr/current     /srv/sites/<alan>/current
  :443 + :8443, varsayılan bloklar
  (DOKUNULMAZ)

İnternet :18443 ── ZTE ── FortiGate VIP :8443 ── yalnız Etking (platform 8443'ü kullanmaz)
```

## booy-prod'a özgü kurallar

| Kural | Neden |
|---|---|
| `LISTEN_ADDR=192.168.100.2` | Mevcut Nginx yalnız bu adreste dinliyor. Aynı yuva paylaşılır; `0.0.0.0` eklenmez |
| Siteler `listen …:443 ssl;` yazar, `http2` yazmaz (`NGINX_HTTP2=socket`) | Nginx 1.24'te `http2` her yuva için bir kez bildirilir. Bu yuvada booy-api bildiriyor; ikinci bildirim "protocol options redefined" uyarısı verir. HTTP/2 yuva düzeyinde yine açıktır. Test: `NginxSyntaxTests.test_site_next_to_etking_layout` |
| `MANAGE_DEFAULT_SERVER=no` | Bilinmeyen adlar için varsayılan bloklar (`ssl_reject_handshake`, 80'de 444) booy-api dosyasında |
| `PROTECTED_HOSTS=api.booy.com.tr api-dev.booy.com.tr` | Etking adları hiçbir platform sitesinde kullanılamaz |
| `FORBIDDEN_PORTS=8443 18443 5080 …` | Platform bu portlarda dinleyemez |
| Sertifika oturum önbelleği `platform_ssl` | Etking'in `booy_ssl` önbelleğinden ayrı |

## Boş bir VPS'te

Ayarlar:
- `LISTEN_ADDR=*`
- `MANAGE_DEFAULT_SERVER=yes`: `platform-default.conf` varsayılan blokları kurar ve HTTP/2'yi o yuvada bir kez açar.
- `PROTECTED_HOSTS`: boş.

Nginx ≥ 1.25.1 ise `NGINX_HTTP2=directive` kullanılır; siteler `http2 on;` yazar.

**Siteyi taşıma adımları:**
1. Envantere yeni sunucu eklenir.
2. `install.sh` çalıştırılır.
3. `platform-site add` çalıştırılır.
4. Sertifika alınır.
5. Son sürüm yayınlanır (`fetch --tag` ya da arşiv).
6. DNS A kaydı çevrilir.

Statik sitede veri yoktur; taşınan tek şey içeriktir.

## Bir sitenin parçaları

| Parça | Yer | Sahibi |
|---|---|---|
| Tanım (kaynak) | `inventory/<sunucu>/sites/<alan>.conf` (bu depo) | Git |
| Tanım (sunucu) | `/etc/platform/sites/<alan>.conf` (`add` kopyalar) | root, 0644 |
| Nginx dosyası | `/etc/nginx/sites-available/platform-<alan>.conf` + `sites-enabled` bağlantısı | root |
| İçerik | `/srv/sites/<alan>/{current,releases/}` | `site-x:www-data` 2750 / 0640 |
| Gelen kutusu, durum | `/srv/sites/<alan>/{incoming,state}/` | `site-x` 0700 |
| Birimler | `/etc/systemd/system/platform-<alan-tireli>-{pull,ingest}.*` | root; site kullanıcısıyla çalışır |
| Belirteç (isteğe bağlı) | `/etc/platform/secrets/<alan>.github-token` | `site-x` 0400 |
| Günlük | `/var/log/nginx/<alan>.{access,error}.log` | Nginx (logrotate mevcut kuralı) |
| Node sitesi (ek) | `app/` ve `static/` bileşenleri, `platform-<…>-app.service`, polkit kuralı, `/etc/platform/env/<alan>.env` | Bkz. [NODE-SITELER.md](NODE-SITELER.md) |

## Bilinen sınırlar ve sonraki adaylar

- **Sertifika işleri bu depoda değil.**
  - PLAT-07'de karar verilecek.
  - Etking deposundaki ixirhost DNS-01 kancası `api.booy.com.tr` adına kısıtlıdır. Platforma taşınırsa bu depoya kopyalanıp alan listesiyle genelleştirilir; Etking'in kancası değişmez.
- **Otomatik itme (A2):** Yayın kullanıcısı ve `rrsync` kurulumu yazılmadı.
- **Node siteleri** (PLAT-15) hazır: [NODE-SITELER.md](NODE-SITELER.md). Geçişte tek süreç yeniden başlar
  (birkaç saniye 502); kesintisiz (mavi/yeşil) geçiş yazılmadı. WebSocket iletimi yok (gerekirse şablona eklenir).
- **Konteyner siteleri** (Compose/Coolify) yazılmadı; karar PLAT-13.
- **Yedek:** `/etc/platform`, `/srv/sites/*/state` ve sertifikalar MIG-01b/PLAT-11 kapsamında yedeklenir. İçerik GitHub Release'lerden yeniden üretilebilir.
- **`add` başarısız olursa:** `nginx -t` hatasında systemd birim dosyaları geri alınır, ama `daemon-reload` tekrarlanmaz. Bu zararsızdır; birimler etkin değildir.
