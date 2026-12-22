# suivi-depenses

Suivi automatique de comptes bancaires (Revolut, BNP Paribas) par open banking, avec des notifications Telegram.

## Fonctionnalités

- Une notification Telegram pour chaque opération comptabilisée (débit ou crédit).
- Un bilan hebdomadaire le lundi (semaine précédente), un bilan de mi-mois le 14 (du 1er au 13, avec une projection des sorties en fin de mois) et un bilan mensuel le 1er (mois précédent).
- Chaque bilan donne les entrées, les sorties, le solde net, la répartition par banque et les plus grosses dépenses.
- Les virements entre comptes personnels peuvent être exclus des bilans à partir de mots-clés.
- Un rappel est envoyé 7 jours avant l'expiration de l'accès bancaire (180 jours en général).

## Fonctionnement

- L'accès aux banques passe par [Enable Banking](https://enablebanking.com), un agrégateur agréé PSD2. Les banques limitent la lecture à environ 4 accès par jour et par compte.
- Un service Railway en mode *Cron Job* lance `python suivi.py auto` toutes les 6 h, puis s'arrête. Ce passage synchronise les comptes et envoie les bilans du jour, une seule fois chacun, à partir de 7 h (heure de Paris).
- Les données sont stockées dans PostgreSQL, dans des tables préfixées `suivi_`, ce qui permet de partager une base existante. Sans `DATABASE_URL`, une base SQLite locale est utilisée.
- Seules les opérations comptabilisées sont prises en compte, avec un délai de 0 à 6 h. La première synchronisation d'un compte importe 30 jours d'historique sans envoyer de notification.

## Organisation

| Chemin | Rôle |
|---|---|
| `suivi.py` | le programme (ligne de commande et cron) |
| `railway.json` | commande de démarrage du service Railway |
| `requirements.txt` | dépendances Python |
| `sql/requetes_analyse.sql` | requêtes d'analyse des dépenses sur PostgreSQL |

La configuration locale (`.env`), la clé privée Enable Banking (`secrets/`) et la base SQLite ne sont pas versionnées.

## Configuration

| Variable | Rôle |
|---|---|
| `EB_APP_ID` | Application ID Enable Banking |
| `EB_PRIVATE_KEY` | contenu de la clé `.pem` (déploiement) |
| `EB_PRIVATE_KEY_PATH` | chemin de la clé `.pem` (local, si `EB_PRIVATE_KEY` est absente) |
| `EB_REDIRECT_URL` | URL de redirection déclarée dans l'application Enable Banking (liaison d'un compte uniquement) |
| `DATABASE_URL` | URL PostgreSQL ; sans elle, SQLite local |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | bot et conversation Telegram ; sans eux, les messages sont affichés dans le terminal |
| `SUIVI_VIREMENTS_INTERNES` | facultatif : mots-clés des virements internes, séparés par des virgules |
| `SUIVI_NOTIF_ZERO` | facultatif : `0` désactive le message « zéro nouvelle opération » |
| `SUIVI_TZ`, `SUIVI_DB` | facultatif : fuseau horaire (`Europe/Paris`) et chemin de la base SQLite |

## Installation locale

1. Création de l'environnement virtuel et installation des dépendances :
   ```bash
   python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
   ```
2. Création d'un fichier `.env` contenant les variables de la section Configuration.
3. Dépôt de la clé privée Enable Banking dans `secrets/enablebanking.pem`.
4. Chargement des variables :
   ```bash
   set -a; . ./.env; set +a
   ```

## Commandes

```bash
python suivi.py banques FR --filtre revolut   # banques disponibles
python suivi.py lier "Revolut" FR             # liaison d'un compte (interactive)
python suivi.py synchro                       # nouvelles opérations, avec notifications
python suivi.py synchro --jours 130           # import d'historique, sans notification
python suivi.py bilan                         # bilan de la semaine précédente
python suivi.py bilan --semaine-en-cours      # bilan de la semaine en cours
python suivi.py bilan --mois                  # bilan du mois en cours (--mois-precedent : mois dernier)
python suivi.py bilan --mi-mois               # bilan du 1er au 13 du mois en cours
python suivi.py auto                          # passage du cron
```

## Liaison d'un compte bancaire

Liaison en local, car elle exige une connexion à la banque dans le navigateur.

1. Recherche du nom exact de la banque : `python suivi.py banques FR --filtre revolut`.
2. Lancement de la liaison : `python suivi.py lier "Revolut" FR`.
3. Ouverture du lien affiché et validation auprès de la banque.
4. Copie dans le terminal de l'adresse complète de redirection (`EB_REDIRECT_URL?code=...`).
5. Enregistrement de la session en base, avec `DATABASE_URL` pointant vers la `DATABASE_PUBLIC_URL` de Railway.
6. Premier import : `python suivi.py synchro` (30 jours d'historique, sans notification).

Ajout d'une autre banque (BNP Paribas) par la même procédure, sans modification du déploiement : le cron lit tous les comptes enregistrés.

## Déploiement sur Railway

1. Création d'un service depuis ce dépôt GitHub, sans domaine public.
2. Définition des variables : `DATABASE_URL=${{Postgres.DATABASE_URL}}`, `EB_APP_ID`, `EB_PRIVATE_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, et les variables facultatives.
3. Réglage du Cron Schedule : `0 1,7,13,19 * * *` (UTC). Commande de démarrage fournie par `railway.json`.
4. Vérification par un passage manuel : `railway cron run`.
