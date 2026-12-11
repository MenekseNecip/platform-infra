# Yayın yöntemleri (karar verilmedi; hepsi desteklenir)

Hangi yöntemin kullanılacağı **site başına** seçilir ve sonradan değiştirilebilir.
Yöntemlerin hepsi aynı çekirdekte birleşir: `release.install_archive`.

1. sha256 doğrulanır.
2. Arşiv güvenli biçimde açılır: bağlantı yok, `..` yok, boyut ve dosya sayısı sınırlı.
3. Arşiv kökünde `index.html` aranır.
4. `current` bağlantısı atomik olarak yeni sürüme çevrilir.
5. Son `KEEP_RELEASES` sürüm tutulur.
6. Geri dönmek tek komuttur.

Bu yüzden bir yöntemden ötekine geçmek yalnız sitenin nasıl beslendiğini değiştirir; sunum,
doğrulama ve geri alma aynı kalır.

## Ortak sözleşme: yayın paketi

| Dosya | İçerik |
|---|---|
| `site.tar.gz` (ad `GITHUB_ASSET` ile değişir) | Derlenmiş statik site. Dosyalar **arşiv kökünde**; kökte `index.html` bulunur. Yalnız normal dosya ve dizin olur; sembolik bağlantı olmaz. |
| `site.tar.gz.sha256` | `sha256sum site.tar.gz` çıktısı ya da yalın 64 haneli hex |

Paketi hangi araç ürettiği önemsiz: Astro, Hugo, Vite, elle yazılmış HTML. Örnek CI tanımları
[`examples/github-actions/`](../examples/github-actions/) altında.

**Node siteleri:** Aynı yöntemler bileşen başına çalışır (`--component app|static`; GitHub Release'te
`GITHUB_ASSET` + `GITHUB_STATIC_ASSET`). Uygulama bileşeninde geçişten sonra servis yeniden başlatılır,
sağlık denetimi yapılır, başarısızsa önceki sürüme dönülür. Bkz. [NODE-SITELER.md](NODE-SITELER.md).

## Yöntemler

| # | Yöntem | Tetikleyen | Sunucuya giriş | GitHub'da tutulan gizli bilgi | Gerekenler |
|---|---|---|---|---|---|
| M1 | **Elle, yerel arşiv** | İnsan | SSH (yönetici) | Yok | `platform-site release install` |
| M2 | **Elle, GitHub Release** | İnsan | SSH (yönetici) | Yok | `SOURCE=github-release`; `platform-site fetch --tag` |
| A1 | **Otomatik çekme** | Sunucudaki timer (yaklaşık 2 dk) | Yok (sunucu dışarı bağlanır) | Yok. Özel depo için sunucuda **salt okunur** belirteç | `SOURCE=github-release`, `AUTO=pull` |
| A2 | **Otomatik itme** | GitHub Actions | SSH 48222, ayrı yayın kullanıcısı, yalnız `incoming/` | **Sunucuya yazabilen SSH anahtarı** | `AUTO=incoming` + rrsync kurulumu (yazılmadı) |

### M1: Elle, yerel arşiv

```sh
scp site.tar.gz site.tar.gz.sha256 booyadmin@sunucu:/tmp/
sudo -u site-etking platform-site release install etking.com.tr /tmp/site.tar.gz \
     --sha256-file /tmp/site.tar.gz.sha256 --label v1.0.0
```

Aynı iş gelen kutusu ile de yapılabilir: dosyaları `/srv/sites/<alan>/incoming/` altına
koyun. `.sha256` dosyası **en son** konur; bu dosya yüklemenin bittiğini gösterir. Ardından
`sudo -u site-etking platform-site release ingest etking.com.tr` çalıştırılır.

### M2: Elle, GitHub Release

```sh
sudo -u site-etking platform-site fetch etking.com.tr --tag v1.0.0   # belirli sürüm
sudo -u site-etking platform-site fetch etking.com.tr                # en son (prerelease değil)
```

- **Aynı içerik zaten yayındaysa** indirme yapılmaz; yalnız küçük `.sha256` dosyası okunur.
- **İçerik diskteki eski bir sürümle aynıysa** yeniden açılmaz, doğrudan o sürüme geçilir.

### A1: Otomatik çekme

```sh
sudo platform-site auto etking.com.tr pull --apply   # timer'ı açar
sudo platform-site auto etking.com.tr off --apply    # kapatır
```

Çekme işini `platform-<alan>-pull.service` birimi yapar; site kullanıcısıyla çalışır.

- **Yazma izni:** `ProtectSystem=strict` ayarlıdır, yalnız kendi site dizinine yazabilir.
- **Ne zaman yayınlar:** Taslak ve prerelease sürümleri otomatik yayınlamaz. Release'te yalnız sha256 değiştiyse yayın yapar.
- **Belirteç (yalnız özel depolar için):**
  - **Saklama:** `/etc/platform/secrets/<alan>.github-token`, mod 0400, sahibi site kullanıcısı.
  - **Yetki:** Yalnız o depo için "Contents: read" yetkisi olan ince ayarlı (fine-grained) belirteç.
  - **Nereye gider:** Belirteç yalnız GitHub API'sine gönderilir. Dosya indirilirken GitHub başka bir ana makineye yönlendirir; o istekte başlık düşürülür. Bu davranış testle doğrulanır.

### A2: Otomatik itme (iskelet)

GitHub Actions paketi `rsync` ile `incoming/` dizinine yükler. `platform-<alan>-ingest.path`
birimi `.sha256` dosyasını görünce `release ingest` çalıştırır. Gelen kutusunu işleyen kod
ile `.path` ve `.service` birimleri hazır ve test edildi.

**Henüz yazılmayanlar:**
- Ayrı yayın kullanıcısı ve `rrsync` ile yalnız `incoming/` dizinine yazma kısıtı.
- `authorized_keys` satırı.

Bu yöntem GitHub'da sunucuya yazabilen bir anahtar tutmayı ve 48222'nin CI'a açık olmasını
gerektirir. Seçilirse ayrı bir görevde yazılır.

## Karşılaştırma

| Ölçüt | M1/M2 elle | A1 çekme | A2 itme |
|---|---|---|---|
| Yayın gecikmesi | İnsan | En çok ~2,5 dk | Saniyeler |
| GitHub ele geçirilirse | Etki yok | Yalnız yayınlanan içerik değişir | İçerik değişir; ayrıca sunucuya yazan anahtar açığa çıkar |
| Sunucu dışarıdan erişilebilir olmalı mı | Hayır | Hayır | Evet (SSH) |
| Taşınabilirlik (VPS) | Aynı | Aynı | Anahtar ve kullanıcı yeniden kurulur |
| Ek kurulum | Yok | Timer'ı açmak | Kullanıcı, rrsync, anahtar |

**Öneri (karar değildir):**
- **Başlangıç:** M1 ya da M2.
- **Site düzenli güncellenmeye başlayınca:** A1.
- **A2:** Yalnız saniyeler önemliyse.

## Geri alma (bütün yöntemlerde aynı)

```sh
sudo -u site-etking platform-site release list etking.com.tr        # * yayındaki sürüm
sudo -u site-etking platform-site release rollback etking.com.tr    # bir önceki sürüm
sudo -u site-etking platform-site release rollback etking.com.tr --to <sürüm>
```

A1 açıkken yapılan geri alma **kalıcı değildir**. Timer her yoklamada yayındaki sha256'yı
en son Release'tekiyle karşılaştırır. Geri alınan sürüm farklı olduğu için en son Release
birkaç dakika içinde **yeniden yayınlanır**. Kalıcı geri dönüş için:

1. Önce `auto ... off`.
2. Ya da GitHub'da sorunlu Release'i silin veya prerelease yapın.
