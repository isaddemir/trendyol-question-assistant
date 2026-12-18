# Trendyol ürün soru asistanı

Asistan, Trendyol’da gelen ürün sorusunu ilgili ürün ve varyantla eşleştiriyor, doğrulayabildiği bilgilerle bir cevap taslağı oluşturuyordu. Mağaza yetkilisi soruyu ve değerlendirmeyi Android uygulamasından izliyordu.

~~~mermaid
flowchart LR
    A["Ürün sorusu"] --> B["Soru türü ve varyant eşleştirmesi"]
    B --> C["Katalog veya onaylı bilgi"]
    C --> D["Taslak veya inceleme gerekçesi"]
    D --> E["Android uygulamasında yetkili incelemesi"]
~~~

## Mağazada kullanım akışı

1. Yetkili Android uygulamasından bekleyen ürün sorusunu açıyordu.
2. Eşleşen ürün veya varyantı, stok kaydını ve varsa önerilen cevabı inceliyordu.
3. Gerekirse metni düzenliyor ve yanıtı onaylıyordu. Özgün backend, Trendyol’a iletilen cevabın durumunu izliyordu.

Stok sorularında kesin cevap için ürün, varyant ve doğrulanmış stok verisi gerekiyordu. Kaynak eksik veya çelişkili olduğunda motor inceleme gerekçesi üretiyordu.

## İncelenebilecek kaynak dosyaları

- [Soru çözümleme](app/question_understanding.py) soru türünü belirler ve ürün eşleşmesini çözer.
- [Cevap motoru](app/answer_engine.py) kaynakları kontrol eder, taslağı veya inceleme gerekçesini oluşturur.
- [Tedarik planları](app/restock_plans.py) onaylı geliş planını seçer ve ilgili bilgiyi hazırlar.
- [Soru durumu](app/question_status.py) yerel soru kaydını Trendyol’dan gelen sonuçla eşitler.

Özgün istemci, başarısız bir gönderimden sonra ikinci onayda başarı bildirimi gösterebiliyordu. Gönderim durumunun ayrı gösterilmesi kod incelemesinde belirlenen iyileştirme alanlarından biri.
