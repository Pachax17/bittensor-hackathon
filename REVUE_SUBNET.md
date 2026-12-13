# Revue du subnet Mekke Resale Intelligence : consignes pour l'agent

Base : commit `35790f0` du dépôt `bittensor-hackathon`. Contexte : 2026 Bittensor Global Hackathon, Track 1, clôture annoncée le 12 janvier 2027 (testnet et NetUID exigés).

## Comment travailler

- Vérifie chaque constat dans le code avant de le corriger.
- Traite les priorités dans l'ordre (P0, puis P1, puis P2), un commit par correctif, avec un test.
- Propose un plan avant de modifier la formule de scoring.
- N'ajoute aucun contournement de blocage anti-bot (rotation d'IP, proxys, imitation de navigateur).
- Ne présente jamais un résultat obtenu hors ligne comme un résultat réel.

## État constaté

- 24 tests passent, tous hors ligne (le README en annonce 19).
- **Vérifié par exécution** : un mineur renvoyant 3 annonces du catalogue, 7 inventées (dates dans le futur) et le prix retrouvé à partir de l'article masqué obtient **0,999**, contre 0,936 pour le mineur honnête du localnet. Test fait sur `score_response`, hors ligne, avec contrôles simulés sur les 3 premières annonces.
- Les autres constats viennent de la lecture du code.

## P0 : le mécanisme de scoring

| # | Problème | Où | Correction attendue | Critère de réussite |
|---|---|---|---|---|
| 1 | Le prix d'un article vendu se retrouve par son titre et sa date | `validator.py`, `protocol.py` | Faire prédire, pour des annonces encore en vente, la vente sous 72 h et le prix ; noter après coup | La réponse n'est pas connue au moment de la requête |
| 2 | Seules les 3 premières annonces sont contrôlées | `spot_check_listings` | Tirage aléatoire, avec graine journalisée pour le rejeu | 7 fausses annonces sur 10 sont détectées dans la proportion attendue du tirage |
| 3 | Marque et date déclarées par le mineur ; date future = fraîcheur maximale | `scoring.py` | Comparer à ce que le validateur lit ; rejeter les dates futures | Une date future ou une marque falsifiée donne 0 |
| 4 | Repli silencieux sur le catalogue fictif en mode live | `validator.py` | Échouer explicitement ; filtrer la recherche sur le statut vendu si besoin | Aucune donnée fictive avec `--live` |
| 5 | Le mode hors ligne est le défaut, y compris pour `testnet_run.sh` | `scripts/`, `validator.py` | Passer `--live` ; refuser `--onchain` en mode hors ligne | Impossible de publier des poids issus de données fictives |
| 6 | Tolérance de prix nulle ; erreur réseau assimilée à « annonce inexistante » | `scoring.py`, `mercari.py` | Distinguer erreur de contrôle et absence ; définir une tolérance | Un mineur honnête n'est pas mis à 0 par un timeout |

Scénario à ajouter à `tests/test_adversaries.py` : le mineur tricheur décrit plus haut doit finir sous le mineur honnête.

## P0 : le testnet

| # | Problème | Correction attendue |
|---|---|---|
| 7 | `testnet_run.sh` n'active pas `--discover-metagraph` : l'UID devient la position dans la liste, les poids iraient aux mauvais mineurs | Lire les UID et hotkeys dans le metagraph |
| 8 | `testnet_setup.sh` inscrit les wallets sur un subnet existant (NetUID 1 par défaut) sans créer le tien | Ajouter la création du subnet et exiger un `NETUID` explicite |
| 9 | `bittensor>=8.0.0` alors que le code vise la version 11 | `>=11.3.11`, puis mettre à jour `poetry.lock` |

## P1 : mécanisme, produit et données

- Envoyer le même défi à tous les mineurs.
- Sanctionner les copies (seulement signalées aujourd'hui), sans pénaliser deux mineurs honnêtes qui trouvent les mêmes annonces.
- Rattacher l'historique des scores à la hotkey, pas à l'URL.
- Noter la couverture des nouvelles annonces et la latence (`PROPOSAL.md` cite la latence, le code ne la note pas).
- Passerelle : vérifier les réponses des mineurs avant de les servir ; signer les requêtes ; authentification et quotas.
- Stocker l'historique des annonces et des ventes.
- Calculer le taux d'écoulement sur une cohorte suivie dans le temps, pas sur les 10 dernières annonces.

## P2 : dossier

- Aligner `PROPOSAL.md`, `README.md` et le code (contrôle « aléatoire », latence, 19 tests, scores hors ligne).
- Retirer l'argument « résilience anti-bot ».
- Déclarer ce qui existait avant le hackathon (Mekke.co) et le travail fait pendant.
- Ajouter une licence, la vidéo de démo, le pitch, les coûts et les revenus estimés, des prospects.
- Retirer des documents publics les références à `GEMINI.md` (volontairement ignoré par git).
- `.gitignore` contient `GUIDE_COMPREHNESION.md` (faute de frappe) : `GUIDE_COMPREHENSION.md` est donc publié. Confirmer avec Luap s'il doit l'être.

## À vérifier par Luap (pas par l'agent)

- Droits d'accès et de revente : les conditions américaines de Mercari interdisent les robots et le scraping ([règles](https://www.mercari.com/help_center/article/341)) ; les conditions japonaises complètes n'ont pas été vérifiées.
- Critères officiels : la page HackQuest n'a pas pu être ouverte. Pondérations reprises de `PROPOSAL.md` : mécanisme 30 %, technique 25 %, marché 15 %, Bittensor 10 %, échelle 10 %, mise sur le marché 10 %.

Note indicative actuelle : 49/100.
