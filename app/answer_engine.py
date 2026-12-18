from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .ai_provider import AiProvider, AiProviderError
from .config import get_settings
from .models import (
    AnswerOrigin,
    AutoMode,
    AutoReplyPolicy,
    Category,
    CustomerQuestion,
    FutureProductPlan,
    KnowledgeEntry,
    KnowledgeKind,
    ProcessingEvent,
    Product,
    ProductVariant,
    QuestionState,
    ReasonCode,
    ResolutionStatus,
    RestockPlan,
    Scope,
    SentAnswer,
    StockSnapshot,
    utcnow,
)
from .question_understanding import (
    analyze_language,
    apply_understanding,
    resolve_product_reference,
    verified_product_alias_targets,
)
from .future_product_plans import future_restock_answer, match_future_plan
from .question_status import extract_question_status, reconcile_question_status
from .restock_plans import active_plan_for_product, restock_answer
from .trendyol import (
    LiveStock,
    TrendyolClient,
    TrendyolError,
    TrendyolQuestionClosedError,
    TrendyolTransientError,
)


@dataclass
class Evaluation:
    category: Category
    answerable: bool
    draft: str | None
    reason_code: ReasonCode | None
    entry_ids: list[int]
    stock: LiveStock | None = None
    target_product_id: int | None = None
    target_variant_id: int | None = None
    auto_safe: bool = False
    restock_plan_id: int | None = None
    future_product_plan_id: int | None = None
    future_product_name: str | None = None


MAX_KNOWLEDGE_CONTEXT = 12


def classify(text: str) -> Category:
    return analyze_language(text).category


def _active_entries(db: Session, category: Category, product_id: int | None) -> list[KnowledgeEntry]:
    now = datetime.now(timezone.utc)
    query = (
        select(KnowledgeEntry)
        .where(
            KnowledgeEntry.active.is_(True),
            KnowledgeEntry.verified_by_user.is_(True),
            KnowledgeEntry.category == category.value,
            or_(KnowledgeEntry.valid_from.is_(None), KnowledgeEntry.valid_from <= now),
            or_(KnowledgeEntry.valid_until.is_(None), KnowledgeEntry.valid_until >= now),
            or_(
                KnowledgeEntry.scope == Scope.GLOBAL.value,
                (KnowledgeEntry.scope == Scope.PRODUCT.value) & (KnowledgeEntry.product_id == product_id),
            ),
        )
        .order_by(
            (KnowledgeEntry.scope == Scope.PRODUCT.value).desc(),
            KnowledgeEntry.priority.desc(),
            KnowledgeEntry.updated_at.desc(),
        )
    )
    entries = list(db.scalars(query))
    product_entries = [e for e in entries if e.scope == Scope.PRODUCT.value]
    return product_entries or entries


def validate_output(text: str) -> str | None:
    cleaned = " ".join(text.split()).strip()
    if not 10 <= len(cleaned) <= 2000:
        return None
    lowered = cleaned.casefold()
    blocked = ("api key", "api secret", "authorization:", "sistem mesajı", "kesinlikle teslim")
    configured_blocked = get_settings().banned_answer_terms
    if any(value in lowered for value in (*blocked, *configured_blocked)):
        return None
    if re.search(r"\b\d+\s*(adet|tane)\b", lowered):
        return None
    return cleaned


def validate_manual_output(text: str) -> str | None:
    """Apply only structural/security checks to an explicitly user-authored answer.

    Manual answers are authoritative operator input. They must not be rejected for
    missing knowledge, stock evidence, exact quantities, or other automated factual
    rules. Credential-leak markers and explicitly configured prohibited terms still
    fail closed because those are security/compliance boundaries, not factual checks.
    """
    cleaned = " ".join(text.split()).strip()
    if not 10 <= len(cleaned) <= 2000:
        return None
    lowered = cleaned.casefold()
    security_blocked = ("api key", "api secret", "authorization:")
    if any(value in lowered for value in (*security_blocked, *get_settings().banned_answer_terms)):
        return None
    return cleaned


def _deterministic_answer(category: Category, entries: list[KnowledgeEntry]) -> str | None:
    for entry in entries:
        if entry.answer_text:
            return entry.answer_text.strip()
    for entry in entries:
        if entry.fact_text:
            return f"Merhaba, {entry.fact_text.strip().rstrip('.')}. İlginiz için teşekkür ederiz."
    return None


def _sources_conflict(entries: list[KnowledgeEntry]) -> bool:
    facts = [entry.fact_text.casefold() for entry in entries if entry.fact_text]
    negative = any(any(word in fact for word in ("değildir", "bulunmaz", "yoktur", "dahil değildir")) for fact in facts)
    positive = any(any(word in fact for word in ("orijinaldir", "bulunur", "vardır", "dahildir")) for fact in facts)
    return negative and positive


def _context_entries(
    entries: list[KnowledgeEntry],
    question_text: str,
) -> list[KnowledgeEntry]:
    """Keep Gemini context bounded while preferring matching approved examples."""
    if len(entries) <= MAX_KNOWLEDGE_CONTEXT:
        return entries
    question_tokens = set(re.findall(r"[\wçğıöşü]+", question_text.casefold()))

    def overlap(entry: KnowledgeEntry) -> int:
        candidate = " ".join(
            value for value in (entry.question_example, entry.title) if value
        ).casefold()
        return len(question_tokens & set(re.findall(r"[\wçğıöşü]+", candidate)))

    # Python's sort is stable, so equal relevance keeps the existing product
    # scope, priority and recency order from the database query.
    return sorted(entries, key=overlap, reverse=True)[:MAX_KNOWLEDGE_CONTEXT]


async def evaluate(
    db: Session,
    question: CustomerQuestion,
    trendyol: TrendyolClient | None,
    ai: AiProvider | None,
    *,
    require_product_match: bool = True,
) -> Evaluation:
    user_confirmed_catalog_target = bool(
        question.resolution_confirmed
        and question.target_product_id
        and question.resolution_status == ResolutionStatus.USER_CONFIRMED.value
    )
    ai_analysis = None
    if ai:
        try:
            ai_analysis = await ai.analyze_question(question.text)
        except AiProviderError:
            # Yüksek kesinlikli yerel kurallar AI kesintisinde de çalışır; belirsiz metinler cevaplanmaz.
            ai_analysis = None
    language = analyze_language(question.text, ai_analysis)
    resolution = resolve_product_reference(db, question, language)
    apply_understanding(question, language, resolution)
    category = language.category
    if category == Category.SECURITY:
        return Evaluation(category, False, None, ReasonCode.NO_INFORMATION, [])

    if (
        category == Category.RESTOCK
        and not user_confirmed_catalog_target
    ):
        future_match = match_future_plan(db, question.text)
        catalog_targets = verified_product_alias_targets(db, question.text)
        if future_match.ambiguous or (future_match.plan is not None and catalog_targets):
            question.target_product_id = None
            question.target_variant_id = None
            question.resolution_status = ResolutionStatus.PRODUCT_AMBIGUOUS.value
            question.resolution_method = "MULTIPLE_VERIFIED_PRODUCT_TERMS"
            question.resolution_confidence = 0
            question.resolution_confirmed = False
            analysis = dict(question.analysis or {})
            analysis["future_plan_candidate_ids"] = list(future_match.matched_plan_ids)
            question.analysis = analysis
            return Evaluation(category, False, None, ReasonCode.PRODUCT_AMBIGUOUS, [])
        if future_match.plan is not None:
            plan = future_match.plan
            answer = validate_output(future_restock_answer(plan))
            question.target_product_id = None
            question.target_variant_id = None
            question.resolution_status = ResolutionStatus.FUTURE_PLAN_MATCHED.value
            question.resolution_method = "VERIFIED_FUTURE_PRODUCT_ALIAS"
            question.resolution_confidence = 100
            question.resolution_confirmed = True
            analysis = dict(question.analysis or {})
            analysis["future_product_plan_id"] = plan.id
            analysis["future_product_name"] = plan.display_name
            question.analysis = analysis
            if answer is None:
                return Evaluation(
                    category,
                    False,
                    None,
                    ReasonCode.AI_OUTPUT_REJECTED,
                    [],
                    future_product_plan_id=plan.id,
                    future_product_name=plan.display_name,
                )
            return Evaluation(
                category,
                True,
                answer,
                None,
                [],
                auto_safe=False,
                future_product_plan_id=plan.id,
                future_product_name=plan.display_name,
            )
    # Canlı Trendyol soruları güvenlik gereği mutlaka bir ürünle eşleşmelidir.
    # Eğitim testi ise GLOBAL kayıtları ürün senkronizasyonundan önce de sınayabilir.
    if not question.product_id and (require_product_match or category == Category.STOCK):
        return Evaluation(category, False, None, ReasonCode.PRODUCT_NOT_MATCHED, [])

    global_training_test = not require_product_match and question.product_id is None and category != Category.STOCK
    if resolution.reason_code and not global_training_test:
        return Evaluation(
            category,
            False,
            None,
            resolution.reason_code,
            [],
            target_product_id=resolution.target_product.id if resolution.target_product else None,
            target_variant_id=resolution.target_variant.id if resolution.target_variant else None,
        )

    target_product = None if global_training_test else resolution.target_product
    target_variant = None if global_training_test else resolution.target_variant
    if not target_product and require_product_match:
        return Evaluation(category, False, None, ReasonCode.TARGET_NOT_CONFIRMED, [])

    if category == Category.STOCK:
        # A live stock answer must always be tied to a confirmed catalog
        # product and variant. Keep this fail-closed even if an upstream
        # resolver returns an inconsistent partial result.
        if not trendyol or not target_product or not target_variant:
            return Evaluation(category, False, None, ReasonCode.STOCK_UNVERIFIED, [])
        try:
            stock = await trendyol.get_live_stock(target_variant.barcode)
        except TrendyolError:
            return Evaluation(category, False, None, ReasonCode.STOCK_UNVERIFIED, [])
        target_variant.quantity = stock.quantity
        target_variant.stock_checked_at = utcnow()
        db.add(
            StockSnapshot(
                variant_id=target_variant.id,
                quantity=stock.quantity,
                available=stock.available,
            )
        )
        target_name = target_product.title
        qualifier = ""
        if question.product_id != target_product.id:
            qualifier = f"bahsettiğiniz {target_name[:180]} ürünü "
        else:
            qualifier = "ürünümüz "
        answer = (
            f"Merhaba, {qualifier}şu anda stokta mevcuttur. İlginiz için teşekkür ederiz."
            if stock.available
            else f"Merhaba, {qualifier}şu anda stokta bulunmamaktadır. İlginiz için teşekkür ederiz."
        )
        return Evaluation(
            category,
            True,
            answer,
            None,
            [],
            stock,
            target_product.id,
            target_variant.id,
            resolution.safe_for_auto and language.safe_for_auto,
        )

    target_product_id = target_product.id if target_product else question.product_id
    if category == Category.RESTOCK and target_product_id is not None:
        restock_plan = active_plan_for_product(db, target_product_id)
        if restock_plan is not None:
            answer = restock_answer(
                restock_plan,
                other_product=bool(
                    question.product_id and question.product_id != target_product_id
                ),
            )
            validated = validate_output(answer)
            if not validated:
                return Evaluation(
                    category,
                    False,
                    None,
                    ReasonCode.AI_OUTPUT_REJECTED,
                    [],
                    target_product_id=target_product_id,
                    target_variant_id=target_variant.id if target_variant else None,
                    restock_plan_id=restock_plan.id,
                )
            return Evaluation(
                category,
                True,
                validated,
                None,
                [],
                target_product_id=target_product_id,
                target_variant_id=target_variant.id if target_variant else None,
                auto_safe=resolution.safe_for_auto and language.safe_for_auto,
                restock_plan_id=restock_plan.id,
            )
    matching_entries = _active_entries(db, category, target_product_id)
    if _sources_conflict(matching_entries):
        return Evaluation(
            category,
            False,
            None,
            ReasonCode.SOURCE_CONFLICT,
            [e.id for e in matching_entries],
        )
    if not matching_entries:
        product = target_product or db.get(Product, target_product_id)
        product_description = (product.description or "").strip() if product else ""
        if category in (Category.PACKAGE_CONTENT, Category.PRODUCT_FEATURE) and product_description and ai:
            try:
                generated_draft = await ai.generate(
                    question.text,
                    category.value,
                    [f"Trendyol Product V2 ürün açıklaması: {product_description}"],
                    [],
                )
            except AiProviderError:
                return Evaluation(category, False, None, ReasonCode.AI_UNAVAILABLE, [])
            validated = validate_output(generated_draft)
            if validated:
                return Evaluation(category, True, validated, None, [])
            return Evaluation(category, False, None, ReasonCode.AI_OUTPUT_REJECTED, [])
        return Evaluation(category, False, None, ReasonCode.NO_INFORMATION, [])

    entries = _context_entries(matching_entries, question.text)
    deterministic = _deterministic_answer(category, entries)
    facts = [entry.fact_text for entry in entries if entry.fact_text]
    examples = [entry.answer_text for entry in entries if entry.kind == KnowledgeKind.EXAMPLE.value and entry.answer_text]
    draft: str | None = deterministic
    if ai and facts:
        try:
            draft = await ai.generate(question.text, category.value, facts, examples)
        except AiProviderError:
            if not deterministic:
                return Evaluation(category, False, None, ReasonCode.AI_UNAVAILABLE, [e.id for e in entries])
    validated = validate_output(draft or "")
    if not validated:
        return Evaluation(category, False, None, ReasonCode.AI_OUTPUT_REJECTED, [e.id for e in entries])
    return Evaluation(
        category,
        True,
        validated,
        None,
        [e.id for e in entries],
        target_product_id=target_product_id,
        target_variant_id=target_variant.id if target_variant else None,
        auto_safe=resolution.safe_for_auto and language.safe_for_auto,
    )


def auto_allowed(
    policy: AutoReplyPolicy,
    question: CustomerQuestion,
    target_product: Product | None,
    automatic_sending_enabled: bool,
) -> bool:
    if not automatic_sending_enabled:
        return False
    if not target_product:
        return False
    if policy.mode == AutoMode.ON.value:
        return True
    if policy.mode != AutoMode.PILOT.value or not target_product.auto_reply_enabled:
        return False
    allowed = set(policy.allowed_categories or [])
    return question.category in allowed


def effective_auto_reply_enabled(mode: str, pilot_selected: bool) -> bool:
    if mode == AutoMode.ON.value:
        return True
    if mode == AutoMode.PILOT.value:
        return pilot_selected
    return False


class AutomaticSendBlockedError(TrendyolTransientError):
    """The final atomic mode/product gate closed before an automatic POST."""


def record_event(
    db: Session,
    question: CustomerQuestion | None,
    event_type: str,
    message: str,
    details: dict | None = None,
    *,
    dedupe_key: str | None = None,
) -> bool:
    event_details = dict(details or {})
    if dedupe_key is not None and question is not None:
        previous = db.scalar(
            select(ProcessingEvent)
            .where(
                ProcessingEvent.question_id == question.id,
                ProcessingEvent.event_type == event_type,
                ProcessingEvent.message == message,
            )
            .order_by(ProcessingEvent.id.desc())
            .limit(1)
        )
        if previous and (previous.details or {}).get("_dedupe_key") == dedupe_key:
            return False
        event_details["_dedupe_key"] = dedupe_key
    db.add(
        ProcessingEvent(
            question_id=question.id if question else None,
            event_type=event_type,
            message=message,
            details=event_details or None,
        )
    )
    return True


async def send_answer_once(
    db: Session,
    question: CustomerQuestion,
    text: str,
    mode: str,
    trendyol: TrendyolClient,
    *,
    allow_automatic: bool | None = None,
    target_product_id: int | None = None,
) -> SentAnswer:
    if mode == "AUTO":
        enabled = get_settings().auto_send_enabled if allow_automatic is None else allow_automatic
        if not enabled:
            raise TrendyolTransientError("Sunucu otomatik gönderim güvenlik kilidi kapalı")
    locked_question = db.scalar(
        select(CustomerQuestion).where(CustomerQuestion.id == question.id).with_for_update()
    )
    if not locked_question:
        raise TrendyolTransientError("Soru kaydı bulunamadı")
    question = locked_question
    existing = db.scalar(select(SentAnswer).where(SentAnswer.question_id == question.id))
    if existing:
        return existing
    if mode == "AUTO":
        # Hold the policy and Pilot-selection rows through the external POST. A
        # concurrent mode/selection change either completes before this gate and
        # is observed here, or waits until this send finishes.
        policy = db.scalar(
            select(AutoReplyPolicy)
            .where(AutoReplyPolicy.id == 1)
            .with_for_update()
        )
        effective_product_id = target_product_id or question.target_product_id
        target_product = (
            db.scalar(
                select(Product)
                .where(Product.id == effective_product_id)
                .with_for_update()
            )
            if effective_product_id is not None
            else None
        )
        if not policy or not auto_allowed(policy, question, target_product, enabled):
            raise AutomaticSendBlockedError(
                "Otomatik gönderim son politika kontrolünde durduruldu"
            )
    detail = await trendyol.get_question(question.external_id)
    status_value = extract_question_status(detail)
    if status_value != "WAITING_FOR_ANSWER":
        reconcile_question_status(db, question, detail)
        record_event(db, question, "SEND_BLOCKED", "Soru artık cevap beklemiyor")
        db.commit()
        raise TrendyolQuestionClosedError(
            "Soru Trendyol'da artık cevap beklemiyor; güncel durum eşitlendi"
        )
    sent = SentAnswer(
        question_id=question.id,
        text=text,
        mode=mode,
        trendyol_status="SENDING",
    )
    db.add(sent)
    question.answer_mode = mode
    record_event(db, question, "ANSWER_SENDING", "Cevap gönderimi için tekil kayıt oluşturuldu")
    # Keep row locks until the POST result is known. If the process dies during
    # the request, the next attempt first reads Trendyol's current question state.
    db.flush()
    try:
        result = await trendyol.answer_question(question.external_id, text)
    except TrendyolError:
        sent.trendyol_status = "UNCERTAIN_OR_REJECTED"
        question.state = QuestionState.ERROR.value
        question.reason_code = ReasonCode.TRENDYOL_REJECTED.value
        record_event(
            db,
            question,
            "ANSWER_RESULT_UNCERTAIN",
            "Gönderim sonucu kesinleşmedi; kör yeniden deneme engellendi",
        )
        db.commit()
        raise
    answer_id = result.get("answerId") or result.get("id")
    sent.answer_id = str(answer_id) if answer_id is not None else None
    sent.trendyol_status = str(result.get("status") or "SUBMITTED")
    question.state = QuestionState.ANSWERED.value
    question.trendyol_status = sent.trendyol_status
    question.answer_origin = (
        AnswerOrigin.APP_AUTO.value if mode == "AUTO" else AnswerOrigin.APP_MANUAL.value
    )
    question.trendyol_answer_id = sent.answer_id
    question.trendyol_answer_text = text
    question.answered_at = utcnow()
    question.status_synced_at = utcnow()
    question.reason_code = None
    record_event(db, question, "ANSWER_SENT", "Cevap Trendyol değerlendirmesine gönderildi")
    db.commit()
    return sent


def store_evidence(
    db: Session,
    question: CustomerQuestion,
    evaluation: Evaluation,
    ai: AiProvider | None,
) -> None:
    entries = (
        list(db.scalars(select(KnowledgeEntry).where(KnowledgeEntry.id.in_(evaluation.entry_ids))))
        if evaluation.entry_ids
        else []
    )
    restock_plan = (
        db.get(RestockPlan, evaluation.restock_plan_id)
        if evaluation.restock_plan_id is not None
        else None
    )
    future_plan = (
        db.get(FutureProductPlan, evaluation.future_product_plan_id)
        if evaluation.future_product_plan_id is not None
        else None
    )
    question.evidence = {
        "source_product": {
            "id": question.product.id,
            "content_id": question.product.content_id,
            "product_main_id": question.product.product_main_id,
            "title": question.product.title,
        }
        if question.product
        else {"id": question.product_id},
        "target_product": {
            "id": question.target_product.id,
            "content_id": question.target_product.content_id,
            "product_main_id": question.target_product.product_main_id,
            "title": question.target_product.title,
        }
        if question.target_product
        else {"id": evaluation.target_product_id},
        "target_variant_id": evaluation.target_variant_id,
        "resolution_status": question.resolution_status,
        "resolution_method": question.resolution_method,
        "resolution_confidence": question.resolution_confidence,
        "normalized_question": question.normalized_text,
        "knowledge_entry_ids": evaluation.entry_ids,
        "knowledge_snapshots": [
            {
                "id": entry.id,
                "title": entry.title,
                "category": entry.category,
                "scope": entry.scope,
                "fact_text": entry.fact_text,
                "answer_text": entry.answer_text,
                "updated_at": entry.updated_at.isoformat(),
            }
            for entry in entries
        ],
        "restock_plan": {
            "id": restock_plan.id,
            "product_id": restock_plan.product_id,
            "display_name": restock_plan.display_name,
            "duration_value": restock_plan.duration_value,
            "duration_unit": restock_plan.duration_unit,
            "starts_at": restock_plan.starts_at.isoformat(),
            "expires_at": restock_plan.expires_at.isoformat(),
            "updated_at": restock_plan.updated_at.isoformat(),
        }
        if restock_plan
        else None,
        "future_product_plan": {
            "id": future_plan.id,
            "display_name": future_plan.display_name,
            "duration_value": future_plan.duration_value,
            "duration_unit": future_plan.duration_unit,
            "starts_at": future_plan.starts_at.isoformat(),
            "expires_at": future_plan.expires_at.isoformat(),
            "updated_at": future_plan.updated_at.isoformat(),
        }
        if future_plan
        else None,
        "stock_checked_at": utcnow().isoformat() if evaluation.stock else None,
        "stock_available": evaluation.stock.available if evaluation.stock else None,
        "generator": get_settings().ai_model if ai else "DETERMINISTIC_TEMPLATE",
    }


async def process_question(
    db: Session,
    question: CustomerQuestion,
    trendyol: TrendyolClient,
    ai: AiProvider | None,
    *,
    allow_automatic: bool | None = None,
) -> Evaluation:
    evaluation = await evaluate(db, question, trendyol, ai)
    store_evidence(db, question, evaluation, ai)
    if not evaluation.answerable:
        question.state = QuestionState.UNANSWERABLE.value
        question.reason_code = evaluation.reason_code.value if evaluation.reason_code else None
        question.draft_text = None
        record_event(
            db,
            question,
            "UNANSWERABLE",
            "Doğrulanmış bilgi yetersiz",
            question.evidence,
            dedupe_key=f"reason:{question.reason_code or 'UNKNOWN'}",
        )
        db.commit()
        return evaluation

    question.draft_text = evaluation.draft
    policy = db.get(AutoReplyPolicy, 1) or AutoReplyPolicy(id=1)
    db.add(policy)
    automatic_sending_enabled = (
        get_settings().auto_send_enabled if allow_automatic is None else allow_automatic
    )
    target_product = db.get(Product, evaluation.target_product_id) if evaluation.target_product_id else None
    if (
        not evaluation.auto_safe
        or not auto_allowed(policy, question, target_product, automatic_sending_enabled)
    ):
        question.state = QuestionState.PENDING_APPROVAL.value
        if not automatic_sending_enabled or policy.mode not in (
            AutoMode.PILOT.value,
            AutoMode.ON.value,
        ):
            question.answer_mode = "SHADOW"
            question.reason_code = ReasonCode.SHADOW_MODE.value
            event_type = "SHADOW_EVALUATED"
            event_message = "Gölge modunda taslak üretildi; dış servise cevap gönderilmedi"
        else:
            if evaluation.future_product_plan_id is not None:
                question.answer_mode = "MANUAL_REQUIRED"
                question.reason_code = None
            else:
                question.reason_code = (
                    ReasonCode.PRODUCT_AUTO_OFF.value
                    if (
                        policy.mode == AutoMode.PILOT.value
                        and target_product
                        and not target_product.auto_reply_enabled
                    )
                    else (ReasonCode.LANGUAGE_AMBIGUOUS.value if not evaluation.auto_safe else None)
                )
            event_type = "DRAFT_READY"
            event_message = (
                "Katalog dışı gelecek ürün taslağı kullanıcı onayı bekliyor"
                if evaluation.future_product_plan_id is not None
                else "Taslak kullanıcı onayı bekliyor"
            )
        record_event(db, question, event_type, event_message, question.evidence)
        db.commit()
        return evaluation

    hourly_cutoff = utcnow() - timedelta(hours=1)
    recent_automatic_answers = db.scalar(
        select(func.count())
        .select_from(SentAnswer)
        .where(SentAnswer.mode == "AUTO", SentAnswer.sent_at >= hourly_cutoff)
    ) or 0
    if recent_automatic_answers >= get_settings().auto_reply_hourly_limit:
        question.state = QuestionState.PENDING_APPROVAL.value
        question.reason_code = ReasonCode.AUTO_RATE_LIMIT.value
        question.answer_mode = "SHADOW"
        record_event(
            db,
            question,
            "AUTO_RATE_LIMIT_REACHED",
            "Saatlik otomatik cevap güvenlik sınırına ulaşıldı; cevap gönderilmedi",
            {"count": recent_automatic_answers},
        )
        db.commit()
        return evaluation

    daily_cutoff = utcnow().replace(hour=0, minute=0, second=0, microsecond=0)
    daily_automatic_answers = db.scalar(
        select(func.count())
        .select_from(SentAnswer)
        .where(SentAnswer.mode == "AUTO", SentAnswer.sent_at >= daily_cutoff)
    ) or 0
    if daily_automatic_answers >= get_settings().auto_reply_daily_limit:
        question.state = QuestionState.PENDING_APPROVAL.value
        question.reason_code = ReasonCode.AUTO_RATE_LIMIT.value
        question.answer_mode = "SHADOW"
        record_event(
            db,
            question,
            "AUTO_DAILY_LIMIT_REACHED",
            "Günlük otomatik cevap güvenlik sınırına ulaşıldı; cevap gönderilmedi",
            {"count": daily_automatic_answers},
        )
        db.commit()
        return evaluation

    if evaluation.stock:
        second = await trendyol.get_live_stock(evaluation.stock.barcode)
        if second.available != evaluation.stock.available or second.quantity != evaluation.stock.quantity:
            question.state = QuestionState.UNANSWERABLE.value
            question.reason_code = ReasonCode.STOCK_UNVERIFIED.value
            question.draft_text = None
            record_event(db, question, "STOCK_CHANGED", "İki canlı stok kontrolü uyuşmadı")
            db.commit()
            return Evaluation(
                evaluation.category,
                False,
                None,
                ReasonCode.STOCK_UNVERIFIED,
                evaluation.entry_ids,
            )
    try:
        await send_answer_once(
            db,
            question,
            evaluation.draft or "",
            "AUTO",
            trendyol,
            allow_automatic=automatic_sending_enabled,
            target_product_id=evaluation.target_product_id,
        )
    except AutomaticSendBlockedError:
        current_policy = db.get(AutoReplyPolicy, 1)
        question.state = QuestionState.PENDING_APPROVAL.value
        question.answer_mode = "SHADOW"
        question.reason_code = (
            ReasonCode.PRODUCT_AUTO_OFF.value
            if current_policy and current_policy.mode == AutoMode.PILOT.value
            else ReasonCode.SHADOW_MODE.value
        )
        record_event(
            db,
            question,
            "AUTO_SEND_BLOCKED_FINAL_GATE",
            "Mod veya Pilot seçimi değişti; otomatik cevap son kontrolde durduruldu",
        )
        db.commit()
    return evaluation
