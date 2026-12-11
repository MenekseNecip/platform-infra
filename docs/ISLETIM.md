# İşletim

Bu el kitabı canlı görevlerde (PLAT-06/07/08) kullanılır. Her adım ayrı onay gerektirir; aşağıdaki
sıra etking.com.tr içindir.

## 0. Ön koşullar

- [ ] PLAT-03 tamam: MX/SPF ixirhost'ta kalır, ama alan adının kendisine bağlı değildir.
- [ ] Bu depo sunucuya alınmış (salt okunur klon ya da arşiv).
- [ ] `python3 -m unittest discover -s tests` sunucuda da geçiyor.

## 1. Kurulum (PLAT-06)

```sh
sudo ./install.sh && sudo ./install.sh --apply
P=inventory/booy-prod/platform.conf; S=inventory/booy-prod/sites/etking.com.tr.conf
sudo platform-site --platform $P --site $S add etking.com.tr            # planı oku
```

Sertifika henüz yoksa iki yol var:
- Site tanımında geçici olarak `TLS=none` ile açın. Bu durumda yalnız HTTP olur ve **dış 80 hâlâ .111'de** olduğundan dışarıdan görünmez.
- Ya da önce sertifikayı alın (adım 2).

```sh
sudo platform-site --platform $P --site $S add etking.com.tr --apply
curl -sI --resolve etking.com.tr:80:192.168.100.2 http://etking.com.tr/          # LAN denemesi
```

Etking'in etkilenmediğini doğrulayın:

```sh
curl -s https://api.booy.com.tr/health
curl -s --resolve api.booy.com.tr:8443:192.168.100.2 https://api.booy.com.tr:8443/health
```

## 2. Sertifika (PLAT-07; yöntem o görevde kesinleşir)

- **DNS-01:** DNS çevrilmeden alınır.
  - Etking'in kancası yalnız `api.booy.com.tr` için izinli olduğundan **kullanılmaz**.
  - Platform için ayrı bir kanca ya da elle TXT kaydı gerekir.
- **HTTP-01:** Yalnız dış 80 .2'ye geldikten **ve** A kaydı çevrildikten sonra çalışır.
  `certbot certonly --webroot -w /var/www/acme -d etking.com.tr -d www.etking.com.tr`

Sonra `TLS=letsencrypt` yapılır ve `add --apply` yeniden çalıştırılır. Komut yalnız değişen
dosyaları yazar, `nginx -t` çalıştırır, ardından reload eder.

## 3. İlk yayın (PLAT-08)

Yöntemler [YAYIN-YONTEMLERI.md](YAYIN-YONTEMLERI.md) belgesinde. İlk yayın elle yapılır (M1 ya da M2):

```sh
curl -skI --resolve etking.com.tr:443:192.168.100.2 https://etking.com.tr/
```

## 4. Dış trafik (PLAT-09, PLAT-10; kullanıcı yapar)

1. FortiGate 80/443 → .2
2. A kaydı → 88.255.9.218

Her adımdan sonra iki kontrol yapılır:
- Etking API sağlık denetimi (443 ve 18443).
- `curl -sI https://etking.com.tr/`.

## Geri dönüş

| Ne bozuldu | Ne yapılır |
|---|---|
| Yeni sürüm hatalı | `sudo -u site-etking platform-site release rollback etking.com.tr` |
| Site Nginx'i etkiliyor | `sudo platform-site … remove etking.com.tr --apply`. Bağlantıyı kaldırır, `nginx -t` + reload; veri kalır |
| Dış trafik sorunu | FortiGate 80/443 → eski hedef, ya da A kaydı → 85.95.237.78 (ixirhost; eski site yerinde duruyor) |

## Node siteleri

Kurulum sırası (her biri ayrı onaylı canlı görev):
1. Node (PLAT-16).
2. `add --apply`.
3. Gizli değerlerin `/etc/platform/env/<alan>.env` dosyasına elle yazılması.
4. İlk `release install … --component app` (ve `static`).
5. `platform-site status <alan>`.

Ayrıntılar: [NODE-SITELER.md](NODE-SITELER.md).

## Günlük kontrol

```sh
sudo -u site-etking platform-site release list etking.com.tr
systemctl list-timers 'platform-*'       # otomatik çekme açıksa
journalctl -u 'platform-*' --since today
tail /var/log/nginx/etking.com.tr.error.log
```
