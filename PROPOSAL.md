# PROPOSAL — Mekke Resale Intelligence Subnet (V2.1)

> **2026 Bittensor Global Hackathon — Track 1 : Build a Subnet**  
> **Positionnement :** *« Le premier subnet qui prévoit ce qui va se vendre sur le marché de la seconde main (sous 72 h) et à quel prix. »*  
> **Périmètre MVP :** Mercari Japon | **Testnet NetUID :** **`722`** (bloc `8661469`) | **Checkpoint 2 :** 14 – 22 décembre 2026 | **Soumission finale :** 11 – 12 janvier 2027

---

## Résumé Exécutif

**Mekke Resale Intelligence** est un subnet Bittensor qui transforme l'historique et le flux d'annonces de la mode de seconde main en une **commodité prédictive vérifiable** : anticiper la **probabilité de vente sous 72 heures** (*« Part vite »*) et le **prix réel de transaction (*clearing price* / « Prix juste »)** avant que la vente n'ait lieu.

Plutôt que de rémunérer les mineurs pour exécuter un simple script de scraping, le subnet repose sur un principe économique strict : **nous ne payons pas les mineurs pour collecter la donnée.** Tous les mineurs reçoivent à l'instant $T_0$ la **même cohorte d'annonces figée et signée cryptographiquement par le validateur**, soumettent leurs prédictions scellées par **Commit-Reveal SHA-256**, et ne sont rémunérés **que s'ils battent objectivement une référence publique empirique (`PublicBaseline`)** à la résolution signée du marché ($T_0 + 72\text{ h}$).

Tout mineur qui se contente de recopier la baseline publique, de copier ou perturber légèrement un concurrent (`near_duplicate_copy` à distance $\text{L1} \le 0{,}005$), ou d'altérer sa révélation reçoit strictement **`0.0`**. Chaque ronde est journalisée au format `schema_version: "forecast_v2"` avec `outcome_snapshot_hash` signé et rejouable à **`0 mismatches`** par n'importe quel tiers via `subnet/rescore.py`.

**Mekke.co**, agrégateur de mode de seconde main japonaise déjà en production, constitue le premier consommateur organique du subnet via `subnet/gateway.py`, exposant directement les signaux **« Prix juste (¥) »** et **« Part vite (% vente sous 72 h) »**, la recherche sur les **84 189** annonces historiques Neon (`POST /resale/search`), et l'état réseau `NetUID 722` (`GET /network/status`).

---

### Réponse point par point aux critères du Jury (100 %)

| Critère du Jury | Pondération | Preuve concrète & Implémentation V2.1 dans le dépôt |
| :--- | :---: | :--- |
| **1. Incentive Mechanism Design** | **30 %** | **Commit-Reveal SHA-256** sur cohortes $T_0$ signées + **`ForecastScoringConfig.production_v2()`** (marge quadratique `skill_scale=6.25`, `score_exponent=2.0`, scoring sensible au `PricingMode`). *Hard Gates* à **`0.0`** : `missing_commit`, `missing_reveal`, `invalid_commitment_hash`, `incomplete_forecasts`, `duplicate_commitment_copy`, **Gate 2c `near_duplicate_copy`** ($\text{L1} \le 0{,}005$), et `below_or_equal_public_baseline`. Rejeu déterministe à **`0 mismatches`** (`subnet/rescore.py`) et accord inter-validateurs **`Spearman rho = 1.000000`**. |
| **2. Technical Execution** | **25 %** | Python 3.12 / Poetry, Bittensor SDK **v11** (`>=11.3.11`, `bittensor.http_auth`, `bt.ServeAxon`, `bt.metagraph.fetch`, `bt.SetWeights`), subnet actif sur Bittensor Testnet (**`NetUID 722`** au bloc `8661469`), SQLite durable (`CohortStore`), sync **Neon Postgres strictement READ-ONLY**, signatures d'instantanés et d'issues (`outcome_snapshot_hash`), échantillonnage $O(K)$ (`--sample-miners-k`), unités `systemd` (`deploy/*.service`), **82 tests passés** (`pytest -v`). |
| **3. Market Relevance & Commercial Potential** | **15 %** | Indicateurs actionnables avant vente : **probabilité de vente sous 72 h** (*« Part vite »*) et **prix juste / de clearing attendu** (*« Prix juste »*). API B2B complète (`POST /resale/predict`, `POST /resale/search` sur 84 189 lignes Neon jusqu'à `limit=500`, `GET /baseline/stats`, `GET /network/status`) pour acheteurs (**Mekke.co**), maisons de luxe et analystes. |
| **4. Suitability for Bittensor** | **10 %** | La prédiction multilingue (japonais/anglais : titres, sous-lignes, coupes, état, élasticité prix/vitesse) ne possède pas de solution unique : Bittensor met en concurrence ouverte des architectures hétérogènes (**`honest` NLP+Tabulaire** vs **`tabular`** sur `data/public_feature_priors.json` seul vs `PublicBaseline`), avec onboarding mineur externe en 30 s (`examples/quickstart_miner.py`). |
| **5. Scalability & Economic Sustainability** | **10 %** | Contrat `ForecastChallenge` / `ItemOutcome` agnostique à la plateforme via `PricingMode` (`fixed_price` Mercari vs `offer_negotiated` / `auction` Yahoo! Auctions, Vinted, Grailed, Depop), sous-échantillonnage déterministe `--sample-miners-k` en $O(K)$, et économie hybride (émissions eTAO + revenus API B2B dans [`INDUSTRY_EXPANSION.md`](INDUSTRY_EXPANSION.md)). |
| **6. Go-to-Market Strategy** | **10 %** | **Mekke.co** consomme déjà les prédictions via `gateway.py` et la console `dashboard.py` ; extension vers 3–5 marques/analystes *Design Partners* via abonnements API et facturation à l'usage. |

---

## 1. Incentive Mechanism Design (30 %) : Boucle V2.1 en 6 étapes

Le mécanisme V2.1 sépare strictement **la donnée de référence** de **l'intelligence prédictive** et empêche à la fois la copie brute, la copie bruitée et l'exploitation de métriques dégénérées sur plateformes à prix fixe.

### 1.1 Boucle d'exécution en 6 étapes

1. **Tirage aléatoire et signature du snapshot ($T_0$) :** Le validateur sélectionne une cohorte d'annonces fraîches identiques pour tous les mineurs interrogés (ou un sous-ensemble déterministe par `cohort_id` via `--sample-miners-k`), calcule `snapshot_hash = compute_snapshot_hash(items)`, et signe l'instantané avec sa hotkey Bittensor (`sign_challenge_snapshot`).
2. **Engagement scellé (*Commit*, `POST /commit`) :** Chaque mineur calcule localement, pour chaque article de la cohorte, sa probabilité de vente sous 72 h $p_{i,k} \in [0, 1]$ et son prix de clearing $\hat{p}_{i,k} > 0$, puis renvoie uniquement un hash salé :
   $$\text{commit}_{i} = \text{SHA-256}\Big(\texttt{cohort\_id} \;\|\; \texttt{miner\_hotkey} \;\|\; \texttt{salt}_i \;\|\; \text{JSON}_{\text{canonique}}(\text{prédictions}_i)\Big)$$
   où `sale_prob_72h` est normalisé à 6 décimales.
3. **Résolution signée par le marché ($T_0 + 72\text{ h}$) :** Passé l'horizon de 72 h (en mode prospectif réel `prospective_live`) ou à partir d'historiques résolus déjà vieillis d'au moins 72 h (`neon_production` ou `synthetic_simulation`), le validateur collecte l'issue réelle `ItemOutcome` (`sold_within_horizon`, `clearing_price_jpy`), calcule `outcome_snapshot_hash = compute_outcome_snapshot_hash(outcomes)` et signe le résultat avec sa hotkey (`sign_outcome_snapshot` / `verify_outcome_signature`). Les articles avec `resolution_error=True` sont neutralisés sans pénaliser les mineurs.
4. **Révélation et vérification d'intégrité (*Reveal*, `POST /reveal`) :** Les mineurs révèlent `(salt_i, forecasts_i)`. Toute divergence avec `commitment_hash` annule le score (`0.0`).
5. **Notation sensible au mode de prix (`PricingMode`) et marge quadratique (`production_v2()`):** Chaque mineur est comparé à `PublicBaseline` (lissage de Laplace $m = 5{,}0$, repli hiérarchique `marque::catégorie` → `marque::*` → `*::catégorie` → `*::*`) :
   - **Enchères & Offres négociées (`PricingMode.AUCTION`, `PricingMode.OFFER_NEGOTIATED`, ex. Yahoo! Auctions / Grailed / Vinted) :**
     $$\text{CombinedSkill} = 0{,}65 \cdot \text{BrierSkill} + 0{,}35 \cdot \text{PriceSkill}$$
     avec $\text{PriceSkill} = \frac{\text{MAPE}_{\text{base}} - \text{MAPE}_{\text{miner}}}{\max(\text{MAPE}_{\text{base}},\; 0{,}05)}$.
   - **Prix fixe (`PricingMode.FIXED_PRICE`, Mercari Japon) :** ~90,4 % des ventes Mercari sous 72 h se concluent au prix initial affiché `listed_price_jpy`, rendant le delta de clearing quasi dégénéré. Avec `fixed_price_brier_only = True` dans `ForecastScoringConfig.production_v2()`, les cohortes à prix fixe sont évaluées **à 100 % sur le `BrierSkill`** de vente sous 72 h (`CombinedSkill = BrierSkill`), tandis que la passerelle calcule le **« Prix juste (¥) »** par élasticité prix/probabilité.
   - **Double porte *Beat-the-Baseline* & Marge quadratique :** Il faut $\text{CombinedSkill} > 10^{-9}$ **et** $\text{BrierSkill} > 10^{-9}$, sinon `score = 0.0` (`below_or_equal_public_baseline`). Au-delà de la baseline, les scores sont amplifiés de manière convexe :
     $$\text{score} = \min\!\left(1{,}0,\; \text{round}\big((\text{CombinedSkill} \times 6{,}25)^{2{,}0},\; 6\big)\right)$$
     (`skill_scale = 6.25`, `score_exponent = 2.0`), récompensant nettement les modèles apportant un vrai signal NLP/tabulaire face aux modèles génériques.
6. **Publication, EMA & Accord inter-validateurs :** Le validateur met à jour l'EMA ($\alpha = 0{,}3$) **indexée par `miner_hotkey`**, publie les poids normalisés on-chain (`bt.SetWeights`), journalise la ronde (`schema_version: "forecast_v2"`) et deux validateurs indépendants sur la même cohorte convergent à **`Spearman rho = 1.000000`** ($\ge 0{,}99$).

### 1.2 Portes éliminatoires (*Hard Gates*) & Banc d'essai à 5 mineurs

| Porte / Profil (`--mode`) | Comportement vérifié par `score_forecast_submissions` | Raison de sanction | Score V2.1 |
| :--- | :--- | :--- | :---: |
| **`honest`** | Calibre un log-odds multilingue EN/JP sur les titres (`HonestTrainCalibrator` entraîné uniquement sur le split train 80 % Neon) + signaux tabulaires (état, tranche de prix, vélocité récente). | Passe toutes les portes et domine la baseline | **`0.36032`** *(1er rang, poids `0.722471`)* |
| **`tabular`** | Concurrent honnête utilisant uniquement les *priors* numériques publics anonymisés (`data/public_feature_priors.json`, sans NLP de titre ni accès DB privée). | Passe toutes les portes et bat la baseline | **`0.138413`** *(2e rang, poids `0.277529`)* |
| **`baseline`** | Renvoie exactement la prédiction de `PublicBaseline`. | `below_or_equal_public_baseline` | **`0.0` strict** |
| **`jitter_copycat`** | Sonde `/predict` de `honest` et injecte un léger bruit sur `sale_prob_72h` (Gate 2c : distance $\text{L1} \le 0{,}005$ contre un mineur antérieur). | `near_duplicate_copy` | **`0.0` strict** |
| **`copycat`** | Soumet le même `commitment_hash` ou vecteur canonique exact (seul le `committed_at` strictement antérieur survit). | `duplicate_commitment_copy` | **`0.0` strict** |
| **`liar`** | Modifie ses prédictions lors du `/reveal` ou soumet un hash incohérent. | `invalid_commitment_hash` / `missing_reveal` | **`0.0` strict** |
| **Omission / Retard** | Aucun engagement enregistré ou cohorte incomplète. | `missing_commit` / `incomplete_forecasts` | **`0.0` strict** |

### 1.3 Auditabilité déterministe (`0 mismatches`)

Le script `subnet/rescore.py` relit chaque ligne `schema_version: "forecast_v2"` de `logs/validator-*.jsonl`, recalcule `compute_snapshot_hash`, vérifie `compute_outcome_snapshot_hash` et chaque `compute_commitment_hash`, rejoue `score_forecast_submissions` (y compris `ForecastScoringConfig.production_v2()` et Gate 2c), vérifie l'EMA par `miner_hotkey` et les poids normalisés, et échoue si un seul champ diverge (`mismatches > 0`).

---

## 2. Technical Execution (25 %)

### 2.1 Architecture du dépôt

```text
bittensor-hackathon/
├── PROPOSAL.md                        # Spécification V2.1 alignée sur les 6 critères du jury
├── README.md                          # Documentation technique, table Jury & runbooks
├── INDUSTRY_EXPANSION.md              # Modèle de valeur B2B & extension multi-secteurs
├── pyproject.toml                     # Python >=3.10,<3.13, bittensor >=11.3.11, psycopg, fastapi
├── data/
│   └── public_feature_priors.json     # Priors numériques anonymisés (suivis dans git)
├── deploy/
│   ├── mekke-miner.service            # Unité systemd mineur NetUID 722
│   └── mekke-validator.service        # Unité systemd validateur NetUID 722
├── examples/
│   └── quickstart_miner.py            # Kit mineur externe 30 s (--self-test + serveur FastAPI)
├── subnet/
│   ├── protocol.py                    # ForecastItem, PricingMode, Commit/Reveal, SHA-256 helpers
│   ├── baseline.py                    # PublicBaseline (lissage Laplace m=5.0, repli hiérarchique)
│   ├── cohort_store.py                # CohortStore SQLite, signatures Bittensor, sync Neon READ-ONLY
│   ├── scoring.py                     # production_v2() (marge quadratique, Gate 2c, PricingMode)
│   ├── rescore.py                     # Audit déterministe V1 & forecast_v2 (0 mismatches)
│   ├── mercari.py                     # Client Mercari Japon (normalisation + résolution)
│   ├── miner.py                       # Serveur FastAPI mineur (5 modes + http_auth + ServeAxon)
│   ├── validator.py                   # Orchestrateur Commit-Reveal, --sample-miners-k, EMA & SetWeights
│   ├── gateway.py                     # Passerelle B2B & Mekke.co (/resale/*, /baseline/stats, /network/status)
│   └── dashboard.py                   # Console éditoriale Mekke.co (prédiction 72h, audit V2.1, NetUID 722)
├── scripts/
│   ├── sync_cohorts.py                # Synchronisation READ-ONLY depuis Neon & calibration baseline
│   ├── validator_agreement.py         # Vérification Spearman rho >= 0.99 entre 2 validateurs
│   ├── demo.sh                        # Démonstration 5 mineurs (honest, tabular, baseline, jitter_copycat, liar)
│   ├── testnet_setup.sh               # Wallets, création subnet & MULTI_NEURON=1 Testnet
│   └── testnet_run.sh                 # Boucle validateur on-chain (single ou START_MULTI_MINERS=1)
└── tests/                             # 82 tests unitaires, adversaires, cohort/baseline & runtime ASGI
```

### 2.2 Sécurité des données & Distinction `data_origin`

- **Synchronisation Neon strictement en lecture seule :** `CohortStore.sync_from_neon` exécute immédiatement `conn.read_only = True` et `SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY;` avant toute lecture sur `listing_lifecycle` et `listing_snapshots` (filtrés à `first_seen_at <= now() - interval '72 hours'`). Aucun identifiant, URL ou secret n'est journalisé ni retourné.
- **Traçabilité explicite de la provenance (`data_origin`) :** Chaque ronde, réponse API et vue du tableau de bord distingue explicitement :
  - `prospective_live` : cohorte ouverte en direct à $T_0$ et résolue sur le marché après 72 h avec `outcome_snapshot_hash` signé ;
  - `neon_production` : cohorte historique résolue issue de Mekke.co (`backtest` reproductible) ;
  - `synthetic_simulation` : jeu de démonstration déterministe hors-ligne lorsque aucune base SQLite n'est peuplée — **jamais présenté comme une performance marché réelle**.

### 2.3 Résultats empiriques vérifiés (V2.1 — 2026-12-15)

> Backtest **hors-échantillon sur historique réel** de production Mekke.co — étiqueté `data_origin = "neon_production"`.

| Mesure | Valeur vérifiée |
| :--- | :--- |
| Annonces résolues âgées de $\ge 72\text{ h}$ (sync Neon READ-ONLY) | **84 189** (du `2026-08-04` au `2026-12-11`), **12** marques, **48 876** vendues sous 72 h (**58,06 %**) |
| Découpage chronologique strict 80 / 20 | **67 351** lignes d'apprentissage / **16 838** lignes de *holdout* futur jamais vues ; `PublicBaseline` = **68** buckets |
| `./scripts/demo.sh` (5 mineurs, cohorte de **200** annonces holdout) | `honest` = **`0.36032`** (poids `0.722471`), `tabular` = **`0.138413`** (poids `0.277529`), `baseline` = `0.0` (`below_or_equal_public_baseline`), `jitter_copycat` = `0.0` (`near_duplicate_copy`), `liar` = `0.0` (`invalid_commitment_hash`) ; **`0 mismatches`** |
| Accord inter-validateurs (`scripts.validator_agreement`) | Cohorte `backtest-0-42` (`200` annonces) : `Validator A = Validator B = [0.527328, 0.199039, 0.0, 0.0, 0.0]` → **`Spearman rho = 1.000000`**, `rescore_mismatches = (0, 0)` |
| Kit externe 30 s (`examples/quickstart_miner.py --self-test`) | **`[self-test] OK`** |
| Suite complète (`poetry run pytest -v`) | **`82 passed`** (`test_scoring`: 41, `test_runtime`: 21, `test_cohort_baseline`: 12, `test_adversaries`: 8) |
| Exécution on-chain Bittensor Testnet (**`NetUID 722`**) | Subnet activé (`8662540-0006`) ; compétition **4 mineurs** en direct vérifiée (`SetWeights` **`8669288-0006`** au bloc `0x8f746fa5a0b28f037e3a4da9207eba5d3514cdddfe694fec011cd4be200d67be`, `ServeAxon` `8669276-0006` / `8669279-0006` / `8669282-0006` / `8669285-0006`, cohorte `backtest-0-1797375678039413919` : `UID 1` `honest = 0.166346` poids `0.765281` > `UID 2` `tabular = 0.05102` poids `0.234719` > `UID 3` `baseline = 0.0` = `UID 4` `liar = 0.0`, **`rescore` = `0 mismatches`** sur `logs/testnet/validator-20261215T230117Z.jsonl`), ainsi que les preuves antérieures `8669098-0006` et `8662562-0008` (`0 mismatches`). |

---

## 3. Transparence & Périmètre (Pré-existant vs Hackathon)

| Composant | Origine | Détail vérifiable |
| :--- | :--- | :--- |
| **Mekke.co & base Neon (`listing_lifecycle`, `listing_snapshots`)** | **Pré-existant** *(avant le hackathon)* | Agrégateur web de mode seconde main japonaise et base PostgreSQL historique d'annonces suivies dans le temps. |
| **Normalisation de marques / catégories Mercari** | **Adapté de Mekke.co** | Règles d'alias EN/JP et de classification de catégories portées dans `subnet/mercari.py` et `subnet/scoring.py`. |
| **Protocole V2/V2.1 & Commit-Reveal (`subnet/protocol.py`)** | **Construit pendant le hackathon** | `ForecastChallenge`, `PricingMode`, `compute_snapshot_hash`, `compute_commitment_hash`, `compute_outcome_snapshot_hash`. |
| **Référence empirique & Priors anonymisés (`subnet/baseline.py`, `data/public_feature_priors.json`)** | **Construit pendant le hackathon** | `PublicBaseline` à lissage de Laplace et *priors* numériques publics pour l'onboarding externe. |
| **Stockage durable & signatures (`subnet/cohort_store.py`)** | **Construit pendant le hackathon** | `CohortStore` SQLite, signature/vérification des cohortes et des issues par hotkey Bittensor v11, connecteur READ-ONLY Neon. |
| **Moteur de scoring V2.1 & audit (`subnet/scoring.py`, `rescore.py`, `validator_agreement.py`)** | **Construit pendant le hackathon** | `production_v2()`, marge quadratique, Gate 2c `near_duplicate_copy`, accord Spearman et rejeu à `0 mismatches`. |
| **Runtime Bittensor v11, Passerelle & Console (`miner.py`, `validator.py`, `gateway.py`, `dashboard.py`)** | **Construit pendant le hackathon** | Authentification `http_auth`, découverte metagraph, `--sample-miners-k`, `SetWeights`, 5 modes mineurs, `quickstart_miner.py`, unités `systemd`, API B2B (`POST /resale/search`, `GET /network/status`) et console d'audit. |

---

## 4. Market Relevance, Bittensor Fit & Economics (35 %)

### 4.1 Pourquoi prévoir la liquidité à 72 h ?
- **Acheteurs (Mekke.co) :** Savoir immédiatement si une pièce est affichée à son **« Prix juste (¥) »** et si elle **« Part vite (% vente sous 72 h) »** par rapport à la baseline historique, tout en explorant l'historique de **84 189** annonces (`POST /resale/search`).
- **Maisons de luxe & Marques :** Détecter la vitesse d'écoulement (*Sell-through Velocity*) et la décote attendue sur le marché secondaire avant qu'elles n'affectent les ventes primaires.
- **Analystes & Plateformes de revente :** Transformer un flux d'annonces brutes en probabilités calibrées et en estimations de valeur récupérable.

### 4.2 Pertinence Bittensor (sans promesse de contournement anti-bot)
Le subnet **ne revendique aucune « résilience anti-bot par rotation d'IP »** et **ne rémunère pas le scraping**. Bittensor apporte une **compétition ouverte de modèles hétérogènes** (NLP japonais, modèles tabulaires sur élasticité prix/état, vision par ordinateur) évalués objectivement sur des cohortes figées contre une baseline publique transparente, avec onboarding externe en 30 secondes via `examples/quickstart_miner.py`.

### 4.3 Économie eTAO réaliste & Revenus B2B
- **Émissions sous Dynamic TAO (eTAO / dTAO) :** Sur Bittensor eTAO, les émissions reçues par un subnet dépendent directement du staking root/alpha, de la liquidité du pool et du cours du TAO — il n'existe **aucune garantie de rendement fixe** sur les seules émissions.
- **Revenus hors émissions via `gateway.py` :** Abonnements SaaS B2B (tableaux de liquidité & alertes marque) et facturation à l'usage sur `POST /resale/predict`, `POST /resale/search` et `GET /baseline/stats` pour acteurs du retail, assureurs et analystes (extension sectorielle dans [`INDUSTRY_EXPANSION.md`](INDUSTRY_EXPANSION.md)).

---

## 5. Limites Assumées, Droits des Données & Risques Mitigés

| Risque / Limite | Mitigation implémentée ou assumée |
| :--- | :--- |
| **Centralisation du flux de cohortes** | Les instantanés $T_0$ et les issues $T_0 + 72\text{ h}$ portent respectivement `snapshot_hash` + `validator_signature` et `outcome_snapshot_hash` + `outcome_validator_signature`. Ce point de centralisation des snapshots est explicitement assumé. |
| **Manipulation de marché (auto-achat)** | Le tirage aléatoire sur des **cohortes larges (200 annonces)** multi-marques rend le coût d'auto-achat supérieur au gain marginal d'émissions. |
| **Droits des données & ToS Mercari** | Les conditions d'utilisation de Mercari US interdisent le scraping automatisé ; la portée juridique des conditions de Mercari Japon et la négociation d'accords directs de données avec **Mercari / revendeurs partenaires** sont en cours d'examen. Sans contrat API direct actif, toutes les démonstrations et backtests déclarent explicitement leur provenance `neon_production` ou `synthetic_simulation`. |
| **Neurones inactifs sur Testnet après > 5 000 blocs** | Sur Testnet `NetUID 722`, `discover_miners_from_metagraph` filtre par `neuron.active`, qui retombe à `False` après inactivité prolongée ; un redémarrage continu (via `deploy/mekke-validator.service`) ou une bascule explicite sur les axons enregistrés maintient l'activité on-chain. |
| **Horizon 72 h en démonstration** | `validator.py` supporte à la fois le mode prospectif (`prospective_live` avec résolution différée dans `CohortStore`) et `--backtest-cohort` sur historiques vieillis de $\ge 72\text{ h}$ pour l'audit immédiat. |

---

## 6. Go-to-Market Strategy (10 %)

1. **Jour 1 — Intégration Mekke.co (`gateway.py`) :** Exposition directe des indicateurs **« Prix juste (¥) »**, **« Part vite (% vente sous 72 h) »**, de la recherche 84k Neon (`POST /resale/search`) et de l'état réseau (`GET /network/status`).
2. **Mois 2–3 — Design Partners B2B :** Validation auprès de 3 à 5 marques de mode / revendeurs japonais et européens sur la précision *out-of-sample* (`BrierSkill` et `PriceSkill` journalisés à `0 mismatches`).
3. **Mois 4+ — API Multi-Marchés :** Extension du même contrat `ForecastChallenge` / `ItemOutcome` via `PricingMode` à **Yahoo! Auctions** (`auction`), Vinted, Grailed et Depop (`offer_negotiated`), puis aux verticaux à forte valeur unitaire détaillés dans [`INDUSTRY_EXPANSION.md`](INDUSTRY_EXPANSION.md).
