# platform-infra

Bu depo ortak web yayın altyapısıdır. Merkezi ürün sunucusunda (bugün `booy-prod`, 192.168.100.2)
ve ileride herhangi bir VPS'te, birbirinden bağımsız alan adlarını mevcut **Nginx** ile sunar.

- **Ne zaman uygun:** İlk hedef statik sitelerdir (etking.com.tr, ardından boos.com.tr ve diğerleri).
- **Neye bağlı değil:** Hiçbir ürün deposuna (Etking, BOOS) bağlı değildir.
- **Neye dokunmaz:** Etking API'sine, onun Nginx dosyasına (`booy-api`) ve 8443 portuna.

> **Durum (PLAT-05):** Kod, şablonlar ve testler hazır. Sunucuya **kurulmadı**. Kurulum ve
> canlı adımlar ayrı görevlerdir (PLAT-06/07/08) ve ayrı onay gerektirir.

## Kapsam ve kararlar

| Konu | Durum |
|---|---|
| Kenar (edge) | Sistem Nginx'i. Site başına ayrı dosya: `sites-available/platform-<alan>.conf` |
| Statik sunum | `/srv/sites/<alan>/current` → `releases/<sürüm>`; atomik geçiş, anında geri alma |
| Yayın yöntemi | **Kesinleşmedi.** Elle (yerel arşiv ya da GitHub Release), otomatik çekme ve otomatik itme desteklenir; seçim site başına yapılır. Bkz. [docs/YAYIN-YONTEMLERI.md](docs/YAYIN-YONTEMLERI.md) |
| Sertifika | Bu depoda değil. PLAT-07'de karar verilir: DNS-01 (DNS çevrilmeden önce) ya da HTTP-01 (webroot hazır: `/var/www/acme`) |
| Coolify / konteyner | BOOS kurulum aşamasına ertelendi. Seçilirse Nginx'in arkasına `127.0.0.1` üzerinden bağlanır; bu depo değişmeden kalır |
| Dinamik siteler | Kapsam dışı (ileride: Compose + `127.0.0.1` + Nginx ters proxy şablonu) |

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
lib/platform_infra/          config (tanım okuma/doğrulama), render (şablon), release (sürüm
                             çekirdeği), fetch (GitHub Release), provision (sunucuda aç/kapa)
templates/nginx/             site şablonu, ortak parçalar (acme, tls, static), boş VPS için varsayılan blok
templates/systemd/           site başına çekme (timer) ve gelen kutusu (path) birimleri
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
python3 -m unittest discover -s tests -v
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
- **Tanım dosyaları:** Kabukta `source` edilmez; yalnız ayrıştırılır. CSP ve HSTS değerlerinde Nginx'ten kaçış karakterleri reddedilir.
