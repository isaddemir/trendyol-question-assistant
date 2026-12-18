# Trendyol Product Q&A Assistant

[Türkçe](README.tr.md)

The application read product questions, matched them to a product and variant, and prepared a proposed answer for the store operator. The Android client put the question, evidence and review state in one place.

~~~mermaid
flowchart LR
    A["Product question"] --> B["Question intent and variant resolution"]
    B --> C["Catalog data or approved knowledge"]
    C --> D["Draft or review reason"]
    D --> E["Operator review on Android"]
~~~

## How staff used it

1. Open a pending question in the Android app.
2. Review the product match, the stock evidence or approved information, and the proposed reply.
3. Edit or approve the answer after checking the question. The original backend tracked the result of submission to Trendyol.

Stock questions required a product, a variant and a verified stock result. Missing or conflicting evidence led to a review reason. The original backend also handled synchronization and notifications.

## Code to read

| Source | Responsibility |
| --- | --- |
| [Question understanding](app/question_understanding.py) | Classifies the question and resolves product references against the catalog. |
| [Answer engine](app/answer_engine.py) | Checks relevant evidence and generates a draft or a review reason. |
| [Restock plans](app/restock_plans.py) | Finds an approved plan and formats the relevant availability information. |
| [Question status](app/question_status.py) | Reconciles the local question with the marketplace result. |

## Known limitation

The original client could show a success message after a previous send attempt had failed. The submission and review states need to be presented separately to the operator.


