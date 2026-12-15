# PROPOSAL — Mekke Resale Intelligence Subnet

> **2026 Bittensor Global Hackathon — Track 1 : Build a Subnet**  
> **Positionnement :** *« Le premier subnet qui prévoit ce qui va se vendre sur le marché de la seconde main (sous 72 h) et à quel prix. »*  
> **Périmètre MVP :** Mercari Japon | **Testnet NetUID :** **`722`** (bloc `8661469`) | **Checkpoint 2 :** 14 – 22 décembre 2026 | **Soumission finale :** 11 – 12 janvier 2027

---

## Résumé Exécutif

**Mekke Resale Intelligence** est un subnet Bittensor qui transforme l'historique et le flux d'annonces de la mode de seconde main en une **commodité prédictive vérifiable** : anticiper la **probabilité de vente sous 72 heures** et le **prix réel de transaction (*clearing price*)** avant que la vente n'ait lieu.

Plutôt que de rémunérer les mineurs pour exécuter un simple script de scraping, le subnet repose sur un principe économique strict : **nous ne payons pas les mineurs pour collecter la donnée.** Tous les mineurs reçoivent à l'instant $T_0$ la **même cohorte d'annonces figée et signée cryptographiquement par le validateur**, soumettent leurs prédictions scellées par **Commit-Reveal SHA-256**, et ne sont rémunérés **que s'ils battent objectivement une référence publique empirique (`PublicBaseline`)** à la résolution du marché ($T_0 + 72\text{ h}$).

Tout mineur qui se contente de recopier la baseline publique, de copier un concurrent ou d'altérer sa révélation reçoit strictement **`0.0`**. Chaque ronde est journalisée au format `schema_version: "forecast_v2"` et rejouable à **`0 mismatches`** par n'importe quel tiers via `subnet/rescore.py`.

**Mekke.co**, agrégateur de mode de seconde main japonaise déjà en production, constitue le premier consommateur organique du subnet via `subnet/gateway.py`, exposant directement les signaux **« Prix juste (¥) »** et **« Part vite (% vente sous 72 h) »** face à la baseline publique.

---

### Réponse point par point aux critères du Jury (100 %)

| Critère du Jury | Pondération | Preuve concrète & Implémentation dans le dépôt |
| :--- | :---: | :--- |
| **1. Incentive Mechanism Design** | **30 %** | **Commit-Reveal SHA-256** sur cohortes $T_0$ identiques + **Beat-the-Baseline** (*Brier Skill* 65 % + *Price MAPE Skill* 35 %). *Hard Gates* à **`0.0`** pour absence de commit/reveal, hash invalide, vecteur incomplet, copie (`duplicate_commitment_copy`) ou skill $\le 0$ (`below_or_equal_public_baseline`). Rejeu déterministe à **`0 mismatches`** (`subnet/rescore.py`). |
| **2. Technical Execution** | **25 %** | Python 3.12 / Poetry, Bittensor SDK **v11** (`>=11.3.11`, `bittensor.http_auth`, `bt.ServeAxon`, `bt.metagraph.fetch`, `bt.SetWeights`), subnet enregistré sur Bittensor Testnet (**`NetUID 722`** au bloc `8661469`), SQLite durable (`CohortStore`), connecteur **Neon Postgres strictement READ-ONLY**, signature de cohorte par hotkey validateur, API FastAPI (`gateway.py` + `dashboard.py`). |
| **3. Market Relevance & Commercial Potential** | **15 %** | Indicateurs actionnables avant vente : **probabilité de vente sous 72 h** (*« Part vite »*) et **prix de clearing attendu** (*« Prix juste »*). Valeur directe pour les acheteurs (**Mekke.co**), marques de mode/luxe (*Resale Retention Rate*, vitesse d'écoulement) et analystes financiers. |
| **4. Suitability for Bittensor** | **10 %** | La prédiction multimodale et multilingue (japonais : état, coupes, éditions limitées, élasticité prix/vitesse) ne possède pas de solution unique : Bittensor met en concurrence ouverte des modèles hétérogènes (tabulaires, LLM, vision) contre une référence publique transparente. |
| **5. Scalability & Economic Sustainability** | **10 %** | Le schéma `ForecastItem` / `ItemOutcome` est agnostique à la plateforme (Mercari → Yahoo! Auctions, Vinted, Grailed, Depop ; puis montres, automobile, immobilier via `INDUSTRY_EXPANSION.md`). Modèle économique hybride combinant émissions TAO (**18 % owner / 41 % validators / 41 % miners**) et revenus API B2B externes. |
| **6. Go-to-Market Strategy** | **10 %** | **Mekke.co** consomme déjà les prédictions via `POST /resale/estimate`, `POST /resale/predict` et `GET /baseline/stats` ; extension ensuite vers 3–5 marques/analystes *Design Partners* via abonnements API et facturation à l'usage. |

---

## 1. Incentive Mechanism Design (30 %) : Boucle en 6 étapes

Le cœur du subnet élimine l'arbitrage trivial du MVP V1 (où une annonce déjà vendue pouvait être retrouvée par ses métadonnées) et sépare strictement **la donnée de référence** de **l'intelligence prédictive**.

### 1.1 Boucle d'exécution en 6 étapes

1. **Tirage aléatoire et signature du snapshot ($T_0$) :** Le validateur sélectionne une cohorte d'annonces fraîches identiques pour tous les mineurs, calcule `snapshot_hash = compute_snapshot_hash(items)` (SHA-256 du JSON canonique trié par `item_id`), et signe l'instantané avec sa hotkey Bittensor (`sign_challenge_snapshot`).
2. **Engagement scellé (*Commit*, `POST /commit`) :** Chaque mineur calcule localement, pour chaque article de la cohorte, sa probabilité de vente sous 72 h $p_{i,k} \in [0, 1]$ et son prix de clearing $\hat{p}_{i,k} > 0$, puis renvoie uniquement un hash salé :
   $$\text{commit}_{i} = \text{SHA-256}\Big(\texttt{cohort\_id} \;\|\; \texttt{miner\_hotkey} \;\|\; \texttt{salt}_i \;\|\; \text{JSON}_{\text{canonique}}(\text{prédictions}_i)\Big)$$
   où `sale_prob_72h` est normalisé à 6 décimales. En phase de commit, aucun concurrent ne peut lire les prédictions d'un autre mineur.
3. **Résolution par le marché ($T_0 + 72\text{ h}$) :** Passé l'horizon de 72 h (en mode prospectif réel `prospective_live`) ou à partir d'historiques résolus déjà vieillis d'au moins 72 h (en mode `backtest` sur historique Neon `neon_production` ou simulation hors-ligne `synthetic_simulation`), le validateur collecte l'issue réelle `ItemOutcome` (`sold_within_horizon`, `clearing_price_jpy`). Les articles en erreur de résolution (`resolution_error=True`) sont neutralisés sans pénaliser les mineurs honnêtes.
4. **Révélation et vérification d'intégrité (*Reveal*, `POST /reveal`) :** Les mineurs révèlent `(salt_i, forecasts_i)`. Le validateur vérifie que l'empreinte recalculée correspond exactement au `commitment_hash` enregistré en phase 1.
5. **Notation contre la `PublicBaseline` (`score_forecast_submissions`) :** Chaque mineur est comparé à la référence empirique publique (`subnet/baseline.py`), calibrée par lissage de Laplace ($m = 5{,}0$) avec repli hiérarchique (`marque::catégorie` → `marque::*` → `*::catégorie` → `*::*`, taux global par défaut $0{,}28$ et prix médian global $24\,000\;\text{JPY}$).
6. **Publication et consommation produit :** Le validateur met à jour une moyenne mobile exponentielle (**EMA**, $\alpha = 0{,}3$) **indexée par `miner_hotkey`**, publie les poids normalisés on-chain (`bt.SetWeights`), journalise le round (`schema_version: "forecast_v2"`) pour audit à `0 mismatches`, et alimente **Mekke.co** via `subnet/gateway.py`.

### 1.2 Formules de Scoring (*Brier Skill* + *Price MAPE Skill*)

Sur les $N$ articles résolus de façon concluante (`not resolution_error`) :

- **Score de Brier (probabilité de vente sous 72 h) :**
  $$\text{Brier}_{\text{miner}} = \frac{1}{N}\sum_{k=1}^{N} (p_k - y_k)^2, \qquad \text{BrierSkill} = \frac{\text{Brier}_{\text{base}} - \text{Brier}_{\text{miner}}}{\max(\text{Brier}_{\text{base}}, 10^{-6})}$$
  où $y_k \in \{0, 1\}$ indique si l'article $k$ s'est vendu sous 72 h.

- **Erreur relative sur le prix de clearing (sur les $N_{\text{sold}}$ articles vendus) :**
  $$\text{MAPE}_{\text{miner}} = \frac{1}{N_{\text{sold}}}\sum_{k \in \text{sold}} \min\!\left(1{,}0,\; \frac{|\hat{p}_k - p^*_k|}{p^*_k}\right), \qquad \text{PriceSkill} = \frac{\text{MAPE}_{\text{base}} - \text{MAPE}_{\text{miner}}}{\max(\text{MAPE}_{\text{base}},\; 0{,}05)}$$

  Le plancher $0{,}05$ (`price_mape_denominator_floor`) évite qu'une baseline quasi parfaite sur les prix (par ex. $\text{MAPE}_{\text{base}} \approx 0$ sur l'historique Neon, où les articles vendus se concluent presque toujours au prix affiché) ne fasse exploser le `PriceSkill` (division par $10^{-6}$).

- **Skill combiné et seuil *Beat-the-Baseline* :**
  $$\text{CombinedSkill} = 0{,}65 \cdot \text{BrierSkill} + 0{,}35 \cdot \text{PriceSkill}$$
  *(ou $\text{BrierSkill}$ seul si $N_{\text{sold}} = 0$).*
  - **Double porte *Beat-the-Baseline* :** il faut à la fois $\text{CombinedSkill} > 10^{-9}$ **et** $\text{BrierSkill} > 10^{-9}$ (`require_positive_brier_skill = True`) : un mineur ne peut pas compenser une probabilité de vente moins bonne que la baseline par un simple gain sur le prix. Si l'une des deux conditions échoue : **`score = 0.0`**, `beat_baseline = False` (`below_or_equal_public_baseline`).
  - Sinon : **`score = min(1.0, round(CombinedSkill × 2.0, 6))`**, `beat_baseline = True`.

### 1.3 Portes éliminatoires (*Hard Gates*) & Profils adversaires

| Porte / Profil (`--mode`) | Comportement vérifié par `score_forecast_submissions` | Raison de sanction | Score |
| :--- | :--- | :--- | :---: |
| **`honest`** | Calibre un prix juste par marque/catégorie/état et modélise l'élasticité du ratio de sous-cotation (*mispricing*) sur la vitesse de vente sous 72 h et le prix de clearing. | Passe toutes les portes et bat `PublicBaseline` | **`> 0` (Top rank)** |
| **`baseline`** | Renvoie exactement la prédiction de `PublicBaseline` sans valeur ajoutée prédictive. | `below_or_equal_public_baseline` ($\text{CombinedSkill} \le 0$) | **`0.0` strict** |
| **`copycat`** | Soumet le même `commitment_hash` ou le même vecteur canonique qu'un autre mineur (seul le `committed_at` strictement antérieur survit ; égalité ou absence d'horodatage élimine tous les duplicats). | `duplicate_commitment_copy` | **`0.0` strict** |
| **`liar`** | Modifie ses prédictions lors du `/reveal` ou soumet un hash/reveal incomplet ou incohérent. | `invalid_commitment_hash` / `missing_reveal` | **`0.0` strict** |
| **Omission / Retard** | Aucun engagement enregistré ou cohorte incomplète. | `missing_commit` / `incomplete_forecasts` | **`0.0` strict** |

### 1.4 Auditabilité déterministe (`0 mismatches`)

Le script `subnet/rescore.py` relit chaque ligne `schema_version: "forecast_v2"` de `logs/validator-*.jsonl`, recalcule `compute_snapshot_hash`, vérifie chaque `compute_commitment_hash`, rejoue `score_forecast_submissions`, vérifie l'EMA par `miner_hotkey` et les poids normalisés, et échoue si un seul champ diverge (`mismatches > 0`).

---

## 2. Technical Execution (25 %)

### 2.1 Architecture du dépôt

```text
bittensor-hackathon/
├── PROPOSAL.md                  # Spécification V2 alignée sur les 6 critères du jury
├── README.md                    # Documentation technique, runbooks & transparence
├── INDUSTRY_EXPANSION.md        # Modèle de valeur B2B & extension multi-secteurs
├── pyproject.toml               # Python >=3.10,<3.13, bittensor >=11.3.11, psycopg, fastapi
├── subnet/
│   ├── protocol.py              # ForecastItem, ForecastChallenge, Commit/Reveal, hashing SHA-256
│   ├── baseline.py              # PublicBaseline (lissage Laplace m=5.0, repli hiérarchique)
│   ├── cohort_store.py          # CohortStore SQLite, signature Bittensor, sync Neon READ-ONLY
│   ├── scoring.py               # score_forecast_submissions (Brier + MAPE skill, Hard Gates)
│   ├── rescore.py               # Audit déterministe V1 & forecast_v2 (0 mismatches)
│   ├── mercari.py               # Client Mercari Japon (normalisation + résolution)
│   ├── miner.py                 # Serveur FastAPI mineur (/commit, /reveal, /predict, /query)
│   ├── validator.py             # Orchestrateur Commit-Reveal, EMA par hotkey, SetWeights
│   ├── gateway.py               # Passerelle B2B & Mekke.co (/resale/estimate, /predict, /baseline/stats, /audit/*)
│   └── dashboard.py             # Console éditoriale Mekke.co (prédiction 72h, audit V2, data_origin)
├── scripts/
│   ├── sync_cohorts.py          # Synchronisation READ-ONLY depuis Neon & calibration baseline
│   ├── demo.sh                  # Démonstration 4 mineurs (honest, baseline, copycat, liar)
│   ├── testnet_setup.sh         # Wallets, création subnet & enregistrement Testnet
│   └── testnet_run.sh           # Boucle validateur on-chain (--discover-metagraph --sign-requests)
└── tests/                       # Suites unitaires, adversaires, cohort/baseline & runtime ASGI
```

### 2.2 Sécurité des données & Distinction `data_origin`

- **Synchronisation Neon strictement en lecture seule :** `CohortStore.sync_from_neon` exécute immédiatement `conn.read_only = True` et `SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;` avant toute lecture sur `listing_lifecycle` et `listing_snapshots` (filtrés à `first_seen_at <= now() - interval '72 hours'` pour éviter tout biais de censure à droite). Aucun identifiant, URL ou secret n'est journalisé ni retourné.
- **Traçabilité explicite de la provenance (`data_origin`) :** Chaque ronde, réponse API et vue du tableau de bord distingue explicitement :
  - `prospective_live` : cohorte ouverte en direct à $T_0$ et résolue sur le marché après 72 h ;
  - `neon_production` : cohorte historique résolue issue de Mekke.co (`backtest` reproductible) ;
  - `synthetic_simulation` : jeu de démonstration déterministe hors-ligne lorsque aucune base SQLite n'est peuplée — **jamais présenté comme une performance marché réelle**.

### 2.3 Résultats empiriques observés (backtest Neon, 2026-12-14)

> Backtest **hors-échantillon sur historique réel** de production Mekke.co — ce n'est **pas** une ronde prospective live : les résultats sont étiquetés `data_origin = "neon_production"`.

| Mesure | Valeur observée |
| :--- | :--- |
| Annonces résolues âgées de $\ge 72\text{ h}$ (sync Neon READ-ONLY) | **84 189** (du `2026-08-04` au `2026-12-11`), **12** marques |
| Vendues sous 72 h | **48 876** soit **58,06 %** |
| Découpage chronologique 80 / 20 | **67 351** lignes d'apprentissage / **16 838** lignes de *holdout* futur jamais vues |
| `PublicBaseline` (ajustée uniquement sur l'apprentissage) | **68** buckets (`marque::catégorie`, `marque::*`, `*::catégorie`) |
| Cohorte de démonstration (`./scripts/demo.sh`) | **200** annonces tirées aléatoirement dans le *holdout* |
| `./scripts/demo.sh` (3 tirages consécutifs + `--round-seed 42`) | `honest` = **0,120969 / 0,117279 / 0,121934** (et **0,175653** avec `--round-seed 42`, `beat_baseline=True`, poids **1,0**) ; `baseline` = `copycat` = `liar` = **0,0** ; **`0 mismatches`** |
| Stabilité hors-échantillon (300 cohortes aléatoires de 200 annonces) | `honest` bat la baseline sur **300 / 300 (100,00 %)** des cohortes (score minimal **0,049038**, zéro graine fixe requise en mode Neon) |
| Exécution on-chain Bittensor Testnet (**`NetUID 722`**) | Subnet activé (`8662540-0006`) ; mineur `UID 1` servi (`ServeAxon` `8662559-0007`) ; ronde V2 200 annonces signée `http_auth` → `honest` = **0,151894** (poids **1,0**) ; `SetWeights` (`TimelockedWeightsCommitted`) **`8662562-0008`** au bloc `0x84bdaf5c8a32daa73369e0513426cb131c440001efaa58f1b1b342127519bc39` ; rejeu `subnet.rescore` = **`0 mismatches`** |
| Suite de tests (`poetry run pytest -v`) | **69 passed** |

*Honnêteté :* l'avantage du mineur `honest` sur la baseline est modeste mais reproductible (signaux de dérive par marque et d'état calibrés sur l'apprentissage) ; le passage de 48 à **200** annonces par cohorte de démonstration élimine la variance d'échantillonnage sur de petits tirages (`300 / 300` victoires hors-échantillon).

---

## 3. Transparence & Périmètre (Pré-existant vs Hackathon)

Conformément à notre engagement d'honnêteté technique vis-à-vis du jury :

| Composant | Origine | Détail vérifiable |
| :--- | :--- | :--- |
| **Mekke.co & base Neon (`listing_lifecycle`, `listing_snapshots`)** | **Pré-existant** *(avant le hackathon)* | Agrégateur web de mode seconde main japonaise et base PostgreSQL historique d'annonces suivies dans le temps. |
| **Normalisation de marques / catégories Mercari** | **Adapté de Mekke.co** | Règles d'alias EN/JP et de classification de catégories portées dans `subnet/mercari.py` et `subnet/scoring.py`. |
| **Protocole V2 & Commit-Reveal (`subnet/protocol.py`)** | **Construit pendant le hackathon** | Modèles `ForecastChallenge`, `ForecastCommitRequest/Response`, `ForecastRevealRequest/Response`, `compute_snapshot_hash`, `compute_commitment_hash`. |
| **Référence empirique (`subnet/baseline.py`)** | **Construit pendant le hackathon** | `PublicBaseline` à lissage de Laplace et repli hiérarchique, calibration via `scripts/sync_cohorts.py`. |
| **Stockage durable & signature (`subnet/cohort_store.py`)** | **Construit pendant le hackathon** | `CohortStore` SQLite, signature/vérification par hotkey Bittensor v11, connecteur READ-ONLY Neon sans fuite de secrets. |
| **Moteur de scoring & audit (`subnet/scoring.py`, `rescore.py`)** | **Construit pendant le hackathon** | `score_forecast_submissions` (Brier Skill + Price MAPE Skill + anti-copie + gates) et rejeu `forecast_v2` à `0 mismatches`. |
| **Runtime Bittensor v11, Passerelle & Console (`miner.py`, `validator.py`, `gateway.py`, `dashboard.py`)** | **Construit pendant le hackathon** | Authentification `http_auth`, découverte metagraph, `SetWeights`, modes adversaires, API B2B V2 et interface d'audit. |

---

## 4. Market Relevance, Bittensor Fit & Economics (35 %)

### 4.1 Pourquoi prévoir la liquidité à 72 h ?
- **Acheteurs (Mekke.co) :** Savoir immédiatement si une pièce est affichée à son **« Prix juste (¥) »** et si elle **« Part vite (% vente sous 72 h) »** par rapport à la baseline historique de la marque.
- **Maisons de luxe & Marques :** Détecter la vitesse d'écoulement (*Sell-through Velocity*) et la décote attendue sur le marché secondaire avant qu'elles n'affectent les ventes primaires.
- **Analystes & Plateformes de revente :** Transformer un flux d'annonces brutes en probabilités calibrées et en estimations de valeur récupérable.

### 4.2 Pertinence Bittensor (sans promesse de contournement anti-bot)
Le subnet **ne revendique aucune « résilience anti-bot par rotation d'IP »** et **ne rémunère pas le scraping**. Bittensor apporte exactement ce dont la prédiction de marché a besoin : une **compétition ouverte de modèles hétérogènes** (NLP japonais, modèles tabulaires sur élasticité prix/état, vision par ordinateur sur photos d'annonces) évalués objectivement sur des cohortes figées contre une baseline publique transparente.

### 4.3 Tokenomics réalistes & Revenus B2B
- **Répartition standard des émissions Bittensor :** **18 %** propriétaire du subnet / **41 %** validateurs / **41 %** mineurs (sous réserve des paramètres protocole actifs sur le réseau). Ces émissions amorcent la compétition prédictive sans constituer une promesse de rentabilité autonome.
- **Revenus hors émissions via `gateway.py` :** Abonnements SaaS B2B (tableaux de liquidité & alertes marque) et facturation à l'usage sur `POST /resale/predict` et `GET /baseline/stats` pour acteurs du retail, assureurs et analystes (voir `INDUSTRY_EXPANSION.md` pour l'extension vers l'horlogerie, l'automobile et l'immobilier).

---

## 5. Limites Assumées & Risques Mitigés

| Risque / Limite | Mitigation implémentée ou assumée |
| :--- | :--- |
| **Centralisation du flux de cohortes** | Si les instantanés $T_0$ proviennent d'un validateur ou d'un flux centralisé, chaque `ForecastChallenge` embarque un `snapshot_hash` et une signature cryptographique `validator_signature` vérifiable (`verify_challenge_signature`). Ce point de centralisation des snapshots est explicitement assumé. |
| **Manipulation de marché (auto-achat)** | Un mineur pourrait acheter un article bon marché pour valider sa prédiction de vente sous 72 h. Le tirage aléatoire sur des **cohortes larges** rend le coût d'auto-achat supérieur au gain marginal d'émissions, et des cohortes multi-marques diluées limitent l'influence d'un item isolé. |
| **Conditions d'utilisation (ToS) Mercari** | Les conditions d'utilisation de Mercari US interdisent le scraping automatisé ; la portée juridique complète des conditions de Mercari Japon et l'obtention d'accords directs avec **Mercari / revendeurs partenaires** font l'objet d'une démarche en cours. Sans accord API direct, les démonstrations hors-ligne ou backtests historiques restent explicitement étiquetés (`neon_production` ou `synthetic_simulation`). |
| **Horizon 72 h en démonstration** | Une ronde prospective réelle demande 72 heures avant résolution : `validator.py` supporte à la fois le mode prospectif (`prospective_live` avec résolution différée dans `CohortStore`) et le mode `--backtest-cohort` sur historiques déjà vieillis de $\ge 72\text{ h}$ pour l'audit immédiat. |

---

## 6. Go-to-Market Strategy (10 %)

1. **Jour 1 — Intégration Mekke.co (`gateway.py`) :** Exposition directe des indicateurs **« Prix juste (¥) »**, **« Part vite (% vente sous 72 h) »** et comparaison à `PublicBaseline` via `/resale/estimate`, `/resale/predict` et `/baseline/stats`.
2. **Mois 2–3 — Design Partners B2B :** Validation auprès de 3 à 5 marques de mode / revendeurs japonais et européens sur la précision *out-of-sample* (Brier Skill et MAPE Skill journalisés).
3. **Mois 4+ — API Multi-Marchés :** Extension du même contrat `ForecastChallenge` / `ItemOutcome` à Yahoo! Auctions, Vinted, Grailed et Depop, puis aux verticaux à forte valeur unitaire détaillés dans [INDUSTRY_EXPANSION.md](INDUSTRY_EXPANSION.md).
