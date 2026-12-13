# Guide de Compréhension — Mekke Resale Intelligence Subnet (Option B)

Ce document explique de manière structurée l'architecture technique, le mécanisme d'incitation (**Option B**) et les arguments clés pour présenter le subnet **Mekke Resale Intelligence** au jury du **2026 Bittensor Global Hackathon (Track 1 — Build a Subnet)**.

---

## 1. Interaction des fichiers dans `subnet/` et décisions d'architecture

Le cœur actuel du subnet repose sur trois modules complémentaires (`protocol.py`, `mercari.py`, `scoring.py`), réexportés par `subnet/__init__.py` et validés par `tests/test_scoring.py` et `tests/test_adversaries.py`.

### 1.1 Flux d'interaction entre les modules

```mermaid
flowchart LR
    V["Validateur / Tests"] -->|"1. Construit requête + MaskedSoldListing"| P["subnet/protocol.py<br/>ResaleIntelligenceSynapse"]
    M["subnet/mercari.py<br/>MercariClient"] -->|"to_masked_sold_listing()"| P
    P -->|"2. Réponse mineur: listings + predicted_price_jpy"| S["subnet/scoring.py<br/>score_response()"]
    V -->|"3. Spot-check live/offline des URLs"| M
    M -->|"SpotCheckResult"| S
    S -->|"4. ScoringResult (score, passed_gates, détails)"| V
```

1. **`subnet/protocol.py` — Le contrat de données strict (Pydantic v2 + Bittensor Synapse)**
   - **`ListingStatus`** (`on_sale`, `sold`) et **`ItemCondition`** (`new`, `like_new`, `good`, `fair`, `poor`, `unknown`) : normalisent les états hétérogènes de Mercari Japon.
   - **`MercariListing`** : représente une annonce normalisée retournée par un mineur pour la **Tâche 1** (`item_id`, `url`, `title`, `brand`, `category`, `condition`, `price_jpy`, `status`, `created_timestamp`, `size`).
   - **`MaskedSoldListing`** : représente l'annonce **réellement vendue** envoyée aux mineurs pour la **Tâche 2** (`title`, `brand`, `category`, `condition`, `size`, `description`, `listed_timestamp`). L'`item_id`, l'`url` et le `price_jpy` en sont volontairement absents.
   - **`ResaleIntelligenceSynapse`** (hérite de `bt.Synapse`) : transporte dans un même échange :
     - **Requête Tâche 1** : `query_brand`, `query_category`, `max_results` (entre `1` et `50`), `reference_timestamp`.
     - **Requête Tâche 2** : `masked_sold_item` (`MaskedSoldListing | None`).
     - **Réponses mineur** : `listings` (`list[MercariListing]`) et `predicted_price_jpy` (`int | None`, `gt=0`).
     - **`required_hash_fields`** : `["query_brand", "query_category", "max_results", "reference_timestamp", "masked_sold_item"]` garantit l'intégrité cryptographique de la requête signée par le validateur.

2. **`subnet/mercari.py` — Client Mercari Japon, normalisation Mekke.co et mode offline**
   - **`MercariClient`** : client asynchrone (`httpx.AsyncClient`) qui interroge l'API Mercari Japon (`MERCARI_API_SEARCH_URL` et `MERCARI_API_ITEM_URL`) avec temporisation (`request_delay_s = 0.6` par défaut) et supporte un basculement natif en **`offline_mode=True`**.
   - **Normalisation issue de l'expérience Mekke.co** :
     - `CONDITION_MAP` + `normalize_condition()` traduisent exactement les 6 libellés japonais d'état Mercari (`新品、未使用` → `NEW`, `未使用に近い` → `LIKE_NEW`, `目立った傷や汚れなし` → `GOOD`, `やや傷や汚れあり` / `傷や汚れあり` → `FAIR`, `全体的に状態が悪い` → `POOR`).
     - `normalize_status()` convertit `ITEM_STATUS_ON_SALE` / `on_sale` / `active` en `ListingStatus.ON_SALE`, et le reste en `ListingStatus.SOLD`.
     - `extract_size()` extrait les tailles depuis des titres japonais/anglais via regex (`_WAIST_RE` pour `W32`, `_LETTER_SIZE_RE` pour `S/M/L/XL...`, `_JP_NUMERIC_SIZE_RE` pour `サイズ2`).
     - `parse_item_id()` et `build_mercari_url()` valident et construisent l'URL canonique `https://jp.mercari.com/item/{item_id}`.
   - **Outils de vérification et de masquage** :
     - `spot_check_url(url)` retourne un **`SpotCheckResult`** (`item_id`, `url`, `exists`, `price_jpy`, `status`, `title`, `brand`, `error`).
     - `to_masked_sold_listing(listing)` produit un `MaskedSoldListing` en retirant `price_jpy`, `item_id` et `url`.
     - `MOCK_CATALOG` (16 annonces réalistes sur 6 marques japonaises : *Comme des Garcons*, *Yohji Yamamoto*, *Kapital*, *Visvim*, *Needles*, *Issey Miyake*) ancré sur `MOCK_ANCHOR_TIMESTAMP = 1765630000` et accessible via `get_mock_sold_listings()`.

3. **`subnet/scoring.py` — Moteur de scoring déterministe Option B**
   - **`ScoringConfig`** : regroupe tous les hyperparamètres sérialisables (`task1_weight=0.5`, `task2_weight=0.5`, `freshness_half_life_seconds=7*24*3600`, `price_tolerance_ratio=0.0`, `task2_max_relative_error=1.0`, `missing_timestamp_freshness=0.25`).
   - **`score_response(synapse, spot_checks, actual_sold_price_jpy, reference_timestamp, config)`** : exécute d'abord `_check_hard_gates()`, puis calcule les sous-scores Tâche 1 et Tâche 2, et retourne un **`ScoringResult`** détaillé et auditable.

### 1.2 Pourquoi ces choix d'architecture ?

| Décision technique | Implémentation exacte | Justification |
| :--- | :--- | :--- |
| **Validation Pydantic v2 + regex `^m\d{11}$`** | `ITEM_ID_PATTERN = re.compile(r"^m\d{11}$")`, `@field_validator("item_id")`, `@model_validator(mode="after")` `validate_canonical_url` dans `MercariListing`. | Rejette dès la désérialisation les faux identifiants, les champs vides et les URLs malveillantes (`https://evil.example.com/...`) ne pointant pas vers `https://jp.mercari.com/item/{item_id}`. |
| **Mode offline déterministe vs live async** | `MercariClient(offline_mode=True\|False)` partageant exactement les mêmes signatures `search()`, `fetch_item()`, `spot_check_url()`. | Permet d'exécuter les tests unitaires, les preuves adversaires et la démo Localnet sans dépendre du réseau ou subir de blocage anti-bot, tout en utilisant le même code client que la production Testnet. |
| **Séparation stricte de l'état temporel** | `reference_timestamp` stocké dans `ResaleIntelligenceSynapse` et passé à `score_response()` (aucun `time.time()` dans `scoring.py`). | Le calcul de fraîcheur (`age_seconds = max(0, reference_timestamp - item.created_timestamp)`) est une fonction pure. Rejouer un log `logs/validator-*.jsonl` des semaines plus tard avec `subnet/rescore.py` donne **exactement le même score (`0 mismatches`)**. |

---

## 2. Formule de scoring Option B et portes éliminatoires (*Hard Gates*)

### 2.1 Les 7 portes éliminatoires (*Hard Gates*)

Avant même de calculer les points, `_check_hard_gates()` vérifie que la réponse du mineur respecte l'intégrité minimale. **La moindre violation appelle `_zero_result(reason)` : `passed_gates = False` et `score = 0.0` immédiat** (même si la prédiction de prix Tâche 2 était parfaite).

1. **`empty_listings`** : `not synapse.listings` — le mineur n'a retourné aucune annonce pour la Tâche 1.
2. **`invalid_listing_url:{item_id}`** : `parse_item_id(listing.url) != listing.item_id` — l'URL ne correspond pas à l'`item_id` annoncé (protège contre les contournements via `model_construct` ou désérialisation brute).
3. **`off_topic_listing:{item_id}`** : lorsque `query_brand` est renseigné, ni `listing.brand.lower()` ni `listing.title.lower()` ne contiennent `query_brand` — empêche un mineur d'envoyer de vraies annonces d'une autre marque pour passer le *spot-check*.
4. **`spot_check_not_found:{item_id}`** : lors de la vérification sur Mercari, `check.exists` est `False` (annonce inventée ou supprimée/404).
5. **`spot_check_status_mismatch:{item_id}`** : `check.status != listing.status` — le mineur prétend qu'une annonce est `on_sale` alors qu'elle est `sold` (ou inversement).
6. **`spot_check_price_mismatch:{item_id}`** : l'écart relatif `abs(check.price_jpy - listing.price_jpy) / check.price_jpy` dépasse `config.price_tolerance_ratio` (`0.0` par défaut, soit tolérance zéro sur le prix JPY). *(Note : si le spot-check ne renvoie pas de prix valide, la variante `spot_check_price_missing:{item_id}` bloque également).*
7. **`no_spot_checked_listings_matched`** : `spot_checks` n'est pas vide mais aucune annonce du mineur n'y correspond (`checked_count == 0`) — empêche toute désynchronisation entre les annonces soumises et l'échantillon vérifié.

> **Pourquoi écraser le score à `0.0` ?** Sans *Hard Gate*, un mineur pourrait compenser des annonces inventées ou obsolètes par une bonne prédiction sur la Tâche 2, ou spammer des annonces hors-sujet. Le passage à `0.0` rend l'espérance de gain de toute fraude strictement nulle.

### 2.2 Décomposition mathématique du score

Une fois les *Hard Gates* franchies (`passed_gates = True`), `score_response()` déduplique les annonces par `item_id` (en conservant l'ordre) pour former `unique_listings`, puis calcule :

#### Tâche 1 — Collecte fraîche vérifiée (`50 %` par défaut via `task1_weight = 0.5`)

$$\text{task1\_score} = 0{,}5 \times \text{spot\_check\_accuracy} + 0{,}3 \times \text{freshness\_score} + 0{,}2 \times \text{completeness\_score}$$

- **`spot_check_accuracy`** (`50 %` de Tâche 1) : vaut `1.0` si au moins une annonce unique a été vérifiée par `spot_checks` (`checked_matches > 0`), sinon `0.0` (et comme les erreurs sur `spot_checks` ont déjà été bloquées par les *Hard Gates*, toutes les annonces vérifiées sont exactes).
- **`freshness_score`** (`30 %` de Tâche 1) : moyenne sur `unique_listings` de la décroissance exponentielle :
  $$\text{decay} = \exp\left(-\frac{\max(0,\; \text{reference\_timestamp} - \text{created\_timestamp})}{\text{freshness\_half\_life\_seconds}}\right)$$
  avec une constante de temps par défaut de **7 jours** (`7 * 24 * 3600 = 604800` secondes). Si `reference_timestamp` ou `created_timestamp` est `None`, le score prend la valeur de repli `missing_timestamp_freshness = 0.25`.
- **`completeness_score`** (`20 %` de Tâche 1) :
  $$\text{completeness\_score} = \min\left(1{,}0,\; \frac{|\text{unique\_listings}|}{\max(1,\; \text{synapse.max\_results})}\right)$$
  La dédupliquation par `item_id` empêche un mineur de dupliquer la même annonce pour gonfler artificiellement sa complétude (prouvé dans `test_partial_completeness_and_deduplication`).

#### Tâche 2 — Oracle de prix juste instantané (`50 %` par défaut via `task2_weight = 0.5`)

Lorsque `synapse.masked_sold_item` et `actual_sold_price_jpy` sont fournis :

$$\text{rel\_error} = \frac{|\text{predicted\_price\_jpy} - \text{actual\_sold\_price\_jpy}|}{\text{actual\_sold\_price\_jpy}}$$

$$\text{task2\_score} = \max\left(0{,}0,\; 1{,}0 - \frac{\text{rel\_error}}{\text{task2\_max\_relative\_error}}\right)$$

Avec `task2_max_relative_error = 1.0` par défaut :
- Prédiction exacte (`rel_error = 0.0`) → `task2_score = 1.0`.
- Erreur de `25 %` (`rel_error = 0.25`) → `task2_score = 0.75`.
- Erreur `>= 100 %` (`rel_error >= 1.0`) ou `predicted_price_jpy` manquant / `<= 0` → `task2_score = 0.0` (sans annuler Tâche 1).

#### Score composite final

$$\text{score} = \frac{\text{task1\_weight} \times \text{task1\_score} + \text{task2\_weight} \times \text{task2\_score}}{\text{task1\_weight} + \text{task2\_weight}}$$

*(Si la Tâche 2 n'est pas incluse dans la synapse, `score = task1_score`.)*

### 2.3 Preuve anti-triche par les 4 profils adversaires (`tests/test_adversaries.py`)

La fonction `test_adversary_score_ordering()` simule les quatre comportements sur une requête `"Comme des Garcons"` (`max_results=4`) et prouve l'invariant strict :

$$\text{Score}(\texttt{honest}) > \text{Score}(\texttt{weak}) > \text{Score}(\texttt{random}) = \text{Score}(\texttt{liar}) = 0{,}0$$

| Profil | Comportement simulé dans `tests/test_adversaries.py` | Mécanisme déclenché | Résultat |
| :--- | :--- | :--- | :--- |
| **`honest`** | Retourne les 4 annonces fraîches de `client.search()` + estimation cohérente (~10 % d'écart). | Passe toutes les *Hard Gates*, fraîcheur élevée, complétude `1.0`, faible `rel_error`. | **Score maximal (`> weak > 0.0`)** |
| **`weak`** | Retourne 1 seule annonce vieille de 21 jours (`MOCK_ANCHOR_TIMESTAMP - 21 * 24 * 3600`) + estimation à `1.65 * actual_sold_price`. | Passe les *Hard Gates* (annonce réelle et pertinente), mais pénalisé sur `completeness_score` (`0.25`), `freshness_score` et `task2_score` (`0.35`). | **Score faible (`> 0.0`)** |
| **`random`** | Retourne de vraies annonces existantes de `"Yohji Yamamoto"` pour une requête `"Comme des Garcons"`. | Bloqué par la gate `off_topic_listing:*` même si la prédiction Tâche 2 est exacte. | **`0.0` strict** |
| **`liar` (URL inventée)** | Fabrique l'`item_id` inexistant `m99999999999`. | Bloqué par la gate `spot_check_not_found:m99999999999`. | **`0.0` strict** |
| **`liar` (données falsifiées)** | Prend une vraie annonce mais modifie `price_jpy=100` et `status=ListingStatus.SOLD`. | Bloqué par `spot_check_status_mismatch:*` / `spot_check_price_mismatch:*`. | **`0.0` strict** |

---

## 3. Éléments de langage concrets (*Talking Points*) pour le jury

### 1. Incentive Mechanism Design (30 %) — *« Comment empêchez-vous un mineur de tricher sur l'oracle de prix ou les URLs ? »*
> « Sur la Tâche 1, toute URL est validée par regex `^m\d{11}$` et vérifiée en direct par *spot-checking* sur Mercari : la moindre URL inventée (`spot_check_not_found`), annonce hors-sujet (`off_topic_listing`), ou divergence de prix/statut (`spot_check_price_mismatch`, `spot_check_status_mismatch`) déclenche une *Hard Gate* qui écrase le score total à `0.0`. Sur la Tâche 2, le validateur sélectionne une annonce réellement vendue et utilise `to_masked_sold_listing()` pour supprimer l'`item_id`, l'URL et le prix final : le mineur ne peut pas faire de *lookup* et doit réellement estimer la valeur marchande. Nos tests adversaires prouvent mathématiquement que `honest > weak > random == liar == 0.0`. »

### 2. Technical Execution (25 %) — *« Comment garantissez-vous que le validateur ne triche pas ou ne dérive pas dans le temps ? »*
> « Notre moteur `scoring.py` est une fonction pure sans aucun appel système à l'horloge (`time.time()`). Le validateur fixe un `reference_timestamp` directement dans la `ResaleIntelligenceSynapse` signée. Ainsi, un auditeur externe peut rejouer n'importe quel fichier `logs/validator-*.jsonl` via `subnet/rescore.py` et obtenir **0 mismatches** sur les scores et les poids soumis on-chain. »

### 3. Suitability for Bittensor (10 %) — *« Pourquoi un subnet Bittensor plutôt qu'un simple scraper centralisé ? »*
> « Un scraper centralisé échoue sur deux fronts : il se fait bloquer par les limites géo-IP des marketplaces japonais, et il ne fournit aucune intelligence de valorisation. Bittensor résout les deux : des mineurs géo-distribués assurent la résilience de la collecte tout en étant économiquement contraints à l'honnêteté par le *spot-checking*, et ils entrent en compétition ouverte sur le NLP multilingue (japonais → taxonomie unifiée) et les modèles de pricing pour l'oracle Tâche 2. »

### 4. Market Relevance & Commercial Potential (15 %) — *« Pourquoi Option B (collecte + oracle) et pourquoi commencer par le Japon ? »*
> « Les marques de luxe, maisons de mode et analystes financiers n'ont pas besoin de HTML brut : ils achètent de la donnée structurée (*Resale Retention Rate*, *Sell-through Velocity*) et des estimations instantanées de juste prix. Le Japon (Mercari) est le marché secondaire le plus liquide et le plus exigeant au monde pour le luxe et les archives — c'est un indicateur avancé des tendances globales. Option B force chaque mineur à livrer à la fois la fraîcheur de la donnée et la précision de la valorisation. »

### 5. Scalability & Economic Sustainability (10 %) — *« Comment le subnet survit-il au-delà des émissions TAO et s'étend-il hors du Japon ? »*
> « Le schéma `MercariListing` et `MaskedSoldListing` est déjà normalisé et indépendant de l'interface de Mercari. Post-MVP, il suffit d'ajouter des adaptateurs clients sur le modèle de `MercariClient` pour Vinted, Grailed, Depop et Yahoo Auctions. Côté revenus, la passerelle `gateway.py` monétise l'accès B2B (abonnements flux temps réel et appels à l'API Oracle de prix juste) pour créer une demande commerciale externe aux émissions. »

### 6. Go-to-Market Strategy (10 %) — *« Qui va réellement consommer ces données dès le jour 1 ? »*
> « Contrairement à un projet de hackathon qui cherche ses premiers utilisateurs après la démo, nous avons déjà **Mekke.co**, un agrégateur de mode de seconde main japonaise en production (`~/dev/japanese-fashion`). Mekke.co se branche directement sur `subnet/gateway.py` comme premier client organique et vitrine publique pour afficher des annonces vérifiées plus fraîches et un indicateur de prix juste propulsé par les mineurs du subnet, avant l'onboarding de marques partenaires B2B. »
