# PROPOSAL — Mekke Resale Intelligence Subnet

> **2026 Bittensor Global Hackathon — Track 1 : Build a Subnet**
> **Périmètre MVP :** Mercari Japon (1 mois) | **Checkpoint 2 :** 14 – 22 décembre 2026 | **Soumission finale :** 11 – 12 janvier 2027

---

## Résumé Exécutif

**Mekke Resale Intelligence** est un subnet Bittensor conçu pour transformer le marché fragmenté et opaque de la mode de seconde main en une **commodité de données B2B vérifiable en temps réel** et un **oracle de prix juste instantané**.

Là où les scrapers centralisés échouent face aux limitations géo-IP, produisent des données obsolètes et ne fournissent aucune garantie d'intégrité, notre subnet met en concurrence des mineurs décentralisés sur deux tâches complémentaires et objectivement vérifiables (**Option B**) :
1. **Collecte fraîche vérifiée (50 % du score)** : indexation en direct d'annonces normalisées sur Mercari Japon, auditée par *spot-checking* aléatoire du validateur.
2. **Oracle de prix juste instantané (50 % du score)** : prédiction du prix réel de vente sur des annonces **effectivement vendues** dont le prix final et l'identifiant direct ont été masqués par le validateur.

Ce mécanisme est protégé par des **portes éliminatoires strictes (*Hard Gates*)** ramenant immédiatement à `0` tout mineur menteur ou hors-sujet, et par une **auditabilité déterministe complète** (`logs/validator-*.jsonl` rejouable à `0 mismatches` via `subnet/rescore.py`).

**Mekke.co**, agrégateur de mode de seconde main déjà en production, constitue le premier consommateur organique et la vitrine publique du subnet via une passerelle API dédiée (`subnet/gateway.py`), ouvrant la voie aux marques de mode, maisons de luxe et analystes marché.

### Alignement avec les 6 critères du Jury

| Critère du Jury | Pondération | Réponse clé de Mekke Resale Intelligence |
| :--- | :---: | :--- |
| **1. Incentive Mechanism Design** | **30 %** | Option B (50 % collecte + 50 % oracle), *Hard Gates* à `0`, preuve anti-triche (`honest > weak > random == liar == 0`), rejeu déterministe (`0 mismatches`). |
| **2. Technical Execution** | **25 %** | Stack Python 3.10+ / Poetry / `bittensor` / `httpx` / `pydantic` / `fastapi` ; démo Localnet puis Bittensor Testnet (`netuid`, émissions on-chain). |
| **3. Market Relevance & Commercial Potential** | **15 %** | Indicateurs B2B actionnables (*Resale Retention Rate*, *Sell-through Velocity*, signaux faibles Japon) pour marques, maisons de luxe et analystes. |
| **4. Suitability for Bittensor** | **10 %** | Collecte géo-distribuée anti-blocage + compétition ouverte de modèles NLP/pricing multilingues (japonais → taxonomie unifiée). |
| **5. Scalability & Economic Sustainability** | **10 %** | Adaptateurs modulaires (Vinted, Grailed, Depop, Yahoo Auction) + revenus API B2B hors émissions. |
| **6. Go-to-Market Strategy** | **10 %** | Déploiement immédiat sur **Mekke.co** via `gateway.py` comme preuve de consommation réelle, puis ouverture B2B. |

---

## 1. Incentive Mechanism Design (30 %)

L'économie du subnet repose sur un principe fondamental : **aucun mineur ne peut obtenir de récompense durable sans fournir à la fois de la donnée fraîche authentique et une intelligence de valorisation réelle.**

### 1.1 Architecture du Scoring — Option B (50 % / 50 %)

À chaque ronde d'évaluation, le validateur attribue à chaque mineur $i$ un score composite $S_i \in [0, 1]$ :

$$S_i = G_i \times \left(0{,}50 \cdot S^{\text{collecte}}_i + 0{,}50 \cdot S^{\text{oracle}}_i\right)$$

où $G_i \in \{0, 1\}$ représente le produit des **portes éliminatoires (*Hard Gates*)**.

#### Tâche 1 — Collecte fraîche vérifiée (50 % du score)
- **Entrée :** Le validateur émet une requête ciblée (ex. marque, catégorie, mots-clés sur Mercari Japon).
- **Sortie attendue :** Le mineur retourne une liste d'annonces récentes et normalisées selon un schéma Pydantic strict : `brand`, `category`, `condition`, `price_jpy`, `status` (`on_sale` | `sold`), `url`, `timestamp`.
- **Vérification en direct (*Spot-Checking*) :** Le validateur sélectionne aléatoirement un sous-ensemble d'URLs renvoyées par le mineur et interroge directement Mercari pour vérifier l'existence de l'annonce, la cohérence du prix en JPY et l'exactitude du statut (`on_sale` / `sold`).
- **Critères de qualité :** Pertinence par rapport à la requête, fraîcheur des annonces, complétude des champs normalisés et latence de réponse.

#### Tâche 2 — Oracle de prix juste instantané (50 % du score)
- **Vérité terrain inaccessible à la triche :** Le validateur sélectionne une annonce **réellement vendue** (*sold*) sur Mercari Japon, **masque le prix final de vente et l'identifiant direct / URL**, puis transmet uniquement les métadonnées descriptives (titre, description, marque, catégorie, état, attributs) aux mineurs.
- **Sortie attendue :** Chaque mineur prédit le prix juste de transaction $\hat{p}_i$ en JPY.
- **Calcul du score :** Basé sur l'**erreur relative absolue** (ARE) par rapport au prix réel de vente $p^*$ :

$$\text{ARE}_i = \frac{|\hat{p}_i - p^*|}{\max(p^*, 1)}, \qquad S^{\text{oracle}}_i = \max\left(0,\; 1 - \text{ARE}_i\right)$$

Ce choix mathématique empêche les mineurs de tricher par simple lookup d'URL (l'identifiant est masqué) et récompense proportionnellement les modèles capables de comprendre les subtilités du marché japonais (état d'usure, éditions limitées, saisonnalité, formulations en japonais).

### 1.2 Portes éliminatoires (*Hard Gates*)

La moindre tentative de fraude ou de dégradation volontaire annule immédiatement le score ($G_i = 0$) :
1. **URL inexistante ou invalide :** Si une URL échantillonnée lors du *spot-check* renvoie une erreur 404/introuvable ou ne correspond pas à une annonce Mercari valide $\Rightarrow S_i = 0$.
2. **Prix ou statut falsifié :** Si le prix JPY ou le statut (`on_sale` vs `sold`) diffère de l'état vérifié en direct sur Mercari $\Rightarrow S_i = 0$.
3. **Réponse hors-sujet ou schéma invalide :** Si les annonces retournées ne correspondent pas à la requête émise ou violent le contrat Pydantic $\Rightarrow S_i = 0$.

### 1.3 Preuve Anti-Triche : 4 Profils de Mineurs Adversaires

Pour démontrer empiriquement la robustesse du mécanisme, le dépôt intègre nativement quatre comportements de mineurs sélectionnables via `--mode` dans `subnet/miner.py` et testés automatiquement dans `tests/test_adversaries.py` :

| Profil (`--mode`) | Comportement simulé | Comportement attendu du Validateur | Score attendu |
| :--- | :--- | :--- | :---: |
| **`honest`** | Collecte live sur Mercari + estimation de prix cohérente via modèle/heuristique marché. | Passe toutes les *Hard Gates*, forte fraîcheur, faible ARE sur l'oracle. | **Élevé (Top rank)** |
| **`weak`** | Sert un cache ancien ou des métadonnées partielles, estimation approximative. | Passe les *Hard Gates* si les URLs existent encore, mais pénalisé sur la fraîcheur et l'erreur oracle. | **Faible (> 0)** |
| **`random`** | Renvoie de vraies annonces Mercari existantes mais totalement hors-sujet par rapport à la requête. | Éliminé par la *Hard Gate* de pertinence hors-sujet. | **`0` strict** |
| **`liar`** | Fabrique des URLs inexistantes ou falsifie le prix/statut d'annonces réelles. | Éliminé immédiatement lors du *spot-check* en direct. | **`0` strict** |

**Invariant prouvé par la suite de tests :**
$$\text{Score}(\texttt{honest}) > \text{Score}(\texttt{weak}) > \text{Score}(\texttt{random}) = \text{Score}(\texttt{liar}) = 0$$

### 1.4 Auditabilité Déterministe (`0 mismatches`)

Chaque cycle du validateur (`subnet/validator.py`) journalise de manière immuable l'intégralité de la session dans `logs/validator-*.jsonl` :
- Requête émise et métadonnées de l'annonce masquée (avec référence de vérité terrain horodatée) ;
- Réponses brutes de chaque mineur ;
- Résultats du *spot-check* en direct ;
- Scores détaillés (Tâche 1, Tâche 2, *Hard Gates*) et vecteur de poids soumis on-chain (`set_weights`).

Un auditeur tiers peut exécuter `subnet/rescore.py` sur n'importe quel fichier `.jsonl` pour recalculer les scores de manière **100 % déterministe** et vérifier l'absence totale de divergence (`0 mismatches`).

---

## 2. Technical Execution (25 %)

L'exécution technique privilégie la sobriété, la reproductibilité et la livraison d'une boucle complète fonctionnelle sur **Localnet** puis sur **Bittensor Testnet** dans le calendrier d'un mois.

### 2.1 Stack Technique & Architecture Cible

- **Langage & Gestionnaire :** Python 3.10+, **Poetry** (`pyproject.toml`).
- **Cœur Bittensor :** `bittensor` (communication Dendrite/Axon, enregistrement `netuid`, soumission `set_weights`).
- **Réseau & Validation :** `httpx` (requêtes asynchrones vers Mercari), `pydantic` (contrats de données stricts), `fastapi` (passerelle API B2B & Mekke.co), `pytest` (tests unitaires et adversariaux).

```text
bittensor-hackathon/
├── GEMINI.md                  # Spécification et priorités d'ingénierie
├── PROPOSAL.md                # Ce document de proposition
├── README.md                  # Guide d'installation, résultats Localnet & Testnet
├── pyproject.toml             # Dépendances Poetry
├── subnet/
│   ├── protocol.py            # Définition Synapse (requête collecte + oracle masqué)
│   ├── mercari.py             # Client Mercari Japon (recherche + spot-check live)
│   ├── miner.py               # Mineur multi-profils (--mode honest|weak|random|liar)
│   ├── validator.py           # Boucle validateur, spot-check, logs .jsonl, set_weights
│   ├── scoring.py             # Formules Option B + Hard Gates déterministes
│   ├── rescore.py             # Audit indépendant des logs (vérification 0 mismatches)
│   └── gateway.py             # API HTTP FastAPI connectant Mekke.co et clients B2B
├── scripts/
│   ├── demo.sh                # Orchestration Localnet (1 validateur + 4 mineurs)
│   ├── testnet_setup.sh       # Création wallets + enregistrement Bittensor Testnet
│   └── testnet_run.sh         # Lancement session de validation on-chain
└── tests/
    ├── test_scoring.py        # Tests unitaires des formules et Hard Gates
    └── test_adversaries.py    # Preuve honest > weak > random == liar == 0
```

### 2.2 Flux d'Exécution & Vérification On-Chain

1. **Protocole (`subnet/protocol.py`) :** Une Synapse dédiée transporte conjointement la requête de collecte (Tâche 1) et le payload anonymisé de l'oracle de prix (Tâche 2).
2. **Boucle Validateur (`subnet/validator.py`) :**
   - Interroge `mercari.py` pour obtenir une annonce vendue récente et prépare le challenge masqué.
   - Envoie la Synapse aux mineurs enregistrés sur le `netuid`.
   - Exécute le *spot-check* sur les résultats de Tâche 1 et calcule l'ARE sur Tâche 2 via `scoring.py`.
   - Écrit le journal complet dans `logs/validator-*.jsonl` et met à jour les poids sur la blockchain via `set_weights`.
3. **Passerelle Applicative (`subnet/gateway.py`) :** Expose des endpoints REST FastAPI permettant à **Mekke.co** et aux clients B2B de requêter les annonces vérifiées et les estimations de prix juste sans manipuler directement l'infrastructure Bittensor.

### 2.3 Feuille de Route MVP (1 Mois)

| Jalon | Période | Livrables techniques |
| :--- | :--- | :--- |
| **Phase 1 : Fondations & Protocole** | Semaine 1 | `pyproject.toml`, `protocol.py`, client `mercari.py` (recherche + vérification unitaire). |
| **Phase 2 : Moteur de Scoring & Mineurs** | Semaine 2 | `scoring.py` (Option B + *Hard Gates*), `miner.py` (`honest`, `weak`, `random`, `liar`), `test_scoring.py` & `test_adversaries.py`. |
| **Phase 3 : Checkpoint 2 & Localnet** | **14 – 22 déc. 2026** | `validator.py`, `rescore.py` (`0 mismatches`), `scripts/demo.sh` (1 validateur + 4 mineurs sur Localnet). |
| **Phase 4 : Testnet & Passerelle Mekke** | Semaine 4 → **11 – 12 janv. 2027** | `testnet_setup.sh`, `testnet_run.sh` (émissions on-chain sur Bittensor Testnet), `gateway.py` connecté à Mekke.co, `README.md` finalisé. |

---

## 3. Market Relevance & Commercial Potential (15 %)

Le marché mondial de la mode de seconde main connaît une croissance structurelle, mais souffre d'un déficit critique de données fiables, standardisées et temps réel.

### 3.1 Le Problème B2B : Opacité & Données Périmées
Les maisons de luxe, marques de mode et analystes financiers prennent des décisions de pricing, de production et de lutte contre la dévalorisation sans visibilité claire sur la valeur réelle de leurs pièces sur le marché secondaire. Les fournisseurs de données classiques reposent sur des scrapers centralisés fragiles, facilement bloqués, et incapables de garantir qu'une annonce est encore active ou que son prix reflète une transaction réelle.

### 3.2 Pourquoi commencer par le Japon (Mercari) ?
Le Japon est l'un des marchés de seconde main les plus matures, liquides et exigeants au monde pour le luxe, le streetwear et les pièces d'archives. **Mercari Japon** concentre un volume massif de transactions réelles quotidiennes, faisant du marché japonais un **indicateur avancé (*leading indicator*)** des tendances mondiales de valorisation et de désirabilité des marques.

### 3.3 Commodités & Indicateurs Livrés aux Clients Cibles

| Segment Client B2B | Besoin critique | Signaux fournis par le Subnet |
| :--- | :--- | :--- |
| **Maisons de luxe** | Protéger la désirabilité et surveiller la rétention de valeur par collection/SKU. | **Resale Retention Rate** (ratio prix de revente réel / prix retail), détection précoce de décote. |
| **Marques de mode & Streetwear** | Ajuster les volumes de production et repérer les pièces virales par région. | **Sell-through Velocity** (vitesse d'écoulement entre mise en ligne et statut `sold`), **signaux faibles géographiques** (émergence au Japon avant l'Occident). |
| **Analystes marché & Fonds** | Quantifier la santé réelle d'une marque au-delà des déclarations trimestrielles. | Flux structuré et auditable de transactions vérifiées + **Oracle de prix juste instantané** par attributs. |

---

## 4. Suitability for Bittensor (10 %)

Un subnet Bittensor n'est pas un simple habillage Web3 autour d'un script Python : il résout deux goulots d'étranglement structurels impossibles à résoudre efficacement de manière centralisée.

1. **Collecte géo-distribuée et résilience anti-bot :**
   Les plateformes de seconde main comme Mercari limitent fortement les requêtes provenant d'adresses IP uniques ou de datacenters centralisés. Sur Bittensor, des dizaines de mineurs indépendants répartis géographiquement assurent une couverture continue et résiliente, tout en étant **économiquement incités à ne jamais mentir** grâce au *spot-checking* et aux *Hard Gates*.
2. **Compétition ouverte sur le NLP multilingue et le Pricing :**
   Comprendre une annonce japonaise (« 美品 », « 付属品完備 », « 訳あり »), la normaliser dans une taxonomie B2B internationale (marque, catégorie, état) et prédire son prix de vente exact sur un item masqué est un problème d'intelligence artificielle à part entière. Bittensor permet à des mineurs d'itérer librement sur leurs modèles (LLM fine-tunés, vision par ordinateur, XGBoost/réseaux tabulaires sur historiques) : **les meilleurs modèles captent mécaniquement la majorité des émissions.**

---

## 5. Scalability & Economic Sustainability (10 %)

### 5.1 Extensibilité Multi-Plateformes (Post-MVP)
Bien que le MVP de 1 mois se concentre exclusivement sur **Mercari Japon** afin de garantir une exécution irréprochable avant le 12 janvier 2027, l'architecture du client et du protocole est conçue par **adaptateurs modulaires**.
- **Phase post-MVP :** Ajout transparent de nouvelles sources géographiques et sectorielles — **Yahoo Auctions** (Japon), **Vinted** (Europe), **Grailed** (Amérique du Nord / Menswear & Archives), **Depop** (UK / US Gen-Z).
- **Normalisation unifiée :** Le schéma Pydantic de la Synapse reste identique quel que soit le marketplace d'origine, permettant aux clients B2B de comparer le *Resale Retention Rate* d'une même pièce à Tokyo, Paris et New York.

### 5.2 Modèle Économique Hybride (Hors Émissions)
La pérennité d'un subnet Bittensor exige une demande réelle externe aux émissions de TAO :
1. **Amorçage par les émissions TAO :** Finance l'infrastructure de collecte distribuée et la R&D des modèles de pricing des mineurs.
2. **Revenus API B2B via `gateway.py` :**
   - **Accès Flux Temps Réel & Historique :** Abonnements SaaS / API pour analystes, marques et maisons de luxe.
   - **API Oracle de Prix Juste :** Facturation à l'usage (au millier d'appels) pour les plateformes de revente, assureurs ou acteurs de la finance cherchant une estimation instantanée.
   - **Flux de valeur :** Une part des revenus commerciaux B2B alimente la soutenabilité du validateur et la demande organique autour du subnet, réduisant la dépendance pure aux émissions inflationnistes.

---

## 6. Go-to-Market Strategy (10 %)

Contrairement à la majorité des projets de hackathon qui doivent chercher un premier utilisateur après le concours, notre subnet dispose déjà d'un **débouché de production immédiat**.

### 6.1 Phase 1 — Mekke.co comme Premier Consommateur Organique (Jour 1)
**Mekke.co** (dépôt voisin `~/dev/japanese-fashion`), notre agrégateur de mode de seconde main japonaise déjà en ligne, est intégré directement au subnet via `subnet/gateway.py` :
- **Vitrine publique :** Les utilisateurs de Mekke.co bénéficient d'annonces vérifiées plus fraîches et d'un indicateur de « prix juste estimé » propulsé en direct par les mineurs du subnet.
- **Boucle de rétroaction réelle :** Le trafic réel de Mekke.co génère des requêtes organiques qui valident la latence, la pertinence et la valeur commerciale de la passerelle API dès le MVP.

### 6.2 Phase 2 — Ouverture B2B (Post-Hackathon)
1. **Design Partners (Mois 2–3) :** Onboarding de 3 à 5 marques de mode / studios d'analyse via des tableaux de bord *Resale Retention Rate* & *Sell-through Velocity* basés sur les données japonaises.
2. **API Commerciale Multi-Marchés (Mois 4+) :** Lancement de l'offre commerciale complète couvrant Japon + Europe + US (Mercari, Yahoo Auctions, Vinted, Grailed, Depop) avec SLA de fraîcheur et auditabilité garantie par les preuves on-chain du subnet.
