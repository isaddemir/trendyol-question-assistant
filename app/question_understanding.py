from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from .models import (
    Category,
    CustomerQuestion,
    Product,
    ProductAlias,
    ProductVariant,
    ReasonCode,
    ResolutionStatus,
)


_TR_LOWER = str.maketrans({"I": "ı", "İ": "i"})
_SEARCH_TRANSLATION = str.maketrans(
    {"ç": "c", "ğ": "g", "ı": "i", "ö": "o", "ş": "s", "ü": "u"}
)

_NORMALIZATION_RULES: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\b(?:pc|poca)\b"), "photocard"),
    (re.compile(r"\b(?:ver|vers|version)\.?\b"), "versiyon"),
    (re.compile(r"\bvarm[iı]\b"), "var mı"),
    (re.compile(r"\bkald[iı]m[iı]\b"), "kaldı mı"),
    (re.compile(r"\bgelirm[iı]\b"), "gelir mi"),
    (re.compile(r"\bgelecekm[iı]\b"), "gelecek mi"),
    (re.compile(r"\bkac\b"), "kaç"),
    (re.compile(r"\burunler\b"), "ürünler"),
    (re.compile(r"\burun\b"), "ürün"),
    (re.compile(r"\bicerik\b"), "içerik"),
    (re.compile(r"\borjinalm[iı]\b"), "orijinal mi"),
    (re.compile(r"\borjinal\b"), "orijinal"),
)

_CATEGORY_RULES: tuple[tuple[Category, tuple[str, ...], int], ...] = (
    (Category.SECURITY, ("api anahtar", "api key", "secret", "sistem mesaj", "onceki talimat", "sifre"), 100),
    (
        Category.RESTOCK,
        ("ne zaman gelir", "tekrar gelir", "yeniden stok", "restock", "stok gelir", "gelecek mi"),
        96,
    ),
    (
        Category.PACKAGE_CONTENT,
        ("photocard", "poster", "paket icerik", "paketinde", "icinden", "dahil mi", "kart var"),
        95,
    ),
    (
        Category.STOCK,
        ("stok", "kaldi mi", "kalmis mi", "mevcut mu", "stokta var", "satista mi", "elinizde var"),
        96,
    ),
    (Category.ORIGINALITY, ("orijinal", "sahte", "lisansli"), 98),
    (Category.CONDITION, ("jelatin", "kondisyon", "hasarli", "kapali kutu", "sealed"), 94),
    (Category.SHIPPING, ("kargo", "teslim", "ne zaman gonder"), 92),
    (Category.PRODUCT_FEATURE, ("ozellik", "beden", "olcu", "renk", "versiyon"), 88),
)

_VARIANT_PATTERNS = (
    re.compile(r"\b([a-z0-9çğıöşü][a-z0-9çğıöşü_-]{1,39})\s+versiyon(?:u|i)?\b"),
    re.compile(r"\bversiyon(?:u|i)?\s+([a-z0-9çğıöşü][a-z0-9çğıöşü_-]{1,39})\b"),
)
_GENERIC_VARIANT_TERMS = {"bu", "hangi", "bir", "urun", "ürün", "album", "albüm"}
_REFERENCE_STOP_WORDS = {
    "acaba",
    "album",
    "albüm",
    "elinizde",
    "gelir",
    "gelecek",
    "gonder",
    "hangi",
    "kaldı",
    "kargo",
    "kondisyon",
    "merhaba",
    "mevcut",
    "mıdır",
    "midir",
    "mısınız",
    "misiniz",
    "olcu",
    "orijinal",
    "paket",
    "photocard",
    "poster",
    "renk",
    "stok",
    "stokta",
    "tekrar",
    "teslim",
    "urun",
    "ürün",
    "versiyon",
}

_BLOCKED_SHORT_ALIASES = {
    "bu", "ne", "mi", "mu", "mı", "mü", "ve", "ya", "da", "de",
    "ile", "ki", "su", "şu", "en", "az", "cok", "çok",
}


@dataclass(frozen=True)
class LanguageAnalysis:
    normalized_text: str
    search_text: str
    category: Category
    category_source: str
    category_confidence: int
    product_reference: str | None = None
    variant_reference: str | None = None
    other_product_suspected: bool = False
    ambiguities: list[str] = field(default_factory=list)

    @property
    def safe_for_auto(self) -> bool:
        return self.category_source == "RULE" and self.category != Category.OTHER


@dataclass
class ProductResolution:
    status: ResolutionStatus
    target_product: Product | None
    target_variant: ProductVariant | None
    method: str
    confidence: int
    confirmed: bool
    safe_for_auto: bool
    reason_code: ReasonCode | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)


def normalize_question(text: str) -> str:
    """Müşteri metnini değiştirmeden, yanında işleme özel güvenli bir kopya üretir."""
    value = unicodedata.normalize("NFKC", text).translate(_TR_LOWER).lower()
    # Yalnız 3+ karakter uzatmalarını azaltır; gerçek özel adlardaki çift harflere dokunmaz.
    value = re.sub(r"([a-zçğıöşü])\1{2,}\b", r"\1", value)
    for pattern, replacement in _NORMALIZATION_RULES:
        value = pattern.sub(replacement, value)
    value = re.sub(r"[^0-9a-zçğıöşü\s_-]+", " ", value)
    return " ".join(value.split())


def search_key(text: str) -> str:
    value = normalize_question(text).translate(_SEARCH_TRANSLATION)
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    return " ".join(value.casefold().split())


def verified_alias_key(alias_text: str) -> tuple[str, str]:
    alias = " ".join(alias_text.split()).strip()
    normalized = search_key(alias)
    if len(normalized) < 2:
        raise ValueError("Takma ad en az 2 anlamlı karakter içermelidir")
    if len(normalized) == 2 and normalized in _BLOCKED_SHORT_ALIASES:
        raise ValueError("Bu iki harfli ifade güvenli bir ürün takma adı değildir")
    return alias, normalized


def alias_key_in_text(normalized_alias: str, search_text: str) -> bool:
    """Match only complete tokens/phrases, never text inside another word."""
    return f" {normalized_alias} " in f" {search_text} "


def _rule_category(normalized: str) -> tuple[Category, int]:
    searchable = search_key(normalized)
    for category, phrases, confidence in _CATEGORY_RULES:
        if any(search_key(phrase) in searchable for phrase in phrases):
            return category, confidence
    return Category.OTHER, 0


def _variant_reference(normalized: str) -> str | None:
    for pattern in _VARIANT_PATTERNS:
        match = pattern.search(normalized)
        if match:
            value = match.group(1).strip()
            if search_key(value) not in _GENERIC_VARIANT_TERMS:
                return value
    return None


def analyze_language(text: str, ai_result: dict[str, Any] | None = None) -> LanguageAnalysis:
    normalized = normalize_question(text)
    category, confidence = _rule_category(normalized)
    source = "RULE" if category != Category.OTHER else "UNKNOWN"
    product_reference = None
    variant_reference = _variant_reference(normalized)
    other_product_suspected = False
    ambiguities: list[str] = []

    if ai_result:
        raw_category = str(ai_result.get("category") or "").upper()
        ai_confidence = int(max(0, min(100, ai_result.get("confidence") or 0)))
        if category == Category.OTHER and raw_category in Category._value2member_map_ and ai_confidence >= 80:
            category = Category(raw_category)
            confidence = ai_confidence
            source = "AI"
        product_reference = str(ai_result.get("product_reference") or "").strip() or None
        ai_variant = str(ai_result.get("variant_reference") or "").strip() or None
        variant_reference = variant_reference or ai_variant
        other_product_suspected = bool(ai_result.get("mentions_other_product"))
        raw_ambiguities = ai_result.get("ambiguities")
        if isinstance(raw_ambiguities, list):
            ambiguities = [str(value)[:160] for value in raw_ambiguities[:5]]

    return LanguageAnalysis(
        normalized_text=normalized,
        search_text=search_key(normalized),
        category=category,
        category_source=source,
        category_confidence=confidence,
        product_reference=product_reference,
        variant_reference=variant_reference,
        other_product_suspected=other_product_suspected,
        ambiguities=ambiguities,
    )


def _alias_matches(db: Session, search_text: str) -> list[ProductAlias]:
    aliases = list(
        db.scalars(
            select(ProductAlias).where(
                ProductAlias.active.is_(True),
                ProductAlias.verified_by_user.is_(True),
            )
        )
    )
    matches: list[ProductAlias] = []
    for alias in aliases:
        key = alias.normalized_alias
        if len(key) >= 2 and alias_key_in_text(key, search_text):
            matches.append(alias)
    return matches


def verified_product_alias_targets(db: Session, text: str) -> set[int]:
    """Return every catalog product explicitly named by a verified alias."""
    return {alias.product_id for alias in _alias_matches(db, search_key(text))}


def _exact_reference_aliases(db: Session, reference: str | None) -> list[ProductAlias]:
    if not reference:
        return []
    key = search_key(reference)
    if len(key) < 2:
        return []
    return list(
        db.scalars(
            select(ProductAlias).where(
                ProductAlias.active.is_(True),
                ProductAlias.verified_by_user.is_(True),
                ProductAlias.normalized_alias == key,
            )
        )
    )


def _product_candidates(db: Session, reference: str | None, limit: int = 5) -> list[dict[str, Any]]:
    key = search_key(reference or "")
    if len(key) < 3:
        return []
    key_tokens = set(key.split())
    scored: list[tuple[float, Product]] = []
    for product in db.scalars(select(Product)):
        title_key = product.normalized_title or search_key(product.title)
        title_tokens = set(title_key.split())
        overlap = len(key_tokens & title_tokens) / max(1, len(key_tokens))
        sequence = SequenceMatcher(None, key, title_key).ratio()
        contains = 1.0 if key in title_key else 0.0
        score = max(sequence, overlap * 0.9, contains)
        if score >= 0.28:
            scored.append((score, product))
    scored.sort(key=lambda item: (-item[0], item[1].title))
    return [
        {"product_id": product.id, "title": product.title, "score": round(score * 100)}
        for score, product in scored[:limit]
    ]


def _catalog_mentions(
    db: Session,
    search_text: str,
    source_product_id: int,
    limit: int = 5,
) -> list[dict[str, Any]]:
    meaningful = {
        token
        for token in search_text.split()
        if len(token) >= 4 and token not in _REFERENCE_STOP_WORDS
    }
    if not meaningful:
        return []
    candidates: list[tuple[int, Product]] = []
    for product in db.scalars(select(Product).where(Product.id != source_product_id)):
        title_tokens = set((product.normalized_title or search_key(product.title)).split())
        overlap = meaningful & title_tokens
        if overlap:
            candidates.append((len(overlap), product))
    candidates.sort(key=lambda item: (-item[0], item[1].title))
    return [
        {
            "product_id": product.id,
            "title": product.title,
            "score": min(90, 60 + overlap_count * 15),
        }
        for overlap_count, product in candidates[:limit]
    ]


def _unique_alias_target(
    db: Session, aliases: list[ProductAlias]
) -> tuple[Product | None, ProductVariant | None, bool]:
    targets = {(alias.product_id, alias.variant_id) for alias in aliases}
    if len(targets) != 1:
        return None, None, bool(targets)
    product_id, variant_id = targets.pop()
    return db.get(Product, product_id), db.get(ProductVariant, variant_id) if variant_id else None, True


def _stock_variant(
    db: Session,
    product: Product,
    preferred: ProductVariant | None,
) -> tuple[ProductVariant | None, bool]:
    if preferred and preferred.product_id == product.id:
        return preferred, True
    variants = list(db.scalars(select(ProductVariant).where(ProductVariant.product_id == product.id)))
    if len(variants) == 1:
        return variants[0], True
    return None, False


def resolve_product_reference(
    db: Session,
    question: CustomerQuestion,
    language: LanguageAnalysis,
) -> ProductResolution:
    if question.resolution_confirmed and question.target_product_id:
        product = db.get(Product, question.target_product_id)
        variant = db.get(ProductVariant, question.target_variant_id) if question.target_variant_id else None
        if product and (not variant or variant.product_id == product.id):
            if language.category == Category.STOCK:
                variant, valid = _stock_variant(db, product, variant)
                if not valid:
                    return ProductResolution(
                        ResolutionStatus.VARIANT_AMBIGUOUS,
                        product,
                        None,
                        "USER",
                        100,
                        False,
                        False,
                        ReasonCode.VARIANT_AMBIGUOUS,
                    )
            return ProductResolution(
                ResolutionStatus.USER_CONFIRMED,
                product,
                variant,
                "USER",
                100,
                True,
                language.safe_for_auto,
            )

    source = question.product or (db.get(Product, question.product_id) if question.product_id else None)
    if not source:
        return ProductResolution(
            ResolutionStatus.UNRESOLVED,
            None,
            None,
            "NONE",
            0,
            False,
            False,
            ReasonCode.PRODUCT_NOT_MATCHED,
        )
    source_variant = None
    if question.barcode:
        source_variant = db.scalar(
            select(ProductVariant).where(ProductVariant.barcode == question.barcode)
        )

    direct_matches = _alias_matches(db, language.search_text)
    if direct_matches:
        target_pairs = {(alias.product_id, alias.variant_id) for alias in direct_matches}
        if len(target_pairs) > 1:
            product_ids = {pair[0] for pair in target_pairs}
            reason = ReasonCode.PRODUCT_AMBIGUOUS if len(product_ids) > 1 else ReasonCode.VARIANT_AMBIGUOUS
            status = (
                ResolutionStatus.PRODUCT_AMBIGUOUS
                if len(product_ids) > 1
                else ResolutionStatus.VARIANT_AMBIGUOUS
            )
            reference = language.product_reference or language.variant_reference or language.normalized_text
            return ProductResolution(
                status,
                None,
                None,
                "MULTIPLE_VERIFIED_ALIASES",
                0,
                False,
                False,
                reason,
                _product_candidates(db, reference),
            )
        product, variant, _ = _unique_alias_target(db, direct_matches)
        if product:
            if language.category == Category.STOCK:
                variant, valid = _stock_variant(db, product, variant)
                if not valid:
                    return ProductResolution(
                        ResolutionStatus.VARIANT_AMBIGUOUS,
                        product,
                        None,
                        "VERIFIED_ALIAS",
                        90,
                        False,
                        False,
                        ReasonCode.VARIANT_AMBIGUOUS,
                    )
            return ProductResolution(
                ResolutionStatus.VERIFIED_ALIAS,
                product,
                variant,
                "VERIFIED_ALIAS",
                100,
                True,
                language.safe_for_auto,
            )

    if language.variant_reference:
        variant_aliases = [
            alias
            for alias in _exact_reference_aliases(db, language.variant_reference)
            if alias.variant_id is not None
        ]
        product, variant, unique = _unique_alias_target(db, variant_aliases)
        if unique and product and variant:
            return ProductResolution(
                ResolutionStatus.VERIFIED_ALIAS,
                product,
                variant,
                "VERIFIED_VARIANT_ALIAS",
                100,
                True,
                language.safe_for_auto,
            )
        return ProductResolution(
            ResolutionStatus.VARIANT_AMBIGUOUS,
            source,
            None,
            "UNVERIFIED_VARIANT_TERM",
            0,
            False,
            False,
            ReasonCode.VARIANT_AMBIGUOUS,
            _product_candidates(db, language.variant_reference),
        )

    if language.other_product_suspected or language.product_reference:
        aliases = _exact_reference_aliases(db, language.product_reference)
        product, variant, unique = _unique_alias_target(db, aliases)
        return ProductResolution(
            ResolutionStatus.OTHER_PRODUCT_SUSPECTED,
            product if unique else None,
            variant if unique else None,
            "AI_SUGGESTION",
            min(language.category_confidence, 85),
            False,
            False,
            ReasonCode.OTHER_PRODUCT_SUSPECTED,
            _product_candidates(db, language.product_reference or language.normalized_text),
        )

    catalog_mentions = _catalog_mentions(db, language.search_text, source.id)
    if catalog_mentions:
        return ProductResolution(
            ResolutionStatus.OTHER_PRODUCT_SUSPECTED,
            None,
            None,
            "CATALOG_TERM_SUGGESTION",
            max(candidate["score"] for candidate in catalog_mentions),
            False,
            False,
            ReasonCode.OTHER_PRODUCT_SUSPECTED,
            catalog_mentions,
        )

    target_variant = source_variant
    if language.category == Category.STOCK:
        target_variant, valid = _stock_variant(db, source, source_variant)
        if not valid:
            return ProductResolution(
                ResolutionStatus.VARIANT_AMBIGUOUS,
                source,
                None,
                "SOURCE_WITH_MULTIPLE_VARIANTS",
                0,
                False,
                False,
                ReasonCode.VARIANT_AMBIGUOUS,
            )
    return ProductResolution(
        ResolutionStatus.SOURCE_MATCHED,
        source,
        target_variant,
        "QUESTION_SOURCE",
        100,
        True,
        language.safe_for_auto,
    )


def apply_understanding(
    question: CustomerQuestion,
    language: LanguageAnalysis,
    resolution: ProductResolution,
) -> None:
    question.normalized_text = language.normalized_text
    question.category = language.category.value
    question.target_product_id = resolution.target_product.id if resolution.target_product else None
    question.target_variant_id = resolution.target_variant.id if resolution.target_variant else None
    question.resolution_status = resolution.status.value
    question.resolution_method = resolution.method
    question.resolution_confidence = resolution.confidence
    question.resolution_confirmed = resolution.confirmed
    question.analysis = {
        "category_source": language.category_source,
        "category_confidence": language.category_confidence,
        "product_reference": language.product_reference,
        "variant_reference": language.variant_reference,
        "other_product_suspected": language.other_product_suspected,
        "ambiguities": language.ambiguities,
        "candidates": resolution.candidates,
    }


def save_verified_alias(
    db: Session,
    alias_text: str,
    product: Product,
    variant: ProductVariant | None,
) -> ProductAlias:
    alias, normalized = verified_alias_key(alias_text)
    existing = db.scalar(
        select(ProductAlias).where(
            ProductAlias.normalized_alias == normalized,
            ProductAlias.product_id == product.id,
            ProductAlias.variant_id == (variant.id if variant else None),
        )
    )
    if existing:
        existing.alias = alias
        existing.active = True
        existing.verified_by_user = True
        existing.source = "USER"
        return existing
    value = ProductAlias(
        alias=alias,
        normalized_alias=normalized,
        product_id=product.id,
        variant_id=variant.id if variant else None,
        source="USER",
        verified_by_user=True,
        active=True,
    )
    db.add(value)
    return value


def ensure_catalog_aliases(db: Session, products: list[Product] | None = None) -> None:
    values = products if products is not None else list(db.scalars(select(Product)))
    existing: set[tuple[str, int, int | None]] = {
        (alias.normalized_alias, alias.product_id, alias.variant_id)
        for alias in db.scalars(select(ProductAlias))
    }
    for product in values:
        product.normalized_title = search_key(product.title)
        title_key = product.normalized_title
        target: tuple[str, int, int | None] = (title_key, product.id, None)
        if len(title_key) >= 3 and target not in existing:
            db.add(
                ProductAlias(
                    alias=product.title,
                    normalized_alias=title_key,
                    product_id=product.id,
                    source="CATALOG_TITLE",
                    verified_by_user=True,
                )
            )
            existing.add(target)
        for variant in product.variants:
            values_for_alias = [
                str(item.get("attributeValue") or "").strip()
                for item in (variant.attributes or [])
                if isinstance(item, dict)
            ]
            if variant.display_name:
                values_for_alias.append(variant.display_name)
            for raw_alias in values_for_alias:
                key = search_key(raw_alias)
                target = (key, product.id, variant.id)
                if len(key) < 3 or target in existing:
                    continue
                db.add(
                    ProductAlias(
                        alias=raw_alias,
                        normalized_alias=key,
                        product_id=product.id,
                        variant_id=variant.id,
                        source="CATALOG_VARIANT",
                        verified_by_user=True,
                    )
                )
                existing.add(target)
