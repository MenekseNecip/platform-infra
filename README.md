# platform-infra

Bu depo ortak web yayın altyapısıdır. Merkezi ürün sunucusunda (bugün `booy-prod`, 192.168.100.2)
ve ileride herhangi bir VPS'te, birbirinden bağımsız alan adlarını mevcut **Nginx** ile sunar.

- **Ne zaman uygun:** Statik siteler ve (PLAT-15) Node uygulamaları: Nuxt SSR + BFF, statik SPA + Node BFF.
  Etking, BOOS ve başka ürünler aynı tanım biçimini kullanır.
- **Neye bağlı değil:** Hiçbir ürün deposuna (Etking, BOOS) bağlı değildir.
- **Neye dokunmaz:** Etking API'sine, onun Nginx dosyasına (`booy-api`) ve 8443 portuna.

> **Durum (PLAT-05, PLAT-15):** Kod, şablonlar ve testler hazır. Sunucuya **kurulmadı**. Kurulum ve
> canlı adımlar ayrı görevlerdir (PLAT-06/07/08, Node için PLAT-16/17) ve ayrı onay gerektirir.

## Kapsam ve kararlar

| Konu | Durum |
|---|---|
| Kenar (edge) | Sistem Nginx'i. Site başına ayrı dosya: `sites-available/platform-<alan>.conf` |
| Statik sunum | `/srv/sites/<alan>/current` → `releases/<sürüm>`; atomik geçiş, anında geri alma |
| Yayın yöntemi | **Kesinleşmedi.** Elle (yerel arşiv ya da GitHub Release), otomatik çekme ve otomatik itme desteklenir; seçim site başına yapılır. Bkz. [docs/YAYIN-YONTEMLERI.md](docs/YAYIN-YONTEMLERI.md) |
| Sertifika | Bu depoda değil. PLAT-07'de karar verilir: DNS-01 (DNS çevrilmeden önce) ya da HTTP-01 (webroot hazır: `/var/www/acme`) |
| Coolify / konteyner | BOOS kurulum aşamasına ertelendi. Seçilirse Nginx'in arkasına `127.0.0.1` üzerinden bağlanır; bu depo değişmeden kalır |
| Node siteleri | `TYPE=node` (PLAT-15): `127.0.0.1:<port>` + Nginx ters proxy, site kullanıcısıyla sertleştirilmiş systemd servisi, CPU/RAM sınırı, sağlık denetimi, başarısız yayında otomatik geri dönüş. Bkz. [docs/NODE-SITELER.md](docs/NODE-SITELER.md) |
| Konteyner (Compose/Coolify) siteleri | Kapsam dışı (PLAT-13 kararı) |

## Sunucuya ve siteye özgü değerler

Şablonlarda ve kodda sunucuya özgü değer yoktur. Bütün bu değerler envanterden gelir:

| Değer | Nerede | Varsayılan |
|---|---|---|
| Dinleme adresi | `inventory/<sunucu>/platform.conf` → `LISTEN_ADDR` | **Yok, zorunlu.** IP adresi ya da tüm arayüzler için `*` |
| Portlar, dizinler, korunan adlar ve portlar | aynı dosya | `platform-site check` ile görülür |
| Saklanacak sürüm sayısı | `inventory/<sunucu>/sites/<alan>.conf` → `KEEP_RELEASES` (site başına) | 5 (izin verilen aralık 2–50) |

## Depo düzeni

```
bin/platform-site            tek komut (Python 3.12, yalnız standart kütüphane)
bin/platform-node            Node çalışma ortamı kurulumu: resmi ikili, imza + sha256, /opt/node-<ana>, geri alma (PLAT-16)
lib/platform_infra/          config (tanım okuma/doğrulama), render (şablon), release (sürüm
                             çekirdeği), fetch (GitHub Release), provision (sunucuda aç/kapa),
                             service (Node servisi: yeniden başlatma, durum, sağlık), runtime (platform-node)
templates/nginx/             statik ve Node site şablonları, ortak parçalar (acme, tls, static), boş VPS için varsayılan blok
templates/systemd/           site başına çekme (timer), gelen kutusu (path) ve Node uygulama birimleri
templates/polkit/            Node sitesi: site kullanıcısının yalnız kendi birimini yeniden başlatma izni
inventory/<sunucu>/          sunucu ayarı (platform.conf) + site tanımları (sites/<alan>.conf)
examples/github-actions/     site depoları için örnek CI (paket üretme; isteğe bağlı itme)
docs/                        mimari, yayın yöntemleri, işletim
tests/                       birim ve tümleşik testler (root ve ağ gerektirmez)
install.sh                   kodu sunucuya kurar (varsayılan: yalnız plan)
```

## Hızlı başlangıç (yerelde, sunucuya dokunmadan)

```sh
bin/platform-site check inventory/booy-prod
bin/platform-site --platform inventory/booy-prod/platform.conf \
                  --site inventory/booy-prod/sites/etking.com.tr.conf render etking.com.tr
python3 -m unittest discover -s tests -v   # ~2 dk; nginx ve systemd-analyze varsa onlarla da denetler
bin/platform-site --platform inventory/booy-prod/platform.conf \
                  --site inventory/booy-prod/sites/admin.etking.com.tr.conf render admin.etking.com.tr
```

## Sunucuda (onaylı canlı görevlerde)

```sh
sudo ./install.sh                     # plan
sudo ./install.sh --apply             # /usr/local/lib/platform-infra + /usr/local/sbin/platform-site
sudo platform-site --platform inventory/booy-prod/platform.conf \
     --site inventory/booy-prod/sites/etking.com.tr.conf add etking.com.tr          # plan
sudo platform-site ... add etking.com.tr --apply   # kullanıcı, dizinler, Nginx dosyası, nginx -t, reload
```

`add` komutunun güvenceleri:
- Yalnız kendi işaretini (`# platform-infra: managed`) taşıyan dosyalara yazar.
- Platform dışı bir Nginx dosyasında aynı ad varsa durur.
- `PROTECTED_HOSTS` içindeki adları (`api.booy.com.tr` …) kullanmaz.
- `nginx -t` başarısız olursa yazdığı her şeyi geri alır ve reload yapmaz.
- Otomatik yayını **açmaz**.

Ayrıntılar: [docs/MIMARI.md](docs/MIMARI.md), [docs/ISLETIM.md](docs/ISLETIM.md).

## Güvenlik ilkeleri

- **Site kullanıcısı:** Her site için ayrı, giriş kabuğu olmayan bir kullanıcı vardır.
  - Sürüm dizinleri `site-x:www-data 2750` modundadır, dosyalar `0640`; Nginx yalnız okur, siteler birbirini göremez.
  - `incoming/` ve `state/` yalnız site kullanıcısınındır.
- **Yayın komutları:** `release` ve `fetch` root olarak çalışmaz. systemd birimleri site kullanıcısıyla çalışır ve şu kısıtlarla sertleştirilmiştir: `ProtectSystem=strict`, `NoNewPrivileges`, yetenek (capability) yok, gelen kutusu biriminde ağ yok.
- **Gizli bilgi:** Depoda tutulmaz. Özel depo belirteci sunucuda `/etc/platform/secrets/` altında durur ve hiçbir çıktıya yazılmaz.
- **Node uygulamaları:** Yalnız `127.0.0.1:<APP_PORT>` üzerinde dinler (adres zorla verilir, `SocketBindAllow`,
  varsayılan `IPAddressDeny=any`). Gizli ortam dosyası `/etc/platform/env/<alan>.env` root 0600'dür; içeriği
  hiçbir çıktıya yazılmaz. Sunucuda kaynak kodu derlenmez, paket kurulmaz.
- **Tanım dosyaları:** Kabukta `source` edilmez; yalnız ayrıştırılır. CSP ve HSTS değerlerinde Nginx'ten kaçış karakterleri reddedilir.
